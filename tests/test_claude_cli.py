from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import time
from pathlib import Path

import pytest

from assistant.claude_cli import (
    BUILTIN_PLUGINS,
    ClaudeAuthError,
    ClaudeCLI,
    ClaudeError,
    ClaudeLimitError,
    ClaudeTimeout,
    classify_failure,
    parse_result,
)

posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")

TOKEN = "sk-ant-oat01-fake-token-for-tests"
PROFILE = "PROFILE-TEXT о'зим"

FAKE_CLAUDE = r'''
import json, os, stat, subprocess, sys, time

argv = sys.argv[1:]
prompt_file = argv[argv.index("--system-prompt-file") + 1]
token = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "")
mode = os.environ.get("FAKE_MODE", "ok")
log = os.environ["FAKE_LOG"]
record = {
    "argv": argv,
    "stdin": sys.stdin.buffer.read().decode("utf-8"),
    "env": dict(os.environ),
    "cwd": os.getcwd(),
    "files": os.listdir("."),
    "pid": os.getpid(),
    "prompt_file": prompt_file,
    "prompt": open(prompt_file, encoding="utf-8").read(),
    "prompt_mode": stat.S_IMODE(os.stat(prompt_file).st_mode),
    "dir_mode": stat.S_IMODE(os.stat(".").st_mode),
}
if mode == "sleep":
    # The grandchild would write this file if it outlived the timeout.
    code = "import sys, time; time.sleep(3); open(sys.argv[1], 'w').close()"
    subprocess.Popen([sys.executable, "-c", code, log + ".survived"])
with open(log, "w", encoding="utf-8") as stream:
    json.dump(record, stream)

def result(text, **extra):
    data = {"type": "result", "subtype": "success", "is_error": False, "result": text}
    data.update(extra)
    print(json.dumps(data))

if mode == "ok":
    if "stream-json" in argv:
        print(json.dumps({"type": "system", "subtype": "init", "tools": [], "mcp_servers": [],
                          "plugins": [], "skills": [], "apiKeySource": "none", "model": "m"}))
    result("  Salom!  \n")
elif mode == "sleep":
    time.sleep(60)
elif mode == "limit_epoch":
    result("Claude AI usage limit reached|1760000000", is_error=True)
    sys.exit(1)
elif mode == "limit_text":
    result("You've hit your limit · resets 3pm (Asia/Tashkent)", is_error=True)
    sys.exit(1)
elif mode == "auth":
    result("Failed to authenticate: OAuth token " + token + " is invalid", is_error=True,
           api_error_status=401)
    sys.exit(1)
elif mode == "crash":
    sys.stderr.write("segfault somewhere\n")
    sys.exit(3)
elif mode == "empty":
    result("   ")
elif mode == "echo_token":
    sys.stderr.write("debug: " + token + "\n")
    sys.exit(1)
'''


def install_fake_claude(directory: Path) -> str:
    script = directory / "claude"
    if os.name != "nt":
        script.write_text(f"#!{sys.executable}\n{FAKE_CLAUDE}", encoding="utf-8")
        script.chmod(0o755)
        return str(script)
    # Windows has no shebangs; the launcher that pip uses for console scripts does the same job.
    from pip._vendor.distlib.scripts import ScriptMaker

    source = directory / "src"
    source.mkdir()
    (source / "claude.py").write_text(f"#!python\n{FAKE_CLAUDE}", encoding="utf-8")
    maker = ScriptMaker(str(source), str(directory), add_launchers=True)
    maker.executable = sys.executable
    (path,) = [p for p in maker.make("claude.py") if p.endswith(".exe")]
    return path


class Fake:
    def __init__(self, tmp_path: Path, monkeypatch) -> None:
        self.binary = install_fake_claude(tmp_path)
        self.log = tmp_path / "record.json"
        self.workdir = tmp_path / "run"
        self.monkeypatch = monkeypatch
        monkeypatch.setenv("FAKE_LOG", str(self.log))

    def cli(self, mode: str = "ok", **kwargs) -> ClaudeCLI:
        self.monkeypatch.setenv("FAKE_MODE", mode)
        kwargs.setdefault("timeout", 30)
        return ClaudeCLI(self.binary, workdir=self.workdir, **kwargs)

    @property
    def record(self) -> dict:
        return json.loads(self.log.read_text(encoding="utf-8"))


@pytest.fixture
def fake(tmp_path, monkeypatch) -> Fake:
    return Fake(tmp_path, monkeypatch)


# --- how the process is started ---------------------------------------------


async def test_reply_is_stripped_and_inputs_stay_out_of_argv(fake):
    message = "SECRET-MESSAGE шахсий 👍"
    assert await fake.cli().generate(PROFILE, message) == "Salom!"
    record = fake.record
    assert record["stdin"] == message
    assert record["prompt"] == PROFILE
    arguments = " ".join(record["argv"])
    assert "SECRET-MESSAGE" not in arguments and "PROFILE-TEXT" not in arguments
    assert list(fake.workdir.iterdir()) == []


@posix_only
async def test_prompt_file_and_directory_modes(fake):
    await fake.cli().generate(PROFILE, "hi")
    assert fake.record["prompt_mode"] == 0o600
    assert fake.record["dir_mode"] == 0o700
    assert stat.S_IMODE(fake.workdir.stat().st_mode) == 0o700


async def test_runs_in_its_own_empty_directory(fake):
    await fake.cli().generate(PROFILE, "hi")
    record = fake.record
    assert os.path.samefile(record["cwd"], fake.workdir)
    assert record["files"] == [os.path.basename(record["prompt_file"])]


async def test_prompt_file_is_removed_after_a_failure(fake):
    with pytest.raises(ClaudeError):
        await fake.cli("crash").generate(PROFILE, "hi")
    assert list(fake.workdir.iterdir()) == []


async def test_no_shell(fake, tmp_path):
    target = tmp_path / "pwned"
    text = f'$(touch {target}); `touch {target}` & echo x > "{target}"'
    await fake.cli(model=text).generate(text, text)
    assert not target.exists()
    assert fake.record["stdin"] == text
    assert fake.record["argv"][-1] == text


async def test_isolation_flags_in_order(fake):
    await fake.cli(effort="high").generate(PROFILE, "hi")
    argv = fake.record["argv"]
    settings = json.loads(argv[3])
    assert argv == [
        "-p",
        "--safe-mode",
        "--settings",
        argv[3],
        "--tools",
        "",
        "--strict-mcp-config",
        "--setting-sources",
        "",
        "--disable-slash-commands",
        "--no-session-persistence",
        "--system-prompt-file",
        fake.record["prompt_file"],
        "--output-format",
        "json",
        "--effort",
        "high",
    ]
    assert settings["disableAllHooks"] is True
    assert settings["enabledPlugins"] == {name: False for name in BUILTIN_PLUGINS}
    assert "--bare" not in argv and "--mcp-config" not in argv


def test_optional_flags(tmp_path):
    cli = ClaudeCLI("claude", workdir=tmp_path, model="opus")
    assert cli.build_command("f", "stream-json")[-3:] == ["--verbose", "--model", "opus"]


async def test_child_environment(fake, monkeypatch):
    removed = (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "TELEGRAM_BOT_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_FOUNDRY",
        "CLAUDECODE",
        "CLAUDE_CODE_ENTRYPOINT",
        "CLAUDE_CODE_SIMPLE",
    )
    for name in removed:
        monkeypatch.setenv(name, "parent-value")
    monkeypatch.setenv("HOME", "/home/test")
    await fake.cli().generate(PROFILE, "hi")
    env = fake.record["env"]
    assert [name for name in removed if name in env] == []
    assert env["HOME"] == "/home/test"
    assert env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
    assert env["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] == "1"


# --- token ------------------------------------------------------------------


async def test_token_only_reaches_the_child_environment(fake, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "parent-token")
    cli = fake.cli(oauth_token=TOKEN)
    await cli.generate(PROFILE, "hi")
    record = fake.record
    assert record["env"].pop("CLAUDE_CODE_OAUTH_TOKEN") == TOKEN
    assert TOKEN not in json.dumps(record)
    assert TOKEN not in repr(cli)
    assert os.environ["CLAUDE_CODE_OAUTH_TOKEN"] == "parent-token"


async def test_token_is_redacted(fake):
    with pytest.raises(ClaudeError) as caught:
        await fake.cli("echo_token", oauth_token=TOKEN).generate(PROFILE, "hi")
    assert TOKEN not in str(caught.value)
    assert "[REDACTED]" in str(caught.value)


async def test_rejected_token_message(fake):
    with pytest.raises(ClaudeAuthError) as caught:
        await fake.cli("auth", oauth_token=TOKEN).generate(PROFILE, "hi")
    text = str(caught.value)
    assert "claude setup-token" in text
    assert "CLI said: Failed to authenticate: OAuth token [REDACTED]" in text
    assert TOKEN not in text + caught.value.detail


async def test_missing_login_message(fake):
    with pytest.raises(ClaudeAuthError, match="/login"):
        await fake.cli("auth").generate(PROFILE, "hi")


async def test_inspect(fake):
    label = "subscription token from .env"
    result = await fake.cli(oauth_token=TOKEN, auth_label=label).inspect()
    assert result["auth"] == label
    assert result["reply"] == "Salom!"
    assert result["init"]["tools"] == [] and result["init"]["apiKeySource"] == "none"
    assert fake.record["stdin"] == "ping"
    assert fake.record["prompt"] == "Reply with exactly: OK"
    assert fake.cli().auth_mode == "this machine's claude login"


# --- failures ---------------------------------------------------------------


async def test_timeout_kills_the_whole_tree(fake, tmp_path):
    started = time.monotonic()
    with pytest.raises(ClaudeTimeout):
        await fake.cli("sleep", timeout=1.5).generate(PROFILE, "hi")
    assert time.monotonic() - started < 5
    assert fake.record["pid"]  # the process really was running
    await asyncio.sleep(3.5)
    assert not Path(str(fake.log) + ".survived").exists()
    assert list(fake.workdir.iterdir()) == []


async def test_cancellation_kills_the_whole_tree(fake):
    task = asyncio.ensure_future(fake.cli("sleep").generate(PROFILE, "hi"))
    while not fake.log.exists():
        await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(3.5)
    assert not Path(str(fake.log) + ".survived").exists()


async def test_limits(fake):
    with pytest.raises(ClaudeLimitError) as caught:
        await fake.cli("limit_epoch").generate(PROFILE, "hi")
    assert caught.value.resets_at == 1760000000
    assert caught.value.detail == "Claude AI usage limit reached"

    with pytest.raises(ClaudeLimitError) as caught:
        await fake.cli("limit_text").generate(PROFILE, "hi")
    assert caught.value.resets_at is None
    assert caught.value.reset_text == "3pm (Asia/Tashkent)"
    assert "resets 3pm (Asia/Tashkent)" in str(caught.value)


async def test_crash_empty_and_missing_binary(fake, tmp_path):
    with pytest.raises(ClaudeError, match="segfault"):
        await fake.cli("crash").generate(PROFILE, "hi")
    with pytest.raises(ClaudeError, match="empty"):
        await fake.cli("empty").generate(PROFILE, "hi")
    with pytest.raises(ClaudeError, match="not found"):
        await ClaudeCLI(str(tmp_path / "nope"), workdir=fake.workdir).generate(PROFILE, "hi")
    assert list(fake.workdir.iterdir()) == []


@pytest.mark.parametrize(
    "message, status, expected",
    [
        ("anything", 429, ClaudeLimitError),
        ("You're out of extra usage", None, ClaudeLimitError),
        ("You've hit your usage limit", None, ClaudeLimitError),
        ("rate_limit_error", None, ClaudeLimitError),
        ("anything", 401, ClaudeAuthError),
        ("anything", 403, ClaudeAuthError),
        ("Not logged in · Please run /login", None, ClaudeAuthError),
        ("Invalid API key", None, ClaudeAuthError),
        ("overloaded", 529, ClaudeError),
    ],
)
def test_classify_failure(message, status, expected):
    assert type(classify_failure(message, status)) is expected


def test_classify_failure_shortens_text():
    assert len(str(classify_failure("x" * 5000))) < 600
    assert len(classify_failure("not logged in " + "x" * 5000).detail) == 300


def test_parse_result():
    good = json.dumps({"subtype": "success", "is_error": False, "result": " hi "})
    assert parse_result(0, f"noise\n{good}\n\n", "") == "hi"
    with pytest.raises(ClaudeError, match="error_during_execution"):
        parse_result(1, json.dumps({"subtype": "error_during_execution"}), "")
    with pytest.raises(ClaudeError, match="exit code 7"):
        parse_result(7, "", "")
    with pytest.raises(ClaudeError, match="plain text"):
        parse_result(0, "plain text", "")
    with pytest.raises(ClaudeLimitError):
        failed = {"subtype": "success", "is_error": True, "result": "x", "api_error_status": 429}
        parse_result(1, json.dumps(failed), "")

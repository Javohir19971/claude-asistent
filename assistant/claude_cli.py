"""Runs one isolated `claude -p` process per reply, billed to the Claude subscription.

Never uses a shell, never uses an Anthropic API key. Conversation text goes through
stdin and the system prompt through a private temporary file, so neither shows up in `ps`.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .store import ensure_private_dir

# Every plugin built into CLI 2.1.345, read from the stream-json init event.
# `python bot.py --check-claude` fails if a different CLI version loads another one.
BUILTIN_PLUGINS = (
    "cc-plugin-agents-md@builtin",
    "cc-plugin-telemetry@builtin",
    "cc-plugin-plugin-authoring@builtin",
    "cc-plugin-privacy@builtin",
    "cc-plugin-verbs@builtin",
)

ISOLATION_SETTINGS: Dict[str, Any] = {
    "disableAllHooks": True,
    "enabledPlugins": {name: False for name in BUILTIN_PLUGINS},
}

_STRIPPED_ENV = {
    "TELEGRAM_BOT_TOKEN",
    "PEXELS_API_KEY",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    # Set by --bare; it turns OAuth logins off.
    "CLAUDE_CODE_SIMPLE",
}

_LIMIT = re.compile(
    r"usage limit|hit your (usage )?limit|limit reached|rate[ _-]?limit"
    r"|out of (extra )?usage|quota",
    re.IGNORECASE,
)
_AUTH = re.compile(
    r"not logged in|/login|invalid api key|authentication|unauthori[sz]ed|oauth token",
    re.IGNORECASE,
)
_EPOCH = re.compile(r"\s*\|\s*(\d{10})\b")
_RESET_TEXT = re.compile(r"\bresets?\s+(?:at\s+)?([^\n|·]{1,60})", re.IGNORECASE)


class ClaudeError(Exception):
    """Generation failed. The message is safe to show to the owner."""


class ClaudeTimeout(ClaudeError):
    pass


class ClaudeAuthError(ClaudeError):
    def __init__(self, message: str, detail: str = "") -> None:
        super().__init__(message)
        self.detail = detail


class ClaudeLimitError(ClaudeError):
    def __init__(
        self, detail: str = "", resets_at: Optional[float] = None, reset_text: str = ""
    ) -> None:
        when = reset_text or (f"at epoch {int(resets_at)}" if resets_at else "time unknown")
        super().__init__(f"Claude subscription usage limit reached (resets {when})")
        self.detail = detail
        self.resets_at = resets_at
        self.reset_text = reset_text


def classify_failure(message: str, status: Optional[int] = None) -> ClaudeError:
    """Turn CLI error text into the matching exception. Returns it, does not raise."""
    message = message.strip()
    if status == 429 or _LIMIT.search(message):
        epoch = _EPOCH.search(message)
        detail = _EPOCH.sub("", message).strip()
        reset = _RESET_TEXT.search(detail)
        return ClaudeLimitError(
            detail[:500],
            float(epoch.group(1)) if epoch else None,
            reset.group(1).strip() if reset else "",
        )
    if status in (401, 403) or _AUTH.search(message):
        return ClaudeAuthError(
            "Claude is not logged in. Run `claude` on this machine and use /login.",
            message[:300],
        )
    return ClaudeError(f"Claude failed: {message[:500]}")


def parse_result(returncode: Optional[int], stdout: str, stderr: str) -> str:
    """Extract the reply from the CLI's final JSON line, or raise a ClaudeError."""
    lines = [line for line in stdout.splitlines() if line.strip()]
    data: Any = None
    if lines:
        try:
            data = json.loads(lines[-1])
        except ValueError:
            data = None
    if not isinstance(data, dict):
        raise classify_failure(stderr.strip() or stdout.strip() or f"exit code {returncode}")

    result = data.get("result")
    result = result if isinstance(result, str) else ""
    if data.get("is_error") or data.get("subtype") != "success":
        message = "\n".join(part for part in (result.strip(), stderr.strip()) if part)
        raise classify_failure(
            message or f"{data.get('subtype') or 'unknown error'} (exit code {returncode})",
            data.get("api_error_status"),
        )
    if not result.strip():
        raise ClaudeError("Claude returned an empty reply")
    return result.strip()


def build_env(oauth_token: str = "") -> Dict[str, str]:
    """Environment for the child: no API keys, no bot token, no other providers."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("ANTHROPIC_") and key not in _STRIPPED_ENV
    }
    env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
    env["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] = "1"
    if oauth_token:
        env["CLAUDE_CODE_OAUTH_TOKEN"] = oauth_token
    return env


class ClaudeCLI:
    def __init__(
        self,
        claude_bin: str,
        *,
        workdir: Path,
        model: str = "",
        effort: str = "low",
        timeout: float = 120,
        oauth_token: str = "",
        auth_label: str = "",
    ) -> None:
        self.claude_bin = claude_bin
        self.workdir = Path(workdir)
        self.model = model
        self.effort = effort
        self.timeout = timeout
        self._oauth_token = oauth_token
        self._auth_label = auth_label

    def __repr__(self) -> str:
        return (
            f"ClaudeCLI({self.claude_bin!r}, model={self.model!r}, "
            f"effort={self.effort!r}, auth={self.auth_mode!r})"
        )

    @property
    def auth_mode(self) -> str:
        if self._auth_label:
            return self._auth_label
        return "subscription token" if self._oauth_token else "this machine's claude login"

    def build_command(self, prompt_file: str, output_format: str = "json") -> List[str]:
        # --bare is deliberately not used: it ignores OAuth, so the subscription would not work.
        command = [
            self.claude_bin,
            "-p",
            "--safe-mode",
            "--settings",
            json.dumps(ISOLATION_SETTINGS),
            "--tools",
            "",
            "--strict-mcp-config",
            "--setting-sources",
            "",
            "--disable-slash-commands",
            "--no-session-persistence",
            "--system-prompt-file",
            prompt_file,
            "--output-format",
            output_format,
            "--effort",
            self.effort,
        ]
        if output_format == "stream-json":
            command.append("--verbose")
        if self.model:
            command += ["--model", self.model]
        return command

    async def generate(self, system_prompt: str, user_prompt: str) -> str:
        return self._parse(*await self._run(system_prompt, user_prompt, "json"))

    async def inspect(self) -> Dict[str, Any]:
        """Send a tiny request and report how the CLI session was really set up."""
        returncode, stdout, stderr = await self._run(
            "Reply with exactly: OK", "ping", "stream-json"
        )
        reply = self._parse(returncode, stdout, stderr)
        init: Optional[Dict[str, Any]] = None
        for line in stdout.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if (
                isinstance(event, dict)
                and event.get("type") == "system"
                and event.get("subtype") == "init"
            ):
                keys = (
                    "tools",
                    "mcp_servers",
                    "plugins",
                    "skills",
                    "apiKeySource",
                    "apiProvider",
                    "model",
                )
                init = {key: event.get(key) for key in keys}
                break
        return {"auth": self.auth_mode, "init": init, "reply": reply}

    def _parse(self, returncode: Optional[int], stdout: str, stderr: str) -> str:
        try:
            return parse_result(returncode, stdout, stderr)
        except ClaudeAuthError as error:
            if not self._oauth_token:
                raise
            raise ClaudeAuthError(
                "The Claude token was rejected or has expired. Run `claude setup-token` on a "
                "computer with a browser and update CLAUDE_CODE_OAUTH_TOKEN. "
                f"CLI said: {error.detail}",
                error.detail,
            ) from None

    def _redact(self, data: bytes) -> str:
        text = data.decode("utf-8", errors="replace")
        return text.replace(self._oauth_token, "[REDACTED]") if self._oauth_token else text

    async def _run(
        self, system_prompt: str, user_prompt: str, output_format: str
    ) -> Tuple[Optional[int], str, str]:
        ensure_private_dir(self.workdir)
        # mkstemp creates the file with mode 0600.
        handle, prompt_file = tempfile.mkstemp(prefix="system-", suffix=".txt", dir=self.workdir)
        try:
            with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
                stream.write(system_prompt)
            try:
                process = await asyncio.create_subprocess_exec(
                    *self.build_command(prompt_file, output_format),
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=str(self.workdir),
                    env=build_env(self._oauth_token),
                    start_new_session=True,
                )
            except FileNotFoundError:
                raise ClaudeError(
                    f"Claude CLI not found at {self.claude_bin}. Install it or set CLAUDE_BIN."
                ) from None
            except OSError as error:
                raise ClaudeError(f"Could not start Claude CLI: {error.strerror}") from None
            try:
                stdout, stderr = await asyncio.wait_for(
                    process.communicate(user_prompt.encode("utf-8")), self.timeout
                )
            except asyncio.TimeoutError:
                await _kill_tree(process)
                raise ClaudeTimeout(f"Claude did not answer within {self.timeout} s") from None
            except asyncio.CancelledError:
                await _kill_tree(process)
                raise
            return process.returncode, self._redact(stdout), self._redact(stderr)
        finally:
            try:
                os.unlink(prompt_file)
            except OSError:
                pass


async def _kill_tree(process: asyncio.subprocess.Process) -> None:
    """Kill the CLI together with anything it started."""
    if os.name == "nt":
        # Windows has no process groups to signal; taskkill /T walks the process tree.
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(process.pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    else:
        try:
            # start_new_session=True makes the child its own group leader (pgid == pid).
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    await process.wait()

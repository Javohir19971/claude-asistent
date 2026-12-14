"""Settings: read from exactly one source, validated, never written to os.environ."""
from __future__ import annotations

import os
import re
import shutil
import stat
from dataclasses import dataclass, field
from datetime import time
from pathlib import Path
from typing import Dict, Mapping, Optional, Tuple

from dotenv import dotenv_values

SETTING_KEYS = (
    "TELEGRAM_BOT_TOKEN",
    "OWNER_ID",
    "AUTO_SEND",
    "CHANNEL_ID",
    "POST_TIMES",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_BIN",
    "CLAUDE_MODEL",
    "CLAUDE_EFFORT",
    "CLAUDE_TIMEOUT_SECONDS",
    "LIMIT_COOLDOWN_MINUTES",
    "OWNER_TAKEOVER_MINUTES",
    "HISTORY_LIMIT",
    "DATA_DIR",
    "PROFILE_PATH",
)

EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")

_TRUE = {"true", "1", "yes", "on"}
_FALSE = {"false", "0", "no", "off"}
_BOT_TOKEN = re.compile(r"\d+:\S+")
_CHANNEL_ID = re.compile(r"@[A-Za-z][A-Za-z0-9_]{3,31}|-100[0-9]+")


class ConfigError(Exception):
    """Invalid settings. The message never repeats a secret value."""


@dataclass(frozen=True)
class Settings:
    bot_token: str = field(repr=False)
    owner_id: int
    auto_send: bool
    claude_oauth_token: str = field(repr=False)
    claude_bin: str
    claude_model: str
    claude_effort: str
    claude_timeout: int
    limit_cooldown_minutes: int
    owner_takeover_minutes: int
    history_limit: int
    data_dir: Path
    profile_path: Path
    channel_id: str = ""
    post_times: Tuple[time, ...] = (time(10), time(18))
    from_environment: bool = False

    @property
    def claude_auth_mode(self) -> str:
        if not self.claude_oauth_token:
            return "this machine's claude login"
        if self.from_environment:
            return "subscription token from environment variables"
        return "subscription token from .env"

    @property
    def claude_workdir(self) -> Path:
        return self.data_dir / "claude-run"


def load_settings(
    env_file: Path,
    *,
    require_telegram: bool = True,
    overrides: Optional[Mapping[str, str]] = None,
    source: Optional[Mapping[str, str]] = None,
) -> Settings:
    """Build Settings from `source` if given, otherwise from `env_file` only.

    The two are never mixed, and the surrounding shell environment is ignored.
    `env_file` still anchors relative paths when `source` is used.
    """
    env_file = Path(env_file)
    raw: Dict[str, Optional[str]]
    if source is not None:
        where = "the environment variables"
        raw = dict(source)
    else:
        where = str(env_file)
        if not env_file.is_file():
            raise ConfigError(
                f"{env_file} not found. Create it: cp .env.example .env && chmod 600 .env"
            )
        raw = dict(dotenv_values(env_file, interpolate=False, encoding="utf-8"))
    if overrides:
        raw.update(overrides)

    def get(key: str) -> str:
        return (raw.get(key) or "").strip()

    def integer(key: str, default: int, minimum: int) -> int:
        value = get(key)
        if not value:
            return default
        if not re.fullmatch(r"[0-9]+", value) or int(value) < minimum:
            raise ConfigError(f"{key} must be a whole number >= {minimum}. Check {where}.")
        return int(value)

    def path(key: str, default: str) -> Path:
        return (env_file.parent.absolute() / Path(get(key) or default).expanduser()).absolute()

    bot_token = get("TELEGRAM_BOT_TOKEN")
    if require_telegram and not bot_token:
        raise ConfigError(f"TELEGRAM_BOT_TOKEN is empty. Set it in {where}.")
    if require_telegram and not _BOT_TOKEN.fullmatch(bot_token):
        raise ConfigError(
            f"TELEGRAM_BOT_TOKEN must look like <digits>:<text> (from @BotFather). Check {where}."
        )

    owner_id = get("OWNER_ID")
    if require_telegram and not owner_id:
        raise ConfigError(f"OWNER_ID is empty. Set it in {where}.")
    if require_telegram and not re.fullmatch(r"[0-9]+", owner_id):
        raise ConfigError(f"OWNER_ID must be your numeric Telegram user id. Check {where}.")

    auto_send = (get("AUTO_SEND") or "false").lower()
    if auto_send not in _TRUE | _FALSE:
        raise ConfigError(f"AUTO_SEND must be true or false. Check {where}.")

    channel_id = get("CHANNEL_ID")
    if channel_id and not _CHANNEL_ID.fullmatch(channel_id):
        raise ConfigError(f"CHANNEL_ID must look like @name or -100<digits>. Check {where}.")

    post_times = set()
    for value in (get("POST_TIMES") or "10:00,18:00").split(","):
        match = re.fullmatch(r"([01]?[0-9]|2[0-3]):([0-5][0-9])", value.strip())
        if not match:
            raise ConfigError(f"POST_TIMES must look like 10:00,18:00. Check {where}.")
        post_times.add(time(int(match[1]), int(match[2])))

    effort = (get("CLAUDE_EFFORT") or "low").lower()
    if effort not in EFFORT_LEVELS:
        raise ConfigError(
            f"CLAUDE_EFFORT must be one of: {', '.join(EFFORT_LEVELS)}. Check {where}."
        )

    return Settings(
        bot_token=bot_token,
        owner_id=int(owner_id) if re.fullmatch(r"[0-9]+", owner_id) else 0,
        auto_send=auto_send in _TRUE,
        claude_oauth_token=_check_oauth_token(get("CLAUDE_CODE_OAUTH_TOKEN"), where),
        claude_bin=get("CLAUDE_BIN") or _find_claude(),
        claude_model=get("CLAUDE_MODEL"),
        claude_effort=effort,
        claude_timeout=integer("CLAUDE_TIMEOUT_SECONDS", 120, 1),
        limit_cooldown_minutes=integer("LIMIT_COOLDOWN_MINUTES", 30, 1),
        owner_takeover_minutes=integer("OWNER_TAKEOVER_MINUTES", 15, 0),
        history_limit=integer("HISTORY_LIMIT", 30, 1),
        data_dir=path("DATA_DIR", "data"),
        profile_path=path("PROFILE_PATH", "profile.md"),
        channel_id=channel_id,
        post_times=tuple(sorted(post_times)),
        from_environment=source is not None,
    )


def _check_oauth_token(token: str, where: str) -> str:
    if not token:
        return ""
    if token.startswith("sk-ant-api"):
        raise ConfigError(
            "CLAUDE_CODE_OAUTH_TOKEN holds an Anthropic API key, not a subscription token. "
            f"Run `claude setup-token` and put its sk-ant-oat... token in {where}."
        )
    if re.search(r"\s", token):
        raise ConfigError(
            "CLAUDE_CODE_OAUTH_TOKEN contains whitespace; it must be one unbroken line. "
            f"Check {where}."
        )
    if not token.startswith("sk-ant-oat"):
        raise ConfigError(
            "CLAUDE_CODE_OAUTH_TOKEN is not a `claude setup-token` token "
            f"(it must start with sk-ant-oat). Check {where}."
        )
    return token


def _find_claude() -> str:
    found = shutil.which("claude")
    if found:
        return found
    name = "claude.exe" if os.name == "nt" else "claude"
    return str(Path.home() / ".local" / "bin" / name)


def env_file_warning(path: Path) -> Optional[str]:
    """Warn when .env is readable by other users. POSIX only: Windows uses ACLs, not modes."""
    if os.name == "nt":
        return None
    try:
        mode = stat.S_IMODE(os.stat(path).st_mode)
    except OSError:
        return None
    if mode & 0o077:
        return f"{path} is accessible to other users (mode {mode:o}). Run: chmod 600 {path}"
    return None

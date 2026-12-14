"""Entry point: run the bot, or check the Claude setup without Telegram."""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramUnauthorizedError

from assistant.card import CardMaker
from assistant.claude_cli import ClaudeError
from assistant.config import (
    SETTING_KEYS,
    ConfigError,
    Settings,
    env_file_warning,
    load_settings,
)
from assistant.handlers import ALLOWED_UPDATES, build_router
from assistant.language import detect_language
from assistant.prompts import build_system_prompt, build_user_prompt
from assistant.retry import RetryRequests
from assistant.schedule import PostQueue
from assistant.service import build_assistant, make_claude_cli, read_profile
from assistant.store import ensure_private_dir

ENV_FILE = Path(__file__).resolve().parent / ".env"

log = logging.getLogger("bot")


def settings_from_process_env(*, require_telegram: bool = True) -> Settings:
    """Read settings from os.environ, then remove them so no child process inherits them."""
    try:
        source = {key: os.environ[key] for key in SETTING_KEYS if key in os.environ}
        return load_settings(ENV_FILE, require_telegram=require_telegram, source=source)
    finally:
        for key in SETTING_KEYS:
            os.environ.pop(key, None)


def inspection_problems(init: Optional[Mapping[str, Any]]) -> List[str]:
    """Reasons why the CLI session is not isolated or not billed to the subscription."""
    if not init:
        return ["the CLI sent no init event"]
    problems = [
        f"{key} is not empty"
        for key in ("tools", "mcp_servers", "plugins", "skills")
        if init.get(key) != []
    ]
    if init.get("apiKeySource") in ("ANTHROPIC_API_KEY", "apiKeyHelper", "/login managed key"):
        problems.append(f"an API key is in use ({init['apiKeySource']}), not the subscription")
    if init.get("apiProvider") not in ("firstParty", None):
        problems.append(f"unexpected API provider: {init['apiProvider']}")
    return problems


async def check_claude(settings: Settings) -> int:
    cli = make_claude_cli(settings)
    try:
        result: Dict[str, Any] = await cli.inspect()
    except ClaudeError as error:
        print(f"Claude check failed (auth: {cli.auth_mode}): {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    problems = inspection_problems(result["init"])
    if problems:
        print("Claude check failed: " + "; ".join(problems), file=sys.stderr)
        return 1
    print(f"OK. Claude auth: {result['auth']}")
    return 0


async def try_message(settings: Settings, text: str) -> int:
    language = detect_language(text)
    item = {"role": "other", "name": "Test", "text": text}
    try:
        reply = await make_claude_cli(settings).generate(
            build_system_prompt(read_profile(settings.profile_path), datetime.now().astimezone()),
            build_user_prompt([item], language),
        )
    except ClaudeError as error:
        print(f"Claude failed: {error}", file=sys.stderr)
        return 1
    print(f"Language: {language or 'unknown'}\nMessage:  {text}\nReply:    {reply}")
    return 0


def _profile_is_blank(profile: str) -> bool:
    """True while the file holds only headings and empty "- Label:" lines."""
    for line in profile.splitlines():
        line = line.strip()
        if line and not line.startswith("#") and not (line.startswith("-") and line.endswith(":")):
            return False
    return True


# Messages of the owner that arrive closer together than this are handled as one set.
BURST_SECONDS = 3


async def run_bot(settings: Settings) -> int:
    assistant = build_assistant(settings)
    bot = Bot(settings.bot_token)
    bot.session.middleware(RetryRequests())
    try:
        try:
            me = await bot.me()
        except TelegramUnauthorizedError:
            where = "the environment variables" if settings.from_environment else ".env"
            log.error(
                "Telegram rejected TELEGRAM_BOT_TOKEN. Copy it from @BotFather again into %s.",
                where,
            )
            return 2
        assistant.bot_username = me.username or ""
        log.info("Bot @%s is running", me.username)
        if settings.auto_send:
            log.warning("Mode: AUTO-SEND, replies are sent to real people")
        else:
            log.info("Mode: PREVIEW, replies are only shown in the logs")
        log.info("Claude auth: %s", settings.claude_auth_mode)
        log.info("Claude CLI: %s", settings.claude_bin)
        log.info("Channel for /post: %s", settings.channel_id or "not set")
        if assistant.state.paused:
            log.warning("The bot is paused. Send /resume to it to continue.")
        if _profile_is_blank(read_profile(settings.profile_path)):
            log.warning("%s is not filled in; replies will be generic", settings.profile_path)

        dispatcher = Dispatcher()
        cards = CardMaker(assistant.generator)
        # Railway sets these itself; without a volume its disk is erased by every deployment.
        on_railway = "RAILWAY_ENVIRONMENT_NAME" in os.environ
        persistent = not on_railway or "RAILWAY_VOLUME_MOUNT_PATH" in os.environ
        queue = PostQueue(
            settings.data_dir / "queue.json", settings.post_times, persistent=persistent
        )
        log.info("Posts in the queue: %s, persistent storage: %s", len(queue.posts), persistent)
        dispatcher.include_router(build_router(assistant, cards, BURST_SECONDS, queue))
        await dispatcher.start_polling(bot, allowed_updates=ALLOWED_UPDATES)
        return 0
    finally:
        await bot.session.close()


def parse_args(argv: Optional[Sequence[str]]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--settings-from-env",
        action="store_true",
        help="read settings from environment variables instead of .env (Railway)",
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument(
        "--check-claude",
        action="store_true",
        help="check the Claude login and isolation, without Telegram",
    )
    action.add_argument(
        "--try",
        dest="try_text",
        metavar="TEXT",
        help="show the reply to a made-up message, without Telegram",
    )
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        # Windows consoles often default to a code page without Uzbek letters or emoji.
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )

    require_telegram = not args.check_claude and args.try_text is None
    try:
        if args.settings_from_env:
            settings = settings_from_process_env(require_telegram=require_telegram)
        else:
            settings = load_settings(ENV_FILE, require_telegram=require_telegram)
    except ConfigError as error:
        print(f"Configuration error: {error}", file=sys.stderr)
        return 2
    if not args.settings_from_env:
        warning = env_file_warning(ENV_FILE)
        if warning:
            log.warning(warning)

    ensure_private_dir(settings.data_dir)
    ensure_private_dir(settings.claude_workdir)

    if args.check_claude:
        return asyncio.run(check_claude(settings))
    if args.try_text is not None:
        return asyncio.run(try_message(settings, args.try_text))
    try:
        return asyncio.run(run_bot(settings))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())

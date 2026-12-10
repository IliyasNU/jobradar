"""Manually authorize channel reading; save the secret directly in the local .env.

Run this yourself in a terminal. The phone, login code and optional 2FA password
are requested by this script only; never paste those values into chat.
"""

import argparse
import asyncio
import getpass
import logging
import os
from pathlib import Path


def save_session(path: Path, session: str) -> None:
    from dotenv import set_key

    if not path.is_file():
        raise ValueError("Create .env with bootstrap_env.py first")
    # StringSession alphabet does not include newlines, but validate before touching the file.
    if not session or "\n" in session or "\r" in session:
        raise ValueError("Invalid serialized Telegram session")
    set_key(str(path), "TELEGRAM_SESSION", session, quote_mode="always")
    if os.name != "nt":
        path.chmod(0o600)


async def authorize(path: Path) -> None:
    from dotenv import dotenv_values
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    if not await asyncio.to_thread(path.is_file):
        raise ValueError("Create .env with bootstrap_env.py first")
    env = await asyncio.to_thread(dotenv_values, path)
    api_id, api_hash = env.get("TELEGRAM_API_ID"), env.get("TELEGRAM_API_HASH")
    if not api_id or not api_hash or not api_id.isdigit():
        raise ValueError("Set TELEGRAM_API_ID and TELEGRAM_API_HASH from my.telegram.org in .env")
    client = TelegramClient(
        StringSession(),
        int(api_id),
        api_hash,
        request_retries=1,
        connection_retries=1,
        flood_sleep_threshold=0,
    )
    try:
        await client.start(
            phone=lambda: input("Telegram phone (+country code): ").strip(),
            code_callback=lambda: getpass.getpass("Telegram login code (hidden): ").strip(),
            password=lambda: getpass.getpass("Telegram 2FA password (hidden): "),
        )
        await asyncio.to_thread(save_session, path, client.session.save())
        print("Telegram session saved to .env. No session secret was printed.")
    finally:
        await client.disconnect()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    args = parser.parse_args()
    logging.getLogger("telethon").setLevel(logging.CRITICAL)
    try:
        asyncio.run(authorize(args.env_file))
    except KeyboardInterrupt:
        raise SystemExit("Setup cancelled") from None
    except ImportError:
        raise SystemExit("Install dependencies: uv sync --extra telegram-source") from None
    except Exception as exc:
        # Telegram exceptions can include account information: do not echo their messages.
        raise SystemExit(f"Telegram setup failed: {type(exc).__name__}") from None


if __name__ == "__main__":
    main()

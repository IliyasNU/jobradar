"""Find your numeric ID using only your own bot. Stop the worker first."""

import argparse
import asyncio
import os

from aiogram import Bot
from dotenv import load_dotenv


async def identify(marker: str) -> None:
    load_dotenv()
    token = os.environ.get("BOT_TOKEN")
    if not token or token == "your_telegram_bot_token":
        raise SystemExit("Set BOT_TOKEN in .env first")
    try:
        async with Bot(token) as bot:
            updates = await bot.get_updates(timeout=0, limit=100, allowed_updates=["message"])
        ids = {
            update.message.from_user.id
            for update in updates
            if update.message
            and update.message.chat.type == "private"
            and update.message.from_user
            and update.message.text == marker
        }
        if len(ids) == 1:
            print(f"ADMIN_TELEGRAM_ID={ids.pop()}")
        else:
            print("Send the exact marker to your bot, then retry. Keep the worker stopped.")
    except Exception as exc:
        raise SystemExit(f"Telegram request failed: {type(exc).__name__}") from None


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--marker", required=True, help="Unique text you just sent to your own bot")
    asyncio.run(identify(parser.parse_args().marker))

"""Verify the local bot token without printing it or sending a message."""

import asyncio
import logging

from aiogram import Bot
from dotenv import dotenv_values


async def check() -> int:
    values = dotenv_values(".env")
    token = values.get("BOT_TOKEN")
    if not token:
        print("BOT_TOKEN is missing in .env")
        return 1
    try:
        async with Bot(token) as bot:
            identity = await bot.get_me()
            webhook = await bot.get_webhook_info()
        print(f"Token verified. Bot: @{identity.username}")
        if webhook.url:
            print("An existing webhook is configured. Review it before enabling polling.")
            return 1
    except Exception as exc:
        print(f"Token check failed: {type(exc).__name__}")
        return 1
    return 0


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    raise SystemExit(asyncio.run(check()))

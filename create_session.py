import asyncio
import os

from pyrogram import Client
import config


async def auth():
    os.makedirs(config.SESSION_DIR, exist_ok=True)
    app = Client(
        config.SESSION_NAME,
        api_id=config.API_ID,
        api_hash=config.API_HASH,
        workdir=config.SESSION_DIR,
        proxy=config.PROXY,
    )
    await app.start()
    session_path = os.path.join(config.SESSION_DIR, f"{config.SESSION_NAME}.session")
    print(f"Session OK! File: {session_path}")
    await app.stop()


if __name__ == "__main__":
    asyncio.run(auth())

import logging
from typing import Iterable, Optional, Tuple

import asyncpg

logger = logging.getLogger(__name__)


class Storage:
    def __init__(self, config):
        self.config = config
        self.pool: Optional[asyncpg.Pool] = None

    async def connect(self) -> None:
        """Initialize connection pool and ensure schema & additive migrations exist."""
        self.pool = await asyncpg.create_pool(
            host=self.config.DB_HOST,
            port=self.config.DB_PORT,
            user=self.config.DB_USER,
            password=self.config.DB_PASS,
            database=self.config.DB_NAME,
            min_size=2,
            max_size=10,
            command_timeout=30,
            max_inactive_connection_lifetime=60,
        )
        async with self.pool.acquire() as conn:
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS posted_messages (
                    chat_id BIGINT,
                    msg_id INTEGER,
                    target_msg_id INTEGER,
                    posted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (chat_id, msg_id)
                );
            """)
            # Safe additive migration for existing prod tables
            await conn.execute("""
                ALTER TABLE posted_messages
                ADD COLUMN IF NOT EXISTS target_msg_id INTEGER;
            """)
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS bot_logs (
                    id SERIAL PRIMARY KEY,
                    event_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    event_type VARCHAR(20),
                    message_type VARCHAR(20),
                    description TEXT
                );
            """)
        logger.info("Database storage initialized (asyncpg).")

    async def close(self) -> None:
        if self.pool is not None:
            await self.pool.close()
            self.pool = None
            logger.info("Database pool closed.")

    async def is_processed(self, chat_id: int, msg_id: int) -> bool:
        async with self.pool.acquire() as conn:
            res = await conn.fetchval(
                "SELECT 1 FROM posted_messages WHERE chat_id = $1 AND msg_id = $2",
                chat_id,
                msg_id,
            )
            return res is not None

    async def get_target_msg_id(self, chat_id: int, source_msg_id: int) -> Optional[int]:
        """Return mirrored message ID in target channel for reply-chain linking."""
        async with self.pool.acquire() as conn:
            return await conn.fetchval(
                "SELECT target_msg_id FROM posted_messages WHERE chat_id = $1 AND msg_id = $2",
                chat_id,
                source_msg_id,
            )

    async def get_max_processed_id(self, chat_id: int) -> int:
        async with self.pool.acquire() as conn:
            res = await conn.fetchval(
                "SELECT MAX(msg_id) FROM posted_messages WHERE chat_id = $1",
                chat_id,
            )
            return res or 0

    async def mark_processed(
        self,
        chat_id: int,
        msg_id: int,
        target_msg_id: Optional[int] = None,
    ) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO posted_messages (chat_id, msg_id, target_msg_id)
                VALUES ($1, $2, $3)
                ON CONFLICT (chat_id, msg_id)
                DO UPDATE SET target_msg_id = COALESCE(
                    posted_messages.target_msg_id,
                    EXCLUDED.target_msg_id
                )
                """,
                chat_id,
                msg_id,
                target_msg_id,
            )

    async def mark_processed_many(
        self,
        chat_id: int,
        pairs: Iterable[Tuple[int, Optional[int]]],
    ) -> None:
        rows = [(chat_id, src_id, dst_id) for src_id, dst_id in pairs]
        if not rows:
            return
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.executemany(
                    """
                    INSERT INTO posted_messages (chat_id, msg_id, target_msg_id)
                    VALUES ($1, $2, $3)
                    ON CONFLICT (chat_id, msg_id)
                    DO UPDATE SET target_msg_id = COALESCE(
                        posted_messages.target_msg_id,
                        EXCLUDED.target_msg_id
                    )
                    """,
                    rows,
                )

    @staticmethod
    def _detect_message_type(message) -> str:
        if not hasattr(message, "id"):
            return "System"
        if getattr(message, "media_group_id", None):
            return "Album"
        if getattr(message, "photo", None):
            return "Photo"
        if getattr(message, "video", None):
            return "Video"
        if getattr(message, "voice", None):
            return "Voice"
        if getattr(message, "video_note", None):
            return "Round Video"
        if getattr(message, "animation", None):
            return "Animation"
        if getattr(message, "document", None):
            return "File"
        if getattr(message, "audio", None):
            return "Audio"
        if getattr(message, "sticker", None):
            return "Sticker"
        if getattr(message, "poll", None):
            return "Poll"
        if getattr(message, "story", None):
            return "Story"
        if getattr(message, "paid_media", None):
            return "Paid Media"
        if getattr(message, "text", None):
            return "Text"
        return "Other"

    async def log_event(self, event_type: str, message, description: str) -> None:
        """Persist event into bot_logs without ever crashing the caller."""
        msg_type = self._detect_message_type(message)
        try:
            async with self.pool.acquire() as conn:
                await conn.execute(
                    "INSERT INTO bot_logs (event_type, message_type, description) "
                    "VALUES ($1, $2, $3)",
                    event_type[:20],
                    msg_type[:20],
                    description,
                )
        except Exception as e:
            logger.warning("Failed to write bot_logs entry: %s", e)

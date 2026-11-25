"""
Рассылка альбома: id всех частей исходного поста, чтобы после рестарта слать его целиком
"""
from loguru import logger
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.database.migrations.base import Migration


class AddMessageIdsToBroadcastsMigration(Migration):
    """Добавляет broadcasts.message_ids"""

    def get_version(self) -> str:
        return "20261125_000001"

    def get_description(self) -> str:
        return "Add message_ids column to broadcasts table"

    async def check_can_apply(self, connection: AsyncConnection) -> bool:
        result = await connection.execute(text("""
            SELECT EXISTS (
                SELECT FROM information_schema.tables
                WHERE table_schema = 'public' AND table_name = 'broadcasts'
            ) AND NOT EXISTS (
                SELECT FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = 'broadcasts' AND column_name = 'message_ids'
            );
        """))
        return bool(result.scalar())

    async def upgrade(self, connection: AsyncConnection) -> None:
        await connection.execute(text("""
            ALTER TABLE broadcasts
            ADD COLUMN IF NOT EXISTS message_ids INTEGER[];
        """))
        logger.info("✅ Added message_ids column to broadcasts table")

    async def downgrade(self, connection: AsyncConnection) -> None:
        await connection.execute(text("ALTER TABLE broadcasts DROP COLUMN IF EXISTS message_ids;"))
        logger.info("✅ Removed message_ids column from broadcasts table")

"""
Миграция для добавления таблицы финансовых операций
"""
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection
from loguru import logger

from app.database.migrations.base import Migration


class AddTransactionsTableMigration(Migration):
    """Миграция для добавления таблицы transactions (доходы и расходы)"""

    def get_version(self) -> str:
        return "20260822_000004"

    def get_description(self) -> str:
        return "Add transactions table for income/expense tracking"

    async def check_can_apply(self, connection: AsyncConnection) -> bool:
        """Применяем, только если таблицы ещё нет"""
        result = await connection.execute(text("""
            SELECT EXISTS (
                SELECT FROM information_schema.tables
                WHERE table_schema = 'public'
                AND table_name = 'transactions'
            );
        """))
        return not result.scalar()

    async def upgrade(self, connection: AsyncConnection) -> None:
        """Создание таблицы операций"""
        await connection.execute(text("""
            CREATE TABLE IF NOT EXISTS transactions (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                type VARCHAR(10) NOT NULL CHECK (type IN ('income', 'expense')),
                amount NUMERIC(14, 2) NOT NULL CHECK (amount > 0),
                category VARCHAR(64) NOT NULL DEFAULT 'Прочее',
                description TEXT,
                created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
            );
        """))

        await connection.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_transactions_user_created
            ON transactions(user_id, created_at);
        """))
        await connection.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_transactions_created_at
            ON transactions(created_at);
        """))

        logger.info("✅ Created transactions table")

    async def downgrade(self, connection: AsyncConnection) -> None:
        """Откат миграции - удаление таблицы"""
        await connection.execute(text("DROP TABLE IF EXISTS transactions CASCADE;"))
        logger.info("✅ Dropped transactions table")

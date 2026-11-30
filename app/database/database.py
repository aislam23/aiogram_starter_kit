"""
Класс для работы с базой данных
"""
from datetime import datetime
from decimal import Decimal
from typing import Optional, List, Tuple
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker
from sqlalchemy import select, func, update, delete
from loguru import logger

from app.config import settings
from .models import Base, User, BotStats, MigrationHistory, Transaction
from .migrations import MigrationManager


class Database:
    """Класс для работы с базой данных"""
    
    def __init__(self):
        # Преобразуем URL для асинхронной работы
        async_url = settings.database_url.replace("postgresql://", "postgresql+asyncpg://")
        
        self.engine = create_async_engine(
            async_url,
            echo=False,
            pool_pre_ping=True
        )
        
        self.session_maker = async_sessionmaker(
            bind=self.engine,
            class_=AsyncSession,
            expire_on_commit=False
        )
        
        # Инициализируем менеджер миграций
        self.migration_manager = MigrationManager(self.engine)
    
    async def run_migrations(self):
        """Запуск всех неприменённых миграций"""
        try:
            await self.migration_manager.run_migrations()
            logger.info("✅ Database migrations completed successfully")
        except Exception as e:
            logger.error(f"❌ Failed to run migrations: {e}")
            raise
    
    async def create_tables(self):
        """Создание таблиц в базе данных"""
        # Сначала запускаем миграции
        await self.run_migrations()
        
        # Затем создаем таблицы через SQLAlchemy (для новых моделей)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        logger.info("✅ Database tables created successfully")
    
    async def add_user(self, user_id: int, username: Optional[str] = None, 
                      first_name: Optional[str] = None, last_name: Optional[str] = None) -> User:
        """Добавление нового пользователя"""
        async with self.session_maker() as session:
            # Проверяем, существует ли пользователь
            existing_user = await session.get(User, user_id)
            if existing_user:
                # Обновляем данные существующего пользователя
                existing_user.username = username
                existing_user.first_name = first_name
                existing_user.last_name = last_name
                existing_user.is_active = True
                existing_user.updated_at = datetime.utcnow()
                await session.commit()
                return existing_user
            
            # Создаем нового пользователя
            user = User(
                id=user_id,
                username=username,
                first_name=first_name,
                last_name=last_name
            )
            session.add(user)
            await session.commit()
            await session.refresh(user)
            return user
    
    async def get_user(self, user_id: int) -> Optional[User]:
        """Получение пользователя по ID"""
        async with self.session_maker() as session:
            return await session.get(User, user_id)
    
    async def get_all_users(self) -> List[User]:
        """Получение всех пользователей"""
        async with self.session_maker() as session:
            result = await session.execute(select(User))
            return result.scalars().all()
    
    async def get_active_users(self) -> List[User]:
        """Получение активных пользователей"""
        async with self.session_maker() as session:
            result = await session.execute(select(User).where(User.is_active == True))
            return result.scalars().all()
    
    async def get_users_count(self) -> int:
        """Получение количества пользователей"""
        async with self.session_maker() as session:
            result = await session.execute(select(func.count(User.id)))
            return result.scalar() or 0
    
    async def get_active_users_count(self) -> int:
        """Получение количества активных пользователей"""
        async with self.session_maker() as session:
            result = await session.execute(select(func.count(User.id)).where(User.is_active == True))
            return result.scalar() or 0
    
    async def update_bot_stats(self) -> BotStats:
        """Обновление статистики бота"""
        async with self.session_maker() as session:
            total_users = await self.get_users_count()
            active_users = await self.get_active_users_count()
            
            # Получаем последнюю запись статистики
            result = await session.execute(select(BotStats).order_by(BotStats.id.desc()).limit(1))
            stats = result.scalar_one_or_none()
            
            if stats:
                # Обновляем существующую запись
                stats.total_users = total_users
                stats.active_users = active_users
                stats.last_restart = datetime.utcnow()
            else:
                # Создаем новую запись
                stats = BotStats(
                    total_users=total_users,
                    active_users=active_users,
                    last_restart=datetime.utcnow()
                )
                session.add(stats)
            
            await session.commit()
            await session.refresh(stats)
            return stats
    
    async def get_bot_stats(self) -> Optional[BotStats]:
        """Получение статистики бота"""
        async with self.session_maker() as session:
            result = await session.execute(select(BotStats).order_by(BotStats.id.desc()).limit(1))
            return result.scalar_one_or_none()
    
    # ─── Финансовые операции ────────────────────────────────────────────

    async def add_transaction(self, user_id: int, tx_type: str, amount: Decimal,
                              category: str, description: Optional[str] = None) -> Transaction:
        """Добавление финансовой операции"""
        async with self.session_maker() as session:
            transaction = Transaction(
                user_id=user_id,
                type=tx_type,
                amount=amount,
                category=category,
                description=description,
            )
            session.add(transaction)
            await session.commit()
            await session.refresh(transaction)
            return transaction

    async def delete_transaction(self, transaction_id: int, user_id: int) -> bool:
        """Удаление операции (только своей); True — если запись была удалена"""
        async with self.session_maker() as session:
            result = await session.execute(
                delete(Transaction).where(
                    Transaction.id == transaction_id,
                    Transaction.user_id == user_id,
                )
            )
            await session.commit()
            return result.rowcount > 0

    async def get_last_transactions(self, user_id: int, limit: int = 10) -> List[Transaction]:
        """Последние операции пользователя"""
        async with self.session_maker() as session:
            result = await session.execute(
                select(Transaction)
                .where(Transaction.user_id == user_id)
                .order_by(Transaction.created_at.desc(), Transaction.id.desc())
                .limit(limit)
            )
            return result.scalars().all()

    async def get_period_stats(self, user_id: int,
                               start: datetime) -> List[Tuple[str, str, Decimal, int]]:
        """
        Агрегаты операций с момента `start` (aware UTC):
        список кортежей (type, category, сумма, количество)
        """
        async with self.session_maker() as session:
            result = await session.execute(
                select(
                    Transaction.type,
                    Transaction.category,
                    func.sum(Transaction.amount),
                    func.count(),
                )
                .where(
                    Transaction.user_id == user_id,
                    Transaction.created_at >= start,
                )
                .group_by(Transaction.type, Transaction.category)
            )
            return [tuple(row) for row in result.all()]

    async def get_period_total(self, user_id: int, tx_type: str,
                               start: datetime) -> Decimal:
        """Сумма операций одного типа с момента `start` (aware UTC)"""
        async with self.session_maker() as session:
            result = await session.execute(
                select(func.coalesce(func.sum(Transaction.amount), 0))
                .where(
                    Transaction.user_id == user_id,
                    Transaction.type == tx_type,
                    Transaction.created_at >= start,
                )
            )
            return Decimal(result.scalar())

    async def get_migration_history(self) -> List[MigrationHistory]:
        """Получение истории миграций"""
        async with self.session_maker() as session:
            result = await session.execute(
                select(MigrationHistory).order_by(MigrationHistory.applied_at.desc())
            )
            return result.scalars().all()


# Создаем глобальный экземпляр базы данных
db = Database() 
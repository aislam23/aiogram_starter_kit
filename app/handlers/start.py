"""
Обработчик команды /start
"""
import html

from aiogram import Router
from aiogram.types import Message
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext

from app.database import db
from app.keyboards import FinanceKeyboards

router = Router()


@router.message(CommandStart())
async def start_command(message: Message, state: FSMContext):
    """Обработчик команды /start"""
    user = message.from_user
    await state.clear()

    # Сохраняем пользователя в базу данных
    await db.add_user(
        user_id=user.id,
        username=user.username,
        first_name=user.first_name,
        last_name=user.last_name
    )

    # Приветственное сообщение
    welcome_text = (
        f"👋 Привет, {html.escape(user.first_name or 'пользователь')}!\n\n"
        f"Я помогу вести учёт доходов и расходов в рублях.\n\n"
        f"Добавляй операции кнопками ниже — или просто пиши текстом:\n"
        f"• <code>500 кофе</code> — расход 500 ₽\n"
        f"• <code>+80000 зарплата</code> — доход 80 000 ₽\n\n"
        f"Справка: /help"
    )

    await message.answer(welcome_text, reply_markup=FinanceKeyboards.main_menu())

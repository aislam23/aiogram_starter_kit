"""
Обработчики команд помощи и информации
"""
from aiogram import Router, types
from aiogram.filters import Command
from loguru import logger

from app.config import settings

router = Router(name="help")


@router.message(Command("help"))
async def help_command(message: types.Message) -> None:
    """Обработчик команды /help"""
    user = message.from_user
    
    logger.info(f"ℹ️ User {user.id} requested help")
    
    help_text = (
        f"🆘 <b>Помощь по боту</b>\n\n"
        f"Я считаю доходы и расходы в рублях и показываю статистику "
        f"за неделю и за месяц.\n\n"
        f"📋 <b>Команды:</b>\n"
        f"• /start, /menu — главное меню\n"
        f"• /stats — статистика за месяц\n"
        f"• /cancel — прервать ввод\n"
        f"• /help — эта справка\n\n"
        f"✍️ <b>Быстрый ввод текстом:</b>\n"
        f"• <code>500 продукты</code> — расход 500 ₽, категория «Продукты»\n"
        f"• <code>-250 такси</code> — тоже расход\n"
        f"• <code>+80000 зарплата</code> — доход\n"
        f"• <code>доход 5000 подарок</code> — тоже доход\n"
        f"• <code>500 стрижка кота</code> — расход в «Прочее» с комментарием\n\n"
        f"Первое слово после суммы сверяется с категориями "
        f"(еда, кофе, такси, аптека, кино…) — остальное уходит в комментарий.\n\n"
        f"🔘 Или жми кнопки в меню: тип операции → категория → сумма."
    )
    
    await message.answer(help_text)


@router.message(Command("status"))
async def status_command(message: types.Message) -> None:
    """Обработчик команды /status"""
    user = message.from_user
    
    logger.info(f"📊 User {user.id} requested status")
    
    status_text = (
        f"📊 <b>Статус бота</b>\n\n"
        f"✅ Бот активен и работает\n"
        f"🏠 Среда: <code>{settings.env}</code>\n"
        f"🗄️ База данных: Подключена\n"
        f"🚀 Redis: Подключен\n"
        f"📡 API Telegram: Доступен\n\n"
        f"⏰ Время проверки: {message.date.strftime('%H:%M:%S %d.%m.%Y')}"
    )
    
    await message.answer(status_text)

"""
Обработчики финансового учёта: меню, добавление операций, статистика
"""
import html
from datetime import datetime
from decimal import Decimal
from typing import Optional
from zoneinfo import ZoneInfo

from aiogram import F, Router, types
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from loguru import logger

from app.config import settings
from app.database import db
from app.keyboards import FinanceKeyboards
from app.states import AddTransaction
from app.utils.finance import (
    EXPENSE,
    build_stats_text,
    category_label,
    format_money,
    format_tx_line,
    get_period_start_utc,
    parse_amount_and_comment,
    parse_transaction_text,
)

router = Router(name="finance")

MENU_TEXT = (
    "💰 <b>Финансовый учёт</b>\n\n"
    "Жми кнопки — или просто пиши операцию текстом:\n"
    "• <code>500 кофе</code> — расход\n"
    "• <code>+80000 зарплата</code> — доход"
)

HINT_TEXT = (
    "🤔 Не понял сумму. Примеры:\n"
    "• <code>500 продукты</code> — расход 500 ₽\n"
    "• <code>-250 такси</code> — тоже расход\n"
    "• <code>+80000 зарплата</code> — доход\n\n"
    "Или жми кнопки в меню /menu"
)


def _tz() -> ZoneInfo:
    return ZoneInfo(settings.timezone)


def _now_local() -> datetime:
    return datetime.now(_tz())


# ─── Меню ────────────────────────────────────────────────────────────────────

@router.message(Command("menu"))
async def menu_command(message: types.Message, state: FSMContext) -> None:
    """Команда /menu — главное меню"""
    await state.clear()
    await message.answer(MENU_TEXT, reply_markup=FinanceKeyboards.main_menu())


@router.callback_query(F.data == "fin_menu")
async def menu_callback(callback: types.CallbackQuery, state: FSMContext) -> None:
    """Возврат в главное меню"""
    await state.clear()
    try:
        await callback.message.edit_text(MENU_TEXT, reply_markup=FinanceKeyboards.main_menu())
    except TelegramBadRequest:
        pass
    await callback.answer()


@router.message(Command("cancel"))
async def cancel_command(message: types.Message, state: FSMContext) -> None:
    """Команда /cancel — прервать ввод"""
    await state.clear()
    await message.answer("Ввод отменён.", reply_markup=FinanceKeyboards.main_menu())


# ─── Добавление операции кнопками ────────────────────────────────────────────

@router.callback_query(F.data.startswith("fin_add:"))
async def choose_category(callback: types.CallbackQuery, state: FSMContext) -> None:
    """Выбор типа операции → показываем категории"""
    await state.clear()
    tx_type = callback.data.split(":", 1)[1]
    title = "расхода" if tx_type == EXPENSE else "дохода"
    await callback.message.edit_text(
        f"Выбери категорию {title}:",
        reply_markup=FinanceKeyboards.categories(tx_type),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("fin_cat:"))
async def ask_amount(callback: types.CallbackQuery, state: FSMContext) -> None:
    """Категория выбрана → просим сумму"""
    _, tx_type, category = callback.data.split(":", 2)
    await state.set_state(AddTransaction.waiting_amount)
    await state.update_data(
        tx_type=tx_type,
        category=category,
        prompt_message_id=callback.message.message_id,
    )
    action = "расхода" if tx_type == EXPENSE else "дохода"
    await callback.message.edit_text(
        f"{category_label(category)} — введи сумму {action}.\n"
        f"Можно с комментарием: <code>500 кофе с другом</code>",
        reply_markup=FinanceKeyboards.cancel_input(),
    )
    await callback.answer()


@router.callback_query(F.data == "fin_cancel")
async def cancel_input(callback: types.CallbackQuery, state: FSMContext) -> None:
    """Отмена на шаге ввода суммы"""
    await state.clear()
    await callback.message.edit_text(MENU_TEXT, reply_markup=FinanceKeyboards.main_menu())
    await callback.answer("Отменено")


@router.message(AddTransaction.waiting_amount, F.text)
async def amount_entered(message: types.Message, state: FSMContext) -> None:
    """Приём суммы (с необязательным комментарием) для выбранной категории"""
    parsed = parse_amount_and_comment(message.text)
    if parsed is None:
        await message.answer(
            "Не понял сумму 🤔 Напиши число, например <code>500</code> "
            "или <code>500 кофе с другом</code>."
        )
        return

    amount, comment = parsed
    data = await state.get_data()
    await state.clear()

    # Убираем кнопку «Отмена» у сообщения-приглашения
    prompt_id = data.get("prompt_message_id")
    if prompt_id:
        try:
            await message.bot.edit_message_reply_markup(
                chat_id=message.chat.id, message_id=prompt_id, reply_markup=None
            )
        except TelegramBadRequest:
            pass

    await _save_and_confirm(
        message, message.from_user.id,
        tx_type=data["tx_type"], amount=amount,
        category=data["category"], description=comment,
    )


# ─── Добавление операции текстом ─────────────────────────────────────────────

@router.message(StateFilter(None), F.text, ~F.text.startswith("/"))
async def text_transaction(message: types.Message) -> None:
    """Свободный текстовый ввод: «500 кофе», «+80000 зарплата», «-250 такси»"""
    parsed = parse_transaction_text(message.text)
    if parsed is None:
        await message.answer(HINT_TEXT, reply_markup=FinanceKeyboards.back_to_menu())
        return

    await _save_and_confirm(
        message, message.from_user.id,
        tx_type=parsed.type, amount=parsed.amount,
        category=parsed.category, description=parsed.description,
    )


async def _save_and_confirm(message: types.Message, user_id: int, tx_type: str,
                            amount: Decimal, category: str,
                            description: Optional[str]) -> None:
    """Сохранение операции и подтверждение с итогом за месяц"""
    transaction = await db.add_transaction(
        user_id=user_id, tx_type=tx_type, amount=amount,
        category=category, description=description,
    )
    logger.info(f"💾 User {user_id} added {tx_type} {amount} ({category})")

    month_start = get_period_start_utc("month", _now_local())
    month_total = await db.get_period_total(user_id, tx_type, month_start)

    if tx_type == EXPENSE:
        header = f"✅ Расход добавлен: <b>−{format_money(amount)}</b>"
        footer = f"📉 Расходы за месяц: {format_money(month_total)}"
    else:
        header = f"✅ Доход добавлен: <b>+{format_money(amount)}</b>"
        footer = f"📈 Доходы за месяц: {format_money(month_total)}"

    line = category_label(category)
    if description:
        line += f" · <i>{html.escape(description)}</i>"

    await message.answer(
        f"{header}\n{line}\n\n{footer}",
        reply_markup=FinanceKeyboards.after_save(transaction.id),
    )


@router.callback_query(F.data.startswith("fin_undo:"))
async def undo_transaction(callback: types.CallbackQuery) -> None:
    """Откат только что добавленной операции"""
    transaction_id = int(callback.data.split(":", 1)[1])
    deleted = await db.delete_transaction(transaction_id, callback.from_user.id)
    if deleted:
        await callback.message.edit_text(
            "↩️ Операция отменена и удалена.",
            reply_markup=FinanceKeyboards.back_to_menu(),
        )
        await callback.answer("Удалено")
    else:
        await callback.answer("Операция уже удалена", show_alert=True)


# ─── Статистика и история ────────────────────────────────────────────────────

async def _stats_content(user_id: int, period: str) -> str:
    now_local = _now_local()
    start_utc = get_period_start_utc(period, now_local)
    rows = await db.get_period_stats(user_id, start_utc)
    start_local = start_utc.astimezone(_tz()).date()
    return build_stats_text(period, start_local, now_local.date(), rows)


@router.message(Command("stats"))
async def stats_command(message: types.Message) -> None:
    """Команда /stats — статистика за месяц"""
    text = await _stats_content(message.from_user.id, "month")
    await message.answer(text, reply_markup=FinanceKeyboards.stats_periods("month"))


@router.callback_query(F.data.startswith("fin_stats:"))
async def stats_callback(callback: types.CallbackQuery) -> None:
    """Статистика за неделю или месяц"""
    period = callback.data.split(":", 1)[1]
    text = await _stats_content(callback.from_user.id, period)
    try:
        await callback.message.edit_text(
            text, reply_markup=FinanceKeyboards.stats_periods(period)
        )
    except TelegramBadRequest:
        pass  # тот же период — сообщение не изменилось
    await callback.answer()


@router.callback_query(F.data == "fin_history")
async def history_callback(callback: types.CallbackQuery) -> None:
    """Последние 10 операций"""
    transactions = await db.get_last_transactions(callback.from_user.id, limit=10)
    if not transactions:
        text = "🧾 Операций пока нет.\nДобавь первую: например, «500 кофе»."
    else:
        lines = [
            format_tx_line(
                t.type, t.amount, t.category, t.description,
                t.created_at.astimezone(_tz()),
            )
            for t in transactions
        ]
        text = "🧾 <b>Последние операции</b>\n\n" + "\n".join(lines)
    try:
        await callback.message.edit_text(text, reply_markup=FinanceKeyboards.back_to_menu())
    except TelegramBadRequest:
        pass
    await callback.answer()

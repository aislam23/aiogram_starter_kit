"""
Клавиатуры для финансовой части
"""
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.utils.keyboard import InlineKeyboardBuilder

from app.utils.finance import (
    EXPENSE,
    EXPENSE_CATEGORIES,
    INCOME_CATEGORIES,
    category_label,
)


class FinanceKeyboards:
    """Клавиатуры финансового бота"""

    @staticmethod
    def main_menu() -> InlineKeyboardMarkup:
        """Главное меню"""
        builder = InlineKeyboardBuilder()

        builder.add(InlineKeyboardButton(text="➖ Расход", callback_data="fin_add:expense"))
        builder.add(InlineKeyboardButton(text="➕ Доход", callback_data="fin_add:income"))
        builder.add(InlineKeyboardButton(text="📊 Статистика", callback_data="fin_stats:month"))
        builder.add(InlineKeyboardButton(text="🧾 Последние", callback_data="fin_history"))

        builder.adjust(2, 2)
        return builder.as_markup()

    @staticmethod
    def categories(tx_type: str) -> InlineKeyboardMarkup:
        """Выбор категории для операции"""
        categories = EXPENSE_CATEGORIES if tx_type == EXPENSE else INCOME_CATEGORIES
        builder = InlineKeyboardBuilder()

        for category in categories:
            builder.add(InlineKeyboardButton(
                text=category_label(category),
                callback_data=f"fin_cat:{tx_type}:{category}"
            ))
        builder.add(InlineKeyboardButton(text="◀️ Назад", callback_data="fin_menu"))

        builder.adjust(2)
        return builder.as_markup()

    @staticmethod
    def cancel_input() -> InlineKeyboardMarkup:
        """Отмена на шаге ввода суммы"""
        builder = InlineKeyboardBuilder()

        builder.add(InlineKeyboardButton(text="❌ Отмена", callback_data="fin_cancel"))

        return builder.as_markup()

    @staticmethod
    def after_save(transaction_id: int) -> InlineKeyboardMarkup:
        """После сохранения операции: откат и возврат в меню"""
        builder = InlineKeyboardBuilder()

        builder.add(InlineKeyboardButton(
            text="↩️ Отменить операцию",
            callback_data=f"fin_undo:{transaction_id}"
        ))
        builder.add(InlineKeyboardButton(text="🏠 Меню", callback_data="fin_menu"))

        builder.adjust(1)
        return builder.as_markup()

    @staticmethod
    def stats_periods(active: str) -> InlineKeyboardMarkup:
        """Переключение периода статистики"""
        builder = InlineKeyboardBuilder()

        week_text = "· 📅 Неделя ·" if active == "week" else "📅 Неделя"
        month_text = "· 🗓 Месяц ·" if active == "month" else "🗓 Месяц"
        builder.add(InlineKeyboardButton(text=week_text, callback_data="fin_stats:week"))
        builder.add(InlineKeyboardButton(text=month_text, callback_data="fin_stats:month"))
        builder.add(InlineKeyboardButton(text="🏠 Меню", callback_data="fin_menu"))

        builder.adjust(2, 1)
        return builder.as_markup()

    @staticmethod
    def back_to_menu() -> InlineKeyboardMarkup:
        """Возврат в меню"""
        builder = InlineKeyboardBuilder()

        builder.add(InlineKeyboardButton(text="🏠 Меню", callback_data="fin_menu"))

        return builder.as_markup()

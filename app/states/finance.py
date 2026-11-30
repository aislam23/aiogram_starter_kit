"""
Состояния для добавления финансовых операций
"""
from aiogram.fsm.state import State, StatesGroup


class AddTransaction(StatesGroup):
    """Добавление операции через кнопки"""

    # Ожидание суммы (тип и категория уже выбраны и лежат в данных состояния)
    waiting_amount = State()

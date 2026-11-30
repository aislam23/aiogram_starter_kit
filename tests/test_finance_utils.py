"""
Тесты чистой финансовой логики (app/utils/finance.py)
"""
from datetime import date, datetime, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from app.utils.finance import (
    DEFAULT_CATEGORY,
    EXPENSE,
    INCOME,
    build_stats_text,
    format_amount,
    format_money,
    get_period_start_utc,
    parse_amount,
    parse_amount_and_comment,
    parse_transaction_text,
)

MSK = ZoneInfo("Europe/Moscow")


# ─── parse_amount ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw, expected", [
    ("500", Decimal("500")),
    ("1234.56", Decimal("1234.56")),
    ("1234,56", Decimal("1234.56")),
    ("1 234,56", Decimal("1234.56")),
    ("12 345 678", Decimal("12345678")),
    ("0.5", Decimal("0.5")),
])
def test_parse_amount_valid(raw, expected):
    assert parse_amount(raw) == expected


@pytest.mark.parametrize("raw", ["", "abc", "0", "-5", "12.345", "1 23", "500 кофе"])
def test_parse_amount_invalid(raw):
    assert parse_amount(raw) is None


# ─── parse_amount_and_comment (шаг FSM «введи сумму») ────────────────────────

@pytest.mark.parametrize("raw, amount, comment", [
    ("500", Decimal("500"), None),
    ("500 кофе с другом", Decimal("500"), "кофе с другом"),
    ("1 500,50 такси до дома", Decimal("1500.50"), "такси до дома"),
    ("500 руб кофе", Decimal("500"), "кофе"),
    ("500₽", Decimal("500"), None),
])
def test_parse_amount_and_comment_valid(raw, amount, comment):
    assert parse_amount_and_comment(raw) == (amount, comment)


@pytest.mark.parametrize("raw", ["привет", "", "кофе 500"])
def test_parse_amount_and_comment_invalid(raw):
    assert parse_amount_and_comment(raw) is None


# ─── parse_transaction_text (свободный текстовый ввод) ───────────────────────

@pytest.mark.parametrize("raw, tx_type, amount, category, description", [
    # расход по умолчанию, категория по точному имени
    ("500 продукты", EXPENSE, Decimal("500"), "Продукты", None),
    # синоним категории
    ("500 еда", EXPENSE, Decimal("500"), "Продукты", None),
    ("500 кофе с подругой", EXPENSE, Decimal("500"), "Кафе", "с подругой"),
    ("-250 такси", EXPENSE, Decimal("250"), "Транспорт", None),
    # без категории — Прочее, текст в комментарий
    ("500", EXPENSE, Decimal("500"), DEFAULT_CATEGORY, None),
    ("500 стрижка кота", EXPENSE, Decimal("500"), DEFAULT_CATEGORY, "стрижка кота"),
    # доход через плюс и через слово
    ("+80000 зарплата", INCOME, Decimal("80000"), "Зарплата", None),
    ("доход 5000 подарок", INCOME, Decimal("5000"), "Подарок", None),
    ("расход 100", EXPENSE, Decimal("100"), DEFAULT_CATEGORY, None),
    # регистр не важен
    ("500 ПРОДУКТЫ", EXPENSE, Decimal("500"), "Продукты", None),
    # разделители тысяч и валюта
    ("1 200 продукты", EXPENSE, Decimal("1200"), "Продукты", None),
    ("500 руб кофе", EXPENSE, Decimal("500"), "Кафе", None),
    # доходная категория не подхватывается для расхода
    ("500 зарплата", EXPENSE, Decimal("500"), DEFAULT_CATEGORY, "зарплата"),
])
def test_parse_transaction_text_valid(raw, tx_type, amount, category, description):
    parsed = parse_transaction_text(raw)
    assert parsed is not None
    assert parsed.type == tx_type
    assert parsed.amount == amount
    assert parsed.category == category
    assert parsed.description == description


@pytest.mark.parametrize("raw", ["привет как дела", "", "/start", "кофе"])
def test_parse_transaction_text_invalid(raw):
    assert parse_transaction_text(raw) is None


def test_parse_transaction_text_no_greedy_merge():
    """Не склеиваем «500 5» в 5005: тысячные группы — только по 3 цифры"""
    parsed = parse_transaction_text("500 5 звёзд такси")
    assert parsed.amount == Decimal("500")
    assert parsed.description == "5 звёзд такси"


# ─── границы периодов ────────────────────────────────────────────────────────

def test_week_start_msk():
    # 22.08.2026 — суббота; неделя началась в пн 17.08 00:00 МСК = 16.08 21:00 UTC
    now = datetime(2026, 8, 22, 12, 0, tzinfo=MSK)
    start = get_period_start_utc("week", now)
    assert start == datetime(2026, 8, 16, 21, 0, tzinfo=timezone.utc)


def test_month_start_msk():
    now = datetime(2026, 8, 22, 12, 0, tzinfo=MSK)
    start = get_period_start_utc("month", now)
    assert start == datetime(2026, 7, 31, 21, 0, tzinfo=timezone.utc)


def test_week_start_on_monday():
    # в сам понедельник неделя начинается сегодня в 00:00
    now = datetime(2026, 8, 17, 0, 30, tzinfo=MSK)
    start = get_period_start_utc("week", now)
    assert start == datetime(2026, 8, 16, 21, 0, tzinfo=timezone.utc)


# ─── форматирование ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("value, expected", [
    (Decimal("500"), "500"),
    (Decimal("500.00"), "500"),
    (Decimal("1234.5"), "1 234.50"),
    (Decimal("1234567.89"), "1 234 567.89"),
    (Decimal("0.5"), "0.50"),
])
def test_format_amount(value, expected):
    assert format_amount(value) == expected


def test_format_money():
    assert format_money(Decimal("1500")) == "1 500 ₽"


# ─── текст статистики ────────────────────────────────────────────────────────

def test_build_stats_text():
    rows = [
        (EXPENSE, "Продукты", Decimal("3000"), 4),
        (EXPENSE, "Кафе", Decimal("1000"), 2),
        (INCOME, "Зарплата", Decimal("80000"), 1),
    ]
    text = build_stats_text(
        period="month",
        start_local=date(2026, 8, 1),
        today_local=date(2026, 8, 22),
        rows=rows,
    )
    assert "80 000 ₽" in text          # доходы
    assert "4 000 ₽" in text           # сумма расходов
    assert "76 000 ₽" in text          # баланс
    assert "Продукты" in text
    assert "75%" in text               # доля категории Продукты
    assert "7" in text                 # количество операций


def test_build_stats_text_empty():
    text = build_stats_text(
        period="week",
        start_local=date(2026, 8, 17),
        today_local=date(2026, 8, 22),
        rows=[],
    )
    assert "нет операций" in text.lower()

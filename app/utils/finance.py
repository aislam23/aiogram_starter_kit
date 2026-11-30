"""
Чистая финансовая логика: парсинг операций, периоды, форматирование.

Модуль намеренно не зависит ни от aiogram, ни от базы данных, ни от конфига —
его целиком покрывают юнит-тесты (tests/test_finance_utils.py).
"""
import html
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import List, Optional, Sequence, Tuple

# Типы операций (значения хранятся в БД)
EXPENSE = "expense"
INCOME = "income"

# Единственная валюта бота
CURRENCY = "₽"

DEFAULT_CATEGORY = "Прочее"

EXPENSE_CATEGORIES = [
    "Продукты", "Кафе", "Транспорт", "Жильё",
    "Здоровье", "Развлечения", "Одежда", DEFAULT_CATEGORY,
]
INCOME_CATEGORIES = ["Зарплата", "Подработка", "Подарок", DEFAULT_CATEGORY]

CATEGORY_EMOJI = {
    "Продукты": "🛒",
    "Кафе": "🍽",
    "Транспорт": "🚕",
    "Жильё": "🏠",
    "Здоровье": "💊",
    "Развлечения": "🎉",
    "Одежда": "👕",
    "Зарплата": "💼",
    "Подработка": "💻",
    "Подарок": "🎁",
    DEFAULT_CATEGORY: "📦",
}

# Синонимы для распознавания категории по первому слову после суммы
_EXPENSE_SYNONYMS = {
    "продукты": "Продукты", "еда": "Продукты", "магазин": "Продукты",
    "супермаркет": "Продукты",
    "кафе": "Кафе", "кофе": "Кафе", "ресторан": "Кафе", "обед": "Кафе",
    "бар": "Кафе",
    "транспорт": "Транспорт", "такси": "Транспорт", "метро": "Транспорт",
    "бензин": "Транспорт", "автобус": "Транспорт", "проезд": "Транспорт",
    "жильё": "Жильё", "жилье": "Жильё", "аренда": "Жильё",
    "квартира": "Жильё", "коммуналка": "Жильё", "жкх": "Жильё",
    "здоровье": "Здоровье", "аптека": "Здоровье", "врач": "Здоровье",
    "лекарства": "Здоровье",
    "развлечения": "Развлечения", "кино": "Развлечения", "игры": "Развлечения",
    "концерт": "Развлечения", "подписка": "Развлечения",
    "одежда": "Одежда", "обувь": "Одежда",
    "прочее": DEFAULT_CATEGORY,
}
_INCOME_SYNONYMS = {
    "зарплата": "Зарплата", "зп": "Зарплата", "аванс": "Зарплата",
    "премия": "Зарплата",
    "подработка": "Подработка", "фриланс": "Подработка",
    "подарок": "Подарок",
    "прочее": DEFAULT_CATEGORY,
}

# Сумма: целая часть либо с пробелами-разделителями тысяч (группы ровно по 3),
# либо слитно; дробная часть — 1–2 цифры через точку или запятую
_AMOUNT_RE = re.compile(r"(?P<int>\d{1,3}(?: \d{3})+|\d+)(?:[.,](?P<frac>\d{1,2}))?")
# Необязательное обозначение валюты сразу после суммы
_CURRENCY_RE = re.compile(r"\s*(?:₽|руб(?:лей|ля)?\.?|р\.?)(?=\s|$)", re.IGNORECASE)


@dataclass
class ParsedTransaction:
    """Распознанная из текста операция"""
    type: str
    amount: Decimal
    category: str
    description: Optional[str]


def _amount_from_match(m: re.Match) -> Decimal:
    int_part = m.group("int").replace(" ", "")
    frac = m.group("frac")
    return Decimal(f"{int_part}.{frac}" if frac else int_part)


def parse_amount(text: str) -> Optional[Decimal]:
    """Строгий парсинг суммы: вся строка — одно положительное число"""
    m = _AMOUNT_RE.fullmatch(text.strip())
    if not m:
        return None
    amount = _amount_from_match(m)
    return amount if amount > 0 else None


def _match_amount_prefix(text: str) -> Optional[Tuple[Decimal, str]]:
    """Сумма в начале строки (+ необязательная валюта); возвращает (сумма, остаток)"""
    m = _AMOUNT_RE.match(text)
    if not m:
        return None
    rest = text[m.end():]
    cur = _CURRENCY_RE.match(rest)
    if cur:
        rest = rest[cur.end():]
    # после суммы допустим только конец строки или пробел
    if rest and not rest[0].isspace():
        return None
    amount = _amount_from_match(m)
    if amount <= 0:
        return None
    return amount, rest.strip()


def parse_amount_and_comment(text: str) -> Optional[Tuple[Decimal, Optional[str]]]:
    """Парсинг сообщения вида «500 [комментарий]» (шаг ввода суммы)"""
    result = _match_amount_prefix(text.strip())
    if result is None:
        return None
    amount, rest = result
    return amount, rest or None


def parse_transaction_text(text: str) -> Optional[ParsedTransaction]:
    """
    Парсинг свободного текстового ввода операции.

    Примеры: «500 продукты», «-250 такси», «+80000 зарплата»,
    «доход 5000 подарок», «500 стрижка кота» (категория Прочее).
    """
    s = text.strip()
    if not s:
        return None

    tx_type = EXPENSE
    if s.startswith("+"):
        tx_type = INCOME
        s = s[1:].lstrip()
    elif s.startswith("-"):
        s = s[1:].lstrip()
    else:
        first, _, rest = s.partition(" ")
        if first.lower() == "доход":
            tx_type = INCOME
            s = rest.strip()
        elif first.lower() == "расход":
            s = rest.strip()

    result = _match_amount_prefix(s)
    if result is None:
        return None
    amount, rest = result

    synonyms = _INCOME_SYNONYMS if tx_type == INCOME else _EXPENSE_SYNONYMS
    category = DEFAULT_CATEGORY
    description: Optional[str] = rest or None
    if rest:
        first_word, _, tail = rest.partition(" ")
        matched = synonyms.get(first_word.lower())
        if matched:
            category = matched
            description = tail.strip() or None

    return ParsedTransaction(tx_type, amount, category, description)


# ─── Периоды ─────────────────────────────────────────────────────────────────

def get_period_start_utc(period: str, now: datetime) -> datetime:
    """
    Начало периода ('week' — с понедельника, 'month' — с 1 числа) в UTC.

    `now` — текущий момент с таймзоной пользователя; границы считаются
    в этой таймзоне и переводятся в UTC для запроса к БД.
    """
    if period == "week":
        start_day = now.date() - timedelta(days=now.weekday())
    elif period == "month":
        start_day = now.date().replace(day=1)
    else:
        raise ValueError(f"Unknown period: {period}")
    start_local = datetime.combine(start_day, datetime.min.time(), tzinfo=now.tzinfo)
    return start_local.astimezone(timezone.utc)


# ─── Форматирование ──────────────────────────────────────────────────────────

def format_amount(value: Decimal) -> str:
    """«1 234 567.89»; целые суммы — без дробной части"""
    quantized = value.quantize(Decimal("0.01"))
    int_part = int(quantized)
    grouped = f"{int_part:,}".replace(",", " ")
    frac = quantized - int_part
    if frac == 0:
        return grouped
    return f"{grouped}.{int(frac * 100):02d}"


def format_money(value: Decimal) -> str:
    return f"{format_amount(value)} {CURRENCY}"


def category_label(category: str) -> str:
    emoji = CATEGORY_EMOJI.get(category, "•")
    return f"{emoji} {category}"


def format_tx_line(tx_type: str, amount: Decimal, category: str,
                   description: Optional[str], created_local: datetime) -> str:
    """Строка операции для списка «Последние» (HTML-безопасно)"""
    sign = "+" if tx_type == INCOME else "−"
    line = (
        f"{created_local.strftime('%d.%m')} · {sign}{format_money(amount)} · "
        f"{category_label(category)}"
    )
    if description:
        line += f" · <i>{html.escape(description)}</i>"
    return line


# ─── Статистика ──────────────────────────────────────────────────────────────

_PERIOD_TITLES = {"week": "неделю", "month": "месяц"}
_PERIOD_EMPTY = {"week": "За эту неделю пока нет операций.",
                 "month": "За этот месяц пока нет операций."}

StatsRow = Tuple[str, str, Decimal, int]  # (type, category, sum, count)


def build_stats_text(period: str, start_local: date, today_local: date,
                     rows: Sequence[StatsRow]) -> str:
    """Текст статистики за период по агрегированным строкам из БД"""
    title = (
        f"📊 <b>Статистика за {_PERIOD_TITLES[period]}</b> "
        f"({start_local.strftime('%d.%m')} – {today_local.strftime('%d.%m')})"
    )
    if not rows:
        return f"{title}\n\n{_PERIOD_EMPTY[period]}\nДобавь первую: например, «500 кофе»."

    income_total = sum((r[2] for r in rows if r[0] == INCOME), Decimal(0))
    expense_total = sum((r[2] for r in rows if r[0] == EXPENSE), Decimal(0))
    count = sum(r[3] for r in rows)
    balance = income_total - expense_total
    balance_str = f"+{format_money(balance)}" if balance >= 0 else f"−{format_money(-balance)}"

    lines: List[str] = [
        title,
        "",
        f"📈 Доходы: <b>{format_money(income_total)}</b>",
        f"📉 Расходы: <b>{format_money(expense_total)}</b>",
        f"💰 Баланс: <b>{balance_str}</b>",
        f"🧾 Операций: {count}",
    ]

    for tx_type, header in ((EXPENSE, "Расходы по категориям:"),
                            (INCOME, "Доходы по категориям:")):
        type_rows = sorted(
            (r for r in rows if r[0] == tx_type), key=lambda r: r[2], reverse=True
        )
        total = expense_total if tx_type == EXPENSE else income_total
        if not type_rows or total == 0:
            continue
        lines += ["", f"<b>{header}</b>"]
        for _, category, cat_sum, _ in type_rows:
            share = round(cat_sum / total * 100)
            lines.append(
                f"{category_label(category)} — {format_money(cat_sum)} ({share}%)"
            )

    return "\n".join(lines)

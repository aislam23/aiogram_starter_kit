"""
Тесты рассылки: троттлинг прогресса, отправка с ровным темпом, flood-wait, чекпоинты,
остановка и возобновление, экраны админки.

Прогресс рассылки редактирует одно сообщение тысячи раз подряд — без троттлинга
Telegram отвечает flood control, экран замирает, а финальный отчёт не доходит.
"""
import asyncio
import importlib
from datetime import UTC, datetime
from typing import Any, Callable
from unittest.mock import patch

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import (
    AnswerCallbackQuery,
    CopyMessages,
    EditMessageText,
    SendMessage,
    SendPhoto,
    SendSticker,
)
from aiogram.types import Chat, Message, MessageEntity, MessageId, PhotoSize, Sticker, User

from app.handlers.admin import admin as admin_handlers
from app.keyboards import AdminKeyboards
from app.services.broadcast import (
    MAX_CONSECUTIVE_FAILURES,
    MAX_RETRIES,
    BroadcastProgress,
    BroadcastService,
    ProgressReporter,
    broadcast,
    build_send_method,
    format_broadcast_result,
)
from app.services.liveness import LivenessProgress, liveness
from app.utils import media_group
from tests.harness import callbacks_of

broadcast_module = importlib.import_module("app.services.broadcast")
_real_sleep = asyncio.sleep


def retry_after(seconds: int) -> TelegramRetryAfter:
    return TelegramRetryAfter(
        method=SendMessage(chat_id=1, text="x"), message="Flood control exceeded", retry_after=seconds
    )


def forbidden() -> TelegramForbiddenError:
    return TelegramForbiddenError(method=SendMessage(chat_id=1, text="x"), message="Forbidden: bot was blocked by the user")


def bad_request(text: str) -> TelegramBadRequest:
    return TelegramBadRequest(method=SendMessage(chat_id=1, text="x"), message=f"Bad Request: {text}")


_ADMIN = User(id=777, is_bot=False, first_name="Админ")
_CHAT = Chat(id=777, type="private")


def text_message(text: str = "привет", entities=None) -> Message:
    return Message(message_id=1, date=datetime.now(UTC), chat=_CHAT, from_user=_ADMIN, text=text, entities=entities)


def bold_message() -> Message:
    """«жирный и <» с bold на первом слове: html_text даёт <b>жирный</b> и &lt;"""
    return text_message("жирный и <", entities=[MessageEntity(type="bold", offset=0, length=6)])


def photo_message(caption: str = "подпись") -> Message:
    photo = PhotoSize(file_id="f", file_unique_id="u", width=1, height=1)
    return Message(message_id=1, date=datetime.now(UTC), chat=_CHAT, from_user=_ADMIN, photo=[photo], caption=caption)


def sticker_message() -> Message:
    sticker = Sticker(file_id="s", file_unique_id="su", type="regular", width=1, height=1, is_animated=False, is_video=False)
    return Message(message_id=1, date=datetime.now(UTC), chat=_CHAT, from_user=_ADMIN, sticker=sticker)


class FakeBot:
    """Записывает отправленные методы; по сценарию бросает исключения на заданных chat_id."""

    def __init__(self, fail: dict[int, list[Exception]] | None = None, copied: int | None = None) -> None:
        self.methods: list = []
        self.fail = fail or {}  # chat_id -> очередь исключений, по одному на попытку
        self.copied = copied    # сколько частей альбома «скопировал» Telegram; None — все

    async def __call__(self, method):
        self.methods.append(method)
        queue = self.fail.get(method.chat_id)
        if queue:
            raise queue.pop(0)
        if isinstance(method, CopyMessages):
            copied = len(method.message_ids) if self.copied is None else self.copied
            return [MessageId(message_id=i) for i in range(copied)]
        return None

    @property
    def chat_ids(self) -> list[int]:
        return [m.chat_id for m in self.methods]


def _service(bot) -> BroadcastService:
    service = BroadcastService()
    service.configure(bot)
    return service


@pytest.fixture
def sleeps(monkeypatch) -> list[float]:
    """asyncio.sleep в модуле рассылки не ждёт, но записывает запрошенные интервалы."""
    calls: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        calls.append(seconds)
        await _real_sleep(0)  # уступить event loop

    monkeypatch.setattr(broadcast_module.asyncio, "sleep", fake_sleep)
    return calls


async def _cancel_all(tasks: set[asyncio.Task]) -> None:
    """Отменить незавершённые задачи и дождаться их — хвост упавшего теста не должен уходить в следующий."""
    pending = [t for t in tasks if not t.done()]
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.wait(pending, timeout=1)
    tasks.clear()


@pytest.fixture
async def fresh_broadcast():
    """Глобальный сервис общий на процесс — сбрасываем между тестами."""
    def _reset() -> None:
        broadcast._task, broadcast.progress, broadcast.last_result = None, None, None
        broadcast._stop_requested = False

    _reset()
    yield broadcast
    task = broadcast._task
    if task is not None and not task.done():
        task.cancel()
        await asyncio.wait({task}, timeout=1)
    await _cancel_all(broadcast_module._watchers)
    await _cancel_all(admin_handlers._watchers)
    _reset()


async def _drain(watchers: set[asyncio.Task]) -> None:
    """Дождаться наблюдателей с таймаутом — зависший наблюдатель роняет тест, а не сессию."""
    if watchers:
        await asyncio.wait_for(asyncio.gather(*list(watchers)), timeout=2)


async def _drain_watchers() -> None:
    """Дождаться наблюдателей сервиса (они дописывают итог после задачи рассылки)."""
    await _drain(broadcast_module._watchers)


async def no_sleep(_seconds: float) -> None:
    pass


class FakeProgressMessage:
    """Сообщение прогресса: считает правки и умеет падать flood-wait заданное число раз."""

    def __init__(self, fail_edits: int = 0) -> None:
        self.edits: list[str] = []
        self.answers: list[str] = []
        self.fail_edits = fail_edits

    async def edit_text(self, text: str, reply_markup=None):
        if self.fail_edits > 0:
            self.fail_edits -= 1
            raise retry_after(2)
        self.edits.append(text)

    async def answer(self, text: str, reply_markup=None):
        self.answers.append(text)


# --- ProgressReporter -------------------------------------------------------


async def test_progress_reporter_throttles_edits():
    message = FakeProgressMessage()
    reporter = ProgressReporter(message, min_interval=5)

    results = [await reporter.update(f"шаг {i}") for i in range(100)]

    assert sum(results) == 1
    assert message.edits == ["шаг 0"]


async def test_progress_reporter_edits_again_after_interval():
    message = FakeProgressMessage()
    reporter = ProgressReporter(message, min_interval=5)
    await reporter.update("первый")

    reporter._last_edit_at -= 10  # прошло больше min_interval

    assert await reporter.update("второй") is True
    assert message.edits[-1] == "второй"


async def test_progress_reporter_stays_silent_during_flood_wait():
    message = FakeProgressMessage(fail_edits=1)
    reporter = ProgressReporter(message, min_interval=0)

    assert await reporter.update("a") is False  # получили flood-wait
    assert await reporter.update("b") is False  # молчим, API не трогаем
    assert message.edits == []

    reporter._muted_until = 0  # flood-wait истёк
    assert await reporter.update("c") is True
    assert message.edits == ["c"]


async def test_progress_reporter_finish_waits_out_flood_wait():
    message = FakeProgressMessage(fail_edits=2)
    reporter = ProgressReporter(message)

    with patch("app.services.broadcast.asyncio.sleep", no_sleep):
        await reporter.finish("итог")

    assert message.edits == ["итог"]
    assert message.answers == []


async def test_progress_reporter_finish_falls_back_to_new_message():
    message = FakeProgressMessage(fail_edits=99)
    reporter = ProgressReporter(message)

    with patch("app.services.broadcast.asyncio.sleep", no_sleep):
        await reporter.finish("итог")

    assert message.edits == []
    assert message.answers == ["итог"]


# --- build_send_method: Send* по типу сообщения, текст как HTML -------------


def test_build_send_method_text_uses_html_without_entities():
    method = build_send_method(bold_message(), chat_id=5, keyboard=None)

    assert isinstance(method, SendMessage)
    assert method.chat_id == 5
    assert method.text == "<b>жирный</b> и &lt;"
    assert method.entities is None
    assert method.parse_mode == "HTML"


def test_build_send_method_caption_and_keyboard():
    keyboard = AdminKeyboards.create_custom_button("Сайт", "https://example.com")

    method = build_send_method(photo_message(), chat_id=5, keyboard=keyboard)

    assert isinstance(method, SendPhoto)
    assert method.photo == "f"
    assert (method.caption, method.caption_entities, method.parse_mode) == ("подпись", None, "HTML")
    assert method.reply_markup is keyboard


def test_build_send_method_leaves_sticker_untouched():
    method = build_send_method(sticker_message(), chat_id=5, keyboard=None)

    assert isinstance(method, SendSticker)
    assert method.sticker == "s"


def test_build_send_method_works_after_json_round_trip():
    restored = Message.model_validate_json(bold_message().model_dump_json())

    assert build_send_method(restored, chat_id=1, keyboard=None).text == "<b>жирный</b> и &lt;"


def test_build_send_method_rejects_empty_message():
    empty = Message(message_id=1, date=datetime.now(UTC), chat=_CHAT, from_user=_ADMIN)

    with pytest.raises(TypeError):
        build_send_method(empty, chat_id=1, keyboard=None)


# --- _send: одна отправка с вердиктом ----------------------------------------


async def test_send_waits_full_retry_after_and_retries(fake_db, sleeps):
    bot = FakeBot({42: [retry_after(7)]})

    verdict = await _service(bot)._send(42, text_message(), None)

    assert verdict == "sent"
    assert sleeps == [7]  # без урезания: меньше ждать — получить следующий 429
    assert bot.chat_ids == [42, 42]


async def test_send_gives_up_after_max_retries(fake_db, sleeps):
    bot = FakeBot({42: [retry_after(1)] * MAX_RETRIES})
    service = _service(bot)

    assert await service._send(42, text_message(), None) == "failed"
    assert len(bot.chat_ids) == MAX_RETRIES
    assert sleeps == [1] * MAX_RETRIES
    assert service._error_kinds["RetryAfter:exhausted"] == 1


async def test_send_marks_blocked_on_forbidden(fake_db, sleeps):
    await fake_db.add_user(42)
    bot = FakeBot({42: [forbidden()]})

    assert await _service(bot)._send(42, text_message(), None) == "blocked"
    assert fake_db.users[42].bot_blocked is True


async def test_send_treats_deleted_account_as_blocked(fake_db, sleeps):
    await fake_db.add_user(42)
    bot = FakeBot({42: [bad_request("chat not found")]})

    assert await _service(bot)._send(42, text_message(), None) == "blocked"
    assert fake_db.users[42].bot_blocked is True


async def test_send_counts_other_bad_request_as_failed(fake_db, sleeps):
    bot = FakeBot({42: [bad_request("wrong file identifier")]})
    service = _service(bot)

    assert await service._send(42, text_message(), None) == "failed"
    assert list(service._error_kinds) == ["BadRequest:Bad Request: wrong file identifier"]


# --- run: ровный темп, курсор, чекпоинты, статусы ----------------------------


async def _new_broadcast(fake_db, message: Message | None = None, total: int | None = None, **button) -> int:
    message = message or text_message()
    return await fake_db.create_broadcast(
        created_by=777, content=message.model_dump_json(), button_text=button.get("button_text"),
        button_url=button.get("button_url"), total=len(fake_db.users) if total is None else total,
        message_ids=button.get("message_ids"),
    )


async def test_run_paces_sends_evenly(fake_db, sleeps, monkeypatch):
    for uid in range(1, 6):
        await fake_db.add_user(uid)
    monkeypatch.setattr(broadcast_module.settings, "broadcast_rate_limit_rps", 10)
    bot = FakeBot()
    bid = await _new_broadcast(fake_db)

    result = await _service(bot).run(bid)

    assert bot.chat_ids == [1, 2, 3, 4, 5]
    assert (result.status, result.sent, result.processed) == ("done", 5, 5)
    # sleep не ждёт, monotonic почти не растёт → аргументы кумулятивны (0, 0.1, 0.2…); ровный темп = равные разности
    assert len(sleeps) == 5
    gaps = [b - a for a, b in zip(sleeps, sleeps[1:], strict=False)]  # ruff B905
    assert all(abs(gap - 0.1) < 0.02 for gap in gaps), sleeps


async def test_run_checkpoints_cursor_every_n_sends(fake_db, sleeps):
    n = broadcast_module.CHECKPOINT_EVERY * 2 + 20
    for uid in range(1, n + 1):
        await fake_db.add_user(uid)
    bid = await _new_broadcast(fake_db)

    await _service(FakeBot()).run(bid)

    updates = [c[1] for c in fake_db.calls if c[0] == "update_broadcast"]
    assert [u["last_user_id"] for u in updates] == [50, 100, n]
    assert [u["status"] for u in updates] == [None, None, "done"]
    row = fake_db.broadcasts[bid]
    assert (row.status, row.sent, row.last_user_id) == ("done", n, n)
    assert row.finished_at is not None


async def test_run_resumes_from_cursor(fake_db, sleeps):
    for uid in (1, 2, 3, 4, 5):
        await fake_db.add_user(uid)
    bid = await _new_broadcast(fake_db)
    await fake_db.update_broadcast(bid, last_user_id=3, sent=3, failed=0, blocked=0)
    bot = FakeBot()

    result = await _service(bot).run(bid)

    assert bot.chat_ids == [4, 5]
    assert (result.sent, result.processed, result.status) == (5, 5, "done")


async def test_run_skips_users_who_blocked_bot(fake_db, sleeps):
    for uid in (1, 2, 3):
        await fake_db.add_user(uid)
    await fake_db.set_bot_blocked(2, True)
    bid = await _new_broadcast(fake_db, total=2)
    bot = FakeBot()

    await _service(bot).run(bid)

    assert bot.chat_ids == [1, 3]


async def test_run_sends_button_from_row(fake_db, sleeps):
    await fake_db.add_user(1)
    bid = await _new_broadcast(fake_db, button_text="Сайт", button_url="https://example.com")
    bot = FakeBot()

    await _service(bot).run(bid)

    button = bot.methods[0].reply_markup.inline_keyboard[0][0]
    assert (button.text, button.url) == ("Сайт", "https://example.com")


async def test_run_reports_progress_immediately_then_throttled(fake_db, sleeps):
    for uid in (1, 2, 3):
        await fake_db.add_user(uid)
    bid = await _new_broadcast(fake_db)
    seen: list[int] = []

    async def on_progress(progress) -> None:
        seen.append(progress.processed)

    await _service(FakeBot()).run(bid, on_progress)

    assert seen == [1]  # первый отчёт сразу, следующие не чаще PROGRESS_EVERY_SECONDS


async def test_run_fails_when_content_is_invalid(fake_db, sleeps):
    from pydantic import ValidationError

    await fake_db.add_user(1)
    bid = await fake_db.create_broadcast(created_by=777, content="{not json", button_text=None, button_url=None, total=1)
    service = _service(FakeBot())

    with pytest.raises(ValidationError):
        await service.run(bid)

    row = fake_db.broadcasts[bid]
    assert row.status == "failed" and row.finished_at is not None  # иначе resume_pending поднимал бы её вечно
    assert service.last_result.status == "failed"
    assert not service.is_running()


async def test_run_fails_fast_on_unsupported_message_type(fake_db, sleeps):
    for uid in (1, 2, 3):
        await fake_db.add_user(uid)
    empty = Message(message_id=1, date=datetime.now(UTC), chat=_CHAT, from_user=_ADMIN)
    bid = await _new_broadcast(fake_db, message=empty)
    bot = FakeBot()

    with pytest.raises(TypeError):
        await _service(bot).run(bid)

    assert bot.chat_ids == []  # не 3 «failed» по одному, а сразу стоп
    assert fake_db.broadcasts[bid].status == "failed"


async def test_run_aborts_after_consecutive_identical_failures(fake_db, sleeps):
    """Одна и та же ошибка у всех подряд — проблема в контенте, а не в получателях: стоп, а не 150 000 «failed»."""
    for uid in range(1, 31):
        await fake_db.add_user(uid)
    bot = FakeBot({uid: [bad_request("wrong file identifier")] for uid in range(1, 31)})
    bid = await _new_broadcast(fake_db)

    with pytest.raises(RuntimeError):
        await _service(bot).run(bid)

    assert len(bot.chat_ids) == MAX_CONSECUTIVE_FAILURES
    assert fake_db.broadcasts[bid].status == "failed"


async def test_run_continues_on_mixed_failures(fake_db, sleeps):
    """Разные ошибки подряд — это получатели, а не контент: рассылка идёт до конца."""
    for uid in range(1, 31):
        await fake_db.add_user(uid)
    texts = ("wrong file identifier", "message is too long")
    bot = FakeBot({uid: [bad_request(texts[uid % 2])] for uid in range(1, 31)})
    bid = await _new_broadcast(fake_db)

    result = await _service(bot).run(bid)

    assert (result.status, result.failed) == ("done", 30)
    assert fake_db.broadcasts[bid].status == "done"


async def test_run_refuses_finished_broadcast(fake_db, sleeps):
    bid = await _new_broadcast(fake_db)
    await fake_db.update_broadcast(bid, last_user_id=0, sent=0, failed=0, blocked=0, status="done")

    with pytest.raises(RuntimeError):
        await _service(FakeBot()).run(bid)


# --- start/stop/wait, shutdown, resume_pending ------------------------------


async def test_stop_marks_stopped_and_keeps_cursor(fake_db, fresh_broadcast, monkeypatch):
    for uid in range(1, 2001):
        await fake_db.add_user(uid)
    monkeypatch.setattr(broadcast_module.settings, "broadcast_rate_limit_rps", 1000)  # 1 мс на получателя, реальный sleep
    bot = FakeBot()
    fresh_broadcast.configure(bot)
    bid = await _new_broadcast(fake_db)

    task = fresh_broadcast.start(bid)
    assert task is not None
    assert fresh_broadcast.start(bid) is None  # вторая параллельно не стартует
    await _real_sleep(0.01)
    assert fresh_broadcast.stop() is True
    await fresh_broadcast.wait(timeout=1)

    assert task.cancelled()
    result = fresh_broadcast.last_result
    assert result.status == "stopped" and 0 < result.processed < 2000
    row = fake_db.broadcasts[bid]
    assert row.status == "stopped" and row.finished_at is not None
    assert row.last_user_id == bot.chat_ids[-1]  # курсор — последний обработанный
    assert not fresh_broadcast.is_running()
    assert fresh_broadcast.stop() is False


async def test_shutdown_keeps_broadcast_running_in_db(fake_db, fresh_broadcast, monkeypatch):
    for uid in range(1, 2001):
        await fake_db.add_user(uid)
    monkeypatch.setattr(broadcast_module.settings, "broadcast_rate_limit_rps", 1000)
    fresh_broadcast.configure(FakeBot())
    bid = await _new_broadcast(fake_db)

    fresh_broadcast.start(bid)
    await _real_sleep(0.01)
    assert fresh_broadcast.stop_for_shutdown() is True
    await fresh_broadcast.wait(timeout=1)

    row = fake_db.broadcasts[bid]
    assert row.status == "running" and row.finished_at is None  # возобновится после рестарта
    assert 0 < row.last_user_id < 2000
    assert fresh_broadcast.last_result.status == "running"


async def test_resume_pending_continues_and_notifies_admins(fake_db, fresh_broadcast, sleeps, monkeypatch):
    for uid in (1, 2, 3, 4, 5):
        await fake_db.add_user(uid)
    bid = await _new_broadcast(fake_db)
    await fake_db.update_broadcast(bid, last_user_id=3, sent=3, failed=0, blocked=0)
    bot = FakeBot()
    fresh_broadcast.configure(bot)
    notified: list[str] = []

    async def fake_notify(_bot, text: str) -> None:
        notified.append(text)

    monkeypatch.setattr(broadcast_module, "notify_admins", fake_notify)

    await fresh_broadcast.resume_pending()
    await fresh_broadcast.wait(timeout=1)
    await _drain_watchers()

    assert bot.chat_ids == [4, 5]
    assert fake_db.broadcasts[bid].status == "done"
    assert len(notified) == 1 and "Рассылка завершена" in notified[0] and "<b>5</b>" in notified[0]


async def test_resume_pending_without_running_broadcast_does_nothing(fake_db, fresh_broadcast):
    fresh_broadcast.configure(FakeBot())

    await fresh_broadcast.resume_pending()

    assert not fresh_broadcast.is_running()


async def test_resume_pending_stays_silent_if_interrupted_again(fake_db, fresh_broadcast, monkeypatch):
    for uid in range(1, 2001):
        await fake_db.add_user(uid)
    monkeypatch.setattr(broadcast_module.settings, "broadcast_rate_limit_rps", 1000)
    await _new_broadcast(fake_db)
    fresh_broadcast.configure(FakeBot())
    notified: list[str] = []

    async def fake_notify(_bot, text: str) -> None:
        notified.append(text)

    monkeypatch.setattr(broadcast_module, "notify_admins", fake_notify)

    await fresh_broadcast.resume_pending()
    await _real_sleep(0.01)
    fresh_broadcast.stop_for_shutdown()
    await fresh_broadcast.wait(timeout=1)
    await _drain_watchers()

    assert notified == []


async def test_broadcast_refuses_while_liveness_runs(fake_db, fresh_broadcast):
    liveness.progress = LivenessProgress(total=1)  # эмулируем идущий прогон
    try:
        assert fresh_broadcast.start(1) is None
    finally:
        liveness.progress = None


async def test_liveness_refuses_while_broadcast_runs(fake_db, fresh_broadcast):
    fresh_broadcast.progress = BroadcastProgress(broadcast_id=1, total=1)

    assert liveness.start("manual") is None


def _gate(
    monkeypatch, name: str, *, when: Callable[[dict[str, Any]], bool]
) -> tuple[asyncio.Event, asyncio.Event]:
    """Подвесить db.<name> на событии: `entered` — задача внутри вызова, `release` — отпустить.

    Даёт детерминированное окно для второй отмены (двойной «Стоп», asyncio.run на выходе).
    """
    entered, release = asyncio.Event(), asyncio.Event()
    original = getattr(broadcast_module.db, name)

    async def gated(*args, **kwargs):
        if when(kwargs):
            entered.set()
            await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(broadcast_module.db, name, gated)
    return entered, release


async def _start_and_stop_in_final_checkpoint(fake_db, fresh_broadcast, monkeypatch) -> tuple[int, asyncio.Event]:
    """Рассылка остановлена и висит в finally на записи итога."""
    entered, release = _gate(monkeypatch, "update_broadcast", when=lambda kw: kw.get("status") is not None)
    for uid in range(1, 2001):
        await fake_db.add_user(uid)
    monkeypatch.setattr(broadcast_module.settings, "broadcast_rate_limit_rps", 1000)
    fresh_broadcast.configure(FakeBot())
    bid = await _new_broadcast(fake_db)

    fresh_broadcast.start(bid)
    await _real_sleep(0.01)
    assert fresh_broadcast.stop() is True
    await asyncio.wait_for(entered.wait(), 1)
    return bid, release


async def test_second_stop_during_final_checkpoint_is_idempotent(fake_db, fresh_broadcast, monkeypatch):
    bid, release = await _start_and_stop_in_final_checkpoint(fake_db, fresh_broadcast, monkeypatch)

    assert fresh_broadcast.stop() is True  # админ нажал «Стоп» дважды — второго cancel() быть не должно
    release.set()
    await fresh_broadcast.wait(timeout=1)

    assert fake_db.broadcasts[bid].status == "stopped"
    assert fresh_broadcast.last_result.status == "stopped"
    assert not fresh_broadcast.is_running()


async def test_cancel_during_final_checkpoint_still_resets_state(fake_db, fresh_broadcast, monkeypatch):
    """asyncio.run добивает задачи на выходе: второй cancel() прилетает в await внутри finally."""
    bid, _release = await _start_and_stop_in_final_checkpoint(fake_db, fresh_broadcast, monkeypatch)

    fresh_broadcast._task.cancel()
    await fresh_broadcast.wait(timeout=1)

    assert fresh_broadcast.last_result is not None and fresh_broadcast.last_result.status == "stopped"
    assert not fresh_broadcast.is_running()
    # Запись итога прервана вторым cancel(): строка в БД так и остаётся running — это задумано,
    # после рестарта её подхватит resume_pending()
    assert fake_db.broadcasts[bid].status == "running"


async def test_stop_before_first_await_does_not_keep_stale_result(fake_db, fresh_broadcast, monkeypatch):
    """stop() в окне первого await: итог прошлой рассылки не должен остаться в last_result."""
    entered, release = _gate(monkeypatch, "get_broadcast", when=lambda kw: True)
    await fake_db.add_user(1)
    fresh_broadcast.configure(FakeBot())
    bid = await _new_broadcast(fake_db)
    fresh_broadcast.last_result = BroadcastProgress(broadcast_id=99, total=1, sent=1, status="done")

    fresh_broadcast.start(bid)
    await asyncio.wait_for(entered.wait(), 1)
    assert fresh_broadcast.stop() is True
    release.set()
    await fresh_broadcast.wait(timeout=1)

    assert fresh_broadcast.last_result is None
    assert not fresh_broadcast.is_running()


async def test_resume_watcher_ignores_result_of_other_broadcast(fake_db, fresh_broadcast, sleeps, monkeypatch):
    """Наблюдатель возобновлённой рассылки не должен отчитаться итогом чужой."""
    await fake_db.add_user(1)
    bid = await _new_broadcast(fake_db)
    fresh_broadcast.configure(FakeBot())
    notified: list[str] = []

    async def fake_notify(_bot, text: str) -> None:
        notified.append(text)

    monkeypatch.setattr(broadcast_module, "notify_admins", fake_notify)

    await fresh_broadcast.resume_pending()
    await fresh_broadcast.wait(timeout=1)
    # done-callback из wait() зарегистрирован раньше, чем у наблюдателя, поэтому мы просыпаемся первыми
    # и успеваем подменить last_result до того, как наблюдатель его прочитает
    fresh_broadcast.last_result = BroadcastProgress(broadcast_id=bid + 1, total=1, sent=1, status="done")
    await _drain_watchers()

    assert notified == []


def test_progress_count_by_verdict():
    progress = BroadcastProgress(broadcast_id=1, total=3)

    for verdict in ("sent", "blocked", "failed", "sent"):
        progress.count(verdict)

    assert (progress.sent, progress.blocked, progress.failed, progress.processed) == (2, 1, 1, 4)


# --- тексты ------------------------------------------------------------------


def test_format_result_for_stopped_broadcast():
    result = BroadcastProgress(broadcast_id=1, total=100, sent=40, failed=2, blocked=3, status="stopped")

    text = format_broadcast_result(result)

    assert text.startswith("⏹ <b>Рассылка остановлена</b>")
    assert "Остановлена на <b>45</b> из 100" in text
    assert "Доставлено: <b>40</b>" in text and "Успешность: <b>40%</b>" in text


# --- админка: мастер, подтверждение, стоп, панель ----------------------------


async def _arm_confirm_state(harness, admin, text: str = "Текст рассылки"):
    """Админ уже отправил контент рассылки и видит кнопку подтверждения."""
    await harness.send_message("/start", admin)
    await harness.send_callback("admin_broadcast", admin)
    await harness.send_message(text, admin)
    harness.clear()


async def _drain_handler_watchers() -> None:
    """Дождаться наблюдателей из confirm_broadcast (они дописывают итог в сообщение админа)."""
    await _drain(admin_handlers._watchers)


async def test_receive_broadcast_message_stores_json_string(harness, admin):
    """RedisStorage делает json.dumps — объект Message туда не помещается, только строка."""
    await harness.send_message("/start", admin)
    await harness.send_callback("admin_broadcast", admin)

    await harness.send_message("Текст <рассылки>", admin)

    content = (await harness.data_of(admin))["broadcast_message"]
    assert isinstance(content, str)
    assert Message.model_validate_json(content).text == "Текст <рассылки>"


async def test_confirm_broadcast_starts_background_and_clears_state(harness, admin, fake_db, fresh_broadcast, monkeypatch):
    await fake_db.add_user(1)
    await fake_db.add_user(2)
    await _arm_confirm_state(harness, admin)
    monkeypatch.setattr(broadcast_module.settings, "broadcast_rate_limit_rps", 1000)

    replies = await harness.send_callback("broadcast_confirm_yes", admin)

    assert "Запускаю" in replies[-1].text
    assert "broadcast:stop" in callbacks_of(replies[-1])
    assert await harness.state_of(admin) is None  # хендлер не ждёт конца рассылки
    row = fake_db.broadcasts[1]
    assert (row.created_by, row.total, row.status) == (admin.id, len(fake_db.users), "running")
    assert Message.model_validate_json(row.content).text == "Текст рассылки"

    await fresh_broadcast.wait(timeout=1)
    await _drain_handler_watchers()

    assert fake_db.broadcasts[1].status == "done"
    assert "Рассылка завершена" in harness.last_text
    delivered = [c for c in harness.calls if isinstance(c, SendMessage) and c.chat_id in (1, 2)]
    assert [c.text for c in delivered] == ["Текст рассылки", "Текст рассылки"]


async def test_confirm_broadcast_answers_callback_before_starting(harness, admin, fake_db, fresh_broadcast, monkeypatch):
    """Рассылка идёт долго, а callback query протухает — отвечать надо до старта."""
    await _arm_confirm_state(harness, admin)
    monkeypatch.setattr(broadcast_module.settings, "broadcast_rate_limit_rps", 1000)

    await harness.send_callback("broadcast_confirm_yes", admin)
    await fresh_broadcast.wait(timeout=1)
    await _drain_handler_watchers()

    answered_at = next(i for i, c in enumerate(harness.calls) if isinstance(c, AnswerCallbackQuery))
    started_at = next(i for i, c in enumerate(harness.calls) if isinstance(c, EditMessageText) and "Запускаю" in c.text)
    assert answered_at < started_at


async def test_confirm_broadcast_rejects_second_run(harness, admin, fake_db, fresh_broadcast):
    await _arm_confirm_state(harness, admin)
    fresh_broadcast.progress = BroadcastProgress(broadcast_id=1, total=10, sent=4)

    replies = await harness.send_callback("broadcast_confirm_yes", admin)

    assert fake_db.broadcasts == {}
    assert await harness.state_of(admin) is None
    assert "Рассылка…" in replies[-1].text and "<b>4</b> из 10" in replies[-1].text
    alert = next(c for c in harness.calls if isinstance(c, AnswerCallbackQuery) and c.show_alert)
    assert "уже идёт" in alert.text


async def test_confirm_broadcast_rejects_while_liveness_runs(harness, admin, fake_db, fresh_broadcast):
    await _arm_confirm_state(harness, admin)
    liveness.progress = LivenessProgress(total=1)
    try:
        await harness.send_callback("broadcast_confirm_yes", admin)
    finally:
        liveness.progress = None

    assert fake_db.broadcasts == {}
    assert await harness.state_of(admin) is None
    alert = next(c for c in harness.calls if isinstance(c, AnswerCallbackQuery) and c.show_alert)
    assert "проверка живых" in alert.text


async def test_broadcast_stop_button_cancels_and_reports(harness, admin, fake_db, fresh_broadcast, monkeypatch):
    for uid in range(1, 2001):
        await fake_db.add_user(uid)
    await _arm_confirm_state(harness, admin)
    monkeypatch.setattr(broadcast_module.settings, "broadcast_rate_limit_rps", 1000)

    await harness.send_callback("broadcast_confirm_yes", admin)
    await _real_sleep(0.01)
    await harness.send_callback("broadcast:stop", admin)
    await fresh_broadcast.wait(timeout=1)
    await _drain_handler_watchers()

    row = fake_db.broadcasts[1]
    assert row.status == "stopped" and 0 < row.last_user_id
    assert "Рассылка остановлена" in harness.last_text
    assert "broadcast:back" in callbacks_of(harness.sent[-1])


async def test_broadcast_refresh_shows_progress(harness, admin, fresh_broadcast):
    await harness.send_message("/start", admin)
    fresh_broadcast.progress = BroadcastProgress(broadcast_id=1, total=10, sent=4)

    replies = await harness.send_callback("broadcast:refresh", admin)

    assert "<b>4</b> из 10 (40%)" in replies[-1].text


async def test_admin_broadcast_button_opens_progress_when_running(harness, admin, fresh_broadcast):
    await harness.send_message("/start", admin)
    fresh_broadcast.progress = BroadcastProgress(broadcast_id=1, total=5)

    replies = await harness.send_callback("admin_broadcast", admin)

    assert "Рассылка…" in replies[-1].text
    assert "broadcast:stop" in callbacks_of(replies[-1])
    assert await harness.state_of(admin) is None  # мастер не открылся


async def test_admin_panel_shows_running_broadcast(harness, admin, fake_db, fresh_broadcast):
    fresh_broadcast.progress = BroadcastProgress(broadcast_id=1, total=150000, sent=12000, failed=300, blocked=40)

    replies = await harness.send_message("/admin", admin)

    assert "📤 Рассылка: идёт <b>12340 / 150000</b> (8%)" in replies[0].text


async def test_admin_panel_shows_last_broadcast(harness, admin, fake_db):
    bid = await fake_db.create_broadcast(created_by=777, content="{}", button_text=None, button_url=None, total=10)
    await fake_db.update_broadcast(bid, last_user_id=10, sent=9, failed=0, blocked=1, status="done")

    replies = await harness.send_message("/admin", admin)

    assert "📤 Последняя рассылка: <b>" in replies[0].text
    assert "</b> — завершена, 9 / 10" in replies[0].text


async def test_admin_panel_without_broadcasts(harness, admin, fake_db):
    replies = await harness.send_message("/admin", admin)

    assert "📤 Рассылок ещё не было" in replies[0].text


# --- FakeDb: рассылки и курсор живых --------------------------------------


async def test_fake_db_alive_user_ids_cursor_skips_blocked(fake_db):
    for uid in (1, 2, 3, 4):
        await fake_db.add_user(uid)
    await fake_db.set_bot_blocked(2, True)

    assert await fake_db.get_alive_user_ids(0, 2) == [1, 3]
    assert await fake_db.get_alive_user_ids(3, 2) == [4]
    assert await fake_db.get_alive_user_ids(4, 2) == []


async def test_fake_db_broadcast_lifecycle(fake_db):
    bid = await fake_db.create_broadcast(created_by=777, content="{}", button_text=None, button_url=None, total=5)

    row = await fake_db.get_running_broadcast()
    assert row is not None and row.id == bid and row.status == "running" and row.finished_at is None

    await fake_db.update_broadcast(bid, last_user_id=3, sent=3, failed=0, blocked=0)
    assert (await fake_db.get_broadcast(bid)).last_user_id == 3
    assert (await fake_db.get_running_broadcast()).id == bid  # без статуса — всё ещё running

    await fake_db.update_broadcast(bid, last_user_id=5, sent=4, failed=0, blocked=1, status="done")
    assert await fake_db.get_running_broadcast() is None
    last = await fake_db.get_last_broadcast()
    assert (last.status, last.sent, last.blocked) == ("done", 4, 1) and last.finished_at is not None


# --- сквозной: CustomEmojiMiddleware конвертирует эмодзи в тексте рассылки ------


async def test_broadcast_text_gets_custom_emoji_icons(harness, admin, fake_db, fresh_broadcast, monkeypatch):
    harness.premium("on")
    await fake_db.add_user(1)
    await _arm_confirm_state(harness, admin, text="📤 Новости")
    monkeypatch.setattr(broadcast_module.settings, "broadcast_rate_limit_rps", 1000)

    await harness.send_callback("broadcast_confirm_yes", admin)
    await fresh_broadcast.wait(timeout=1)
    await _drain_handler_watchers()

    delivered = next(c for c in harness.calls if isinstance(c, SendMessage) and c.chat_id == 1)
    assert "<tg-emoji" in delivered.text and "Новости" in delivered.text
    assert delivered.parse_mode == "HTML"
    assert fake_db.broadcasts[1].status == "done"


# --- альбом: отправка одним постом через copyMessages -------------------------
# 25.11.2026: пост из двух видео с подписью принимался как два сообщения, второе затирало первое


async def test_run_copies_album_as_one_post(fake_db, sleeps):
    for uid in (1, 2):
        await fake_db.add_user(uid)
    bot = FakeBot()
    bid = await _new_broadcast(fake_db, photo_message(), message_ids=[10, 11])

    result = await _service(bot).run(bid)

    assert all(isinstance(m, CopyMessages) for m in bot.methods)
    # исходный чат — из сохранённого сообщения админа
    assert [(m.chat_id, m.from_chat_id, m.message_ids) for m in bot.methods] == [(1, 777, [10, 11]), (2, 777, [10, 11])]
    assert (result.status, result.sent) == ("done", 2)


async def test_run_paces_album_by_number_of_parts(fake_db, sleeps, monkeypatch):
    """Лимит Telegram считает сообщения: альбом из трёх частей — это три отправки."""
    for uid in range(1, 6):
        await fake_db.add_user(uid)
    monkeypatch.setattr(broadcast_module.settings, "broadcast_rate_limit_rps", 10)
    bid = await _new_broadcast(fake_db, photo_message(), message_ids=[10, 11, 12])

    await _service(FakeBot()).run(bid)

    gaps = [b - a for a, b in zip(sleeps, sleeps[1:], strict=False)]
    assert len(gaps) == 4 and all(abs(gap - 0.3) < 0.02 for gap in gaps), sleeps


async def test_run_resumes_album_from_cursor(fake_db, sleeps):
    for uid in (1, 2, 3):
        await fake_db.add_user(uid)
    bid = await _new_broadcast(fake_db, photo_message(), message_ids=[10, 11])
    await fake_db.update_broadcast(bid, last_user_id=2, sent=2, failed=0, blocked=0)
    bot = FakeBot()

    await _service(bot).run(bid)

    assert [(m.chat_id, m.message_ids) for m in bot.methods] == [(3, [10, 11])]


async def test_partially_copied_album_is_not_success(fake_db, sleeps):
    """copyMessages молча пропускает части, которые не смог скопировать."""
    await fake_db.add_user(1)
    bid = await _new_broadcast(fake_db, photo_message(), message_ids=[10, 11])
    service = _service(FakeBot(copied=1))

    result = await service.run(bid)

    assert (result.sent, result.failed) == (0, 1)
    assert list(service._error_kinds) == ["AlbumIncomplete:1/2"]


async def test_run_aborts_when_album_is_incomplete_for_everyone(fake_db, sleeps):
    """Админ удалил часть исходного альбома: стоп по серии, а не 150 000 огрызков."""
    for uid in range(1, 31):
        await fake_db.add_user(uid)
    bot = FakeBot(copied=1)
    bid = await _new_broadcast(fake_db, photo_message(), message_ids=[10, 11])

    with pytest.raises(RuntimeError):
        await _service(bot).run(bid)

    assert len(bot.chat_ids) == MAX_CONSECUTIVE_FAILURES
    assert fake_db.broadcasts[bid].status == "failed"


async def test_album_waits_out_flood_and_marks_blocked(fake_db, sleeps):
    for uid in (1, 2):
        await fake_db.add_user(uid)
    bot = FakeBot({1: [retry_after(7)], 2: [forbidden()]})
    bid = await _new_broadcast(fake_db, photo_message(), message_ids=[10, 11])

    result = await _service(bot).run(bid)

    assert 7 in sleeps and bot.chat_ids == [1, 1, 2]
    assert (result.sent, result.blocked) == (1, 1)
    assert fake_db.users[2].bot_blocked is True



def album_error(code: str) -> TelegramBadRequest:
    """Как отвечает copyMessages: причина зашита в текст 400 (живая рассылка 25.11.2026)"""
    return bad_request(f'failed to send message #1 with the error message "{code}"')


@pytest.mark.parametrize("code", ["USER_IS_BLOCKED", "INPUT_USER_DEACTIVATED"])
async def test_album_blocked_users_do_not_abort_broadcast(fake_db, sleeps, code):
    """О блокировке copyMessages сообщает кодом 400, а не 403: это получатели, а не сломанный контент."""
    n = MAX_CONSECUTIVE_FAILURES + 5
    for uid in range(1, n + 1):
        await fake_db.add_user(uid)
    bot = FakeBot({uid: [album_error(code)] for uid in range(1, n)})  # дошло только до последнего
    bid = await _new_broadcast(fake_db, photo_message(), message_ids=[10, 11])

    result = await _service(bot).run(bid)

    assert (result.status, result.sent, result.blocked, result.failed) == ("done", 1, n - 1, 0)
    assert [u.id for u in fake_db.users.values() if not u.bot_blocked] == [n]


async def test_album_other_copy_error_still_aborts(fake_db, sleeps):
    """Прочие ошибки copyMessages — по-прежнему контент: стоп по серии, никого не помечаем."""
    for uid in range(1, 31):
        await fake_db.add_user(uid)
    bot = FakeBot({uid: [album_error("MEDIA_EMPTY")] for uid in range(1, 31)})
    bid = await _new_broadcast(fake_db, photo_message(), message_ids=[10, 11])

    with pytest.raises(RuntimeError):
        await _service(bot).run(bid)

    assert len(bot.chat_ids) == MAX_CONSECUTIVE_FAILURES
    assert not any(u.bot_blocked for u in fake_db.users.values())


async def test_album_errors_differ_by_code(fake_db, sleeps):
    """Код причины стоит в конце длинного текста: его нельзя обрезать, иначе разные ошибки выглядят одинаковыми."""
    for uid in range(1, 31):
        await fake_db.add_user(uid)
    codes = ("MEDIA_EMPTY", "PEER_ID_INVALID")
    bot = FakeBot({uid: [album_error(codes[uid % 2])] for uid in range(1, 31)})
    bid = await _new_broadcast(fake_db, photo_message(), message_ids=[10, 11])
    service = _service(bot)

    result = await service.run(bid)

    assert (result.status, result.failed) == ("done", 30)
    assert len(service._error_kinds) == 2 and all(any(c in k for c in codes) for k in service._error_kinds)


# --- альбом: мастер в админке ---------------------------------------------------


@pytest.fixture
def short_album_wait(monkeypatch) -> None:
    monkeypatch.setattr(media_group, "ALBUM_WAIT_SECONDS", 0.02)


def _alerts(harness) -> list[str]:
    return [c.text for c in harness.calls if isinstance(c, AnswerCallbackQuery) and c.show_alert]


async def test_album_is_accepted_as_one_post_without_button(harness, admin, short_album_wait):
    await harness.send_callback("admin_broadcast", admin)

    replies = await harness.send_album(parts=3, caption="Общая подпись", user=admin)

    assert len(replies) == 1  # один ответ, а не три «Сообщение получено»
    # кнопку к альбому Telegram не прикрепит — сразу подтверждение
    assert callbacks_of(replies[0]) == ["broadcast_confirm_yes", "broadcast_confirm_no"]
    data = await harness.data_of(admin)
    first = Message.model_validate_json(data["broadcast_message"])
    assert data["broadcast_message_ids"] == [first.message_id, first.message_id + 1, first.message_id + 2]
    assert first.caption == "Общая подпись"


async def test_album_broadcast_end_to_end(harness, admin, fake_db, fresh_broadcast, short_album_wait, monkeypatch):
    await fake_db.add_user(1)
    await fake_db.add_user(2)
    await harness.send_callback("admin_broadcast", admin)
    await harness.send_album(parts=2, user=admin)
    message_ids = (await harness.data_of(admin))["broadcast_message_ids"]
    monkeypatch.setattr(broadcast_module.settings, "broadcast_rate_limit_rps", 1000)

    await harness.send_callback("broadcast_confirm_yes", admin)
    await fresh_broadcast.wait(timeout=1)
    await _drain_handler_watchers()

    row = fake_db.broadcasts[1]
    assert (row.message_ids, row.status, row.sent) == (message_ids, "done", len(fake_db.users))
    copied = [c for c in harness.calls if isinstance(c, CopyMessages) and c.chat_id in (1, 2)]
    assert [(c.chat_id, c.from_chat_id, c.message_ids) for c in copied] == [
        (1, admin.id, message_ids), (2, admin.id, message_ids),
    ]


async def test_button_is_refused_for_album(harness, admin, short_album_wait):
    """«Добавить кнопку» под прежним сообщением, а следом прислали альбом."""
    await harness.send_callback("admin_broadcast", admin)
    await harness.send_message("Сначала текст", admin)
    await harness.send_album(user=admin)
    state = await harness.state_of(admin)

    await harness.send_callback("broadcast_add_button", admin)

    assert await harness.state_of(admin) == state
    assert len(_alerts(harness)) == 1 and "альбом" in _alerts(harness)[0]


async def test_single_message_replaces_album(harness, admin, short_album_wait):
    await harness.send_callback("admin_broadcast", admin)
    await harness.send_album(user=admin)

    replies = await harness.send_message("Лучше текстом", admin)

    assert "broadcast_add_button" in callbacks_of(replies[0])
    data = await harness.data_of(admin)
    assert not data["broadcast_message_ids"]
    assert Message.model_validate_json(data["broadcast_message"]).text == "Лучше текстом"


async def test_new_content_drops_button_of_unfinished_broadcast(
    harness, admin, fake_db, fresh_broadcast, short_album_wait, monkeypatch
):
    await _arm_confirm_state(harness, admin)
    await harness.send_callback("broadcast_add_button", admin)
    await harness.send_message("Сайт | https://example.com", admin)
    await harness.send_callback("admin_broadcast", admin)  # передумал, начал заново
    await harness.send_album(user=admin)
    monkeypatch.setattr(broadcast_module.settings, "broadcast_rate_limit_rps", 1000)

    await harness.send_callback("broadcast_confirm_yes", admin)
    await fresh_broadcast.wait(timeout=1)
    await _drain_handler_watchers()

    row = fake_db.broadcasts[1]
    assert (row.button_text, row.button_url) == (None, None)


async def test_lone_part_of_media_group_is_ordinary_message(harness, admin, short_album_wait):
    """Из альбома дошла одна часть (остальные удалены) — обычный пост, кнопка доступна."""
    await harness.send_callback("admin_broadcast", admin)

    replies = await harness.send_album(parts=1, user=admin)

    assert "broadcast_add_button" in callbacks_of(replies[0])
    assert not (await harness.data_of(admin))["broadcast_message_ids"]


# --- /cancel: отменяет мастер, а не становится контентом ---------------------------


async def test_cancel_is_not_taken_as_broadcast_content(harness, admin):
    await harness.send_callback("admin_broadcast", admin)

    replies = await harness.send_message("/cancel", admin)

    assert "отменена" in replies[0].text
    assert await harness.state_of(admin) is None
    assert await harness.data_of(admin) == {}


async def test_cancel_is_not_taken_as_button(harness, admin):
    await _arm_confirm_state(harness, admin)
    await harness.send_callback("broadcast_add_button", admin)

    replies = await harness.send_message("/cancel", admin)

    assert "отменена" in replies[0].text
    assert await harness.state_of(admin) is None
    assert await harness.data_of(admin) == {}


async def test_cancel_while_album_is_collected(harness, admin, monkeypatch):
    """Пока ждём тишину, мастер отменили — собранный альбом не должен его воскресить."""
    monkeypatch.setattr(media_group, "ALBUM_WAIT_SECONDS", 0.05)
    await harness.send_callback("admin_broadcast", admin)
    album = asyncio.create_task(harness.send_album(user=admin))
    await _real_sleep(0.01)

    await harness.send_message("/cancel", admin)
    harness.clear()
    await album

    assert harness.sent == []
    assert await harness.data_of(admin) == {}

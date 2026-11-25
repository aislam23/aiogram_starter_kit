"""
Сборка альбома (media group) из отдельных апдейтов.

Telegram присылает альбом несколькими сообщениями с общим media_group_id, aiogram обрабатывает их
параллельно, каждое своим вызовом хендлера. Без сборки хендлер, который кладёт сообщение в FSM,
сохранит одну часть: остальные затрутся.

Буфер живёт в памяти процесса ~секунду, пока собирается альбом, поэтому он не в FSM и не в БД.
Нужна параллельная обработка апдейтов одного чата: с events_isolation у Dispatcher части пришли бы
по очереди, и первый вызов не дождался бы остальных.
"""
import asyncio
from typing import Optional

from aiogram.types import Message

# Пауза тишины, после которой альбом считается полным. Части приходят с разницей в миллисекунды,
# секунда — запас на медленную сеть
ALBUM_WAIT_SECONDS = 1.0

_buffers: dict[tuple[int, str], list[Message]] = {}  # (chat_id, media_group_id) -> части


async def collect_media_group(message: Message, wait: Optional[float] = None) -> Optional[list[Message]]:
    """
    Собрать все части альбома.

    Первый вызов по альбому ждёт, пока части перестанут приходить, и возвращает их все по порядку
    message_id. Остальные вызовы возвращают None: их хендлер должен просто выйти.
    """
    key = (message.chat.id, message.media_group_id)
    buffer = _buffers.get(key)
    if buffer is not None:
        buffer.append(message)
        return None

    buffer = _buffers[key] = [message]
    try:
        seen = 0
        while len(buffer) != seen:  # пришла новая часть — тишину ждём заново
            seen = len(buffer)
            await asyncio.sleep(ALBUM_WAIT_SECONDS if wait is None else wait)
    finally:
        del _buffers[key]

    return sorted(buffer, key=lambda m: m.message_id)

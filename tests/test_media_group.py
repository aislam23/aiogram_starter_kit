"""
Тесты сборки альбома: Telegram присылает его части отдельными апдейтами, aiogram обрабатывает их параллельно.
"""
import asyncio
from types import SimpleNamespace

from app.utils.media_group import _buffers, collect_media_group


def part(message_id: int, group: str = "g", chat_id: int = 1):
    return SimpleNamespace(message_id=message_id, media_group_id=group, chat=SimpleNamespace(id=chat_id))


def ids(parts) -> list[int]:
    return [m.message_id for m in parts]


async def test_first_call_gets_all_parts_in_order_others_get_none():
    results = await asyncio.gather(*(collect_media_group(part(i), wait=0.02) for i in (11, 10, 12)))

    assert ids(results[0]) == [10, 11, 12]
    assert results[1:] == [None, None]


async def test_buffer_is_released():
    await asyncio.gather(*(collect_media_group(part(i), wait=0.01) for i in (1, 2)))

    assert _buffers == {}


async def test_late_part_restarts_silence_timer():
    async def late():
        await asyncio.sleep(0.03)
        return await collect_media_group(part(2), wait=0.05)

    async def later():
        await asyncio.sleep(0.07)  # больше одного окна от первой части, но меньше окна от второй
        return await collect_media_group(part(3), wait=0.05)

    first, second, third = await asyncio.gather(collect_media_group(part(1), wait=0.05), late(), later())

    assert ids(first) == [1, 2, 3]
    assert second is None and third is None


async def test_albums_are_separated_by_group_and_chat():
    results = await asyncio.gather(
        collect_media_group(part(1, "a"), wait=0.01),
        collect_media_group(part(2, "b"), wait=0.01),
        collect_media_group(part(3, "a", chat_id=2), wait=0.01),
    )

    assert [ids(r) for r in results] == [[1], [2], [3]]


async def test_buffer_is_released_when_collector_is_cancelled():
    task = asyncio.create_task(collect_media_group(part(1), wait=10))
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.wait({task})

    assert _buffers == {}

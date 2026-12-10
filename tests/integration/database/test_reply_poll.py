"""Показ карточки в подтверждённом ответе с кодом через настоящую очередь."""

import time
from collections.abc import AsyncIterator
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from requests.exceptions import ReadTimeout

from src.vkbot.http import RateGate
from src.vkbot.processor import Processor
from src.vkbot.queue import QueueStore, event_record
from src.vkbot.reply_poll import ReplyPoll

PEER = 901
ADDRESS = "Тестовый город, улица Примерная, дом 1"
POLL_ATTACHMENT = "wall-123_10"


@pytest_asyncio.fixture
async def processor(store: QueueStore) -> AsyncIterator[Processor]:
    """Использовать настоящую очередь и синтетические сетевые ответы."""
    store.reply_poll = ReplyPoll(POLL_ATTACHMENT, "Пройди, пожалуйста, опрос 💜", int(time.time()) + 600)
    settings = SimpleNamespace(vk_group_token="test-token", vk_group_id=str(store.group_id), dev_faults_enabled=False)
    instance = Processor(settings, store, RateGate(0))
    instance.vk = MagicMock()
    instance.vk.groups.isMember.return_value = 1
    instance.lookup = AsyncMock(return_value=lookup_result({"1": [("test", "yaeda")]}))
    yield instance
    await instance.close()


def lookup_result(data: dict) -> dict:
    """Описать результат поиска по синтетическому адресу."""
    return {"status": "found", "address": ADDRESS, "data": data}


async def plan_query(processor: Processor, number: int, *, vk_id: int | None = None) -> None:
    """Принять новый запрос и подготовить ответ без вызова VK."""
    store = processor.store
    message = {
        "peer_id": PEER,
        "from_id": PEER,
        "id": number if vk_id is None else vk_id,
        "conversation_message_id": number,
        "text": ADDRESS,
    }
    await store.ingest([event_record(store.group_id, "message_new", {"message": message})])
    job = await store.claim("bot_inbox")
    assert job is not None
    await processor.plan(job)


async def send_next_reply(processor: Processor, message_id: int) -> dict:
    """Подтвердить ожидающую отправку обычного ответа тестовым VK."""
    vk = processor.vk
    vk.messages.send.return_value = message_id
    vk.messages.getById.return_value = {"items": [{"conversation_message_id": message_id}]}
    job = await processor.store.claim("bot_outbox")
    assert job is not None
    assert job["method"] == "send"
    await processor.deliver(job)
    return job


async def click_entrance(processor: Processor, cmid: int, entrance: str) -> None:
    """Подтвердить редактирование с кодом после реального планирования кнопки."""
    store = processor.store
    callback = {
        "peer_id": PEER,
        "user_id": PEER,
        "conversation_message_id": cmid,
        "event_id": f"test-{entrance}",
        "payload": {"entrance": entrance, "ent_slice": ["1", "2"]},
    }
    await store.ingest([event_record(store.group_id, "message_event", callback)], callback_window=0)
    job = await store.claim("bot_inbox")
    assert job is not None
    await processor.plan(job)
    reply = await store.claim("bot_outbox")
    assert reply is not None
    assert reply["method"] == "edit"
    processor.vk.messages.edit.return_value = 1
    await processor.deliver(reply)


@pytest.mark.asyncio
async def test_poll_counts_only_independent_confirmed_code_replies(processor: Processor) -> None:
    """Два нажатия из одного поиска дают одну выдачу, а подсказка без кодов даёт ноль."""
    store = processor.store
    assert store.reply_poll is not None
    state_key = store.reply_poll.state_key(PEER)
    await plan_query(processor, 1)
    await send_next_reply(processor, 101)
    assert len((await store.get_state(state_key))["lookups"]) == 1
    processor.lookup.return_value = lookup_result({"1": [("test-one", "yaeda")], "2": [("test-two", "yaeda")]})
    await plan_query(processor, 2)
    await send_next_reply(processor, 102)
    assert len((await store.get_state(state_key))["lookups"]) == 1
    await click_entrance(processor, 102, "1")
    await click_entrance(processor, 102, "2")
    assert len((await store.get_state(state_key))["lookups"]) == 2
    assert await store.claim("bot_outbox") is None
    processor.lookup.return_value = {"status": "no_codes", "address": ADDRESS, "data": {}}
    await plan_query(processor, 3)
    await send_next_reply(processor, 103)
    assert len((await store.get_state(state_key))["lookups"]) == 2
    processor.lookup.return_value = lookup_result({"1": [("test", "yaeda")]})
    await plan_query(processor, 4, vk_id=0)
    await send_next_reply(processor, 104)
    assert len((await store.get_state(state_key))["lookups"]) == 2
    await plan_query(processor, 5)
    await send_next_reply(processor, 105)
    poll = await store.claim("bot_outbox")
    assert poll is not None
    assert poll["method"] == "poll_edit"
    assert poll["params"]["message_id"] == 105
    assert poll["params"]["attachment"] == POLL_ATTACHMENT


@pytest.mark.asyncio
async def test_poll_counts_one_vk_message_even_if_old_queue_has_two_inbox_rows(processor: Processor) -> None:
    """Две записи с одним глобальным ID VK дают один подтверждённый поиск."""
    store = processor.store
    assert store.reply_poll is not None
    message = {"peer_id": PEER, "from_id": PEER, "id": 42, "text": ADDRESS}
    shapes = [message, dict(message, conversation_message_id=7)]
    async with store.connect() as conn:
        await store._insert_inbox(
            conn,
            [event_record(store.group_id, "message_new", {"message": shape}) for shape in shapes],
        )
    for reply_id in (101, 102):
        job = await store.claim("bot_inbox")
        assert job is not None
        await processor.plan(job)
        await send_next_reply(processor, reply_id)
    assert (await store.get_state(store.reply_poll.state_key(PEER)))["lookups"] == [42]
    assert await store.claim("bot_outbox") is None


@pytest.mark.asyncio
async def test_poll_targets_latest_reply_and_uses_same_message_after_timeout(processor: Processor) -> None:
    """До первого обращения карточка выбирает свежий ответ, после таймаута ID закреплён."""
    store = processor.store
    assert store.reply_poll is not None
    for number in range(1, 3):
        await plan_query(processor, number)
        await send_next_reply(processor, 100 + number)
    await plan_query(processor, 3)
    await plan_query(processor, 4)
    await send_next_reply(processor, 103)
    latest = await send_next_reply(processor, 104)
    poll = await store.claim("bot_outbox")
    assert poll is not None
    assert poll["method"] == "poll_edit"
    params = poll["params"]
    assert params["message_id"] == 104
    assert params["keyboard"] == latest["params"]["keyboard"]
    reply = {"id": 104, "from_id": -store.group_id, "text": latest["params"]["message"]}
    processor.vk.messages.getHistory.return_value = {"items": [reply]}
    processor.vk.messages.edit.side_effect = ReadTimeout
    with pytest.raises(ReadTimeout):
        await processor.deliver(poll)
    processor.vk.messages.edit.assert_called_once_with(**params)
    await store.fail("bot_outbox", poll, "timeout", 0)

    processor.store = QueueStore(store.dsn, store.group_id, reply_poll=store.reply_poll)
    retry = await processor.store.claim("bot_outbox")
    assert retry is not None
    assert retry["id"] == poll["id"]
    assert retry["params"] == params
    processor.vk.messages.edit.reset_mock()
    reply["text"] = params["message"]
    reply["attachments"] = [{"type": "wall", "wall": {"owner_id": -123, "id": 10}}]
    await processor.deliver(retry)
    processor.vk.messages.edit.assert_not_called()
    await plan_query(processor, 5)
    await send_next_reply(processor, 105)
    assert await processor.store.claim("bot_outbox") is None


@pytest.mark.asyncio
async def test_poll_after_entrance_selection_keeps_the_reply_and_buttons(processor: Processor) -> None:
    """По третьей выдаче через кнопку пост редактирует сообщение с той же клавиатурой."""
    store = processor.store
    for number in range(1, 3):
        await plan_query(processor, number)
        await send_next_reply(processor, 100 + number)
    processor.lookup.return_value = lookup_result({"1": [("test-one", "yaeda")], "2": [("test-two", "yaeda")]})
    await plan_query(processor, 3)
    await send_next_reply(processor, 103)
    await click_entrance(processor, 103, "1")
    vk = processor.vk
    code = vk.messages.edit.call_args.kwargs
    poll = await store.claim("bot_outbox")
    assert poll is not None
    assert poll["method"] == "poll_edit"
    assert poll["params"]["conversation_message_id"] == 103
    assert poll["params"]["keyboard"] == code["keyboard"]
    vk.messages.getHistory.return_value = {
        "items": [{"conversation_message_id": 103, "from_id": -store.group_id, "text": code["message"]}]
    }
    await processor.deliver(poll)
    vk.messages.edit.assert_called_with(**poll["params"])
    assert await store.claim("bot_outbox") is None


@pytest.mark.asyncio
async def test_poll_excludes_the_preview_recipient(processor: Processor) -> None:
    """Получатель пробного поста продолжает получать обычные ответы с кодами."""
    store = processor.store
    assert store.reply_poll is not None
    store.reply_poll = replace(store.reply_poll, excluded_peer_id=PEER)
    processor.reply_poll = store.reply_poll
    for number in range(1, 4):
        await plan_query(processor, number)
        await send_next_reply(processor, 100 + number)
    assert await store.get_state(store.reply_poll.state_key(PEER)) is None
    assert await store.claim("bot_outbox") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["expired", "not_subscribed", "old_reply", "changed_reply"])
async def test_poll_skips_ineligible_edit(processor: Processor, reason: str) -> None:
    """Код уже отправлен, а срок, подписка или состояние сообщения запрещают патч."""
    store = processor.store
    assert store.reply_poll is not None
    for number in range(1, 4):
        await plan_query(processor, number)
        await send_next_reply(processor, 100 + number)
    poll = await store.claim("bot_outbox")
    assert poll is not None
    assert poll["method"] == "poll_edit"
    if reason == "expired":
        processor.reply_poll = replace(store.reply_poll, ends_at=1)
    elif reason == "not_subscribed":
        processor.vk.groups.isMember.return_value = 0
    elif reason == "old_reply":
        processor.vk.messages.getHistory.return_value = {"items": [{"id": 104}, {"id": 105}]}
    else:
        processor.vk.messages.getHistory.return_value = {
            "items": [{"id": 103, "from_id": -store.group_id, "text": "Открылся список адресов"}]
        }
    await processor.deliver(poll)
    processor.vk.messages.edit.assert_not_called()
    assert await store.claim("bot_outbox") is None

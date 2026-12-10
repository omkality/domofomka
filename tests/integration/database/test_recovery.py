"""Проверки восстановления на PostgreSQL с синтетическими сообщениями VK."""

import asyncio
import time
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.vkbot.processor import Processor
from src.vkbot.queue import QueueStore, event_record
from src.vkbot.recovery import Reconciler


def message(store: QueueStore, vk_id: int | None, cmid: int | None, date: float, peer: int = 10) -> dict:
    """Создать входящее сообщение с указанным набором идентификаторов."""
    payload = {"peer_id": peer, "from_id": peer, "date": date, "text": "Адрес 1"}
    if vk_id is not None:
        payload["id"] = vk_id
    if cmid is not None:
        payload["conversation_message_id"] = cmid
    return event_record(store.group_id, "message_new", {"message": payload, "_event_source": "longpoll"})


def history(record: dict) -> dict:
    """Пометить найденное в истории сообщение как уже получившее ответ."""
    return dict(record, status="done", payload=dict(record["payload"], _event_source="history"))


async def geo_retry(store: QueueStore, date: float, cmid: int = 8, vk_id: int | None = 80) -> dict:
    """Спланировать уведомление и отложить повтор одной геометки."""
    await store.ingest([message(store, vk_id, cmid, date)])
    await store.plan(
        await store.claim("bot_inbox"),
        [
            {
                "method": "send",
                "params": {"peer_id": 10, "message": "Геометка сохранена"},
                "defer_geo": {"delay": 60, "max_age": 120},
            }
        ],
    )
    await store.finish(await store.claim("bot_outbox"))
    async with store.connect() as db:
        retry = await (
            await db.execute("SELECT * FROM bot_inbox WHERE group_id=%s AND kind='geo_retry'", (store.group_id,))
        ).fetchone()
        assert retry
        return retry


async def make_due(store: QueueStore, retry: dict) -> None:
    """Сделать повтор доступным для взятия без ожидания таймера."""
    async with store.connect() as db:
        await db.execute("UPDATE bot_inbox SET next_at=0 WHERE id=%s", (retry["id"],))


async def retry_status(store: QueueStore, retry: dict) -> str:
    """Прочитать итоговое состояние отложенного геозапроса."""
    async with store.connect() as db:
        row = await (await db.execute("SELECT status FROM bot_inbox WHERE id=%s", (retry["id"],))).fetchone()
        assert row
        return row["status"]


@pytest.mark.asyncio
async def test_history_waits_for_extended_shared_vk_pause_between_pages(store, monkeypatch):
    """Сохранить первую страницу и прочитать следующую только после общей паузы."""
    controller = QueueStore(store.dsn, store.group_id)
    start = time.time()
    now = start
    checkpoint = start - 60
    await store.set_state("reconcile_watermark", checkpoint)
    requests = []
    sleeps = []
    first = message(store, 81, 8, start - 1)["payload"]["message"]
    second = message(store, 80, 7, start - 2)["payload"]["message"]

    async def get_conversations(**params: int) -> dict:
        """Вернуть один личный диалог с двумя страницами истории."""
        return {
            "count": 1,
            "items": [{"conversation": {"peer": {"type": "user", "id": 10}}, "last_message": first}],
        }

    async def get_history(*, peer_id: int, offset: int, count: int) -> dict:
        """Поставить паузу после первой страницы и проконтролировать вторую."""
        requests.append((offset, now))
        if offset == 0:
            await controller.pause_vk_until(start + 10)
        else:
            assert now >= start + 30
            assert await store.get_state("reconcile_watermark") == checkpoint
        return {"count": 2, "items": [first if offset == 0 else second]}

    async def invoke(method: Callable[..., Awaitable[dict]], **params: int) -> dict:
        """Выполнить синтетический метод VK."""
        return await method(**params)

    async def sleep(seconds: float) -> None:
        """Сдвинуть часы и продлить общую паузу при первом ожидании."""
        nonlocal now
        assert requests == [(0, start)]
        assert await store.get_state("reconcile_watermark") == checkpoint
        assert (await store.stats())["bot_inbox"] == [{"status": "pending", "count": 1}]
        if not sleeps:
            await controller.pause_vk_until(start + 30)
        sleeps.append(seconds)
        now += seconds

    monkeypatch.setattr("src.vkbot.recovery.call_vk", invoke)
    monkeypatch.setattr("src.vkbot.recovery.time", SimpleNamespace(time=lambda: now, monotonic=lambda: now))
    monkeypatch.setattr("src.vkbot.recovery.asyncio", SimpleNamespace(sleep=sleep))
    vk = SimpleNamespace(messages=SimpleNamespace(getConversations=get_conversations, getHistory=get_history))
    settings = SimpleNamespace(
        recovery_overlap_seconds=15, recovery_bootstrap_seconds=86400, recovery_not_before_epoch=0
    )

    assert await Reconciler(vk, store, settings).run() == 2
    assert requests == [(0, start), (1, start + 30)]
    assert sleeps == [10, 20]
    assert await store.get_state("reconcile_watermark") == start


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source_id", "date_offset", "vk_id", "cmid", "supersedes"),
    [
        (80, -1, 81, 9, False),
        (80, 0, 81, 7, False),
        (80, 0, 79, None, False),
        (None, 0, 99, None, False),
        (80, 0, 81, None, True),
        (80, 0, None, 9, True),
        (80, 1, 79, 7, True),
    ],
)
async def test_geo_history_cancellation_uses_vk_order(store, source_id, date_offset, vk_id, cmid, supersedes):
    """Отменять повтор геометки только при доказанно более новом сообщении."""
    date = int(time.time()) - 10
    retry = await geo_retry(store, date, vk_id=source_id)
    assert await store.ingest([history(message(store, vk_id, cmid, date + date_offset))]) == 1
    assert await retry_status(store, retry) == ("done" if supersedes else "deferred")


@pytest.mark.asyncio
@pytest.mark.parametrize("older", [True, False])
async def test_claim_geo_uses_history_already_stored_before_ingest_fix(store, older):
    """Читать сохранённый порядок VK у строк, записанных прежним приложением."""
    date = int(time.time()) - 10
    retry = await geo_retry(store, date)
    restored = history(message(store, 79 if older else 81, 7 if older else 9, date))
    async with store.connect() as db:
        await store._insert_inbox(db, [restored])
    await make_due(store, retry)
    claimed = await store.claim("bot_inbox")
    if older:
        assert claimed
        assert claimed["id"] == retry["id"]
        assert await store.geo_retry_current(claimed)
    else:
        assert claimed is None
        assert await retry_status(store, retry) == "done"


@pytest.mark.asyncio
@pytest.mark.parametrize("older", [True, False])
async def test_geo_requeue_only_superseded_by_new_vk_message(store, older):
    """Проверить актуальность уже взятой геометки перед повторной отсрочкой."""
    date = int(time.time()) - 10
    retry = await geo_retry(store, date)
    await make_due(store, retry)
    claimed = await store.claim("bot_inbox")
    await store.ingest([history(message(store, 79 if older else 81, None, date))])
    assert await store.geo_retry_current(claimed) is older
    await store.defer_geo_retry(claimed, 30)
    assert await retry_status(store, retry) == ("deferred" if older else "done")


@pytest.mark.asyncio
async def test_geo_plan_and_delivery_ignore_older_history_but_stop_on_new_request(store):
    """Не отменить ответ на геометку при планировании и при отправке из-за старой истории."""
    date = int(time.time()) - 10
    retry = await geo_retry(store, date)
    await make_due(store, retry)
    claimed = await store.claim("bot_inbox")
    await store.ingest([history(message(store, 79, 7, date))])
    await store.plan(claimed, [{"method": "send", "params": {"peer_id": 10, "message": "Геоответ"}}])
    outgoing = await store.claim("bot_outbox")
    assert outgoing
    assert outgoing["inbox_id"] == retry["id"]
    await store.ingest([history(message(store, 78, 6, date - 1))])
    assert await store.outbox_geo_current(outgoing)
    await store.ingest([message(store, 81, 9, date)])
    assert not await store.outbox_geo_current(outgoing)


@pytest.mark.asyncio
@pytest.mark.parametrize("global_only_first", [False, True])
async def test_longpoll_history_alias_preserves_already_planned_send(store, global_only_first):
    """Связать два представления после создания единственного плана отправки."""
    date = int(time.time())
    rich = message(store, 80, 8, date)
    global_only = message(store, 80, None, date)
    first, replay = (global_only, rich) if global_only_first else (rich, global_only)
    assert await store.ingest([first]) == 1
    claimed = await store.claim("bot_inbox")
    await store.plan(claimed, [{"method": "send", "params": {"peer_id": 10, "message": "Один ответ"}}])
    outgoing = await store.claim("bot_outbox")
    assert await store.ingest([history(replay)], cursor="after-replay") == 0
    assert await store.get_state("longpoll_ts") == "after-replay"
    assert outgoing["inbox_id"] == claimed["id"]
    send = Mock(return_value=123)
    processor = Processor.__new__(Processor)
    processor.store = store
    processor.settings = SimpleNamespace(dev_faults_enabled=False)
    processor.vk = SimpleNamespace(messages=SimpleNamespace(send=send))
    await processor.deliver(outgoing)
    send.assert_called_once_with(peer_id=10, message="Один ответ", random_id=outgoing["id"])
    assert await store.claim("bot_inbox") is None
    assert await store.claim("bot_outbox") is None


@pytest.mark.asyncio
async def test_concurrent_longpoll_history_alias_keeps_one_request(store):
    """Дедуплицировать разный формат события при двух транзакциях одного сообщества."""
    date = int(time.time())
    worker = QueueStore(store.dsn, store.group_id)
    inserted = await asyncio.gather(
        store.ingest([message(store, 80, 8, date)], cursor="concurrent"),
        worker.ingest([message(store, 80, None, date)]),
    )
    assert sum(inserted) == 1
    assert await worker.get_state("longpoll_ts") == "concurrent"
    assert (await worker.stats())["bot_inbox"] == [{"status": "pending", "count": 1}]


@pytest.mark.asyncio
async def test_alias_lookup_uses_payload_of_old_inbox_row(store):
    """Найти второй идентификатор из строки, созданной до появления квитанций для вариантов ключа."""
    date = int(time.time())
    async with store.connect() as db:
        await store._insert_inbox(db, [message(store, 80, 8, date)])
    assert await store.ingest([history(message(store, 80, None, date))]) == 0


@pytest.mark.asyncio
async def test_aliases_do_not_merge_same_text_across_vk_ids_or_peers(store, queue_factory):
    """Различать тип идентификатора, диалог и сообщество независимо от текста."""
    date = int(time.time())
    other = await queue_factory()
    assert (
        await store.ingest(
            [
                message(store, 80, 8, date),
                message(store, 8, 80, date),
                message(store, 80, 8, date, peer=20),
            ]
        )
        == 3
    )
    assert await other.ingest([message(other, 80, 8, date)]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_aliases_batch_and_compaction_preserve_variant_receipts(store, legacy):
    """Сохранить оба известных ключа после пакетного приёма и удаления старого payload."""
    from src.vkbot.maintenance import compact

    date = int(time.time())
    rich = message(store, 80, 8, date)
    global_only = message(store, 80, None, date)
    if legacy:
        async with store.connect() as db:
            await store._insert_inbox(db, [rich])
    else:
        assert await store.ingest([rich, global_only]) == 1
    await store.plan(await store.claim("bot_inbox"), [])
    async with store.connect() as db:
        await db.execute("UPDATE bot_inbox SET completed_at=1 WHERE group_id=%s", (store.group_id,))
    assert (await compact(store, 60, 60, 50))["inbox_removed"] == 1
    assert await store.ingest([global_only]) == 0


@pytest.mark.asyncio
async def test_legacy_receipt_learns_alias_only_with_a_common_vk_id(store):
    """Связать прежнюю квитанцию при наличии доказуемого общего ключа."""
    date = int(time.time())
    both = message(store, 80, 8, date)
    global_only = message(store, 80, None, date)
    async with store.connect() as db:
        await db.execute("INSERT INTO bot_receipts VALUES (%s,%s)", (store.group_id, global_only["event_key"]))
    assert await store.ingest([both]) == 0
    assert await store.ingest([message(store, None, 8, date)]) == 0
    assert await store.ingest([message(store, None, 9, date)]) == 1

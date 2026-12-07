"""Воспроизводимая волна входящих событий на одноразовом PostgreSQL и моке VK."""

import asyncio
import json
import math
import os
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from requests import PreparedRequest, Response
from requests.adapters import BaseAdapter

from src.vkbot.config import settings
from src.vkbot.http import VkApi
from src.vkbot.membership import MembershipCache
from src.vkbot.processor import Processor
from src.vkbot.queue import QueueStore, event_record
from src.vkbot.runtime import INGEST_BATCH_SIZE, Runtime

WAVE_PEERS = range(1000, 2000)
RETURNING_PEERS = (10, 11, 12, 13)
NEW_PEERS = (20, 21, 22, 23)


class MockVK(BaseAdapter):
    """Подменить HTTP-ответы, сохраняя настоящий RateSession и VK SDK."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def send(self, request: PreparedRequest, **kwargs: object) -> Response:
        url = urlsplit(request.url)
        assert url.netloc == "api.vk.com"
        method = url.path.removeprefix("/method/")
        body = request.body.decode() if isinstance(request.body, bytes) else request.body
        params = parse_qs(body or "")
        assert params["access_token"] == ["isolated-wave-test"]
        if method == "groups.isMember":
            peer = int(params["user_id"][0])
            result = int(peer < WAVE_PEERS.start or peer % 3 == 0)
        elif method == "messages.send":
            result = int(params["random_id"][0])
        elif method == "messages.getById":
            result = {"items": [{"conversation_message_id": int(params["message_ids"][0])}]}
        else:
            raise AssertionError(f"Unexpected mock method {method}")
        self.calls.append(method)
        time.sleep(0.05)
        response = Response()
        response.url = request.url
        response.status_code = 200
        response._content = json.dumps({"response": result}).encode()
        return response

    def close(self) -> None:
        pass


def event(store: QueueStore, peer: int, number: int) -> dict:
    return event_record(
        store.group_id,
        "message_new",
        {
            "message": {
                "id": number,
                "peer_id": peer,
                "from_id": peer,
                "conversation_message_id": number,
                "text": f"Улица Тестовая, дом {peer}",
                "date": time.time(),
            }
        },
    )


async def counts(store: QueueStore) -> dict:
    async with store.connect() as conn:
        return await (
            await conn.execute(
                """
                SELECT count(*) AS received,
                       count(*) FILTER (WHERE status='pending' AND next_at<=extract(epoch FROM now())) AS ready,
                       round(max(extract(epoch FROM now())-created_at) FILTER (
                           WHERE status='pending' AND next_at<=extract(epoch FROM now())
                       )::numeric, 1) AS oldest_ready_s,
                       count(*) FILTER (WHERE status='failed') AS failed
                FROM bot_inbox WHERE group_id=%s
                """,
                (store.group_id,),
            )
        ).fetchone()


async def latency_report(store: QueueStore) -> dict:
    async with store.connect() as conn:
        stages = await (
            await conn.execute(
                """
                SELECT s.stage, count(*) AS samples,
                       round(percentile_cont(.95) WITHIN GROUP (ORDER BY s.duration_ms)::numeric, 1) AS p95_ms
                FROM request_spans s JOIN request_log r ON r.id=s.request_id
                WHERE r.group_id=%s
                  AND s.stage IN ('vk.rate_limit_wait','inbox.process','outbox.deliver','api.lookup','inbox_wait')
                GROUP BY s.stage
                UNION ALL
                SELECT 'inbox_wait', count(*), round(percentile_cont(.95) WITHIN GROUP (
                    ORDER BY (outcome ->> 'processing_delay_ms')::float8
                )::numeric, 1)
                FROM request_log WHERE group_id=%s AND outcome ->> 'processing_delay_ms' IS NOT NULL
                ORDER BY 1
                """,
                (store.group_id, store.group_id),
            )
        ).fetchall()
        controls = await (
            await conn.execute(
                """
                SELECT i.peer_id,
                       round(((r.outcome ->> 'last_delivery_at')::float8-i.created_at)::numeric, 3) AS seconds
                FROM bot_inbox i LEFT JOIN request_log r ON r.inbox_id=i.id AND r.group_id=i.group_id
                WHERE i.group_id=%s AND i.peer_id=ANY(%s) AND i.event_key LIKE '%%:cmid:2'
                ORDER BY i.peer_id
                """,
                (store.group_id, [*RETURNING_PEERS, *NEW_PEERS]),
            )
        ).fetchall()
    return {"stages": stages, "controls": controls}


@pytest.mark.skipif(os.getenv("DOMOFOMKA_QUEUE_WAVE") != "1", reason="Опциональный замер с реальным темпом поступления")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("vk_interval", "overload_wait"), [(0, 0), (0.4, 0), (0.4, 5)], ids=["fast-vk", "vk-budget", "protected"]
)
async def test_queue_wave(observed_store, monkeypatch, vk_interval, overload_wait):
    vk = MockVK()

    def mock_vk(*, token, api_version, session):
        session.mount("https://", vk)
        session.mount("http://", vk)
        return VkApi(token=token, api_version=api_version, session=session)

    async def lookup(self, url, params, *, timeout=None):
        await asyncio.sleep(0.04)
        return httpx.Response(200, json={"status": "ok", "engine": "v2", "address": "Тест", "data": {"1": []}})

    monkeypatch.setattr("src.vkbot.processor.VkApi", mock_vk)
    monkeypatch.setattr(Processor, "_get", lookup)
    group = str(observed_store.group_id)
    runtime = Runtime(
        settings.model_copy(
            update={
                "vk_group_id": group,
                "expected_vk_group_id": group,
                "vk_group_token": "isolated-wave-test",
                "queue_database_url": observed_store.dsn,
                "dev_faults_enabled": False,
                "app_environment": "development",
                "vk_min_interval_seconds": vk_interval,
                "queue_overload_wait_seconds": overload_wait,
            }
        )
    )
    store = runtime.store
    store.telemetry = True
    membership = MembershipCache(runtime.settings.vk_negative_membership_ttl_seconds)
    await store.ingest([event(store, peer, 1) for peer in RETURNING_PEERS])
    workers = [
        asyncio.create_task(runtime._worker(table, index, membership if table == "bot_inbox" else None))
        for table in ("bot_inbox", "bot_outbox")
        for index in range(runtime.settings.queue_workers)
    ]
    batches = []
    try:
        async with asyncio.timeout(15):
            while True:
                async with store.connect() as conn:
                    done = await (
                        await conn.execute(
                            "SELECT count(*) AS n FROM bot_outbox WHERE group_id=%s AND status='done'",
                            (store.group_id,),
                        )
                    ).fetchone()
                if done["n"] == len(RETURNING_PEERS):
                    break
                await asyncio.sleep(0.1)
        if overload_wait:
            for peer in RETURNING_PEERS:
                assert await store.get_state(f"direct_answer:{peer}") is not None
        vk.calls.clear()
        wave_started = time.monotonic()
        for index, first in enumerate(range(WAVE_PEERS.start, WAVE_PEERS.stop, INGEST_BATCH_SIZE)):
            await asyncio.sleep(max(0, wave_started + index - time.monotonic()))
            batch = [event(store, peer, 1) for peer in range(first, first + INGEST_BATCH_SIZE)]
            if index % 5 == 4:
                batch.extend(event(store, peers[index // 5], 2) for peers in (RETURNING_PEERS, NEW_PEERS))
            before = time.monotonic()
            for offset in range(0, len(batch), INGEST_BATCH_SIZE):
                await store.ingest(batch[offset : offset + INGEST_BATCH_SIZE])
            batches.append(round((time.monotonic() - before) * 1000, 1))
        await asyncio.sleep(max(0, wave_started + 28 - time.monotonic()))
    finally:
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
    queue = await counts(store)
    report = await latency_report(store)
    report.update(
        vk_interval=vk_interval,
        overload_wait=overload_wait,
        ingest_p95_ms=sorted(batches)[math.ceil(len(batches) * 0.95) - 1],
        queue=queue,
        vk_calls=len(vk.calls),
    )
    print(json.dumps(report, default=str))  # noqa: T201 - JSON report of the opt-in experiment.
    assert queue["received"] == len(WAVE_PEERS) + len(RETURNING_PEERS) * 2 + len(NEW_PEERS)
    assert queue["failed"] == 0

import json
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from requests.exceptions import ReadTimeout

from src.vkbot.membership import MembershipCache
from src.vkbot.processor import LookupUnavailable, Processor, RateGate, RateSession, code_answer
from src.vkbot.queue import QueueStore, event_record
from src.vkbot.recovery import Reconciler
from src.vkbot.runtime import Runtime, validate_environment


def queue_mock(**options: Any):
    store = MagicMock(spec=QueueStore, **options)
    store.telemetry = False
    store.muted_peers = frozenset()
    return store


@pytest.fixture
def settings() -> SimpleNamespace:
    return SimpleNamespace(
        vk_group_token="test-token",
        vk_group_id="223949627",
        expected_vk_group_id="223949627",
        app_environment="development",
        dev_faults_enabled=True,
        vk_error_pause_seconds=30,
        queue_workers=2,
        queue_lease_seconds=120,
        domofomka_api_host="api",
        domofomka_api_port=8000,
        anti_spam_time=5,
        geo_retry_delay_seconds=60,
        geo_retry_max_age_seconds=1800,
        recovery_overlap_seconds=15,
        recovery_bootstrap_seconds=100,
        recovery_not_before_epoch=0,
    )


@pytest_asyncio.fixture
async def processor(settings: SimpleNamespace) -> Processor:
    store = queue_mock()
    store.renew.return_value = True
    store.consume_fault.return_value = False
    store.get_state.return_value = 0
    p = Processor(settings, store, RateGate(0))
    p.vk = MagicMock()
    p.vk.groups.isMember.return_value = 1
    p.vk.messages.send.return_value = 77
    p.vk.messages.getById.return_value = {"items": [{"conversation_message_id": 12}]}
    yield p
    await p.close()


def test_message_identity_matches_longpoll_and_history() -> None:
    message = {"id": 42, "peer_id": 100, "from_id": 100, "conversation_message_id": 7, "date": 1}
    a = event_record(1, "message_new", {"message": message}, now=2)
    b = event_record(1, "message_new", {"message": dict(message)}, now=3)
    assert a["event_key"] == b["event_key"]
    assert a["occurred_at"] == 1


def test_callback_identity_preserves_payload_for_replay() -> None:
    obj = {"peer_id": 100, "user_id": 100, "event_id": "event-a", "payload": {"entrance": "1"}}
    record = event_record(1, "message_event", obj, now=10)
    assert record["payload"] == obj
    assert record["event_key"] == "callback:100:event-a"


def test_outgoing_messages_are_not_reprocessed() -> None:
    with pytest.raises(ValueError, match="incoming private"):
        event_record(1, "message_new", {"message": {"peer_id": 1, "from_id": 1, "out": 1}})


@pytest.mark.asyncio
async def test_failed_send_is_retried_with_persistent_random_id(processor: Processor) -> None:
    job = {
        "id": 123,
        "owner": "lease",
        "params": {"peer_id": 100, "message": "reply"},
        "method": "send",
        "context": None,
        "result": None,
    }
    processor.vk.messages.send.side_effect = [ReadTimeout(), 77]
    with pytest.raises(ReadTimeout):
        await processor.deliver(job)
    processor.store.finish.assert_not_called()
    await processor.deliver(job)
    assert [c.kwargs["random_id"] for c in processor.vk.messages.send.call_args_list] == [123, 123]
    processor.store.finish.assert_called_once()


@pytest.mark.asyncio
async def test_saved_send_result_does_not_send_again(processor: Processor) -> None:
    job = {"id": 123, "params": {"peer_id": 100}, "method": "send", "context": {"data": {}}, "result": 77}
    await processor.deliver(job)
    processor.vk.messages.send.assert_not_called()
    processor.store.finish.assert_called_once_with(job, (12, {"data": {}}))


@pytest.mark.asyncio
async def test_timeout_after_vk_acceptance_preserves_same_send_identity(processor: Processor) -> None:
    job = {"id": 123, "params": {"peer_id": 100, "message": "reply"}, "method": "send", "context": None, "result": None}
    faults = {"vk-send-after": 1}

    def consume(name: str) -> bool:
        if faults.get(name, 0):
            faults[name] -= 1
            return True
        return False

    processor.store.consume_fault.side_effect = consume
    with pytest.raises(TimeoutError):
        await processor.deliver(job)
    processor.store.save_result.assert_not_called()
    await processor.deliver(job)
    assert processor.vk.messages.send.call_count == 2
    assert all(c.kwargs["random_id"] == 123 for c in processor.vk.messages.send.call_args_list)


@pytest.mark.asyncio
async def test_received_click_can_retry_identical_edit(processor: Processor) -> None:
    params = {"peer_id": 100, "conversation_message_id": 12, "message": "codes", "keyboard": "{}"}
    job = {"id": 55, "method": "edit", "params": params, "context": None}
    processor.vk.messages.edit.side_effect = [ReadTimeout(), 1]
    with pytest.raises(ReadTimeout):
        await processor.deliver(job)
    await processor.deliver(job)
    assert processor.vk.messages.edit.call_args_list[0] == processor.vk.messages.edit.call_args_list[1]
    processor.store.finish.assert_called_once()


@pytest.mark.asyncio
async def test_callback_uses_durable_context_without_redis(processor: Processor) -> None:
    result = {"address": "address", "data": {"1": [["code", "yaeda"]]}}
    processor.store.message_context.return_value = result
    job = {
        "peer_id": 100,
        "occurred_at": 100,
        "kind": "message_event",
        "payload": {
            "peer_id": 100,
            "user_id": 100,
            "conversation_message_id": 12,
            "payload": {"entrance": "1", "ent_slice": ["1"]},
            "event_id": "a",
        },
    }
    await processor.plan(job)
    effects = processor.store.plan.call_args.args[1]
    assert effects[0]["method"] == "edit"
    assert "YAEDA:" in effects[0]["params"]["message"]
    processor.vk.messages.getByConversationMessageId.assert_not_called()


@pytest.mark.asyncio
async def test_missing_old_context_rebuilds_from_original_message(processor: Processor) -> None:
    processor.store.message_context.return_value = None
    processor.vk.messages.getByConversationMessageId.return_value = {
        "items": [{"text": "address\nПодъезд 1\nold codes"}]
    }
    processor.lookup = AsyncMock(return_value={"address": "address", "data": {"1": [["code", "delivery"]]}})
    job = {
        "peer_id": 100,
        "occurred_at": 100,
        "kind": "message_event",
        "payload": {"conversation_message_id": 12, "payload": {"entrance": "1", "ent_slice": ["1"]}},
    }
    await processor.plan(job)
    processor.lookup.assert_called_once_with("address")
    assert processor.store.plan.call_args.args[1][0]["method"] == "edit"


@pytest.mark.asyncio
async def test_lease_loss_prevents_dispatch(processor: Processor) -> None:
    processor.store.renew.return_value = False
    with pytest.raises(RuntimeError):
        await processor.deliver({"params": {}, "method": "send"})
    processor.vk.messages.send.assert_not_called()


def test_environment_guard_blocks_production_token_mixup(settings: SimpleNamespace) -> None:
    settings.vk_group_id = "213361259"
    with pytest.raises(ValueError, match="match|Fault injection"):
        validate_environment(settings)


def test_faults_cannot_be_enabled_on_production(settings: SimpleNamespace) -> None:
    settings.app_environment = "production"
    with pytest.raises(ValueError, match="match|Fault injection"):
        validate_environment(settings)


def test_unknown_code_type_does_not_crash_formatting() -> None:
    assert "OTHER:" in code_answer({"address": "a", "data": {"1": [["x", "other"]]}}, "1")


@pytest.mark.asyncio
@pytest.mark.parametrize("geo", [None, {"latitude": 55.9, "longitude": 37.8}])
async def test_single_entrance_codes_are_sent_without_a_button(processor, geo):
    result = {
        "address": "Королев, улица Мичурина, дом 1А",
        "data": {"3": [["TEST-Y", "yaeda"], ["TEST-D", "delivery"]]},
    }
    processor.lookup = AsyncMock(return_value=result)
    message = {"id": 1, "text": "мичурина 1а"}
    if geo:
        message = {"id": 1, "geo": {"coordinates": geo}}
    await processor.plan({"kind": "message_new", "peer_id": 100, "payload": {"message": message}})
    effects = processor.store.plan.call_args.args[1]
    assert len(effects) == 1
    effect = effects[0]
    assert effect["params"]["message"] == code_answer(result, "3")
    assert json.loads(effect["params"]["keyboard"])["buttons"] == []
    assert effect.get("context") is None
    await processor.deliver(dict(effect, id=123, result=None))
    processor.vk.messages.getById.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("entrance", ["1", "8"])
async def test_explicit_entrance_is_respected_before_automatic_reply(processor, entrance):
    processor.lookup = AsyncMock(
        return_value={"address": "Тестовый адрес", "data": {"1": [["CONTROL", "test"]]}, "requested_entrance": entrance}
    )
    await processor.plan(
        {"kind": "message_new", "peer_id": 100, "payload": {"message": {"text": f"адрес 17 подъезд {entrance}"}}}
    )
    (effect,) = processor.store.plan.call_args.args[1]
    assert f"Подъезд {entrance}" in effect["params"]["message"]
    assert ("CONTROL" in effect["params"]["message"]) == (entrance == "1")
    assert bool(effect.get("automatic_code")) == (entrance == "1")
    if entrance == "8":
        assert "По этому подъезду кодов" in effect["params"]["message"]


@pytest.mark.asyncio
async def test_last_batch_with_one_of_many_entrances_still_requires_selection(processor):
    result = {"address": "Адрес", "data": {str(i): [["TEST", "test"]] for i in range(11)}}
    processor.lookup = AsyncMock(return_value=result)
    await processor.plan({"kind": "message_new", "peer_id": 100, "payload": {"message": {"text": "адрес"}}})
    effects = processor.store.plan.call_args.args[1]
    assert len(effects) == 2
    assert effects[1]["params"]["message"] == result["address"]
    assert json.loads(effects[1]["params"]["keyboard"])["buttons"][0][0]["action"]["label"] == "10"


@pytest.mark.asyncio
async def test_recovery_uses_watermark_and_preserves_untracked_new_requests(
    settings: SimpleNamespace, monkeypatch
) -> None:
    monkeypatch.setattr("src.vkbot.recovery.time.time", lambda: 210)
    store = queue_mock(group_id=1)
    store.muted_peers = frozenset({9})
    store.get_state.side_effect = lambda key, default=None: {"tracking_started": 100, "reconcile_watermark": 200}.get(
        key, default
    )
    vk = MagicMock()
    vk.messages.getConversations.return_value = {
        "count": 2,
        "items": [
            {"conversation": {"peer": {"type": "user", "id": 9}}, "last_message": {"date": 206}},
            {"conversation": {"peer": {"type": "user", "id": 10}}, "last_message": {"date": 205}},
        ],
    }
    vk.messages.getHistory.return_value = {
        "count": 3,
        "items": [
            {"id": 3, "peer_id": 10, "from_id": 10, "date": 205, "out": 1},
            {"id": 2, "peer_id": 10, "from_id": 10, "date": 195, "out": 0},
            {"id": 1, "peer_id": 10, "from_id": 10, "date": 180, "out": 0},
        ],
    }
    store.ingest.return_value = 1
    assert (await Reconciler(vk, store, settings).run()) == 1
    vk.messages.getHistory.assert_called_once_with(peer_id=10, count=50, offset=0)
    records = store.ingest.call_args.args[0]
    assert len(records) == 1
    assert records[0]["payload"]["message"]["id"] == 2
    assert records[0].get("status", "pending") == "pending"


@pytest.mark.asyncio
async def test_muted_callback_is_not_acknowledged(settings: SimpleNamespace) -> None:
    runtime = object.__new__(Runtime)
    runtime.settings = settings
    runtime.gate = RateGate(0)
    runtime.store = queue_mock()
    runtime.store.muted_peers = frozenset({10})
    record = event_record(1, "message_event", {"peer_id": 10, "user_id": 10, "event_id": "muted"})
    await runtime._acknowledge([record])
    runtime.store.get_state.assert_not_called()
    runtime.store.callback_feedback.assert_not_called()


@pytest.mark.asyncio
async def test_recovery_does_not_advance_checkpoint_on_failure(settings: SimpleNamespace) -> None:
    store = queue_mock(group_id=1)
    store.get_state.return_value = time.time()
    vk = MagicMock()
    vk.messages.getConversations.side_effect = ReadTimeout()
    with pytest.raises(ReadTimeout):
        await Reconciler(vk, store, settings).run()
    store.set_state.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("reply_key", ["id", "conversation_message_id"])
async def test_history_commits_pages_and_preserves_replies_across_pages(
    settings: SimpleNamespace, monkeypatch, reply_key
) -> None:
    monkeypatch.setattr("src.vkbot.recovery.time.time", lambda: 210)
    store = queue_mock(group_id=1)
    store.get_state.side_effect = lambda name, default=None: {"tracking_started": 180, "reconcile_watermark": 200}.get(
        name, default
    )
    store.ingest.side_effect = lambda records: len(records)
    vk = MagicMock()
    vk.messages.getConversations.return_value = {
        "count": 1,
        "items": [{"conversation": {"peer": {"type": "user", "id": 10}}, "last_message": {"date": 205}}],
    }
    recent = {"id": 3, "conversation_message_id": 1, "peer_id": 10, "from_id": 10, "date": 204}
    old = {"id": 1, "conversation_message_id": 71, "peer_id": 10, "from_id": 10, "date": 195}
    first_page = {
        "count": 3,
        "items": [{"id": 4, "out": 1, "date": 205, "reply_message": {reply_key: old[reply_key]}}, recent],
    }
    vk.messages.getHistory.side_effect = [
        first_page,
        ReadTimeout(),
    ]
    reconciler = Reconciler(vk, store, settings)
    with pytest.raises(ReadTimeout):
        await reconciler.run()
    assert store.ingest.call_args.args[0][0]["payload"]["message"] == recent
    assert store.ingest.call_args.args[0][0].get("status", "pending") == "pending"
    store.set_state.assert_not_called()

    vk.messages.getHistory.side_effect = [
        first_page,
        {"count": 3, "items": [old]},
    ]
    assert await reconciler.run() == 2
    assert store.ingest.call_args.args[0][0]["status"] == "done"
    store.set_state.assert_awaited_once()


@pytest.mark.asyncio
async def test_history_missing_reply_ids_does_not_abort_or_repeat_an_uncertain_answer(
    settings: SimpleNamespace, monkeypatch
) -> None:
    monkeypatch.setattr("src.vkbot.recovery.time.time", lambda: 220)
    store = queue_mock(group_id=1)
    store.get_state.side_effect = lambda name, default=None: {"tracking_started": 180, "reconcile_watermark": 200}.get(
        name, default
    )
    store.ingest.side_effect = len
    vk = MagicMock()
    recent = {"conversation_message_id": 8, "peer_id": 10, "from_id": 10, "date": 213}
    vk.messages.getConversations.return_value = {
        "count": 1,
        "items": [{"conversation": {"peer": {"type": "user", "id": 10}}, "last_message": recent}],
    }
    vk.messages.getHistory.return_value = {
        "count": 3,
        "items": [
            recent,
            {"id": 7, "out": 1, "date": 212, "reply_message": {"from_id": 10}},
            {"id": 6, "peer_id": 10, "from_id": 10, "date": 210},
        ],
    }

    assert await Reconciler(vk, store, settings).run() == 2
    records = store.ingest.call_args.args[0]
    assert [(row["event_key"], row.get("status", "pending")) for row in records] == [
        ("message:10:id:6", "done"),
        ("message:10:cmid:8", "pending"),
    ]
    assert records[0]["payload"]["_queue_disposition"] == "history_reply_without_id"
    store.set_state.assert_awaited_once_with("reconcile_watermark", 220)


@pytest.mark.asyncio
async def test_longpoll_events_have_a_separate_budget_from_key_refresh(settings, monkeypatch):
    settings.queue_database_url = "postgresql://test@localhost/test"
    settings.vk_min_interval_seconds = 0.4
    runtime = Runtime(settings)
    runtime.store = queue_mock(group_id=223949627)
    runtime.store.get_state.return_value = "saved"
    issue_key = MagicMock(return_value={"key": "test-key", "server": "https://lp.vk.com/test", "ts": "new"})
    monkeypatch.setattr("src.vkbot.http.VkApi.method", issue_key)

    poll = await runtime._longpoll()
    try:
        assert poll.ts == "saved"
        assert poll.session.gate is runtime.longpoll_gate
        assert poll.vk.http.gate is runtime.gate
        assert poll.session.gate is not poll.vk.http.gate
        assert poll.session.gate.interval == poll.vk.http.gate.interval == 0.4
        poll.update_longpoll_server(update_ts=False)
        assert issue_key.call_count == 2
        assert poll.ts == "saved"
    finally:
        poll.session.close()


@pytest.mark.asyncio
async def test_longpoll_writes_cursor_after_all_chunks(settings: SimpleNamespace) -> None:
    import asyncio

    settings.callback_notice_interval_seconds = 10
    settings.callback_ack_interval_seconds = 1
    runtime = object.__new__(Runtime)
    runtime.settings = settings
    runtime.store = queue_mock(group_id=1)
    runtime.store.get_state.return_value = 0
    runtime.store.ingest.side_effect = lambda records, cursor, **_: len(records)
    events = [
        SimpleNamespace(type="message_new", obj={"message": {"id": i, "from_id": i, "peer_id": i}})
        for i in range(1, 102)
    ]
    poll = SimpleNamespace(ts="next", check=MagicMock(side_effect=[events, asyncio.CancelledError]))
    runtime._longpoll = AsyncMock(return_value=poll)
    with pytest.raises(asyncio.CancelledError):
        await runtime._collect()
    assert [(len(call.args[0]), call.args[1]) for call in runtime.store.ingest.call_args_list] == [
        (50, None),
        (50, None),
        (1, "next"),
    ]


@pytest.mark.asyncio
async def test_fast_distinct_click_is_not_discarded(processor: Processor) -> None:
    processor.store.get_state.return_value = 100
    processor.store.message_context.return_value = {"address": "a", "data": {"2": [["c", "yaeda"]]}}
    job = {
        "peer_id": 100,
        "occurred_at": 101,
        "kind": "message_event",
        "payload": {"conversation_message_id": 12, "payload": {"entrance": "2", "ent_slice": ["2"]}},
    }
    await processor.plan(job)
    assert len(processor.store.plan.call_args.args[1]) == 1


def test_wrong_community_token_stops_before_queue_or_workers(
    settings: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    runtime = object.__new__(Runtime)
    runtime.settings = settings
    runtime.store = queue_mock(group_id=223949627)
    runtime.gate = RateGate(0)
    client = MagicMock()
    client.method.side_effect = ValueError("token belongs to another community")
    monkeypatch.setattr("src.vkbot.runtime.VkApi", MagicMock(return_value=client))
    with pytest.raises(ValueError, match="another community"):
        asyncio.run(runtime.run())
    runtime.store.initialize.assert_not_called()
    runtime.store.connect.assert_not_called()


@pytest.mark.asyncio
async def test_expired_callback_ack_does_not_abort_durable_processing(
    settings: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = object.__new__(Runtime)
    runtime.settings = settings
    runtime.gate = RateGate(0)
    runtime.store = queue_mock()
    runtime.store.get_state.return_value = 0
    runtime.store.callback_feedback.return_value = {"feedback": "silent"}
    client = MagicMock()
    client.get_api.return_value.messages.sendMessageEventAnswer.side_effect = ReadTimeout()
    monkeypatch.setattr("src.vkbot.runtime.VkApi", MagicMock(return_value=client))
    await runtime._acknowledge(
        [
            {
                "kind": "message_event",
                "peer_id": 100,
                "event_key": "callback:100:x",
                "payload": {"event_id": "x", "user_id": 100, "peer_id": 100},
            }
        ]
    )
    client.get_api.return_value.messages.sendMessageEventAnswer.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("feedback", "text"),
    [("silent", None), ("wait", "Подождите 4 сек."), ("pending", "Запрос сохранён, повторно нажимать не нужно.")],
)
async def test_callback_feedback_only_shows_text_when_needed(
    settings: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, feedback: str, text: str | None
) -> None:
    import json

    runtime = object.__new__(Runtime)
    runtime.settings = settings
    runtime.gate = RateGate(0)
    runtime.store = queue_mock()
    runtime.store.get_state.return_value = 0
    runtime.store.callback_feedback.return_value = {"feedback": feedback, "wait_seconds": 4}
    client = MagicMock()
    monkeypatch.setattr("src.vkbot.runtime.VkApi", MagicMock(return_value=client))
    await runtime._acknowledge(
        [
            {
                "kind": "message_event",
                "peer_id": 100,
                "event_key": "callback:100:x",
                "payload": {"event_id": "x", "user_id": 100, "peer_id": 100},
            }
        ]
    )
    params = client.get_api.return_value.messages.sendMessageEventAnswer.call_args.kwargs
    if text is None:
        assert "event_data" not in params
    else:
        assert json.loads(params["event_data"])["text"] == text


@pytest.mark.asyncio
@pytest.mark.parametrize("error_code", [6, 9, 29])
async def test_vk_limit_on_callback_ack_pauses_all_requests_without_immediate_retry(settings, monkeypatch, error_code):
    class Limited(Exception):
        code = error_code

    settings.vk_error_pause_seconds = 30
    runtime = object.__new__(Runtime)
    runtime.settings = settings
    runtime.gate = RateGate(0)
    runtime.store = queue_mock()
    runtime.store.get_state.return_value = 0
    runtime.store.callback_feedback.return_value = {"feedback": "silent"}
    client = MagicMock()
    client.get_api.return_value.messages.sendMessageEventAnswer.side_effect = Limited()
    monkeypatch.setattr("src.vkbot.runtime.VkApi", MagicMock(return_value=client))
    monkeypatch.setattr("src.vkbot.runtime.time.time", lambda: 100)
    await runtime._acknowledge(
        [
            {
                "kind": "message_event",
                "peer_id": 100,
                "event_key": "callback:100:" + event,
                "payload": {"event_id": event, "user_id": 100, "peer_id": 100},
            }
            for event in ["a", "b"]
        ]
    )
    client.get_api.return_value.messages.sendMessageEventAnswer.assert_called_once()
    runtime.store.pause_vk_until.assert_awaited_once_with(130)


@pytest.mark.asyncio
async def test_callback_feedback_rate_limit_does_not_call_vk(
    settings: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = object.__new__(Runtime)
    runtime.settings = settings
    runtime.gate = RateGate(0)
    runtime.store = queue_mock()
    runtime.store.get_state.return_value = 0
    runtime.store.callback_feedback.return_value = None
    client = MagicMock()
    monkeypatch.setattr("src.vkbot.runtime.VkApi", MagicMock(return_value=client))
    await runtime._acknowledge([{"kind": "message_event", "peer_id": 100, "event_key": "callback:100:x"}])
    client.get_api.return_value.messages.sendMessageEventAnswer.assert_not_called()


def test_rate_gate_applies_to_each_actual_http_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    from requests import Response, Session

    gate = MagicMock()
    response = Response()
    response.status_code = 200
    response._content = b"{}"
    send = MagicMock(side_effect=[ReadTimeout(), response])
    monkeypatch.setattr(Session, "send", send)
    monkeypatch.setattr("src.vkbot.http.time.sleep", MagicMock())
    result = RateSession(gate).post("https://api.vk.com/method/messages.send", data={"peer_id": 100, "random_id": 99})
    assert result is response
    assert gate.wait.call_count == 2


@pytest.mark.asyncio
async def test_acknowledgement_flood_response_pauses_vk_and_stops_batch(
    settings: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = object.__new__(Runtime)
    runtime.settings = settings
    runtime.gate = RateGate(0)
    runtime.store = queue_mock()
    runtime.store.get_state.return_value = 0
    runtime.store.callback_feedback.return_value = {"feedback": "silent"}
    error = RuntimeError("rate limited")
    error.code = 6
    client = MagicMock()
    client.get_api.return_value.messages.sendMessageEventAnswer.side_effect = error
    monkeypatch.setattr("src.vkbot.runtime.VkApi", MagicMock(return_value=client))
    events = [
        {
            "kind": "message_event",
            "peer_id": 100,
            "event_key": f"callback:100:{i}",
            "payload": {"event_id": str(i), "peer_id": 100, "user_id": 100},
        }
        for i in range(2)
    ]
    await runtime._acknowledge(events)
    client.get_api.return_value.messages.sendMessageEventAnswer.assert_called_once()
    runtime.store.pause_vk_until.assert_awaited_once()


@pytest.mark.asyncio
async def test_geolocation_failure_plans_text_fallback_instead_of_blocking_peer(processor: Processor) -> None:
    processor.lookup = AsyncMock(side_effect=LookupUnavailable())
    job = {
        "kind": "message_new",
        "peer_id": 100,
        "payload": {"message": {"id": 42, "text": "", "geo": {"coordinates": {"latitude": 1, "longitude": 2}}}},
    }
    await processor.plan(job)
    effects = processor.store.plan.call_args.args[1]
    assert effects[0]["method"] == "send"
    assert "адрес текстом" in effects[0]["params"]["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["message_new", "geo_retry"])
async def test_geo_access_failure_finishes_with_notice_instead_of_enqueuing_retries(processor, kind):
    processor._get = AsyncMock(return_value=MagicMock())
    processor._get.return_value.status_code = 503
    processor._get.return_value.json.return_value = {"extra": {"geocoding_retryable": False}}
    job = {
        "kind": kind,
        "peer_id": 100,
        "payload": {"message": {"id": 42, "text": "", "geo": {"coordinates": {"latitude": 1, "longitude": 2}}}},
    }
    await processor.plan(job)
    effects = processor.store.plan.call_args.args[1]
    assert len(effects) == 1
    assert "временно недоступно" in effects[0]["params"]["message"]
    assert "defer_geo" not in effects[0]
    processor.store.defer_geo_retry.assert_not_called()


@pytest.mark.asyncio
async def test_access_error_marker_does_not_disable_text_retries(processor):
    processor._get = AsyncMock(return_value=MagicMock())
    processor._get.return_value.status_code = 503
    processor._get.return_value.json.return_value = {"extra": {"geocoding_retryable": False}}
    with pytest.raises(LookupUnavailable):
        await processor.lookup("Москва Тестовая 1")


@pytest.mark.asyncio
async def test_subscription_invitation_is_a_hint_and_membership_is_checked_again(processor):
    processor.vk.groups.isMember.side_effect = [0, 1]
    processor.lookup = AsyncMock(return_value={"status": "not_found"})
    job = {
        "kind": "message_new",
        "peer_id": 100,
        "payload": {"message": {"id": 42, "text": "address"}},
    }
    await processor.plan(job)
    hint = processor.store.plan.call_args.args[1][0]
    assert hint["hint"] == "subscription_prompt"
    assert "подпишитесь" in hint["params"]["message"]
    assert json.loads(hint["params"]["keyboard"])["buttons"][0][0]["action"]["label"] == "Проверить подписку"
    processor.lookup.assert_not_called()
    await processor.plan(job)
    assert processor.vk.groups.isMember.call_count == 2
    processor.lookup.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("member", [False, True])
async def test_explicit_subscription_check_replies_independently_of_hints(processor, member):
    processor.membership = MembershipCache(negative_ttl=20)
    processor.vk.groups.isMember.return_value = int(member)
    processor.lookup = AsyncMock()
    job = {
        "id": 1,
        "kind": "message_new",
        "peer_id": 100,
        "payload": {"message": {"id": 42, "text": "Проверить подписку"}},
    }
    await processor.plan(job)
    processor.vk.groups.isMember.assert_called_once()
    processor.lookup.assert_not_called()
    (reply,) = processor.store.plan.call_args.args[1]
    assert not reply.get("hint")
    assert reply["params"]["reply_to"] == 42
    if member:
        assert "Подписка подтверждена" in reply["params"]["message"]
    else:
        assert "10 секунд" in reply["params"]["message"]
        assert "Проверить подписку" in reply["params"]["keyboard"]


@pytest.mark.asyncio
async def test_subscription_check_retry_after_timeout_is_not_a_second_click(processor):
    processor.membership = MembershipCache(negative_ttl=20)
    processor.vk.groups.isMember.side_effect = [ReadTimeout(), 1]
    job = {
        "id": 1,
        "kind": "message_new",
        "peer_id": 100,
        "payload": {"message": {"id": 42, "text": "Проверить подписку"}},
    }
    with pytest.raises(ReadTimeout):
        await processor.plan(dict(job, attempts=1))
    processor.store.plan.assert_not_called()
    await processor.plan(dict(job, attempts=2))
    (reply,) = processor.store.plan.call_args.args[1]
    assert "Подписка подтверждена" in reply["params"]["message"]


@pytest.mark.asyncio
async def test_cached_negative_subscription_has_no_search_or_invitation(processor):
    processor.membership = MagicMock(check=AsyncMock(return_value=None))
    processor.lookup = AsyncMock()
    job = {"kind": "message_new", "peer_id": 100, "payload": {"message": {"id": 42, "text": "address"}}}
    await processor.plan(job)
    processor.lookup.assert_not_called()
    processor.store.plan.assert_awaited_once_with(job, [])


@pytest.mark.asyncio
async def test_text_lookup_failure_keeps_durable_retry_behavior(processor: Processor) -> None:
    processor.lookup = AsyncMock(side_effect=LookupUnavailable())
    with pytest.raises(LookupUnavailable):
        await processor.plan(
            {"kind": "message_new", "peer_id": 100, "payload": {"message": {"id": 42, "text": "address"}}}
        )
    processor.store.plan.assert_not_called()


@pytest.mark.asyncio
async def test_lookup_passes_internal_query_to_http_client(processor: Processor) -> None:
    processor._get = AsyncMock(return_value=MagicMock())
    response = processor._get.return_value
    response.status_code = 200
    response.json.return_value = {"address": "a", "data": {}}
    assert (await processor.lookup("address")) == {"address": "a", "data": {}}
    processor._get.assert_called_once_with("http://api:8000/api/v1/codes/msg", {"message": "address"}, timeout=None)


@pytest.mark.asyncio
async def test_lookup_status_failure_is_retryable_without_requests_dependency(processor: Processor) -> None:
    processor._get = AsyncMock(return_value=MagicMock())
    processor._get.return_value.status_code = 503
    with pytest.raises(LookupUnavailable):
        await processor.lookup(geo={"latitude": 1, "longitude": 2})


@pytest.mark.asyncio
async def test_known_house_without_codes_explains_result(processor: Processor) -> None:
    processor.lookup = AsyncMock(return_value={"status": "no_codes", "address": "Known house", "data": {}})
    await processor.plan({"kind": "message_new", "peer_id": 100, "payload": {"message": {"id": 1, "text": "house"}}})
    effect = processor.store.plan.call_args.args[1][0]
    assert "Known house" in effect["params"]["message"]
    assert effect["method"] == "send"


@pytest.mark.asyncio
@pytest.mark.parametrize("entrance_count", [1, 13])
async def test_ambiguous_choice_edits_the_same_message(processor: Processor, entrance_count: int) -> None:
    processor.store.message_context.return_value = {
        "candidates": [{"building_id": "gar:test", "address": "Known house"}]
    }
    processor._get = AsyncMock(return_value=MagicMock())
    response = processor._get.return_value
    response.status_code = 200
    response.json.return_value = {
        "address": "Known house",
        "data": {str(i): [["TEST", "test"]] for i in range(1, entrance_count + 1)},
    }
    await processor.plan(
        {
            "kind": "message_event",
            "peer_id": 100,
            "payload": {"conversation_message_id": 42, "payload": {"select_building": 0}},
        }
    )
    effect = processor.store.plan.call_args.args[1][0]
    assert effect["method"] == "edit"
    assert effect["params"]["conversation_message_id"] == 42
    assert effect["context"]["data"]
    effects = processor.store.plan.call_args.args[1]
    labels = {
        button["action"]["label"]
        for effect in effects
        for row in json.loads(effect["params"]["keyboard"])["buttons"]
        for button in row
    }
    if entrance_count == 1:
        assert labels == {"Назад к адресам"}
        assert "TEST" in effect["params"]["message"]
    else:
        assert labels >= {str(i) for i in range(1, min(entrance_count, 7) + 1)}
    assert "Назад к адресам" in labels
    assert ("Следующие подъезды" in labels) is (entrance_count > 7)
    assert len(effects) == 1


@pytest.mark.asyncio
async def test_address_choices_can_be_paged_without_repeating_lookup(processor: Processor) -> None:
    from src.vkbot.processor import address_choices

    result = {
        "status": "ambiguous",
        "candidates": [{"building_id": str(i), "address": f"City {i}, house"} for i in range(12)],
    }
    text, keyboard = address_choices(result, 1)
    assert "City 5" in text
    assert "City 0" not in text
    assert "choice_page" in keyboard
    processor.store.message_context.return_value = result
    await processor.plan(
        {
            "kind": "message_event",
            "peer_id": 100,
            "payload": {"conversation_message_id": 42, "payload": {"choice_page": 1}},
        }
    )
    effect = processor.store.plan.call_args.args[1][0]
    assert effect["method"] == "edit"
    assert effect["params"]["conversation_message_id"] == 42


@pytest.mark.asyncio
async def test_long_query_does_not_poison_retry_queue(processor: Processor) -> None:
    assert (await processor.lookup("x" * 501))["status"] == "invalid_query"


@pytest.mark.asyncio
@pytest.mark.parametrize(("limit", "length", "rejected"), [(20, 21, True), (600, 501, False)])
async def test_bot_query_length_uses_environment_setting(processor, monkeypatch, limit, length, rejected):
    for key, value in {
        "VK_GROUP_TOKEN": "unused",
        "VK_GROUP_ID": "223949627",
        "EXPECTED_VK_GROUP_ID": "223949627",
        "QUEUE_DATABASE_URL": "postgresql://unused",
    }.items():
        monkeypatch.setenv(key, value)
    from src.vkbot.config import VKBotSettings

    monkeypatch.setenv("SEARCH_MAX_QUERY_LENGTH", str(limit))
    processor.settings = VKBotSettings(
        _env_file=None,
        vk_group_token="unused",
        vk_group_id="223949627",
        expected_vk_group_id="223949627",
        cache_expire_time=1200,
        anti_spam_time=5,
        domofomka_api_host="api",
        domofomka_api_port=8000,
        queue_database_url="postgresql://unused",
    )
    processor._get = AsyncMock(return_value=MagicMock())
    processor._get.return_value.status_code = 200
    processor._get.return_value.json.return_value = {"status": "not_found"}
    answer = await processor.lookup("x" * length)
    assert (answer["status"] == "invalid_query") is rejected
    assert processor._get.called is not rejected


@pytest.mark.parametrize("count", [1, 5, 6, 12, 100])
def test_choice_pages_have_rejection_and_fit_button_budget(count):
    from src.vkbot.processor import address_choices

    result = {
        "status": "ambiguous",
        "candidates": [{"address": f"Город {i}, дом", "building_id": str(i)} for i in range(count)],
    }
    seen = []
    for page in range((count + 4) // 5):
        text, encoded = address_choices(result, page)
        rows = json.loads(encoded)["buttons"]
        buttons = [b for row in rows for b in row]
        assert len(buttons) <= 10
        assert all(0 < len(row) <= 5 for row in rows)
        assert sum(json.loads(b["action"]["payload"]).get("dismiss_choices") is True for b in buttons) == 1
        seen.extend(
            json.loads(b["action"]["payload"])["select_building"]
            for b in buttons
            if "select_building" in json.loads(b["action"]["payload"])
        )
        assert "адрес целиком одним сообщением" in text
        assert "Можно добавить город" not in text
    assert seen == list(range(count))


@pytest.mark.asyncio
@pytest.mark.parametrize("context", [None, {"status": "ambiguous", "candidates": [{"building_id": "a"}]}])
async def test_rejecting_addresses_clears_buttons_in_the_same_message(processor, context):
    processor.store.message_context.return_value = context
    await processor.plan(
        {
            "kind": "message_event",
            "peer_id": 100,
            "payload": {"conversation_message_id": 42, "payload": {"dismiss_choices": True}},
        }
    )
    effect = processor.store.plan.call_args.args[1][0]
    assert effect["method"] == "edit"
    assert effect["params"]["conversation_message_id"] == 42
    assert json.loads(effect["params"]["keyboard"])["buttons"] == []
    assert "одним сообщением" in effect["params"]["message"]
    assert effect["close_choices"] is True
    assert effect["context"]["status"] == "dismissed"


@pytest.mark.asyncio
@pytest.mark.parametrize("action", [{"dismiss_choices": True}, {"choice_page": 1}, {"select_building": 0}])
@pytest.mark.parametrize("context", [{"status": "found", "data": {"3": []}}, {"data": {"3": []}}])
async def test_old_choice_ignores_completed_context_without_close_marker(processor, action, context):
    processor._get = AsyncMock(return_value=MagicMock())
    processor.store.message_context.return_value = context
    processor.store.choices_closed.return_value = False
    await processor.plan(
        {"kind": "message_event", "peer_id": 100, "payload": {"conversation_message_id": 42, "payload": action}}
    )
    assert processor.store.plan.call_args.args[1] == []
    processor._get.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", [{"dismiss_choices": True}, {"choice_page": 1}, {"select_building": 0}])
async def test_old_choices_cannot_reopen_a_finalized_menu(processor, action):
    processor.store.message_context.return_value = {"status": "ambiguous", "candidates": [{"building_id": "a"}]}
    processor.store.choices_closed.return_value = True
    await processor.plan(
        {"kind": "message_event", "peer_id": 100, "payload": {"conversation_message_id": 42, "payload": action}}
    )
    assert processor.store.plan.call_args.args[1] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [10, 11, 17, 26, 100])
async def test_every_entrance_is_kept_in_direct_responses(processor, count):
    processor.lookup = AsyncMock(
        return_value={
            "status": "found",
            "address": "Адрес",
            "data": {str(i): [["CODE", "test"]] for i in range(1, count + 1)},
        }
    )
    await processor.plan({"kind": "message_new", "peer_id": 100, "payload": {"message": {"id": 1, "text": "адрес"}}})
    effects = processor.store.plan.call_args.args[1]
    labels = []
    for effect in effects:
        rows = json.loads(effect["params"]["keyboard"])["buttons"]
        assert sum(map(len, rows)) <= 10
        assert all(len(row) <= 5 for row in rows)
        labels.extend(b["action"]["label"] for row in rows for b in row)
    assert labels == [str(i) for i in range(1, count + 1)]


def test_inline_keyboard_rejects_overflow_before_sending_to_vk():
    from src.vkbot.processor import inline_keyboard

    with pytest.raises(ValueError, match="button budget"):
        inline_keyboard([str(i) for i in range(11)])


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["incomplete_query", "no_codes_ambiguous"])
async def test_incomplete_or_empty_address_search_does_not_emit_buttons(processor, status):
    processor.lookup = AsyncMock(return_value={"status": status, "data": {}})
    await processor.plan({"kind": "message_new", "peer_id": 100, "payload": {"message": {"id": 1, "text": "город"}}})
    effects = processor.store.plan.call_args.args[1]
    assert len(effects) == 1
    assert "целиком одним сообщением" in effects[0]["params"]["message"]
    assert "keyboard" not in effects[0]["params"]

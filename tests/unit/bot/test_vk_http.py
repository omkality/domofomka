import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock, patch

import pytest
from requests import Response, Session
from requests.exceptions import ReadTimeout
from vk_api.exceptions import ApiError

from src.infrastructure.network import network_settings
from src.infrastructure.telemetry import Capture
from src.vkbot.http import RateGate, RateSession, TimeoutSession, VkApi, call_vk


def vk_response(error_code=None, message="User authorization failed"):
    response = Response()
    response.status_code = 200
    result = {"response": 47} if error_code is None else {"error": {"error_code": error_code, "error_msg": message}}
    response._content = json.dumps(result).encode()
    return response


def test_transient_auth_failure_reuses_same_send_and_route_without_exposing_credentials(caplog):
    gate = Mock()
    with (
        RateSession(gate) as session,
        Capture() as capture,
        patch.object(
            Session, "send", side_effect=[vk_response(5, "User authorization failed: SECRET"), vk_response()]
        ) as send,
        patch("src.vkbot.http.proxy_health.decision", side_effect=[(True, "preferred")]) as decision,
        patch("src.vkbot.http.time.sleep") as sleep,
    ):
        session.vk_proxy_url = "http://user:SECRET@proxy.invalid"
        vk = VkApi(token="SECRET", session=session)
        assert vk.method("messages.send", {"peer_id": 1, "random_id": 23, "message": "PRIVATE"}) == 47
    decision.assert_called_once()
    first, second = send.call_args_list
    assert first.kwargs["proxies"] == second.kwargs["proxies"]
    assert first.args[0].body == second.args[0].body
    assert gate.wait.call_count == 2
    sleep.assert_called_once_with(network_settings.vk_retry_delay_seconds)
    attempts = [s for s in capture.rows if s["stage"] == "network.vk"]
    assert [s["status"] for s in attempts] == ["error", "success"]
    assert attempts[0]["attributes"]["provider_error_code"] == "5"
    assert attempts[0]["attributes"]["vk_auth_reason"] == "unspecified"
    assert attempts[1]["attributes"]["vk_auth_retry"] is True
    assert all(value not in json.dumps(capture.packet()) + caplog.text for value in ("SECRET", "PRIVATE"))


@pytest.mark.parametrize(
    "method",
    [
        "groups.isMember",
        "groups.getLongPollServer",
        "messages.edit",
        "messages.getById",
        "messages.getByConversationMessageId",
        "messages.getHistory",
        "messages.getConversations",
    ],
)
def test_repeated_auth_refusal_reaches_sdk_after_one_retry_without_telemetry(method):
    with (
        RateSession(RateGate(0)) as session,
        patch.object(Session, "send", return_value=vk_response(5)) as send,
        patch("src.vkbot.http.time.sleep"),
    ):
        with pytest.raises(ApiError) as error:
            VkApi(token="synthetic", session=session).method(method)
        assert error.value.code == 5
        assert send.call_count == 2


@pytest.mark.parametrize(
    ("method", "params", "code", "reason"),
    [
        ("messages.send", {"random_id": 0}, 5, "User authorization failed"),
        ("messages.send", {}, 5, "User authorization failed"),
        ("messages.sendMessageEventAnswer", {}, 5, "User authorization failed"),
        ("unknown.write", {}, 5, "User authorization failed"),
        ("groups.isMember", {}, 5, "User authorization failed: access_token has expired."),
        ("groups.isMember", {}, 5, "User authorization failed: token revoked"),
        ("groups.isMember", {}, 5, "User authorization failed: token from another IP address"),
        ("groups.isMember", {}, 27, "Group authorization failed"),
        ("groups.isMember", {}, 9, "Flood control"),
        ("groups.isMember", {}, 29, "Rate limit reached"),
    ],
)
def test_auth_retry_excludes_unsafe_calls_terminal_rejections_and_limits(method, params, code, reason):
    with (
        RateSession(RateGate(0)) as session,
        patch.object(Session, "send", return_value=vk_response(code, reason)) as send,
        patch("src.vkbot.http.time.sleep") as sleep,
    ):
        with pytest.raises(ApiError) as error:
            VkApi(token="synthetic", session=session).method(method, params)
        assert error.value.code == code
        send.assert_called_once()
        sleep.assert_not_called()


@pytest.mark.parametrize("budget", [1, 2])
def test_auth_retry_respects_remaining_http_budget(monkeypatch, budget):
    monkeypatch.setattr(network_settings, "vk_retry_attempts", budget)
    responses = [ReadTimeout()] * (budget - 1) + [vk_response(5)]
    with (
        RateSession(RateGate(0)) as session,
        patch.object(Session, "send", side_effect=responses) as send,
        patch("src.vkbot.http.time.sleep"),
    ):
        with pytest.raises(ApiError) as error:
            VkApi(token="synthetic", session=session).method("groups.isMember")
        assert error.value.code == 5
        assert send.call_count == budget


def test_auth_retry_preserves_following_rate_limit_and_stops():
    with (
        RateSession(RateGate(0)) as session,
        patch.object(Session, "send", side_effect=[vk_response(5, "invalid access_token"), vk_response(6)]) as send,
        patch("src.vkbot.http.time.sleep"),
    ):
        with pytest.raises(ApiError) as error:
            VkApi(token="synthetic", session=session).method("groups.isMember")
        assert error.value.code == 6
        assert send.call_count == 2


def test_history_read_timeout_keeps_single_attempt():
    with (
        RateSession(RateGate(0)) as session,
        patch.object(Session, "send", side_effect=ReadTimeout()) as send,
        pytest.raises(ReadTimeout),
    ):
        VkApi(token="synthetic", session=session).method("messages.getHistory")
    send.assert_called_once()


@pytest.mark.asyncio
async def test_sdk_rate_limit_returns_first_error_to_scheduler_without_sleep():
    response = Response()
    response.status_code = 200
    response._content = b'{"error":{"error_code":6,"error_msg":"Too many requests"}}'
    with (
        RateSession(RateGate(0)) as session,
        patch.object(Session, "send", return_value=response) as send,
        patch("vk_api.vk_api.time.sleep") as sleep,
    ):
        vk = VkApi(token="synthetic", session=session)
        with pytest.raises(ApiError) as error:
            await call_vk(vk.method, "messages.send", {"peer_id": 1, "random_id": 23})
    assert error.value.code == 6
    send.assert_called_once()
    sleep.assert_not_called()


def test_vk_api_calls_have_connect_and_read_timeouts() -> None:
    with patch.object(Session, "request") as request:
        TimeoutSession().post("https://api.vk.com/method/test", data={})
    assert request.call_args.kwargs["timeout"] == (5, 20)


def test_none_does_not_disable_the_default_timeout() -> None:
    with patch.object(Session, "request") as request:
        TimeoutSession().get("https://api.vk.com/method/test", timeout=None)
    assert request.call_args.kwargs["timeout"] == (5, 20)


def test_longpoll_preserves_its_explicit_wait_timeout() -> None:
    with patch.object(Session, "request") as request:
        TimeoutSession().get("https://lp.vk.com/test", timeout=35)
    assert request.call_args.kwargs["timeout"] == 35


def test_transient_vk_failure_retries_with_same_message_id() -> None:
    data = {"peer_id": 123, "random_id": 456, "message": "test"}
    response = Response()
    with (
        patch.object(Session, "request", side_effect=[ReadTimeout(), response]) as request,
        patch("src.vkbot.http.time.sleep"),
    ):
        result = TimeoutSession().post("https://api.vk.com/method/messages.send", data=data)
    assert result is response
    assert request.call_count == 2
    assert all(call.kwargs["data"]["random_id"] == 456 for call in request.call_args_list)


def test_send_without_deduplication_is_not_retried() -> None:
    with (
        patch.object(Session, "request", side_effect=ReadTimeout()) as request,
        pytest.raises(ReadTimeout),
    ):
        TimeoutSession().post("https://api.vk.com/method/messages.send", data={"random_id": 0})
    assert request.call_count == 1


def test_persistent_vk_failure_has_a_bounded_number_of_attempts() -> None:
    with (
        patch.object(Session, "request", side_effect=ReadTimeout()) as request,
        patch("src.vkbot.http.time.sleep"),
        pytest.raises(ReadTimeout),
    ):
        TimeoutSession().post("https://api.vk.com/method/groups.isMember", data={})
    assert request.call_count == 3


def test_unresponsive_server_raises_read_timeout() -> None:
    class SlowHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            time.sleep(21)
            try:
                self.send_response(200)
                self.end_headers()
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), SlowHandler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        with TimeoutSession() as session, pytest.raises(ReadTimeout):
            session.get(f"http://127.0.0.1:{server.server_port}/")
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)

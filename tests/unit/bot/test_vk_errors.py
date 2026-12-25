import json
import logging
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest
from requests import Response, Session

from src.infrastructure.telemetry import Capture
from src.vkbot import vk_errors
from src.vkbot.http import TimeoutSession


@pytest.fixture(autouse=True)
def isolate_log(monkeypatch):
    monkeypatch.setattr(vk_errors, "rejections", vk_errors.RejectionLog())


def rejection(code, message, **extra: object):
    response = Response()
    response.status_code = 200
    response._content = json.dumps({"error": {"error_code": code, "error_msg": message, **extra}}).encode()
    return response


def test_vk_rejection_preserves_safe_cause_without_raw_data(caplog):
    response = rejection(
        5,
        "User authorization failed: invalid access_token (4). token=SECRET\n"
        "https://example.invalid/PRIVATE?id=12345678 192.0.2.43 me@example.test +79991234567 ул. Цветочная",
        request_params=[{"key": "message", "value": "CONFIDENTIAL"}],
        redirect_uri="https://example.invalid/CREDENTIAL",
    )
    with (
        Capture() as capture,
        patch.object(Session, "request", return_value=response),
        TimeoutSession("http://user:PASS@proxy.invalid") as session,
    ):
        session.post("https://api.vk.com/method/groups.isMember", data={})
    attrs = capture.rows[0]["attributes"]
    assert attrs["vk_auth_reason"] == "invalid_token"
    assert attrs["vk_error_subcode"] == 4
    assert "invalid access_token" in attrs["vk_error_hint"]
    assert "method=groups.isMember" in caplog.text
    assert "route=ru_proxy" in caplog.text
    assert "subcode=4" in caplog.text
    assert "invalid access_token" in caplog.text
    output = (caplog.text + json.dumps(capture.packet(), ensure_ascii=False)).lower()
    for private in (
        "secret",
        "private",
        "confidential",
        "credential",
        "pass",
        "example",
        "12345678",
        "192.0",
        "7999123",
        "цветочная",
        "proxy.invalid",
    ):
        assert private not in output


def test_parameter_failure_visible_without_telemetry_and_has_size_limit(caplog):
    response = rejection(
        100,
        "One of the parameters specified was missing or invalid: reply_to is invalid. " + "user " * 10000,
        error_subcode=71,
    )
    with patch.object(Session, "request", return_value=response) as send, TimeoutSession() as session:
        assert session.post("https://api.vk.com/method/messages.send") is response
    send.assert_called_once()
    assert len(caplog.records) == 1
    line = caplog.records[0].getMessage()
    assert "code=100" in line
    assert "reply_to" in line
    assert "subcode=71" in line
    assert len(line.split("hint=", 1)[1]) <= 160


def test_burst_logs_one_sample_per_reason_then_bounded_summary(monkeypatch, caplog):
    clock = [1000.0]
    monkeypatch.setattr(vk_errors, "monotonic", lambda: clock[0])
    log = vk_errors.RejectionLog()
    caplog.set_level(logging.WARNING)
    with ThreadPoolExecutor(max_workers=8) as workers:
        list(workers.map(log.report, ["same"] * 1000))
    assert len(caplog.records) == 1
    for n in range(99):
        log.report(str(n))
    assert len(caplog.records) == 12
    clock[0] += 299
    log.flush_due()
    assert len(caplog.records) == 12
    clock[0] += 1
    log.flush_due()
    assert len(caplog.records) == 13
    assert "repeated=999" in caplog.text
    assert "over_limit=88" in caplog.text
    log.report("same")
    assert len(caplog.records) == 14
    clock[0] += 300
    log.flush_due()
    assert len(caplog.records) == 14


@pytest.mark.parametrize("error", [None, [], {"error_code": "oops"}, {"error_code": "8" * 500}])
def test_malformed_provider_data_does_not_break_call_or_create_large_log(error, caplog):
    response = Response()
    response.status_code = 200
    response._content = json.dumps({"error": error}).encode()
    with Capture() as capture, patch.object(Session, "request", return_value=response), TimeoutSession() as session:
        assert session.post("https://api.vk.com/method/messages.send") is response
    assert "provider_error_code" not in capture.rows[0]["attributes"]
    assert not caplog.records

"""Ограниченная диагностика отказов VK API без параметров запроса."""

import logging
import re
import threading
from time import monotonic

from requests import Response

logger = logging.getLogger(__name__)
WINDOW_SECONDS = 300
MAX_SAMPLES = 12
HINT_LENGTH = 160
_METHODS = frozenset(
    {
        "groups.isMember",
        "groups.getLongPollServer",
        "messages.getById",
        "messages.getByConversationMessageId",
        "messages.getHistory",
        "messages.getConversations",
        "messages.edit",
        "messages.send",
        "messages.sendMessageEventAnswer",
    }
)
# VK может вернуть в error_msg значения параметров. Восстанавливаем только слова
# из словаря ошибок, не переносим в журнал произвольные фрагменты исходного ответа.
_VOCABULARY = """
    a access access_token account action address allow allowed another api application apps are as at auth
    authentication authorization bad banned blacklist blocked by callback can cannot captcha change check
    client code community conversation current data deactivated deleted denied deny different disabled does
    edit empty error expired failed flood for forbidden found from given group has have history http id in
    incorrect internal invalid ip is issued key limit limited long many message messages method missing
    must need no not of old on one only or parameter parameters permission permissions please post privacy
    profile rate reached refresh request requests required restriction restricted revoked scope
    second security send server service session settings specified temporary temporarily the this time to
    token too try unavailable unknown unsupported use used user users valid validation version was with
    without wrong attachment conversation_message_id event_data event_id group_id keyboard message_id
    message_ids peer_id random_id reply_to user_id
"""
_WORDS = frozenset(_VOCABULARY.split())


def _hint(message: str) -> str:
    """Сохранить распознанные слова и названия параметров, скрыть значения и числа."""
    words = []
    for token in message.lower().split():
        word = token.strip(".,:;()[]!?")
        if word in _WORDS:
            words.append(word)
        elif not words or words[-1] != "[...]":
            words.append("[...]")
    return " ".join(words)[:HINT_LENGTH] or "-"


def _auth_reason(message: str) -> str:
    """Выделить известную причину отказа авторизации."""
    message = message.lower()
    for marker, category in (
        ("expired", "expired"),
        ("revoked", "revoked"),
        ("blocked", "blocked"),
        ("banned", "blocked"),
        ("ip address", "ip_restricted"),
        ("another ip", "ip_restricted"),
        ("different ip", "ip_restricted"),
        ("invalid access_token", "invalid_token"),
        ("access_token is invalid", "invalid_token"),
    ):
        if marker in message:
            return category
    return "unspecified"


class RejectionLog:
    """Ограничить число примеров и объём памяти сразу для всех потоков SDK."""

    def __init__(self) -> None:
        """Начать первое окно наблюдения."""
        self._lock = threading.Lock()
        self._until = monotonic() + WINDOW_SECONDS
        self._samples: set[str] = set()
        self._repeated = self._over_limit = 0

    def _rollover(self) -> None:
        """Закрыть истёкшее окно под общей блокировкой."""
        now = monotonic()
        if now < self._until:
            return
        if self._repeated or self._over_limit:
            logger.warning(
                "VK rejection summary samples=%d repeated=%d over_limit=%d",
                len(self._samples),
                self._repeated,
                self._over_limit,
            )
        self._samples.clear()
        self._repeated = self._over_limit = 0
        self._until = now + WINDOW_SECONDS

    def flush_due(self) -> None:
        """Вывести накопленную сводку и при отсутствии следующей ошибки."""
        with self._lock:
            self._rollover()

    def report(self, sample: str) -> None:
        """Показать первый пример, повторы и избыток учесть в сводке."""
        with self._lock:
            self._rollover()
            if sample in self._samples:
                self._repeated += 1
            elif len(self._samples) >= MAX_SAMPLES:
                self._over_limit += 1
            else:
                self._samples.add(sample)
                logger.warning("VK rejection %s", sample)


rejections = RejectionLog()


def record_error(response: Response, detail: dict, method: str, route: str, *, allow_auth_retry: bool) -> bool:
    """Сохранить безопасные признаки отказа и решить, нужен ли короткий повтор."""
    try:
        body = response.json()
    except ValueError:
        return False
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return False
    code = str(error.get("error_code"))
    if not re.fullmatch(r"[0-9]{1,6}", code):
        return False
    message = error.get("error_msg")
    message = message[:640] if isinstance(message, str) else ""
    hint = _hint(message)
    detail.update(provider_error_code=code, vk_error_hint=hint)
    subcode = error.get("error_subcode")
    if subcode is None and code == "5":
        match = re.search(r"invalid access_token\s*\(([0-9]{1,3})\)", message, re.I)
        if match:
            subcode = int(match[1])
    if type(subcode) is int and 0 <= subcode <= 99999:
        detail["vk_error_subcode"] = subcode
    reason = "-"
    if code == "5" and response.status_code == 200 and "response" not in body:
        reason = _auth_reason(message)
        detail["vk_auth_reason"] = reason
    retry = allow_auth_retry and reason in {"unspecified", "invalid_token"}
    rejections.report(
        f"code={code} subcode={detail.get('vk_error_subcode', '-')} method={method if method in _METHODS else 'other'} "
        f"route={route} http={response.status_code} reason={reason} retry={retry} hint={hint}"
    )
    return retry

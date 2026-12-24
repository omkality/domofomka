"""Bound the cost of repeated negative VK membership checks."""

from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from time import monotonic

from src.infrastructure.telemetry import span

NEGATIVE_CACHE_LIMIT = 4096
REFRESH_INTERVAL_SECONDS = 10


@dataclass(slots=True)
class NegativeMembership:
    """Результат недавней отрицательной проверки."""

    until: float
    repeated: bool


class MembershipCache:
    """Хранить недавние отказы VK и ограничивать нажатия кнопки в одном сообществе."""

    def __init__(self, negative_ttl: float) -> None:
        """Ограничить время подавления повторных проверок подписки."""
        self.negative_ttl = negative_ttl
        self.negative: OrderedDict[int, NegativeMembership] = OrderedDict()
        self.refreshes: OrderedDict[int, tuple[float, int | None]] = OrderedDict()

    async def check(
        self, peer: int, fetch: Callable[[], Awaitable[bool]], *, refresh: bool = False, inbox_id: int | None = None
    ) -> bool | None:
        """Вернуть ответ VK или None при повторном нажатии либо действующем кеше отказов."""
        now = monotonic()
        if refresh:
            until, previous_id = self.refreshes.get(peer, (0, None))
            if now < until:
                # Повтор того же задания после сбоя должен завершить первую проверку.
                if inbox_id is None or inbox_id != previous_id:
                    with span("vk.membership_refresh_limited"):
                        return None
            else:
                self.refreshes[peer] = now + REFRESH_INTERVAL_SECONDS, inbox_id
                self.refreshes.move_to_end(peer)
                if len(self.refreshes) > NEGATIVE_CACHE_LIMIT:
                    self.refreshes.popitem(last=False)
        cached = self.negative.get(peer)
        if not refresh and cached and cached.repeated and cached.until > now:
            with span("vk.membership_negative_cache"):
                return None
        result = await fetch()
        if result:
            self.invalidate(peer)
        elif self.negative_ttl and self.negative.get(peer) is cached:
            self._remember(peer, cached)
        return result

    def invalidate(self, peer: int) -> None:
        """Забыть отрицательный ответ после полученного события о подписке."""
        self.negative.pop(peer, None)

    def _remember(self, peer: int, previous: NegativeMembership | None) -> None:
        """Сохранить отказ VK и ограничить объём кеша."""
        now = monotonic()
        if previous and previous.repeated and previous.until > now:
            return
        # First refusals allow an immediate retry after joining. For sustained
        # repeats, renew the short pause only after a fresh negative VK result.
        repeated = previous is not None and (
            previous.until > now or (previous.repeated and previous.until + self.negative_ttl > now)
        )
        self.negative[peer] = NegativeMembership(now + self.negative_ttl, repeated)
        self.negative.move_to_end(peer)
        if len(self.negative) > NEGATIVE_CACHE_LIMIT:
            self.negative.popitem(last=False)

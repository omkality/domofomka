"""Bound the cost of repeated negative VK membership checks."""

from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from time import monotonic

from src.infrastructure.telemetry import span

NEGATIVE_CACHE_LIMIT = 4096
REFRESH_INTERVAL_SECONDS = 20


@dataclass(slots=True)
class NegativeMembership:
    """Результат недавней отрицательной проверки."""

    until: float
    repeated: bool


class MembershipCache:
    """Хранить только недавние отказы VK для одного сообщества."""

    def __init__(self, negative_ttl: float) -> None:
        """Ограничить время подавления повторных проверок подписки."""
        self.negative_ttl = negative_ttl
        self.negative: OrderedDict[int, NegativeMembership] = OrderedDict()
        self.refresh_until: OrderedDict[int, float] = OrderedDict()

    async def check(self, peer: int, fetch: Callable[[], Awaitable[bool]], *, refresh: bool = False) -> bool | None:
        """Вернуть свежий ответ VK или None, если повторный отказ уже известен."""
        now = monotonic()
        if refresh:
            if self.refresh_until.get(peer, 0) > now:
                with span("vk.membership_refresh_limited"):
                    return None
            self.refresh_until[peer] = now + REFRESH_INTERVAL_SECONDS
            self.refresh_until.move_to_end(peer)
            if len(self.refresh_until) > NEGATIVE_CACHE_LIMIT:
                self.refresh_until.popitem(last=False)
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

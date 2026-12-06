"""Batch concurrent membership checks without caching authorization."""

import asyncio
from collections.abc import Callable
from contextlib import suppress
from typing import Any

from vk_api.exceptions import ApiError

from src.infrastructure.telemetry import span
from src.vkbot.http import VK_RATE_LIMIT_CODES, call_vk

VK_COOLDOWN_ERRORS = VK_RATE_LIMIT_CODES | {5, 27}


class MembershipBatch:
    """Объединять текущие проверки подписки одного сообщества."""

    def __init__(self, method: Callable[..., Any], group_id: str) -> None:
        """Привязать проверку к одному сообществу и одной сессии VK."""
        self.method = method
        self.group_id = group_id
        self.pending: dict[int, list[asyncio.Future[bool]]] = {}
        self.task: asyncio.Task[None] | None = None

    async def check(self, peer: int) -> bool:
        """Дождаться свежего решения VK для конкретного пользователя."""
        future = asyncio.get_running_loop().create_future()
        self.pending.setdefault(peer, []).append(future)
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._flush())
        return await future

    async def close(self) -> None:
        """Отменить ожидание пакета после остановки обработчиков."""
        if self.task is not None:
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task
        for waiters in self.pending.values():
            for future in waiters:
                future.cancel()
        self.pending.clear()

    async def _flush(self) -> None:
        """Собрать соседние проверки, отправить пакет и вернуть отдельные результаты."""
        batch: dict[int, list[asyncio.Future[bool]]] = {}
        try:
            while self.pending:
                await asyncio.sleep(0.08)
                batch = {peer: self.pending.pop(peer) for peer in list(self.pending)[:50]}
                peers = [peer for peer, waiters in batch.items() if any(not future.done() for future in waiters)]
                if not peers:
                    continue
                try:
                    results = await self._batch_results(peers)
                except Exception as error:
                    results = dict.fromkeys(peers, error)
                for peer in peers:
                    result = results[peer]
                    for future in batch[peer]:
                        if not future.done():
                            if isinstance(result, Exception):
                                future.set_exception(result)
                            else:
                                future.set_result(result)
        finally:
            for waiters in (*batch.values(), *self.pending.values()):
                for future in waiters:
                    if not future.done():
                        future.cancel()
            self.pending.clear()

    async def _batch_results(self, peers: list[int]) -> dict[int, bool | Exception]:
        """Сопоставить результаты по ID и проверить пропущенные ответы отдельно."""
        matched: dict[int, bool | Exception] = {}
        if len(peers) > 1:
            try:
                with span("vk.membership_batch", peer_count=len(peers)):
                    data = await call_vk(self.method, group_id=self.group_id, user_ids=",".join(map(str, peers)))
            except ApiError as error:
                if error.code != 100:
                    raise
                data = None
            if isinstance(data, list):
                for row in data:
                    if isinstance(row, dict):
                        peer, member = row.get("user_id"), row.get("member")
                        if type(peer) is int and peer in peers and type(member) in (int, bool) and member in (0, 1):
                            matched[peer] = bool(member)
        for peer in peers:
            if peer in matched:
                continue
            try:
                member = await call_vk(self.method, group_id=self.group_id, user_id=peer)
                if type(member) not in (int, bool) or member not in (0, 1):
                    raise RuntimeError("Unexpected VK membership response")
                matched[peer] = bool(member)
            except Exception as error:
                matched[peer] = error
                if getattr(error, "code", None) in VK_COOLDOWN_ERRORS:
                    for missing in peers:
                        matched.setdefault(missing, error)
                    break
        return matched

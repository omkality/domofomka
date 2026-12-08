"""Incrementally reconcile VK message history with the durable inbox."""

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from typing import Any

from src.vkbot.http import call_vk
from src.vkbot.queue import QueueStore, event_record

PAGE_SIZE = 50


def _message_ids(message: dict) -> set[tuple[str, int]]:
    """Вернуть доступные идентификаторы VK с указанием их области действия."""
    return {
        (field, value)
        for field in ("id", "conversation_message_id")
        if isinstance(value := message.get(field), int) and value > 0
    }


class Reconciler:
    """Восстановление отсутствующих входящих сообщений из ограниченной истории VK."""

    def __init__(self, vk: Any, store: QueueStore, settings: Any) -> None:
        """Сохранить VK-клиент, очередь и границы восстановления истории."""
        self.vk = vk
        self.store = store
        self.settings = settings
        self.request_interval_seconds = getattr(settings, "recovery_request_interval_seconds", 0)
        self.last_request = float("-inf")

    async def _read(self, method: Callable[..., dict], **params: Any) -> dict:
        """Разнести фоновые запросы, оставляя общий бюджет VK обработчикам."""
        delay = self.last_request + self.request_interval_seconds - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        self.last_request = time.monotonic()
        return await call_vk(method, count=PAGE_SIZE, **params)

    async def run(self) -> int:
        """Добавить отсутствующие входящие сообщения и сохранить watermark сверки."""
        upper = time.time()
        tracking = await self.store.get_state("tracking_started", upper)
        watermark = await self.store.get_state("reconcile_watermark")
        checkpoint = (
            watermark - self.settings.recovery_overlap_seconds
            if watermark is not None
            else tracking - self.settings.recovery_bootstrap_seconds
        )
        lower = max(
            checkpoint,
            upper - self.settings.recovery_bootstrap_seconds,
            self.settings.recovery_not_before_epoch,
        )
        added = 0
        offset = 0
        while True:
            page = await self._read(self.vk.messages.getConversations, offset=offset)
            items = page.get("items", [])
            for item in items:
                conversation = item["conversation"]
                if conversation["peer"]["type"] != "user":
                    continue
                if item.get("last_message", {}).get("date", 0) < lower:
                    continue
                peer = conversation["peer"]["id"]
                if peer in self.store.muted_peers:
                    continue
                added += await self._restore_dialogue(peer, lower, upper, tracking)
            offset += len(items)
            if (
                not items
                or offset >= page.get("count", 0)
                or min(item.get("last_message", {}).get("date", 0) for item in items) < lower
            ):
                break
        # Failed or partial scans must never advance this checkpoint.
        await self.store.set_state("reconcile_watermark", upper)
        return added

    async def _restore_dialogue(self, peer: int, lower: float, upper: float, tracking: float) -> int:
        """Сохранять историю постранично, учитывая ответы с более новых страниц."""
        added = 0
        replies: set[tuple[str, int]] = set()
        last_out = 0
        last_reply_without_id = 0
        async for batch in self._history_pages(peer, lower):
            records = []
            # VK lists newest first. An outgoing reply may refer to a message on
            # an older page, so keep its ID until we cross that message.
            for message in batch:
                if message.get("out"):
                    last_out = max(last_out, message["date"])
                    reply = message.get("reply_message")
                    if reply:
                        identifiers = _message_ids(reply) if isinstance(reply, dict) else set()
                        if identifiers:
                            replies.update(identifiers)
                        else:
                            last_reply_without_id = max(last_reply_without_id, message["date"])
            for message in sorted(
                batch, key=lambda m: (m["date"], m.get("conversation_message_id") or m.get("id") or 0)
            ):
                if message.get("out") or message.get("from_id") != peer or message["date"] > upper:
                    continue
                identifiers = _message_ids(message)
                if not identifiers:
                    continue
                answered = not replies.isdisjoint(identifiers)
                replies.difference_update(identifiers)
                record = event_record(self.store.group_id, "message_new", {"message": message})
                record["payload"]["_event_source"] = "history"
                if answered or (message["date"] < tracking and message["date"] <= last_out):
                    record["status"] = "done"
                elif message["date"] <= last_reply_without_id:
                    # Иначе можно повторно ответить на сообщение, чей ответ VK вернул без ссылки.
                    record["status"] = "done"
                    record["payload"]["_queue_disposition"] = "history_reply_without_id"
                records.append(record)
            if records:
                added += await self.store.ingest(records)
        return added

    async def _history_pages(self, peer: int, lower: float) -> AsyncIterator[list[dict]]:
        """Читать страницы одного диалога до начала окна восстановления."""
        offset = 0
        while True:
            page = await self._read(self.vk.messages.getHistory, peer_id=peer, offset=offset)
            batch = page.get("items", [])
            if not batch:
                return
            yield [message for message in batch if message["date"] >= lower]
            offset += len(batch)
            if offset >= page.get("count", 0) or min(m["date"] for m in batch) < lower:
                return

"""Жизненный цикл сбора событий, обработки, доставки и обслуживания очереди."""

import asyncio
import contextlib
import json
import logging
import time
from typing import Any

from vk_api.bot_longpoll import VkBotLongPoll

from src.infrastructure.network import network_settings
from src.infrastructure.telemetry import (
    Capture,
    note,
    settings as telemetry_settings,
    span,
)
from src.vkbot.http import VK_RATE_LIMIT_CODES, RateGate, RateSession, VkApi, call_vk
from src.vkbot.membership import MembershipCache
from src.vkbot.processor import Processor
from src.vkbot.queue import QueueStore, event_record, retry_delay, safe_error
from src.vkbot.recovery import Reconciler
from src.vkbot.reply_poll import ReplyPoll
from src.vkbot.vk_errors import rejections

logger = logging.getLogger(__name__)
INGEST_BATCH_SIZE = 50


def validate_environment(settings: Any) -> None:
    """Запретить запуск бота с неверным сообществом или опасным сочетанием настроек."""
    if str(settings.vk_group_id) != str(settings.expected_vk_group_id):
        raise ValueError("VK_GROUP_ID does not match EXPECTED_VK_GROUP_ID")
    if settings.dev_faults_enabled and (
        settings.app_environment != "development" or str(settings.vk_group_id) != "223949627"
    ):
        raise ValueError("Fault injection is restricted to the dedicated development community")
    if settings.queue_workers < 1 or settings.queue_lease_seconds < 3:
        raise ValueError("Invalid queue worker or lease configuration")


class Runtime:
    """Жизненный цикл сборщика, обработчиков, доставки и обслуживания очереди."""

    def __init__(self, settings: Any) -> None:
        """Проверить окружение и собрать очередь с общим ограничителем VK."""
        validate_environment(settings)
        self.settings = settings
        self.store = QueueStore(
            settings.queue_database_url,
            int(settings.vk_group_id),
            settings.queue_lease_seconds,
            telemetry=telemetry_settings.telemetry_enabled,
            max_pending_messages_per_peer=getattr(settings, "queue_max_pending_messages_per_peer", 3),
            reply_interval_seconds=getattr(settings, "outbox_peer_min_interval_seconds", 2),
            message_rate_interval_seconds=getattr(settings, "message_rate_interval_seconds", 5),
            message_rate_burst=getattr(settings, "message_rate_burst", 2),
            message_rate_sustained_interval_seconds=getattr(settings, "message_rate_sustained_interval_seconds", 60),
            hint_interval_seconds=getattr(settings, "message_hint_interval_seconds", 15),
            muted_peers=getattr(settings, "incident_muted_peers", frozenset()),
            overload_wait_seconds=getattr(settings, "queue_overload_wait_seconds", 0),
            reply_poll=ReplyPoll(
                getattr(settings, "reply_poll_attachment", ""),
                getattr(settings, "reply_poll_text", ""),
                getattr(settings, "reply_poll_until_epoch", 0),
                getattr(settings, "reply_poll_excluded_peer_id", 0),
            ),
        )
        self.store.environment = settings.app_environment
        self.gate = RateGate(settings.vk_min_interval_seconds)
        self.longpoll_gate = RateGate(settings.vk_min_interval_seconds)

    def verify_token(self) -> None:
        # The token must be authorized for the configured community before any
        # history reads or sends can happen, including on a misconfigured dev.
        """Проверить токен и ожидаемое тестовое или рабочее сообщество VK."""
        session = RateSession(self.gate)
        try:
            vk = VkApi(token=self.settings.vk_group_token, api_version="5.199", session=session)
            vk.method("groups.getLongPollServer", {"group_id": self.store.group_id})
        finally:
            session.close()

    async def run(self) -> None:
        """Удерживать единственный runtime сообщества и выполнять его фоновые задачи."""
        await asyncio.to_thread(self.verify_token)
        await self.store.initialize()
        # One collector/runtime per community. This is an operator-controlled
        # standby, not an automatic two-server failover implementation.
        guard = await self.store.open_guard()
        async with guard:
            row = await (
                await guard.execute(
                    r"""
            SELECT
              pg_try_advisory_lock(20261021, %s) AS locked
            """,
                    (self.store.group_id,),
                )
            ).fetchone()
            if not row["locked"]:
                raise RuntimeError("Another runtime already owns this VK community")
            if self.store.muted_peers:
                logger.warning("Incident peer mute active count=%d", len(self.store.muted_peers))
            membership = MembershipCache(getattr(self.settings, "vk_negative_membership_ttl_seconds", 20))
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(self._guard(guard))
                tasks.create_task(self._collect(membership))
                tasks.create_task(self._reconcile())
                tasks.create_task(self._maintenance())
                for index in range(self.settings.queue_workers):
                    tasks.create_task(self._worker("bot_inbox", index, membership))
                    tasks.create_task(self._worker("bot_outbox", index))

    async def _maintenance(self) -> None:
        """Периодически очищать допустимые записи и проверять состояние хранения."""
        from src.vkbot.maintenance import compact, health

        while True:
            try:
                rejections.flush_due()
                result = await compact(
                    self.store,
                    self.settings.queue_retention_days * 86400,
                    self.settings.queue_context_retention_days * 86400,
                    self.settings.queue_maintenance_batch,
                )
                snapshot = await health(self.store)
                if self.store.telemetry:
                    from src.vkbot.telemetry import maintain

                    snapshot["telemetry"] = await maintain(self.store, self.settings.queue_maintenance_batch)
                logger.info("Queue maintenance result=%s health=%s", result, snapshot)
                import shutil

                free = shutil.disk_usage(".").free
                stale = any(
                    row["status"] in {"pending", "processing"}
                    and row["oldest_age_seconds"] > self.settings.queue_oldest_pending_warn_seconds
                    for rows in snapshot["queues"].values()
                    for row in rows
                )
                failed = any(row["status"] == "failed" for rows in snapshot["queues"].values() for row in rows)
                if (
                    free < self.settings.queue_disk_free_min_bytes
                    or snapshot["database_bytes"] > self.settings.queue_database_warn_bytes
                    or stale
                    or failed
                    or snapshot.get("telemetry", {}).get("dropped_batches", 0)
                ):
                    logger.warning(
                        "Operational warning free_bytes=%s database_bytes=%s stale_jobs=%s failed_jobs=%s",
                        free,
                        snapshot["database_bytes"],
                        stale,
                        failed,
                    )
            except Exception as exc:
                logger.warning("Queue maintenance unavailable error=%s", safe_error(exc))
            await asyncio.sleep(self.settings.queue_maintenance_interval_seconds)

    async def _guard(self, connection: Any) -> None:
        """Остановить runtime при потере сессии, удерживающей блокировку сообщества."""
        while True:
            await asyncio.sleep(self.settings.queue_guard_interval_seconds)
            await (await connection.execute("SELECT 1")).fetchone()

    async def _longpoll(self) -> VkBotLongPoll:
        """Подготовить sync Long Poll и восстановить асинхронно сохранённый курсор."""

        def create() -> VkBotLongPoll:
            """Запросить сервер Long Poll в потоке синхронного VK SDK."""
            session = RateSession(self.gate)
            try:
                vk = VkApi(token=self.settings.vk_group_token, api_version="5.199", session=session)
                poll = VkBotLongPoll(
                    vk=vk, group_id=self.store.group_id, wait=network_settings.vk_longpoll_wait_seconds
                )
            except Exception:
                session.close()
                raise
            poll.session.close()
            # Only a_check uses this budget. The SDK still obtains and
            # refreshes the Long Poll key through the shared method budget.
            poll.session = RateSession(self.longpoll_gate, longpoll=True)
            return poll

        poll = await call_vk(create)
        cursor = await self.store.get_state("longpoll_ts")
        if cursor is not None:
            poll.ts = cursor
        return poll

    async def _acknowledge(self, records: list[dict]) -> None:
        # Ephemeral acknowledgement is best effort and only follows durable ingest.
        """Подтвердить записанное callback-нажатие без повторной рассылки уведомлений."""
        session = RateSession(self.gate)
        try:
            vk = VkApi(token=self.settings.vk_group_token, api_version="5.199", session=session).get_api()
            for record in records:
                if record["kind"] != "message_event" or record["peer_id"] in self.store.muted_peers:
                    continue
                if (await self.store.get_state("vk_paused_until", 0)) > time.time():
                    break
                receipt = await self.store.callback_feedback(record["event_key"])
                if receipt is None:
                    continue
                obj = record["payload"]
                params = {"event_id": obj["event_id"], "user_id": obj["user_id"], "peer_id": obj["peer_id"]}
                if receipt["feedback"] != "silent":
                    text = "Запрос сохранён, повторно нажимать не нужно."
                    if receipt["feedback"] == "wait":
                        text = f"Подождите {receipt['wait_seconds']} сек."
                    params["event_data"] = json.dumps({"type": "show_snackbar", "text": text}, ensure_ascii=False)
                try:
                    if self.store.telemetry is True:
                        await self._observed_job(
                            lambda job, params=params: call_vk(vk.messages.sendMessageEventAnswer, **params),
                            "callback_ack",
                            {"id": receipt["inbox_id"], "inbox_id": receipt["inbox_id"], "attempts": 1},
                        )
                    else:
                        await call_vk(vk.messages.sendMessageEventAnswer, **params)
                except Exception as exc:
                    logger.info("Callback acknowledgement unavailable error=%s", safe_error(exc))
                    if getattr(exc, "code", None) in VK_RATE_LIMIT_CODES:
                        await self.store.pause_vk_until(time.time() + self.settings.vk_error_pause_seconds)
                        break
        finally:
            session.close()

    async def _collect(self, membership: MembershipCache | None = None) -> None:
        """Собирать события VK и сохранять их вместе с курсором до обработки."""
        poll = None
        while True:
            try:
                if poll is None:
                    remaining = (await self.store.get_state("vk_paused_until", 0)) - time.time()
                    if remaining > 0:
                        await asyncio.sleep(remaining)
                        continue
                    poll = await self._longpoll()
                events = await asyncio.to_thread(poll.check)
                records = []
                for event in events:
                    kind = event.type.value if hasattr(event.type, "value") else str(event.type)
                    if kind == "group_join" and membership is not None:
                        peer = event.obj.get("user_id")
                        if type(peer) is int and peer > 0:
                            membership.invalidate(peer)
                    if kind in {"message_new", "message_event"}:
                        try:
                            record = event_record(self.store.group_id, kind, dict(event.obj))
                            record["payload"]["_event_source"] = "longpoll"
                            records.append(record)
                        except (KeyError, ValueError):
                            logger.warning("Unsupported incoming event kind=%s", kind)
                # Commit bounded transactions. Only the last one advances the cursor.
                offset = 0
                count = 0
                while True:
                    try:
                        end = offset + INGEST_BATCH_SIZE
                        count += await self.store.ingest(
                            records[offset:end],
                            str(poll.ts) if end >= len(records) else None,
                            callback_window=self.settings.anti_spam_time,
                            notice_interval=self.settings.callback_notice_interval_seconds,
                            ack_interval=self.settings.callback_ack_interval_seconds,
                        )
                        if end >= len(records):
                            if count:
                                logger.debug("Stored incoming events count=%d", count)
                            break
                        offset = end
                    except Exception as exc:
                        logger.error("Inbox persistence unavailable error=%s", safe_error(exc))
                        await asyncio.sleep(network_settings.bot_restart_delay_seconds)
                if any(record["kind"] == "message_event" for record in records):
                    await self._acknowledge(records)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Long Poll unavailable error=%s", safe_error(exc))
                if getattr(exc, "code", None) in VK_RATE_LIMIT_CODES:
                    await self.store.pause_vk_until(time.time() + self.settings.vk_error_pause_seconds)
                    await asyncio.sleep(self.settings.vk_error_pause_seconds)
                    continue
                await asyncio.sleep(network_settings.bot_restart_delay_seconds)

    async def _reconcile(self) -> None:
        """Периодически добавлять отсутствующие сообщения из истории."""
        processor = Processor(self.settings, self.store, self.gate)
        reconciler = Reconciler(processor.vk, self.store, self.settings)
        try:
            while True:
                try:
                    remaining = (await self.store.get_state("vk_paused_until", 0)) - time.time()
                    if remaining > 0:
                        await asyncio.sleep(remaining)
                        continue
                    added = await reconciler.run()
                    logger.info("History reconciliation complete inserted=%d", added)
                except Exception as exc:
                    logger.warning("History reconciliation deferred error=%s", safe_error(exc))
                    if getattr(exc, "code", None) in VK_RATE_LIMIT_CODES:
                        await self.store.pause_vk_until(time.time() + self.settings.vk_error_pause_seconds)
                await asyncio.sleep(self.settings.recovery_interval_seconds)
        finally:
            await processor.close()

    async def _heartbeat(self, table: str, job: dict) -> None:
        """Продлевать аренду, пока worker выполняет текущую операцию."""
        while True:
            await asyncio.sleep(max(self.settings.queue_heartbeat_min_seconds, self.settings.queue_lease_seconds / 3))
            if not await self.store.renew(table, job):
                return

    async def _worker(self, table: str, index: int, membership: MembershipCache | None = None) -> None:
        """Обрабатывать разрешённые задания очереди, сохраняя исход попытки."""
        processor = Processor(self.settings, self.store, self.gate, membership)
        try:
            while True:
                try:
                    if await self.store.get_state("paused", False):
                        await asyncio.sleep(self.settings.queue_poll_seconds)
                        continue
                    paused_until = await self.store.get_state("vk_paused_until", 0)
                    if time.time() < paused_until:
                        await asyncio.sleep(self.settings.queue_poll_seconds)
                        continue
                    job = await self.store.claim(table)
                    if not job:
                        await asyncio.sleep(self.settings.queue_poll_seconds)
                        continue
                    heartbeat = asyncio.create_task(self._heartbeat(table, job))
                    try:
                        operation = processor.plan if table == "bot_inbox" else processor.deliver
                        await self._observed_job(operation, table, job)
                        logger.debug("Queue job complete queue=%s id=%s worker=%s", table, job["id"], index)
                    except Exception as exc:
                        code = getattr(exc, "code", None)
                        permanent = isinstance(exc, (ValueError, KeyError, TypeError)) or code in {
                            7,
                            15,
                            100,
                            901,
                            902,
                            909,
                            914,
                            917,
                        }
                        if table == "bot_outbox" and job["method"] == "poll_edit" and job["attempts"] >= 2:
                            permanent = True
                        delay = retry_delay(
                            job["attempts"],
                            self.settings.queue_retry_base_seconds,
                            self.settings.queue_retry_max_seconds,
                        )
                        if code in VK_RATE_LIMIT_CODES or code in {5, 27}:
                            await self.store.pause_vk_until(
                                time.time() + max(self.settings.vk_error_pause_seconds, delay),
                            )
                        await self.store.fail(table, job, safe_error(exc), delay, permanent)
                        logger.warning(
                            "Queue job deferred queue=%s id=%s permanent=%s error=%s",
                            table,
                            job["id"],
                            permanent,
                            safe_error(exc),
                        )
                    finally:
                        heartbeat.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await heartbeat
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.error("Queue worker unavailable queue=%s error=%s", table, safe_error(exc))
                    await asyncio.sleep(network_settings.bot_restart_delay_seconds)
        finally:
            await processor.close()

    async def _observed_job(self, operation: Any, table: str, job: dict) -> None:
        """Измерить попытку задания и сохранить диагностику после рабочей операции."""
        if not self.store.telemetry:
            await operation(job)
            return
        from src.vkbot.telemetry import persist

        with Capture() as capture:
            note(
                worker_started_at=time.time(),
                scheduled_at=job.get("next_at"),
                queue=table,
                worker_attempt=job["attempts"],
            )
            try:
                with span(
                    {"bot_inbox": "inbox.process", "bot_outbox": "outbox.deliver", "callback_ack": "vk.callback_ack"}[
                        table
                    ],
                    eligible_at=job.get("next_at"),
                    attempt=job["attempts"],
                    app_revision=telemetry_settings.app_revision,
                ):
                    await operation(job)
            finally:
                try:
                    await persist(self.store, table, job, capture.packet(), self.settings.app_environment)
                except Exception as exc:
                    logger.warning("Telemetry persistence unavailable error=%s", type(exc).__name__)

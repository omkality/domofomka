"""Диагностика в существующей БД, с отдельным сроком хранения и без FK на очередь."""

import hashlib
import json
import logging
import uuid
from collections.abc import Callable
from typing import Any

from psycopg.types.json import Jsonb

from src.infrastructure.database.schema import require_schema_async
from src.infrastructure.telemetry import settings

logger = logging.getLogger(__name__)


async def verify_schema(conn: Any) -> None:
    """Проверить наличие миграции аналитики до её включения, не исполняя DDL."""
    await require_schema_async(conn, telemetry=True)


def identity(group: int, inbox: int) -> str:
    """Получить устойчивый UUID запроса по сообществу и входящему заданию."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"domofomka:{group}:inbox:{inbox}"))


async def guarded(conn: Any, operation: Callable) -> None:
    """SAVEPOINT не даёт сбою аналитики отменить транзакцию рабочей очереди."""
    try:
        async with conn.transaction():
            previous = (await (await conn.execute("SHOW statement_timeout")).fetchone())["statement_timeout"]
            await conn.execute(
                r"""
                SELECT
                  set_config('statement_timeout', %s, true)
                """,
                (str(settings.telemetry_db_timeout_ms),),
            )
            await operation()
            await conn.execute(
                r"""
                SELECT
                  set_config('statement_timeout', %s, true)
                """,
                (previous,),
            )
    except Exception as exc:
        logger.warning("Telemetry incomplete error=%s", type(exc).__name__)


async def storage_bytes(conn: Any) -> int:
    """Измерить физический объём таблиц диагностики и их индексов."""
    return (
        await (
            await conn.execute(
                r"""
        SELECT
          sum(pg_total_relation_size(t::regclass)) AS n
        FROM
          unnest(%s::text[]) AS t
        """,
                (["request_log", "request_spans", "search_runs", "network_attempts"],),
            )
        ).fetchone()
    )["n"]


INSERT_REQUEST_LOG = r"""
        INSERT INTO request_log (
          id,
          group_id,
          inbox_id,
          parent_request_id,
          user_key,
          event_type,
          event_source,
          query_text,
          query_hash,
          query_truncated,
          occurred_at,
          received_at,
          environment,
          app_revision,
          recorded_bytes,
          outcome
        )
        VALUES (
          %s,
          %s,
          %s,
          %s,
          %s,
          %s,
          %s,
          %s,
          %s,
          %s,
          to_timestamp(%s),
          to_timestamp(%s),
          %s,
          %s,
          %s,
          %s
        ) ON CONFLICT (id
        ) DO NOTHING
        """


def _registration(group: int, row: dict, environment: str, outcome: dict) -> tuple[int, tuple]:
    """Подготовить одну запись и её вклад в бюджет диагностики."""
    message = row["payload"].get("message", {})
    text = message.get("text")
    charge = 2048 + len((text or "")[: settings.telemetry_query_max_chars].encode())
    parent = row["payload"].get("_geo_source_id")
    source = "internal" if row["kind"] == "geo_retry" else row["payload"].get("_event_source", "unknown")
    # A deterministic pseudonym, not anonymisation. The database remains private.
    user = hashlib.sha256(f"{group}:{row['peer_id']}".encode()).hexdigest()
    return charge, (
        identity(group, row["id"]),
        group,
        row["id"],
        identity(group, parent) if parent else None,
        user,
        "geo" if message.get("geo") else row["kind"],
        source,
        text[: settings.telemetry_query_max_chars] if text else None,
        hashlib.sha256(text.encode()).hexdigest() if text else None,
        bool(text and len(text) > settings.telemetry_query_max_chars),
        row["occurred_at"] if row["kind"] == "message_new" else None,
        row["created_at"],
        environment,
        settings.app_revision,
        charge,
        Jsonb(outcome),
    )


async def register(conn: Any, group: int, inbox: int, environment: str) -> bool:
    """Создать диагностическую запись для существующего входящего задания."""
    if await (await conn.execute("SELECT 1 FROM request_log WHERE id=%s", (identity(group, inbox),))).fetchone():
        return True
    row = await (
        await conn.execute("SELECT * FROM bot_inbox WHERE group_id = %s AND id = %s", (group, inbox))
    ).fetchone()
    if not row:
        return False
    charge, params = _registration(group, row, environment, {})
    if not await make_room(conn, group, charge, identity(group, inbox)):
        await dropped(conn, group)
        return False
    await conn.execute(INSERT_REQUEST_LOG, params)
    return True


async def register_incoming(conn: Any, group: int, rows: list[dict], environment: str) -> bool:
    """Зарегистрировать новые ожидающие сообщения с одной проверкой бюджета."""
    fits = True

    async def write() -> None:
        nonlocal fits
        entries = [_registration(group, row, environment, _inbox_outcome(row)) for row in rows]
        fits = await make_room(conn, group, sum(charge for charge, _ in entries), evict=False)
        if fits:
            async with conn.cursor() as cursor:
                await cursor.executemany(INSERT_REQUEST_LOG, [params for _, params in entries])

    await guarded(conn, write)
    return fits


async def budget_used(conn: Any, group: int) -> int:
    """Подсчитать начисленный объём диагностики сообщества."""
    return (
        await (
            await conn.execute(
                r"""
        SELECT
          coalesce(sum(recorded_bytes), 0) AS n
        FROM
          request_log
        WHERE
          group_id = %s
        """,
                (group,),
            )
        ).fetchone()
    )["n"]


async def make_room(
    conn: Any, group: int, charge: int, exclude: uuid.UUID | None = None, *, evict: bool = True
) -> bool:
    """Освободить только необходимую часть старой диагностики завершённых задач."""
    await conn.execute(
        r"""
        SELECT
          pg_advisory_xact_lock(20261107, %s)
        """,
        (group,),
    )
    if charge > settings.telemetry_max_storage_bytes:
        return False
    needed = (await budget_used(conn, group)) + charge - settings.telemetry_max_storage_bytes
    if needed <= 0 or not evict:
        return needed <= 0
    rows = await (
        await conn.execute(
            r"""
        SELECT
          r.id,
          r.recorded_bytes
        FROM
          request_log AS r
        WHERE
          r.group_id = %s
          AND r.id IS DISTINCT
          FROM %s
          AND NOT EXISTS
          (
            SELECT
              1
            FROM
              bot_inbox AS i
            WHERE
              i.group_id = r.group_id
              AND i.id = r.inbox_id
              AND i.status <> 'done'
          )
          AND NOT EXISTS
          (
            SELECT
              1
            FROM
              bot_outbox AS o
            WHERE
              o.group_id = r.group_id
              AND o.inbox_id = r.inbox_id
              AND o.status <> 'done'
          )
        ORDER BY
          r.updated_at,
          r.id
        LIMIT
          %s
        FOR
        UPDATE OF r SKIP LOCKED
        """,
            (group, exclude, settings.telemetry_eviction_batch),
        )
    ).fetchall()
    selected = []
    for row in rows:
        selected.append(row["id"])
        needed -= row["recorded_bytes"]
        if needed <= 0:
            break
    if selected:
        await conn.execute(
            r"""
            DELETE FROM request_log
            WHERE
              id = any(%s)
            """,
            (selected,),
        )
    return needed <= 0


async def dropped(conn: Any, group: int) -> None:
    """Отметить пропуск части измерений из-за ограничения бюджета."""
    logger.warning("Telemetry storage budget reached; diagnostic records skipped")
    await conn.execute(
        r"""
        INSERT INTO bot_state
        VALUES (%s, 'telemetry_dropped', '1'::JSONB) ON CONFLICT (group_id, name) DO
        UPDATE
          SET value = to_jsonb(bot_state.value::bigint + 1)
        """,
        (group,),
    )


def _inbox_outcome(row: dict) -> dict:
    """Составить сводку входящей записи до учёта связанных действий."""
    payload = row["payload"]
    receipt = payload.get("_queue_receipt", {})
    return {
        "queue_disposition": payload.get("_queue_disposition"),
        "message_rate_delayed": bool(payload.get("_message_rate_delayed")),
        "message_sustained_delayed": bool(payload.get("_message_sustained_delayed")),
        "hint_suppressed": bool(payload.get("_hint_suppressed")),
        "automatic_code": bool(payload.get("_automatic_code")),
        "inbox_status": row["status"],
        "last_error": row.get("last_error"),
        "completed_at": row.get("completed_at"),
        "throttled": bool(receipt.get("throttled")),
        "duplicate": bool(receipt.get("duplicate")),
        "outbox_total": 0,
        "outbox_done": 0,
        "outbox_skipped": 0,
        "outbox_failed": 0,
        "last_delivery_at": None,
        "processing_delay_ms": None,
        "delivery_status": "no_delivery",
        "effects": [],
    }


async def refresh(conn: Any, group: int, inbox: int) -> None:
    """Обновить диагностическую сводку по фактическому состоянию очереди."""
    row = await (
        await conn.execute(
            r"""
        SELECT
          status,
          last_error,
          payload,
          completed_at,
          event_key
        FROM
          bot_inbox
        WHERE
          group_id = %s
          AND id = %s
        """,
            (group, inbox),
        )
    ).fetchone()
    if not row:
        return
    effects = await (
        await conn.execute(
            r"""
        SELECT
          id,
          METHOD,
          status,
          completed_at,
          context ->> 'status' AS result_status,
          coalesce(context -> 'data' <> '{}'::JSONB, FALSE) AS has_codes
        FROM
          bot_outbox
        WHERE
          group_id = %s
          AND inbox_id = %s
        ORDER BY
          id
        """,
            (group, inbox),
        )
    ).fetchall()
    action = row["payload"].get("payload", {})
    if isinstance(action, str):
        action = json.loads(action)
    existing = await (
        await conn.execute(
            r"""
        SELECT
          outcome
        FROM
          request_log
        WHERE
          id = %s
        """,
            (identity(group, inbox),),
        )
    ).fetchone()
    skipped = (existing or {}).get("outcome", {}).get("skipped_outbox_ids", [])
    state = _inbox_outcome(row)
    disposition = state["queue_disposition"]
    if disposition:
        skipped = [e["id"] for e in effects]
    state.update(
        {
            "outbox_total": len(effects),
            "outbox_done": sum(e["status"] == "done" and e["id"] not in skipped for e in effects),
            "outbox_skipped": sum(e["id"] in skipped for e in effects),
            "outbox_failed": sum(e["status"] == "failed" for e in effects),
            "last_delivery_at": max((e["completed_at"] or 0 for e in effects if e["id"] not in skipped), default=0)
            or None,
            "effects": [
                {
                    "outbox_id": e["id"],
                    "method": e["method"],
                    "status": e["status"],
                    "role": (
                        "code"
                        if "entrance" in action or row["payload"].get("_automatic_code")
                        else (
                            "address_choices"
                            if e["result_status"] == "ambiguous"
                            else "entrance_buttons" if e["has_codes"] else "notice"
                        )
                    ),
                }
                for e in effects[:100]
            ],
        }
    )
    child = await (
        await conn.execute(
            r"""
        SELECT
          status,
          id
        FROM
          bot_inbox
        WHERE
          group_id = %s AND event_key = %s
        """,
            (group, "geo-retry:" + row["event_key"]),
        )
    ).fetchone()
    if child:
        state.update(geo_retry_request_id=identity(group, child["id"]), geo_retry_status=child["status"])
    started = await (
        await conn.execute(
            r"""
        SELECT
          extract(
            EPOCH
            FROM min(p.started_at)
          ) AS t,
          extract(
            EPOCH
            FROM min(r.received_at)
          ) AS received
        FROM
          request_log AS r
        LEFT OUTER JOIN
          request_spans AS p
          ON p.request_id = r.id
          AND p.stage = 'inbox.process'
        WHERE
          r.id = %s
        """,
            (identity(group, inbox),),
        )
    ).fetchone()
    if started and started["t"]:
        state["processing_delay_ms"] = max(0, (float(started["t"]) - float(started["received"])) * 1000)
    if any(e["status"] in {"pending", "processing"} for e in effects):
        state["delivery_status"] = "partial" if state["outbox_done"] else "pending"
    elif state["outbox_failed"]:
        state["delivery_status"] = "failed"
    else:
        state["delivery_status"] = "accepted_by_vk" if effects else "no_delivery"
        if state["outbox_skipped"]:
            state["delivery_status"] = "accepted_with_skips" if state["outbox_done"] else "cancelled"
    if disposition:
        state["delivery_status"] = "cancelled"
    if state["throttled"]:
        await conn.execute(
            r"""
            UPDATE request_log SET telemetry_state = 'not_applicable'
            WHERE
              id = %s
            """,
            (identity(group, inbox),),
        )
    await conn.execute(
        r"""
        UPDATE request_log
        SET
          outcome = outcome || %s,
          updated_at = now()
        WHERE
          id = %s
        """,
        (Jsonb(state), identity(group, inbox)),
    )


async def persist(store: Any, queue: str, job: dict, packet: dict, environment: str) -> None:
    """Сохранить ограниченный пакет этапов попытки без отмены рабочей транзакции."""
    inbox = job["id"] if queue == "bot_inbox" else job["inbox_id"]
    async with store.connect() as conn:

        async def write() -> None:
            # Bound concurrent writers and charge a conservative live-data budget.
            """Записать подготовленное содержимое с сохранением границ текущей операции."""
            await conn.execute(
                r"""
                SELECT
                  pg_advisory_xact_lock(20261107, %s)
                """,
                (store.group_id,),
            )
            charge = len(json.dumps(packet, ensure_ascii=False).encode()) + 2048 * len(packet["spans"])
            if not (await register(conn, store.group_id, inbox, environment)):
                return
            rid = identity(store.group_id, inbox)
            if not (await make_room(conn, store.group_id, charge, rid)):
                await dropped(conn, store.group_id)
                await conn.execute(
                    r"""
                    UPDATE request_log SET telemetry_state = 'partial'
                    WHERE
                      id = %s
                    """,
                    (identity(store.group_id, inbox),),
                )
                return
            spans, searches, attempts = [], [], []
            for row in packet["spans"]:
                attrs = row["attributes"]
                spans.append(
                    (
                        row["id"],
                        rid,
                        row["parent_id"],
                        queue,
                        job["id"],
                        job["attempts"],
                        row.get("service", "vkbot"),
                        row["stage"],
                        row["started_at"],
                        row["duration_ms"],
                        row["status"],
                        row.get("error_type"),
                        row.get("error_code"),
                        Jsonb(attrs),
                        row.get("instance_id", "unknown"),
                    ),
                )
                if row["kind"] == "search":
                    result = attrs.get("result", {})
                    searches.append(
                        (
                            row["id"],
                            attrs["engine"],
                            result.get("status", row["status"]),
                            attrs.get("query"),
                            (
                                json.dumps(packet["notes"].get("normalized_query"), ensure_ascii=False)
                                if attrs["engine"] == "v2"
                                else None
                            ),
                            result.get("building_id"),
                            result.get("address"),
                            Jsonb(result.get("candidates", [])),
                            Jsonb(attrs),
                        ),
                    )
                if row["kind"] == "network":
                    attempts.append(
                        (
                            row["id"],
                            attrs["target"],
                            attrs["operation"],
                            attrs["route"],
                            attrs["route_reason"],
                            attrs.get("attempt", 1),
                            attrs.get("http_status"),
                            attrs.get("provider_error_code"),
                            Jsonb(attrs),
                        ),
                    )
            async with conn.cursor() as cursor:
                await cursor.executemany(
                    r"""
                    INSERT INTO request_spans (
                      id,
                      request_id,
                      parent_span_id,
                      queue,
                      job_id,
                      attempt,
                      service,
                      stage,
                      started_at,
                      duration_ms,
                      status,
                      error_type,
                      error_code,
                      attributes,
                      instance_id
                    )
                    VALUES (
                      %s,
                      %s,
                      %s,
                      %s,
                      %s,
                      %s,
                      %s,
                      %s,
                      to_timestamp(%s),
                      %s,
                      %s,
                      %s,
                      %s,
                      %s,
                      %s
                    ) ON CONFLICT DO NOTHING
                    """,
                    spans,
                )
                if searches:
                    await cursor.executemany(
                        r"""
                        INSERT INTO search_runs
                        VALUES (
                          %s, %s, %s, %s, %s, %s, %s, %s, %s
                        ) ON CONFLICT DO NOTHING
                        """,
                        searches,
                    )
                if attempts:
                    await cursor.executemany(
                        r"""
                        INSERT INTO network_attempts
                        VALUES (
                          %s, %s, %s, %s, %s, %s, %s, %s, %s
                        ) ON CONFLICT DO NOTHING
                        """,
                        attempts,
                    )
            notes = packet["notes"]
            if queue == "bot_outbox" and notes.get("decision") == "delivery_obsolete":
                await conn.execute(
                    r"""
                    UPDATE request_log
                    SET
                      outcome = jsonb_set(
                        outcome,
                        '{skipped_outbox_ids}',
                        coalesce(
                          outcome -> 'skipped_outbox_ids',
                          '[]'::JSONB
                        ) || %s
                      )
                    WHERE
                      id = %s
                    """,
                    (Jsonb([job["id"]]), rid),
                )
            await conn.execute(
                r"""
                UPDATE request_log
                SET
                  outcome = outcome || %s,
                  telemetry_state = CASE
                    WHEN telemetry_state = 'partial' THEN 'partial'
                    ELSE %s
                  END,
                  updated_at = now(),
                  recorded_bytes = recorded_bytes + %s
                WHERE
                  id = %s
                """,
                (
                    Jsonb(notes),
                    "partial" if packet["dropped"] or notes.get("api_measurements", "ok") != "ok" else "recorded",
                    charge,
                    rid,
                ),
            )
            if notes.get("parent_request_id"):
                await conn.execute(
                    r"""
                    UPDATE request_log SET parent_request_id = %s
                    WHERE
                      id = %s
                    """,
                    (notes["parent_request_id"], rid),
                )
            await refresh(conn, store.group_id, inbox)

        await guarded(conn, write)


async def maintain(store: Any, batch: int) -> dict:
    """Освободить избыточную диагностику и обновить незавершённые сводки."""
    async with store.connect() as conn:
        await conn.execute(
            r"""
            SELECT
              pg_advisory_xact_lock(20261107, %s)
            """,
            (store.group_id,),
        )
        size = await storage_bytes(conn)
        # Refresh terminal transitions made without a worker (expiry, superseding).
        changed = await (
            await conn.execute(
                r"""
            SELECT
              r.inbox_id
            FROM
              request_log AS r
            INNER JOIN
              bot_inbox AS i
              ON i.id = r.inbox_id
              AND i.group_id = r.group_id
            WHERE
              r.group_id = %s
              AND (
                r.outcome ->> 'inbox_status' IS DISTINCT
                FROM i.status
                OR coalesce((r.outcome ->> 'outbox_total')::int, 0)
                <> (
                  SELECT
                    count(*)
                  FROM
                    bot_outbox AS o
                  WHERE
                    o.inbox_id = i.id
                )
                OR coalesce(
                  (r.outcome ->> 'outbox_done')::int,
                  0) + coalesce((r.outcome ->> 'outbox_skipped')::int,
                0
                )
                <> (
                  SELECT
                    count(*)
                  FROM
                    bot_outbox AS o
                  WHERE
                    o.inbox_id = i.id
                    AND o.status = 'done'
                )
                OR coalesce((r.outcome ->> 'outbox_failed')::int, 0)
                <> (
                  SELECT
                    count(*)
                  FROM
                    bot_outbox AS o
                  WHERE
                    o.inbox_id = i.id
                    AND o.status = 'failed'
                )
              )
            LIMIT
              %s
            """,
                (store.group_id, batch),
            )
        ).fetchall()
        for row in changed:
            await refresh(conn, store.group_id, row["inbox_id"])
            await conn.execute(
                r"""
                UPDATE request_log SET telemetry_state = 'partial'
                WHERE
                  id = %s
                """,
                (identity(store.group_id, row["inbox_id"]),),
            )
        # Enforce a changed budget even when no new diagnostics arrive. Age alone
        # never removes history. Share the write-path eviction policy and lock.
        before = (
            await (
                await conn.execute(
                    r"""
            SELECT
              count(*) AS n
            FROM
              request_log
            WHERE
              group_id = %s
            """,
                    (store.group_id,),
                )
            ).fetchone()
        )["n"]
        await make_room(conn, store.group_id, 0)
        deleted = (
            before
            - (
                await (
                    await conn.execute(
                        r"""
            SELECT
              count(*) AS n
            FROM
              request_log
            WHERE
              group_id = %s
            """,
                        (store.group_id,),
                    )
                ).fetchone()
            )["n"]
        )
        return {
            "bytes": size,
            "requests_removed": deleted,
            "estimated_live_bytes": (await budget_used(conn, store.group_id)),
            "budget_reached": (await budget_used(conn, store.group_id)) >= settings.telemetry_max_storage_bytes,
            "dropped_batches": (
                (
                    await (
                        await conn.execute(
                            r"""
            SELECT
              value
            FROM
              bot_state
            WHERE
              group_id = %s
              AND name = 'telemetry_dropped'
            """,
                            (store.group_id,),
                        )
                    ).fetchone()
                )
                or {}
            ).get("value", 0),
        }


async def report(store: Any) -> dict:
    """Только агрегаты; текст запросов и идентификаторы пользователей не выводятся."""
    async with store.connect() as conn:
        params = (store.group_id,)
        requests = await (
            await conn.execute(
                r"""
            SELECT
              telemetry_state,
              count(*) AS COUNT
            FROM
              request_log
            WHERE
              group_id = %s
            GROUP BY
              telemetry_state
            """,
                params,
            )
        ).fetchall()
        searches = await (
            await conn.execute(
                r"""
            SELECT
              s.engine,
              s.result,
              count(*) AS attempts,
              percentile_cont(0.5) WITHIN GROUP (
                ORDER BY p.duration_ms
              ) AS p50_ms,
              percentile_cont(0.95) WITHIN GROUP (
                ORDER BY p.duration_ms
              ) AS p95_ms
            FROM
              search_runs AS s
            INNER JOIN
              request_spans AS p
              ON p.id = s.span_id
            INNER JOIN
              request_log AS r
              ON r.id = p.request_id
            WHERE
              r.group_id = %s
            GROUP BY
              s.engine,
              s.result
            """,
                params,
            )
        ).fetchall()
        routes = await (
            await conn.execute(
                r"""
            SELECT
              n.target,
              n.operation,
              n.route,
              n.route_reason,
              p.status,
              count(*) AS attempts,
              percentile_cont(0.95) WITHIN GROUP (
                ORDER BY p.duration_ms
              ) AS p95_ms
            FROM
              network_attempts AS n
            INNER JOIN
              request_spans AS p
              ON p.id = n.span_id
            INNER JOIN
              request_log AS r
              ON r.id = p.request_id
            WHERE
              r.group_id = %s
            GROUP BY
              n.target,
              n.operation,
              n.route,
              n.route_reason,
              p.status
            """,
                params,
            )
        ).fetchall()
        return {
            "schema_version": 1,
            "requests": requests,
            "searches": searches,
            "network": routes,
            "physical_bytes": (await storage_bytes(conn)),
            "estimated_live_bytes": (await budget_used(conn, store.group_id)),
            "budget_bytes": settings.telemetry_max_storage_bytes,
        }

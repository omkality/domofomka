"""Ограниченные порции очистки; идентификаторы доставки сохраняются."""

import time

from src.vkbot.identity import message_event_keys
from src.vkbot.queue import QueueStore


async def compact(store: QueueStore, retention_seconds: float, context_seconds: float, batch: int) -> dict:
    """Удалить допустимые завершённые записи, сохраняя активную работу и дедупликацию."""
    if retention_seconds <= 0 or context_seconds <= 0 or not 1 <= batch <= 10000:
        raise ValueError("Invalid maintenance limits")
    now = time.time()
    async with store.connect() as db:
        await db.execute(
            r"""
            SELECT
              pg_advisory_xact_lock(20261106, %s)
            """,
            (store.group_id,),
        )
        rows = await (
            await db.execute(
                r"""
            SELECT
              i.id,
              i.event_key,
              i.peer_id,
              i.kind,
              i.payload -> 'message' -> 'id' AS vk_id,
              i.payload -> 'message' -> 'conversation_message_id' AS vk_cmid
            FROM
              bot_inbox AS i
            WHERE
              i.group_id = %s
              AND i.status = 'done'
              AND i.completed_at < %s
              AND NOT EXISTS (
                SELECT
                  1
                FROM
                  bot_outbox AS o
                WHERE
                  o.inbox_id = i.id
                  AND (
                    o.status <> 'done'
                    OR o.completed_at IS NULL
                    OR o.completed_at >= %s
                  )
              )
            ORDER BY
              i.completed_at,
              i.id
            FOR UPDATE OF i SKIP LOCKED
            LIMIT
              %s
            """,
                (store.group_id, now - retention_seconds, now - retention_seconds, batch),
            )
        ).fetchall()
        ids = [r["id"] for r in rows]
        receipts = {row["event_key"] for row in rows}
        for row in rows:
            if row["kind"] == "message_new":
                receipts.update(
                    message_event_keys(row["peer_id"], {"id": row["vk_id"], "conversation_message_id": row["vk_cmid"]})
                )
        await store._store_receipts(db, receipts)
        outgoing = (
            await db.execute(
                r"""
            DELETE FROM bot_outbox
            WHERE
              group_id = %s AND inbox_id = any(%s)
            """,
                (store.group_id, ids),
            )
        ).rowcount
        await db.execute(
            r"""
            DELETE FROM bot_inbox
            WHERE
              group_id = %s AND id = any(%s)
            """,
            (store.group_id, ids),
        )
        for peer in {row["peer_id"] for row in rows}:
            await db.execute(
                r"""
                DELETE
                FROM bot_state AS s
                WHERE
                  group_id = %s
                  AND name = any(%s)
                  AND coalesce((value ->> 'updated_at')::double precision, 0) < %s
                  AND NOT EXISTS
                  (
                    SELECT
                      1
                    FROM
                      bot_inbox
                    WHERE
                      group_id = s.group_id
                      AND peer_id = %s
                      AND status <> 'done'
                  )
                  AND NOT EXISTS
                  (
                    SELECT
                      1
                    FROM
                      bot_outbox
                    WHERE
                      group_id = s.group_id
                      AND peer_id = %s
                      AND status <> 'done'
                  )
                """,
                (
                    store.group_id,
                    [f"message_rate:{peer}", f"message_hint:{peer}", f"direct_answer:{peer}"],
                    now - context_seconds,
                    peer,
                    peer,
                ),
            )
        contexts = await (
            await db.execute(
                r"""
            WITH expired AS (
              SELECT
                c.group_id,
                c.peer_id,
                c.conversation_message_id
              FROM
                bot_message_context AS c
              WHERE
                c.group_id = %s
                AND c.updated_at < %s
                AND NOT EXISTS
                (
                  SELECT
                    1
                  FROM
                    bot_inbox AS i
                  WHERE
                    i.group_id = c.group_id
                    AND i.peer_id = c.peer_id
                    AND i.status <> 'done'
                )
                AND NOT EXISTS
                (
                  SELECT
                    1
                  FROM
                    bot_outbox AS o
                  WHERE
                    o.group_id = c.group_id
                    AND o.peer_id = c.peer_id
                    AND o.status <> 'done'
                )
              ORDER BY
                c.updated_at
              LIMIT
                %s
              FOR UPDATE OF c SKIP LOCKED
            )

            DELETE
            FROM bot_message_context AS c
            USING expired AS e
            WHERE
              c.group_id = e.group_id
              AND c.peer_id = e.peer_id
              AND c.conversation_message_id = e.conversation_message_id
            RETURNING
              c.peer_id,
              c.conversation_message_id
            """,
                (store.group_id, now - context_seconds, batch),
            )
        ).fetchall()
        for c in contexts:
            await db.execute(
                r"""
                DELETE FROM bot_state
                WHERE
                  group_id = %s AND name = %s
                """,
                (store.group_id, f"choices_closed:{c['peer_id']}:{c['conversation_message_id']}"),
            )
    return {"inbox_removed": len(ids), "outbox_removed": outgoing, "contexts_removed": len(contexts)}


async def health(store: QueueStore) -> dict:
    """Собрать состояние очереди, возраст задач и доступные ресурсы."""
    now = time.time()
    async with store.connect() as db:
        size = (await (await db.execute(r"""
            SELECT
              pg_database_size(current_database()) AS bytes
            """)).fetchone())["bytes"]
        result = {"database_bytes": size, "queues": {}}
        for table in ("bot_inbox", "bot_outbox"):
            column = "created_at" if table == "bot_inbox" else "(SELECT created_at FROM bot_inbox WHERE id=q.inbox_id)"
            rows = await (
                await db.execute(
                    rf"""
                SELECT
                  status,
                  count(*) AS COUNT,
                  min({column}) AS oldest
                FROM
                  {table} AS q
                WHERE
                  group_id = %s
                GROUP BY
                  status
                """,
                    (store.group_id,),
                )
            ).fetchall()
            result["queues"][table] = [
                {
                    "status": r["status"],
                    "count": r["count"],
                    "oldest_age_seconds": round(max(0, now - r["oldest"])) if r["oldest"] else 0,
                }
                for r in rows
            ]
        result["receipt_count"] = (
            await (
                await db.execute(
                    r"""
            SELECT
              count(*) AS n
            FROM
              bot_receipts
            WHERE
              group_id = %s
            """,
                    (store.group_id,),
                )
            ).fetchone()
        )["n"]
    return result

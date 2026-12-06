#!/usr/bin/env bash
# Read-only incident snapshot. Account IDs are emitted only with --peers.
set -euo pipefail

case "${1:-}" in
    prod) project=domofomka; group_id=213361259 ;;
    dev) project=domofomka-dev; group_id=223949627 ;;
    proxy) project= ;;
    *) printf 'Usage: bash %s {prod|dev|proxy} [--peers]\n' "$0" >&2; exit 2 ;;
esac
case "${2:-}" in
    "") show_peers=false ;;
    --peers) show_peers=true ;;
    *) printf 'Unknown option: %s\n' "$2" >&2; exit 2 ;;
esac

date -u '+Snapshot UTC %Y-%m-%d %H:%M:%S'
free -m
df -h /
if command -v journalctl >/dev/null; then
    if oom_lines=$(timeout 8 journalctl -k --since '2 hours ago' --no-pager -q -o cat |
        awk '/Out of memory|oom-kill|Killed process/ { count++ } END { print count+0 }'); then
        printf 'Kernel OOM log lines over two hours: %s\n' "$oom_lines"
    fi
fi

if [[ -z "$project" ]]; then
    systemctl show tinyproxy.service -p LoadState -p ActiveState -p SubState -p NRestarts
    ss -s
    exit
fi

container_ids=$(docker ps -aq --filter "label=com.docker.compose.project=$project")
if [[ -z "$container_ids" ]]; then
    printf 'Compose project %s has no containers\n' "$project" >&2
    exit 1
fi
readarray -t containers <<< "$container_ids"
docker inspect --format '{{.Name}} status={{.State.Status}} oom={{.State.OOMKilled}} restarts={{.RestartCount}} started={{.State.StartedAt}} mem_limit_bytes={{.HostConfig.Memory}}' "${containers[@]}"
timeout 12 docker stats --no-stream "${containers[@]}" || printf 'Container stats unavailable\n' >&2
timeout 12 docker events --since 2h --until "$(date -u +%FT%TZ)" \
    --filter type=container --filter event=oom --filter "label=com.docker.compose.project=$project" \
    --format '{{.Time}} {{index .Actor.Attributes "name"}} {{.Action}}' ||
    printf 'Docker OOM events unavailable\n' >&2

timeout 45 docker exec -i \
    -e 'PGOPTIONS=-c default_transaction_read_only=on -c statement_timeout=5000 -c lock_timeout=1000' \
    "$project-queue-1" psql -X -P pager=off -U domofomka -d domofomka \
    -v "group_id=$group_id" -v "show_peers=$show_peers" <<'SQL'
SET TIME ZONE 'UTC';

\echo Active queue and oldest arrival
SELECT 'inbox' AS queue, status, count(*) AS jobs, to_timestamp(min(created_at)) AS oldest
FROM bot_inbox
WHERE group_id = :group_id AND status IN ('pending', 'processing', 'deferred', 'failed')
GROUP BY status
UNION ALL
SELECT 'outbox', o.status, count(*), to_timestamp(min(i.created_at))
FROM bot_outbox AS o JOIN bot_inbox AS i ON i.id = o.inbox_id AND i.group_id = o.group_id
WHERE o.group_id = :group_id AND o.status IN ('pending', 'processing', 'deferred', 'failed')
GROUP BY o.status
ORDER BY queue, status;

\echo Ingress per five-minute bucket over two hours
SELECT date_bin(interval '5 minutes', to_timestamp(created_at), '2000-01-01 UTC') AS bucket_utc,
       count(*) AS events, count(DISTINCT peer_id) AS peers,
       count(*) FILTER (WHERE kind = 'message_event') AS callbacks,
       count(*) FILTER (WHERE kind = 'message_new' AND payload -> 'message' ? 'geo') AS geo
FROM bot_inbox
WHERE group_id = :group_id AND created_at >= extract(epoch FROM now() - interval '2 hours')
  AND kind IN ('message_new', 'message_event')
GROUP BY bucket_utc
ORDER BY bucket_utc;

\echo Identical nonempty text across multiple peers over the last 30 minutes
SELECT messages, peers
FROM (
    SELECT count(*) AS messages, count(DISTINCT peer_id) AS peers
    FROM bot_inbox
    WHERE group_id = :group_id AND created_at >= extract(epoch FROM now() - interval '30 minutes')
      AND kind = 'message_new' AND nullif(btrim(payload #>> '{message,text}'), '') IS NOT NULL
    GROUP BY md5(payload #>> '{message,text}')
) AS repeats
WHERE peers >= 3
ORDER BY peers DESC, messages DESC
LIMIT 15;

\echo Current VK cooldown
SELECT to_timestamp((value #>> '{}')::double precision) AS paused_until
FROM bot_state
WHERE group_id = :group_id AND name = 'vk_paused_until';

SELECT to_regclass('public.network_attempts') IS NOT NULL AS has_network_attempts \gset
\if :has_network_attempts
\echo Recorded VK throttling signals over two hours
SELECT n.operation, n.http_status, n.provider_error_code, count(*) AS attempts
FROM request_log AS r
JOIN request_spans AS s ON s.request_id = r.id
JOIN network_attempts AS n ON n.span_id = s.id
WHERE r.group_id = :group_id AND r.updated_at >= now() - interval '2 hours'
  AND s.started_at >= now() - interval '2 hours'
  AND n.target = 'vk' AND (n.http_status = 429 OR n.provider_error_code IN ('6', '9', '29'))
GROUP BY n.operation, n.http_status, n.provider_error_code
ORDER BY attempts DESC;
\endif

\if :show_peers
\echo Private: highest ingress counts by peer over the last 30 minutes
SELECT peer_id, count(*) AS events, min(to_timestamp(created_at)) AS first_in_window
FROM bot_inbox
WHERE group_id = :group_id AND created_at >= extract(epoch FROM now() - interval '30 minutes')
  AND kind IN ('message_new', 'message_event')
GROUP BY peer_id
ORDER BY events DESC, peer_id
LIMIT 30;
\endif
SQL

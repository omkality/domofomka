-- depends: 0001-queue

CREATE INDEX bot_inbox_vk_id_lookup
ON bot_inbox (group_id, peer_id, (payload #>> '{message,id}'))
WHERE kind = 'message_new' AND jsonb_typeof(payload #> '{message,id}') = 'number';

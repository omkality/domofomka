"""Идентификаторы сообщения VK в двух независимых пространствах."""


def message_ids(message: dict) -> set[tuple[str, int]]:
    """Вернуть положительные идентификаторы сообщения с их типами."""
    return {
        (kind, value)
        for field, kind in (("id", "id"), ("conversation_message_id", "cmid"))
        if isinstance(value := message.get(field), int) and not isinstance(value, bool) and value > 0
    }


def message_event_keys(peer: int, message: dict) -> set[str]:
    """Построить ключи обоих видов для конкретного личного диалога."""
    return {f"message:{peer}:{kind}:{value}" for kind, value in message_ids(message)}

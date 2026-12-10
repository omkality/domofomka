"""Settings for a poll attached to an acknowledged code reply."""

import time
from dataclasses import dataclass

POLL_MIN_SEARCHES = 3
POLL_CODE_LOOKUP = "_reply_poll_code_lookup"


@dataclass(frozen=True)
class ReplyPoll:
    """A single wall post and its deadline for display in replies."""

    attachment: str
    text: str
    ends_at: int
    excluded_peer_id: int = 0

    def active_for(self, peer: int) -> bool:
        """Check the campaign window and omit the preview recipient."""
        return bool(self.attachment) and peer != self.excluded_peer_id and time.time() < self.ends_at

    def state_key(self, peer: int) -> str:
        """Keep a distinct durable receipt for each post and recipient."""
        return f"reply_poll:{self.attachment}:{peer}"

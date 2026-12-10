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

    def active(self) -> bool:
        """Check the deadline at planning and before contacting VK."""
        return bool(self.attachment) and time.time() < self.ends_at

    def state_key(self, peer: int) -> str:
        """Keep a distinct durable receipt for each post and recipient."""
        return f"reply_poll:{self.attachment}:{peer}"

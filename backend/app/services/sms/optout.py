"""Opt-out (STOP/START) state for SMS.

Minimal in-memory implementation behind a small interface so the persistent,
privacy-preserving store planned in issue #23 (hashed identifiers, retention)
can replace it without touching the router.
"""

from __future__ import annotations

import threading
from typing import Protocol


class OptOutStore(Protocol):
    def opt_out(self, phone: str) -> None: ...

    def opt_in(self, phone: str) -> None: ...

    def is_opted_out(self, phone: str) -> bool: ...


class InMemoryOptOutStore:
    """Process-local store. State is lost on restart (acceptable for the prototype)."""

    def __init__(self) -> None:
        self._opted_out: set[str] = set()
        self._lock = threading.Lock()

    def opt_out(self, phone: str) -> None:
        with self._lock:
            self._opted_out.add(phone)

    def opt_in(self, phone: str) -> None:
        with self._lock:
            self._opted_out.discard(phone)

    def is_opted_out(self, phone: str) -> bool:
        with self._lock:
            return phone in self._opted_out

    def clear(self) -> None:
        """Delete all state (test data must be deletable — see issue #23)."""
        with self._lock:
            self._opted_out.clear()


default_optout_store = InMemoryOptOutStore()


def may_send_nonessential(phone: str, store: OptOutStore | None = None) -> bool:
    """Gate for any proactive / non-essential outbound message.

    Essential messages (replies to an emergency report, the STOP/START
    confirmations themselves) must not be gated by this.
    """
    return not (store or default_optout_store).is_opted_out(phone)

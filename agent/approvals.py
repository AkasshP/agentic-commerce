"""Human approval of purchases over APPROVAL_OVER. Owner: Akassh.

APPROVAL_MODE=cli (default): rules.ask_human asks y/n on the command line, as before.
APPROVAL_MODE=ui: the purchase waits here for a person to press Approve or Deny in the UI.

Only the orchestrator's HTTP route POST /approvals/{id} calls decide(). No agent tool can reach
it: agent/tools.py only calls request(), which blocks until a decision or the timeout. Timeout or
Deny means False, so rules.ask_human says no and tools raises APPROVAL_DENIED before any payment.
"""

from __future__ import annotations

import os
import secrets
import threading
import time

DEFAULT_TIMEOUT = 300.0   # seconds a card waits before it counts as Deny


def mode() -> str:
    value = (os.getenv("APPROVAL_MODE") or "cli").strip().lower()
    return value if value in ("cli", "ui") else "cli"


def timeout() -> float:
    try:
        return max(1.0, float(os.getenv("APPROVAL_TIMEOUT") or DEFAULT_TIMEOUT))
    except ValueError:
        return DEFAULT_TIMEOUT


class ApprovalError(Exception):
    pass


class Book:
    """Pending approval cards. Thread-safe: purchases wait in worker threads, decisions come from HTTP."""

    def __init__(self):
        self._cond = threading.Condition()
        self._cards: dict[str, dict] = {}
        self.on_change = None      # optional callback(card), e.g. the orchestrator updating its phase

    def _notify(self, card: dict) -> None:
        if self.on_change:
            try:
                self.on_change(dict(card))
            except Exception:
                pass

    def request(self, card: dict, wait: float | None = None) -> bool:
        """Show a card and block until Approve (True), Deny or timeout (False)."""
        card_id = secrets.token_hex(6)
        record = {**card, "id": card_id, "status": "pending", "created": time.time()}
        with self._cond:
            self._cards[card_id] = record
        self._notify(record)
        deadline = time.monotonic() + (wait if wait is not None else timeout())
        with self._cond:
            while record["status"] == "pending":
                left = deadline - time.monotonic()
                if left <= 0:
                    record["status"] = "timeout"
                    break
                self._cond.wait(left)
        self._notify(record)
        return record["status"] == "approved"

    def decide(self, card_id: str, approve: bool) -> dict:
        with self._cond:
            record = self._cards.get(card_id)
            if record is None:
                raise ApprovalError(f"no approval {card_id}")
            if record["status"] != "pending":
                raise ApprovalError(f"approval {card_id} is already {record['status']}")
            record["status"] = "approved" if approve else "denied"
            record["decided"] = time.time()
            self._cond.notify_all()
            return dict(record)

    def pending(self) -> list[dict]:
        with self._cond:
            return [dict(c) for c in self._cards.values() if c["status"] == "pending"]

    def all(self) -> list[dict]:
        with self._cond:
            return [dict(c) for c in self._cards.values()]


BOOK = Book()

"""Persistent accounting for opt-in, routed fixture requests."""

import asyncio
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

UsageStatus = Literal["estimated", "unknown"]
UsageOutcome = Literal["success", "error", "cancelled"]

_CREATE_LEDGER = """
CREATE TABLE IF NOT EXISTS usage_events (
    event_id TEXT PRIMARY KEY NOT NULL,
    recorded_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    policy_version TEXT NOT NULL,
    pricing_version TEXT NOT NULL,
    model TEXT NOT NULL,
    outcome TEXT NOT NULL CHECK (outcome IN ('success', 'error', 'cancelled')),
    usage_status TEXT NOT NULL CHECK (usage_status IN ('estimated', 'unknown')),
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    synthetic_cost_units INTEGER,
    CHECK (
        (usage_status = 'unknown' AND prompt_tokens IS NULL AND completion_tokens IS NULL
            AND synthetic_cost_units IS NULL)
        OR
        (usage_status = 'estimated' AND prompt_tokens IS NOT NULL AND prompt_tokens >= 0
            AND completion_tokens IS NOT NULL AND completion_tokens >= 0
            AND synthetic_cost_units IS NOT NULL AND synthetic_cost_units >= 0)
    )
)
"""

_INSERT_EVENT = """
INSERT INTO usage_events (
    event_id, policy_version, pricing_version, model, outcome, usage_status,
    prompt_tokens, completion_tokens, synthetic_cost_units
)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (event_id) DO NOTHING
"""


class UsageLedgerError(RuntimeError):
    """A local accounting operation could not be completed."""


@dataclass(frozen=True)
class UsageEvent:
    """Metadata only. The event ID is assigned by the gateway per request."""

    event_id: str
    policy_version: str
    pricing_version: str
    model: str
    outcome: UsageOutcome
    usage_status: UsageStatus
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    synthetic_cost_units: int | None = None

    def __post_init__(self) -> None:
        if not all((self.event_id, self.policy_version, self.pricing_version, self.model)):
            raise ValueError("usage event identity fields must be nonempty")
        counts = (self.prompt_tokens, self.completion_tokens, self.synthetic_cost_units)
        if self.usage_status == "unknown" and any(value is not None for value in counts):
            raise ValueError("unknown usage must leave counts and cost empty")
        if self.usage_status == "estimated" and any(value is None or value < 0 for value in counts):
            raise ValueError("estimated usage requires nonnegative counts and cost")


class UsageLedger:
    """Write at most one immutable usage record per server-generated event ID."""

    def __init__(self, path: Path) -> None:
        self._path = path

    async def initialize(self) -> None:
        await asyncio.to_thread(self._initialize)

    def _initialize(self) -> None:
        try:
            with closing(sqlite3.connect(self._path, timeout=1)) as connection, connection:
                connection.execute(_CREATE_LEDGER)
        except sqlite3.Error as exc:
            raise UsageLedgerError("could not initialize the usage ledger") from exc

    async def record(self, event: UsageEvent) -> bool:
        """Return whether this call inserted a row. Retries leave the first write intact."""
        return await asyncio.to_thread(self._record, event)

    def _record(self, event: UsageEvent) -> bool:
        try:
            with closing(sqlite3.connect(self._path, timeout=1)) as connection, connection:
                cursor = connection.execute(
                    _INSERT_EVENT,
                    (
                        event.event_id,
                        event.policy_version,
                        event.pricing_version,
                        event.model,
                        event.outcome,
                        event.usage_status,
                        event.prompt_tokens,
                        event.completion_tokens,
                        event.synthetic_cost_units,
                    ),
                )
                return cursor.rowcount == 1
        except sqlite3.Error as exc:
            raise UsageLedgerError("could not record usage") from exc

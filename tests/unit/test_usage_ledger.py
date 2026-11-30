"""Verify fixture accounting survives restarts and concurrent writes."""

import asyncio
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from switchboard.usage_ledger import UsageEvent, UsageLedger, UsageLedgerError


def test_ledger_persists_estimated_and_unknown_events(tmp_path: Path) -> None:
    path = tmp_path / "usage.sqlite3"
    estimated = UsageEvent(
        event_id="request-a",
        policy_version="policy-1",
        pricing_version="pricing-1",
        model="fixture-model",
        outcome="success",
        usage_status="estimated",
        prompt_tokens=5,
        completion_tokens=4,
        synthetic_cost_units=13,
    )
    unknown = UsageEvent(
        event_id="request-b",
        policy_version="policy-1",
        pricing_version="pricing-1",
        model="fixture-model",
        outcome="cancelled",
        usage_status="unknown",
    )

    async def write() -> None:
        first = UsageLedger(path)
        await first.initialize()
        assert await first.record(estimated)

        reopened = UsageLedger(path)
        await reopened.initialize()
        assert not await reopened.record(replace(estimated, synthetic_cost_units=99))
        assert await reopened.record(unknown)

    asyncio.run(write())
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute(
            """
            SELECT event_id, policy_version, pricing_version, model, outcome, usage_status,
                   prompt_tokens, completion_tokens, synthetic_cost_units
            FROM usage_events ORDER BY event_id
            """
        ).fetchall() == [
            (
                "request-a",
                "policy-1",
                "pricing-1",
                "fixture-model",
                "success",
                "estimated",
                5,
                4,
                13,
            ),
            (
                "request-b",
                "policy-1",
                "pricing-1",
                "fixture-model",
                "cancelled",
                "unknown",
                None,
                None,
                None,
            ),
        ]


def test_ledger_inserts_duplicate_event_once_under_concurrency(tmp_path: Path) -> None:
    path = tmp_path / "usage.sqlite3"
    event = UsageEvent("event", "policy-1", "pricing-1", "fixture-model", "error", "unknown")

    async def write() -> None:
        ledger = UsageLedger(path)
        await ledger.initialize()
        inserted = await asyncio.gather(*(ledger.record(event) for _ in range(8)))
        assert sum(inserted) == 1

    asyncio.run(write())
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM usage_events").fetchone() == (1,)


def test_ledger_wraps_unavailable_database_errors(tmp_path: Path) -> None:
    bad_path = tmp_path / "missing" / "usage.sqlite3"
    event = UsageEvent("event", "policy-1", "pricing-1", "fixture-model", "error", "unknown")

    async def write() -> None:
        ledger = UsageLedger(bad_path)
        with pytest.raises(UsageLedgerError, match="initialize"):
            await ledger.initialize()
        with pytest.raises(UsageLedgerError, match="record"):
            await ledger.record(event)

    asyncio.run(write())


def test_usage_status_and_counts_must_agree() -> None:
    unknown = UsageEvent("event", "policy-1", "pricing-1", "fixture-model", "error", "unknown")
    with pytest.raises(ValueError, match="unknown usage"):
        replace(unknown, synthetic_cost_units=0)
    with pytest.raises(ValueError, match="estimated usage"):
        replace(unknown, usage_status="estimated")
    with pytest.raises(ValueError, match="estimated usage"):
        replace(
            unknown,
            usage_status="estimated",
            prompt_tokens=-1,
            completion_tokens=0,
            synthetic_cost_units=0,
        )

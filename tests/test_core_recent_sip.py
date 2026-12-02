"""Alpaca's free plan refuses SIP data from the last 15 minutes, and a date-only ``end`` means the end of that
day, which on the day itself is in the future. The first nightly run (2026-11-17, 16:44 New York) was refused
with HTTP 403, as would have been every run at the scheduled 16:30: every earlier plan had been decided the next
morning, and the test fakes ignored ``end``. These tests use a broker that enforces the rule, so a same-day
decision is exercised the way the schedule runs it."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from test_core_explain import CLOSES, HELD, Router
from test_core_paper import SESSIONS, Clock, FakeBroker, make_router, policy, proposal
from test_core_shadow import FakeBroker as ShadowBroker
from test_core_shadow import NEXT_AFTER
from test_core_shadow import SESSIONS as SHADOW_SESSIONS
from test_core_shadow import flat, make_bars

import core_paper
from backtest import shadow
from risk_router.alpaca_async import AlpacaError
from swarm import core_allocator

D = Decimal
NY = ZoneInfo("America/New_York")


def refuse_recent(now: datetime, start: str, end: str) -> None:
    """What Alpaca's data API does on the free plan: a date-only ``end`` is the end of that day (New York), and an
    ``end`` within 15 minutes of now is 'recent SIP data'."""
    if len(end) == 10:
        end_at = datetime.combine(date.fromisoformat(end), time(23, 59, 59), NY).astimezone(UTC)
    else:
        end_at = datetime.fromisoformat(end.replace("Z", "+00:00"))
    if end_at > now - timedelta(minutes=15):
        raise AlpacaError('GET /v2/stocks/bars → HTTP 403: {"message":"subscription does not permit querying recent SIP data"}',
                          status_code=403)


class StrictBroker(FakeBroker):
    """The test account, behind the data API's recent-data rule, at a chosen server time."""

    def __init__(self, server_now: datetime, **kw: Any) -> None:
        super().__init__(**kw)
        self.server_now = server_now
        self.asked: list[tuple[str, str]] = []

    async def daily_bars(self, symbols: list[str], start: str, end: str) -> dict[str, list[dict[str, Any]]]:
        self.asked.append((start, end))
        refuse_recent(self.server_now, start, end)
        return await super().daily_bars(symbols, start, end)


def at_4_30_pm(day: str) -> datetime:
    return datetime.combine(date.fromisoformat(day), time(16, 30), NY).astimezone(UTC)


def an_account(day: str, server_now: datetime | None = None) -> StrictBroker:
    broker = StrictBroker(server_now or at_4_30_pm(day), cash="8.42", closes=CLOSES)
    broker.qty = {s: D(q) for s, q in HELD.items()}
    return broker


# --- the instant ------------------------------------------------------------------------------------------------------

def test_the_close_is_4_pm_new_york_in_winter_and_in_summer() -> None:
    assert core_paper.session_close_instant(date(2026, 12, 31)) == "2026-12-31T21:00:00Z"      # EST
    assert core_paper.session_close_instant(date(2027, 7, 12)) == "2027-07-12T20:00:00Z"       # EDT
    assert core_paper.session_close_instant(date(2027, 3, 12)) == "2027-03-12T21:00:00Z"       # the clocks change on Mar 14
    assert core_paper.session_close_instant(date(2027, 3, 15)) == "2027-03-15T20:00:00Z"


def test_the_fake_enforces_the_rule_the_old_request_broke() -> None:
    """If this stops raising, the fake no longer reproduces the failure and the tests below prove nothing."""
    with pytest.raises(AlpacaError, match="recent SIP data"):
        refuse_recent(at_4_30_pm("2026-11-16"), "2026-11-16", "2026-11-16")          # the 2026-11-17 00:44 Istanbul run
    refuse_recent(at_4_30_pm("2026-11-16") + timedelta(days=1), "2026-11-16", "2026-11-16")     # the next morning was fine
    refuse_recent(at_4_30_pm("2026-11-16"), "2026-11-16", core_paper.session_close_instant(date(2026, 11, 16)))
    with pytest.raises(AlpacaError):                                                   # before 16:15 a decision must fail
        refuse_recent(datetime.combine(date(2026, 11, 16), time(16, 10), NY).astimezone(UTC), "2026-11-16",
                      core_paper.session_close_instant(date(2026, 11, 16)))


# --- the decision path, as the schedule runs it -----------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_snapshot_of_todays_close_is_readable_at_4_30_pm() -> None:
    broker = an_account("2026-10-05")
    snap = await core_paper.read_snapshot(broker, policy(), date(2026, 10, 5), forced=False, targets={})
    assert snap.session == date(2026, 10, 5) and snap.closes["VTI"] == D(CLOSES["VTI"])
    assert broker.asked == [("2026-10-05", "2026-10-05T20:00:00Z")]


@pytest.mark.asyncio
async def test_a_decision_before_the_close_is_published_fails_instead_of_using_a_partial_bar() -> None:
    broker = an_account("2026-10-05", server_now=datetime.combine(date(2026, 10, 5), time(15, 0), NY).astimezone(UTC))
    with pytest.raises(AlpacaError, match="recent SIP data"):
        await core_paper.read_snapshot(broker, policy(), date(2026, 10, 5), forced=False, targets={})


@pytest.mark.asyncio
async def test_the_allocators_nightly_proposal_works_at_4_30_pm() -> None:
    router = Router()
    answer = await core_allocator.propose(an_account("2026-10-05"), router, policy(), date(2026, 10, 5), "secret")
    assert answer["http_status"] == 200 and len(router.posted) == 1


@pytest.mark.asyncio
async def test_the_router_verifies_the_proposal_at_4_30_pm_through_the_same_request() -> None:
    clock = Clock(at_4_30_pm("2026-09-30"))
    broker = StrictBroker(clock.at, closes=dict.fromkeys(policy().symbols, "100"))
    router = make_router(__import__("pathlib").Path(__import__("tempfile").mkdtemp()), broker, clock=clock)
    answer = await router.receive_plan(await proposal(router, "2026-09-30"))      # the Allocator's read, then the router's own
    assert answer["status"] == "awaiting_approval" and len(broker.asked) == 2
    assert all(end == "2026-09-30T20:00:00Z" for _, end in broker.asked)


# --- the shadow job ----------------------------------------------------------------------------------------------------------

class StrictShadowBroker(ShadowBroker):
    def __init__(self, server_now: datetime, *a: Any, **kw: Any) -> None:
        super().__init__(*a, **kw)
        self.server_now = server_now

    async def daily_bars(self, symbols: list[str], start: str, end: str, *, adjustment: str = "raw") -> Any:
        refuse_recent(self.server_now, start, end)
        return await super().daily_bars(symbols, start, end, adjustment=adjustment)


@pytest.mark.asyncio
async def test_the_shadow_update_works_at_4_40_pm_on_the_day_of_the_close() -> None:
    server_now = datetime.combine(date(2027, 1, 4), time(16, 40), NY).astimezone(UTC)
    broker = StrictShadowBroker(server_now, SHADOW_SESSIONS + [NEXT_AFTER], make_bars(SHADOW_SESSIONS + [NEXT_AFTER], flat))
    results, _ = await shadow.run(broker, server_now, with_account=False)
    assert results["twin"].days[-1].date == date(2027, 1, 4)


def test_the_sessions_list_the_tests_rely_on_is_unchanged() -> None:
    assert SESSIONS[-1] == "2026-10-06"

"""Ducat's own page: it can only read, it says what the sources say, and one broken source never hides the rest."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from test_core_explain import CLOSES, HELD
from test_core_paper import FakeBroker, policy
from test_core_resilience import build_portfolio, make_router
from test_core_paper import Clock

import core_alloc
from dashboard import collect as c
from dashboard.__main__ import create_app
from risk_router import core_sync

ISTANBUL = timezone(timedelta(hours=3))
NOW = datetime(2026, 12, 23, 17, 30, tzinfo=ISTANBUL)
ROOT = Path(__file__).resolve().parents[1]


class Account(FakeBroker):
    """The real holdings, a real winter calendar, and a count of what was asked."""

    calls = 0

    async def account(self) -> dict[str, Any]:
        self.calls += 1
        return await super().account()

    async def positions(self) -> list[dict[str, Any]]:
        return [{**p, "market_value": str(self.qty[p["symbol"]] * self.closes[p["symbol"]])} for p in await super().positions()]

    async def calendar(self, start: str, end: str) -> list[dict[str, Any]]:
        closed, day, out = {date(2026, 12, 25), date(2027, 1, 1)}, date.fromisoformat(start), []
        while day <= date.fromisoformat(end):
            if day.weekday() < 5 and day not in closed:
                out.append({"date": day.isoformat()})
            day += timedelta(days=1)
        return out


def an_account() -> Account:
    broker = Account(cash="8.42", closes=CLOSES)
    broker.qty = {s: Decimal(q) for s, q in HELD.items()}
    broker.equity = broker.last_equity = broker.cash + sum((q * broker.closes[s] for s, q in broker.qty.items()), Decimal(0))
    return broker


def health(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"status": "ok", "trading_enabled": True, "halted": False, "attention": [], "plan": None,
                                     "tick": {"last_age_seconds": 2, "failures": 0},
                                     "pfw_sync": {"enabled": True, "consecutive_failures": 19, "last_success_at": None,
                                                  "last_error": "ConnectError: [SSL: WRONG_VERSION_NUMBER]"}})


def sources(tmp_path: Path, broker: Any = None, transport: Any = None) -> c.Sources:
    return c.Sources(broker=c.ReadOnlyBroker(broker or an_account()), policy=policy(), state_dir=tmp_path, shadow_dir=tmp_path,
                     log_dir=tmp_path, router_url="http://router", transport=transport or httpx.MockTransport(health), now=lambda: NOW)


# --- it can only read ----------------------------------------------------------------------------------------------------

def test_the_page_has_no_way_to_trade_or_control_anything(tmp_path: Path) -> None:
    broker = c.ReadOnlyBroker(an_account())
    assert not hasattr(broker, "submit_order") and not hasattr(broker, "cancel_all_orders")
    app = create_app(sources(tmp_path))
    assert {m for r in app.routes for m in getattr(r, "methods", ())} <= {"GET", "HEAD"}
    source = "".join(p.read_text() for p in (ROOT / "dashboard").rglob("*") if p.suffix in (".py", ".js", ".html"))
    for word in ("submit_order", "cancel_all_orders", "CORE_PLAN_SECRET", "WEBHOOK_SECRET", "/v1/control", "innerHTML"):
        assert word not in source, word


def test_only_this_machines_own_names_are_answered(tmp_path: Path) -> None:
    client = TestClient(create_app(sources(tmp_path)), base_url="http://127.0.0.1")
    assert client.get("/").status_code == 200 and client.get("/app.js").status_code == 200
    assert client.get("/", headers={"host": "evil.example"}).status_code == 400
    assert "default-src 'none'" in client.get("/").headers["content-security-policy"]


# --- it says what the sources say -----------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_whole_picture_comes_from_the_shared_decision_code(tmp_path: Path) -> None:
    state = await c.collect(sources(tmp_path))
    assert state["decision"]["session"] == "2026-12-22" and state["decision"]["would_plan"] is False
    assert any("did not look" in line for line in state["decision"]["why"])
    following = state["decision"]["next"]
    assert (following["decided_on"], following["trades_on"]) == ("2026-12-31", "2027-01-04")
    assert datetime.fromisoformat(following["opens_at"]).astimezone(ISTANBUL).strftime("%H:%M") == "17:20"
    vnq = next(h for h in state["account"]["holdings"] if h["symbol"] == "VNQ")
    assert vnq["target"] == 0.19 and vnq["gap"] == pytest.approx(0.0132, abs=1e-4)
    json.dumps(state)


@pytest.mark.asyncio
async def test_a_page_left_open_does_not_hammer_alpaca(tmp_path: Path) -> None:
    broker = an_account()
    src = sources(tmp_path, broker)
    await c.collect(src)
    first = broker.calls
    await c.collect(src)
    assert broker.calls == first


@pytest.mark.asyncio
async def test_one_broken_source_never_hides_the_others(tmp_path: Path) -> None:
    class Down(Account):
        async def account(self) -> dict[str, Any]:
            raise RuntimeError("alpaca is down")

    def refused(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    state = await c.collect(sources(tmp_path, Down(), httpx.MockTransport(refused)))
    assert "alpaca is down" in state["account"]["error"] and "refused" in state["router"]["error"]
    assert "error" in state["shadow"] and state["journal"]["entries"] == 0 and len(state["nights"]["allocator"]) == c.NIGHTS


def test_the_next_rebalance_is_the_shared_rules_answer() -> None:
    days = [date(2026, 12, 30), date(2026, 12, 31), date(2027, 1, 4), date(2027, 1, 5)]
    assert c.next_rebalance(policy(), days, date(2026, 12, 30))["trades_on"] == "2027-01-04"  # type: ignore[index]
    assert c.next_rebalance(policy(rule=core_alloc.RULES["none"]), days, date(2026, 12, 30)) is None


# --- the nights -------------------------------------------------------------------------------------------------------------

LOG = """too early: decisions use published closes, after 16:20:00 New York
2026-12-16 00:30:01,000 INFO    httpx: HTTP Request: GET calendar
Traceback (most recent call last):
risk_router.alpaca_async.AlpacaError: HTTP 403
2026-12-17 00:30:01,000 INFO    httpx: HTTP Request: GET calendar
{
 "http_status": 200,
 "status": "no_plan"
}
2026-12-17 19:00:01,000 INFO    httpx: HTTP Request: GET calendar
{"status": "skipped", "reason": "the window has passed"}
2026-12-18 00:38:33,000 INFO    httpx: HTTP Request: GET account
2026-12-18 00:55:37,000 ERROR   swarm.core_allocator: could not reach the core router
2026-12-21 00:30:03,496 INFO    httpx: HTTP Request: GET calendar
{"status": "skipped", "reason": "2026-12-20 is not a trading session"}
2026-12-22 19:00:03,496 INFO    httpx: HTTP Request: GET calendar
{"status": "skipped", "reason": "the window has passed"}
"""


def test_a_log_says_what_each_night_came_to() -> None:
    assert c.job_nights(LOG) == {date(2026, 12, 16): "failed", date(2026, 12, 17): "ok", date(2026, 12, 18): "failed",
                                 date(2026, 12, 21): "skipped", date(2026, 12, 22): "skipped"}


@pytest.mark.asyncio
async def test_a_silent_trading_night_is_missed_and_a_silent_weekend_is_not(tmp_path: Path) -> None:
    (tmp_path / "pfw-core-allocator.log").write_text(LOG)
    rows = {r["night"]: r["state"] for r in (await c.collect(sources(tmp_path)))["nights"]["allocator"]}
    assert rows["2026-12-17"] == "ok" and rows["2026-12-18"] == "failed"
    assert rows["2026-12-22"] == "missed", "it started, but too late for that session"
    assert rows["2026-12-19"] == "missed", "00:30 on Saturday in Istanbul is Friday's New York close"
    assert rows["2026-12-20"] == rows["2026-12-21"] == "no session"


# --- the journal and PFW -------------------------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_real_journal_is_shown_newest_first_and_not_touched(tmp_path: Path) -> None:
    broker, clock = FakeBroker(), Clock(datetime(2026, 9, 30, 21, 0, tzinfo=UTC))
    router = make_router(tmp_path, broker, clock=clock)
    for _ in range(3):
        router.journal.write("started", account="x")
    await build_portfolio(router, broker, clock)
    path = (tmp_path / "journal.jsonl").rename(tmp_path / core_sync.JOURNAL_FILE)
    before = path.read_bytes()
    core_sync.CursorStore(tmp_path / core_sync.STATE_FILE).save(core_sync.Cursor("chain", 5))
    state = await c.collect(sources(tmp_path))
    events = state["journal"]["events"]
    assert state["journal"]["chain_ok"] and events[0]["event"] == "plan_done"
    assert events[-1]["event"] == "started" and events[-1]["count"] == 3
    assert any(e["event"] == "order_submitted" and e["notional"] for e in events)
    assert state["pfw"]["sent"] == 5 and state["pfw"]["waiting"] == state["journal"]["entries"] - 5
    assert state["pfw"]["never_reached"] is True
    assert path.read_bytes() == before


def test_a_tampered_journal_is_said_to_be(tmp_path: Path) -> None:
    (tmp_path / core_sync.JOURNAL_FILE).write_text('{"at":"2026-10-03T09:00:00+00:00","event":"started","prev":"wrong"}\n')
    assert c.journal(sources(tmp_path))["chain_ok"] is False


def test_the_page_knows_whether_the_planner_catches_up(tmp_path: Path) -> None:
    import plistlib
    src = sources(tmp_path)
    src.agents_dir = tmp_path
    assert c.catches_up(src) is False
    (tmp_path / "com.pfw.core-allocator.plist").write_bytes(plistlib.dumps({"RunAtLoad": True}))
    assert c.catches_up(src) is True

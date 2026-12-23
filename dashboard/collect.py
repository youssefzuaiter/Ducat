"""Everything the page shows, gathered from where it already lives. Reads only.

The core already records what it does: the journal, the plan state, the router's ``/health``, the nightly jobs' logs,
the shadow portfolios' file. This puts them side by side, with the account and the reasoning (``core_explain``) read
fresh. It decides nothing: which close matters, when the rule next looks and what a plan would be all come from
``core_paper``/``core_alloc``, so the page cannot disagree with the trader.

Every source fails on its own. A part that cannot be read becomes ``{"error": ...}`` and the rest is still shown,
because the moment something is broken is the moment the owner opens this page.
"""

from __future__ import annotations

import asyncio
import csv
import json
import plistlib
import re
import time as clock
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

import httpx

import core_alloc
import core_explain
import core_paper
import tier0_core
from risk_router import core_sync

NEW_YORK = core_paper.NEW_YORK
ALLOCATOR_AT: Final[time] = time(0, 30)      # com.pfw.core-allocator, on this machine's clock
SHADOW_AT: Final[time] = time(0, 40)         # com.pfw.core-shadow
NIGHTS: Final[int] = 28
ACCOUNT_SECONDS: Final[float] = 60.0
DECISION_SECONDS: Final[float] = 300.0


class ReadOnlyBroker:
    """The account reads and nothing else: the page's process has no method that could place or cancel an order."""

    def __init__(self, broker: Any) -> None:
        self.account: Callable[[], Awaitable[dict[str, Any]]] = broker.account
        self.positions: Callable[[], Awaitable[list[dict[str, Any]]]] = broker.positions
        self.calendar: Callable[[str, str], Awaitable[list[dict[str, Any]]]] = broker.calendar
        self.daily_bars: Callable[..., Awaitable[dict[str, list[dict[str, Any]]]]] = broker.daily_bars


@dataclass
class Sources:
    broker: ReadOnlyBroker | None
    policy: tier0_core.CorePolicy
    state_dir: Path
    shadow_dir: Path
    log_dir: Path
    router_url: str
    agents_dir: Path = Path.home() / "Library" / "LaunchAgents"
    transport: httpx.AsyncBaseTransport | None = None
    now: Callable[[], datetime] = lambda: datetime.now(UTC).astimezone()
    _cache: dict[str, tuple[float, Any]] = field(default_factory=dict)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def cached(self, key: str, seconds: float, make: Callable[[], Awaitable[Any]]) -> Any:
        """One slow read at a time, kept for ``seconds``: a page left open must not hammer Alpaca. Errors are not kept."""
        async with self._lock:
            kept = self._cache.get(key)
            if kept is not None and clock.monotonic() - kept[0] < seconds:
                return kept[1]
            value = await make()
            self._cache[key] = (clock.monotonic(), value)
            return value


def _error(exc: Exception) -> dict[str, str]:
    return {"error": f"{type(exc).__name__}: {exc}"[:240]}


# --- the router ---------------------------------------------------------------------------------------------------------

async def router_health(src: Sources) -> dict[str, Any]:
    try:
        async with httpx.AsyncClient(timeout=4.0, transport=src.transport) as http:
            response = await http.get(f"{src.router_url.rstrip('/')}/health")
            response.raise_for_status()
            return response.json()
    except Exception as exc:  # noqa: BLE001 - "it does not answer" is the news
        return _error(exc)


# --- the journal and the link to PFW ---------------------------------------------------------------------------------------

SHOWN_FIELDS: Final[tuple[str, ...]] = ("kind", "status", "execute_on", "session", "reason", "symbol", "side", "code",
                                        "detail", "error")


def journal_events(entries: list[core_sync.JournalEntry]) -> list[dict[str, Any]]:
    """The journal newest first, with a run of plain restarts folded into one line: on a laptop they are most of it,
    and they hide what matters."""
    out: list[dict[str, Any]] = []
    for entry in entries:
        raw = json.loads(entry.raw)
        event = {"at": raw["at"], "event": raw["event"], "count": 1, "index": entry.index}
        if raw["event"] == "started" and out and out[-1]["event"] == "started":
            out[-1]["count"] += 1
            out[-1]["until"] = raw["at"]
            continue
        payload = raw.get("payload") or {}
        for name in SHOWN_FIELDS:
            value = raw.get(name, payload.get(name))
            if value not in (None, "", [], {}):
                event[name] = str(value)[:200]
        if raw["event"] == "order_submitted" and payload.get("notional"):
            event["notional"] = str(payload["notional"])
        out.append(event)
    return out[::-1]


def journal(src: Sources) -> dict[str, Any]:
    path = src.state_dir / core_sync.JOURNAL_FILE
    try:
        read = core_sync.read_journal(path)
        return {"entries": len(read.entries), "chain_ok": read.problem is None, "problem": read.problem,
                "events": journal_events(read.entries)[:40]}
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


def pfw_link(src: Sources, health: dict[str, Any], entries: int | None) -> dict[str, Any]:
    """How far the website's copy has got, from the router's own cursor and its account of the last attempts."""
    sync = health.get("pfw_sync") or {}
    cursor = core_sync.CursorStore(src.state_dir / core_sync.STATE_FILE).load()
    error = str(sync.get("last_error") or "")
    blocked = "SSL" in error or "ConnectError" in error or "ConnectTimeout" in error
    return {"known": bool(sync), "enabled": bool(sync.get("enabled")), "last_success_at": sync.get("last_success_at"),
            "failures": sync.get("consecutive_failures", 0), "last_error": error or None, "sent": cursor.next_index,
            "waiting": max(entries - cursor.next_index, 0) if entries is not None else None,
            "never_reached": bool(error) and blocked}


# --- the nightly jobs --------------------------------------------------------------------------------------------------------

_STAMP = re.compile(r"^(\d{4}-\d{2}-\d{2}) (\d{2}):(\d{2}):\d{2},\d+ ")


def job_nights(log: str) -> dict[date, str]:
    """What each date's runs came to, from the job's own log: ``ok`` if any of them finished, else ``failed``, else
    ``skipped``. A traceback carries no time of its own and belongs to the last dated line above it; a run that stops
    without saying how it ended did not finish."""
    seen: dict[date, set[str]] = {}
    current: set[str] | None = None
    for line in log.splitlines():
        stamp = _STAMP.match(line)
        if stamp:
            current = seen.setdefault(date.fromisoformat(stamp.group(1)), set())
        if current is None:
            continue
        if '"http_status": 200' in line or "daily values written" in line:
            current.add("ok")
        elif '"status": "skipped"' in line:
            current.add("skipped")
    return {day: "ok" if "ok" in ends else "skipped" if "skipped" in ends else "failed" for day, ends in seen.items()}


def catches_up(src: Sources) -> bool:
    """Whether the planner also runs when this machine starts, so a night it was off is made up for."""
    try:
        with (src.agents_dir / "com.pfw.core-allocator.plist").open("rb") as handle:
            return bool(plistlib.load(handle).get("RunAtLoad"))
    except (OSError, ValueError, plistlib.InvalidFileException):
        return False


def nightly(src: Sources, sessions: set[date] | None) -> dict[str, Any]:
    """The last four weeks of nights. The run at 00:30 decides on the New York session that has just closed; a night
    whose session traded but whose log is silent is a night this machine was off or asleep."""
    now = src.now()
    out: dict[str, Any] = {}
    for name, at in (("allocator", ALLOCATOR_AT), ("shadow", SHADOW_AT)):
        try:
            text = (src.log_dir / f"pfw-core-{name}.log").read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        ran = job_nights(text)
        rows = []
        for back in range(NIGHTS - 1, -1, -1):
            night = now.date() - timedelta(days=back)
            due = datetime.combine(night, at, now.tzinfo)
            if due > now:
                continue
            session = due.astimezone(NEW_YORK).date()
            if sessions is not None and session not in sessions:
                state = "no session"
            else:
                state = ran.get(night, "missed")
                state = "missed" if state == "skipped" else state     # it started too late for that session
            rows.append({"night": night.isoformat(), "session": session.isoformat(), "state": state})
        out[name] = rows
    return out


# --- the shadow portfolios ----------------------------------------------------------------------------------------------------

def shadow_days(src: Sources) -> dict[str, Any]:
    try:
        with (src.shadow_dir / "shadow-days.csv").open(encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))
        return {"days": rows, "last": rows[-1]["date"] if rows else None}
    except (OSError, KeyError) as exc:
        return _error(exc)


# --- the account and the decision ------------------------------------------------------------------------------------------------

async def account(src: Sources) -> dict[str, Any]:
    if src.broker is None:
        return {"error": "no core Alpaca keys in .env"}
    read, positions = await asyncio.gather(src.broker.account(), src.broker.positions())
    equity, cash = Decimal(str(read["equity"])), Decimal(str(read["cash"]))
    held = {p["symbol"]: p for p in positions}
    rows = []
    for symbol in sorted(set(src.policy.mix) | set(held)):
        value = Decimal(str((held.get(symbol) or {}).get("market_value") or 0))
        now, target = (value / equity if equity > 0 else Decimal(0)), src.policy.mix.get(symbol, Decimal(0))
        rows.append({"symbol": symbol, "value": f"{value:.2f}", "weight": float(now), "target": float(target),
                     "gap": float(now - target)})
    last = Decimal(str(read.get("last_equity") or equity))
    return {"equity": f"{equity:.2f}", "cash": f"{cash:.2f}", "day_change": f"{equity - last:.2f}", "holdings": rows}


def next_rebalance(policy: tier0_core.CorePolicy, sessions: list[date], after: date) -> dict[str, str] | None:
    """The next close the policy's rule will look at, and the session it would trade: the first pair of consecutive
    sessions the shared rule says it checks."""
    for session, following in zip(sessions, sessions[1:], strict=False):
        if session > after and policy.rule.checked(core_alloc.period_ends(session, following)):
            opens = datetime.combine(following, tier0_core.SUBMIT_FROM, NEW_YORK)
            until = datetime.combine(following, tier0_core.SUBMIT_UNTIL, NEW_YORK)
            decide = datetime.combine(session, tier0_core.DECIDE_AFTER, NEW_YORK)
            return {"decided_on": session.isoformat(), "trades_on": following.isoformat(),
                    "decide_at": decide.isoformat(), "opens_at": opens.isoformat(), "until": until.isoformat()}
    return None


async def decision(src: Sources) -> dict[str, Any]:
    """The latest published close, what ``decide`` makes of it, and why; plus when the rule looks next."""
    if src.broker is None:
        return {"error": "no core Alpaca keys in .env"}
    now = src.now()
    today = now.astimezone(NEW_YORK).date()
    calendar = await src.broker.calendar((today - timedelta(days=NIGHTS + 7)).isoformat(), (today + timedelta(days=130)).isoformat())
    sessions = sorted(date.fromisoformat(s["date"]) for s in calendar)
    last = core_paper.last_published(sessions, now)
    if last is None:
        return {"error": "no close has been published yet"}
    try:
        state = json.loads((src.state_dir / "core-plan-state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    snap = await core_paper.read_snapshot(src.broker, src.policy, last, forced=bool(state.get("forced")),
                                          targets={s: Decimal(w) for s, w in (state.get("targets") or {}).items()})
    plan = core_paper.decide(src.policy, snap)
    value = snap.cash + sum((q * snap.closes[s] for s, q in snap.qty.items()), Decimal(0))
    return {"session": last.isoformat(), "would_plan": plan is not None, "why": core_explain.explain(src.policy, snap, plan),
            "value_at_close": f"{value:.2f}", "next": next_rebalance(src.policy, sessions, last),
            "sessions": [s.isoformat() for s in sessions]}


# --- all of it ----------------------------------------------------------------------------------------------------------------------

async def collect(src: Sources) -> dict[str, Any]:
    async def guarded(key: str, seconds: float, make: Callable[[Sources], Awaitable[dict[str, Any]]]) -> dict[str, Any]:
        try:
            return await src.cached(key, seconds, lambda: make(src))
        except Exception as exc:  # noqa: BLE001 - one source down must not take the page down
            return _error(exc)

    health = await router_health(src)
    acct = await guarded("account", ACCOUNT_SECONDS, account)
    choice = dict(await guarded("decision", DECISION_SECONDS, decision))
    sessions = choice.pop("sessions", None)
    book = journal(src)
    shadow = shadow_days(src)
    return {"now": src.now().isoformat(), "router": health, "account": acct, "decision": choice, "journal": book,
            "pfw": pfw_link(src, health, book.get("entries")),
            "nights": nightly(src, {date.fromisoformat(s) for s in sessions} if sessions else None), "shadow": shadow,
            "catches_up": catches_up(src)}

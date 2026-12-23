"""The long-term core's Allocator (core design §8.4, system design §7.2): proposes, never trades.

Once per session, after the close (``tier0_core.DECIDE_AFTER``, 16:20 New York, from published bars):

1. ask the core router for the facts only it knows (was the last plan deferred? the last targets?);
2. read the core account and the session's closes with its own connection;
3. decide with ``core_paper.decide``, the backtest's ``core_alloc`` arithmetic;
4. sign the proposal (``CORE_PLAN_SECRET``) and send it. The router recomputes it independently and
   rejects any difference; this process has no way to place an order.

Run it once per session, after 16:20 New York, e.g. a Kubernetes CronJob. Running it more often is safe and useful on a
machine that is not always on: it always decides on the latest published close, sending the same decision twice changes
nothing, and a close whose trading window is over is skipped::

    python -m swarm.core_allocator               # the latest published close
    python -m swarm.core_allocator --session 2026-10-05
    python -m swarm.core_allocator --explain     # why the latest close does, or does not, make a plan; sends nothing

Every run also writes the reasoning to its log (``why: ...``), so each night's decision, and each night's no-plan,
can be read afterwards.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import time
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Final
from zoneinfo import ZoneInfo

import httpx

import core_explain
import core_paper
import tier0_core
import webhook
from risk_router.alpaca_async import AsyncAlpaca

logger = logging.getLogger("swarm.core_allocator")

NEW_YORK: Final[ZoneInfo] = ZoneInfo("America/New_York")
DEFAULT_POLICY: Final[Path] = Path(__file__).resolve().parent.parent / "policy" / "core.toml"


def signed_headers(body: bytes, secret: str) -> dict[str, str]:
    timestamp = str(int(time.time()))
    return {webhook.TIMESTAMP_HEADER: timestamp, webhook.SIGNATURE_HEADER: webhook.sign(body, timestamp, secret),
            "Content-Type": "application/json"}


def explanation(policy: tier0_core.CorePolicy, snap: core_paper.Snapshot, plan: Any) -> list[str]:
    """Why this decision, in sentences (``core_explain``). Never raises: an explanation is a convenience, and a bug in
    it must not stop a proposal."""
    try:
        return core_explain.explain(policy, snap, plan)
    except Exception as exc:  # noqa: BLE001
        logger.warning("could not explain the decision: %s: %s", type(exc).__name__, exc)
        return []


async def propose(alpaca: Any, http: httpx.AsyncClient, policy: tier0_core.CorePolicy, session: date,
                  secret: str, *, explain_only: bool = False) -> dict[str, Any]:
    """One decision for ``session``; returns the router's answer. With ``explain_only`` nothing is sent: it
    reads, decides and explains."""
    state = await http.get("/v1/core/state", headers=signed_headers(b"", secret))
    state.raise_for_status()
    facts = state.json()
    snap = await core_paper.read_snapshot(alpaca, policy, session, forced=bool(facts["forced"]),
                                          targets={s: Decimal(w) for s, w in facts["targets"].items()})
    plan = core_paper.decide(policy, snap)
    why = explanation(policy, snap, plan)
    if why and not explain_only:        # --explain prints it instead
        logger.info("why: %s", "\n".join(why))
    if explain_only:
        return {"http_status": 200, "explained": True, "plan": core_paper.plan_to_json(plan) if plan else None,
                "why": why}
    body = json.dumps({"session": session.isoformat(), "inputs": snap.digest(),
                       "plan": core_paper.plan_to_json(plan) if plan else None}, sort_keys=True).encode()
    response = await http.post("/v1/core/plans", content=body, headers=signed_headers(body, secret))
    answer = {"http_status": response.status_code, **(response.json() if response.content else {})}
    logger.info("session %s: %s", session, answer)
    return answer


async def run(alpaca: Any, http: httpx.AsyncClient, policy: tier0_core.CorePolicy, session: date,
              secret: str, *, explain_only: bool = False) -> int:
    """Decide and propose one session; the process's exit status. A weekend or a holiday is not an error, so a
    daily schedule can simply run this every day."""
    days = await alpaca.calendar(session.isoformat(), session.isoformat())
    if not any(date.fromisoformat(d["date"]) == session for d in days):
        print(json.dumps({"status": "skipped", "reason": f"{session} is not a trading session"}))
        return 0
    answer = await propose(alpaca, http, policy, session, secret, explain_only=explain_only)
    if explain_only:
        print("\n".join(answer["why"]) or "(no explanation)")
        return 0
    print(json.dumps(answer, indent=1, default=str))
    return 0 if answer["http_status"] == 200 else 1


async def last_session(alpaca: Any, now: datetime) -> date:
    """The latest close a decision can use right now. Not "today's": a machine that was off at the scheduled minute
    decides on the close it missed the next time it is on, which is how a quarter-end is not lost to one night."""
    today = now.astimezone(NEW_YORK).date()
    days = [date.fromisoformat(d["date"]) for d in await alpaca.calendar((today - timedelta(days=10)).isoformat(),
                                                                          today.isoformat())]
    last = core_paper.last_published(days, now)
    if last is None:
        raise SystemExit("no session close has been published in the last ten days")
    return last


async def window_passed(alpaca: Any, session: date, now: datetime) -> date | None:
    """The session a plan for ``session``'s close would trade at, if its submit window is already over; else None.
    Such a plan would be born expired: the journal would record an incident that is only a late start."""
    days = [date.fromisoformat(d["date"]) for d in await alpaca.calendar(session.isoformat(),
                                                                          (session + timedelta(days=10)).isoformat())]
    following = min((d for d in days if d > session), default=None)
    if following is None:
        return None                                      # read_snapshot reports the missing session itself
    return following if now > datetime.combine(following, tier0_core.SUBMIT_UNTIL, NEW_YORK) else None


async def wait_for_router(http: httpx.AsyncClient, *, tries: int = 13, pause: float = 10.0) -> None:
    """At login this and the router start together. Two minutes is ample; after that the caller's own request fails
    and says so."""
    for _ in range(tries - 1):
        try:
            await http.get("/health")
            return
        except httpx.TransportError:
            await asyncio.sleep(pause)


async def main_async(session: date | None, explain_only: bool = False, *, now: datetime | None = None) -> int:
    policy = tier0_core.load_policy(Path(os.getenv("CORE_POLICY_PATH", str(DEFAULT_POLICY))))
    problems = tier0_core.violations(policy)
    if problems:
        logger.error("policy outside the tier-0 limits, not proposing: %s", problems)
        return 2
    secret = os.environ["CORE_PLAN_SECRET"]
    router_url = os.environ["CORE_ROUTER_URL"]
    alpaca = AsyncAlpaca(os.environ["CORE_ALPACA_KEY_ID"], os.environ["CORE_ALPACA_SECRET_KEY"])
    try:
        async with httpx.AsyncClient(base_url=router_url, timeout=60.0) as http:
            now = now or datetime.now(UTC)
            chosen = session or await last_session(alpaca, now)
            if session is None and not explain_only:
                late = await window_passed(alpaca, chosen, now)
                if late is not None:
                    print(json.dumps({"status": "skipped", "reason": f"the {chosen} close would trade at the {late} open, "
                                      f"which has passed; the next decision is after {tier0_core.DECIDE_AFTER:%H:%M} New York"}))
                    return 0
            await wait_for_router(http)
            return await run(alpaca, http, policy, chosen, secret, explain_only=explain_only)
    except httpx.HTTPError as exc:
        # The router is down or unreachable: nothing was proposed. The schedule's next attempt can still make
        # the 09:20 window if it comes before the next morning; say plainly what failed.
        logger.error("could not reach the core router at %s: %s", router_url, exc)
        return 1
    finally:
        await alpaca.aclose()


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(prog="python -m swarm.core_allocator", description=__doc__.split("\n\n")[0])
    parser.add_argument("--session", type=date.fromisoformat, default=None)
    parser.add_argument("--explain", action="store_true",
                        help="read, decide and say why, for the latest published close; propose nothing")
    args = parser.parse_args(argv)
    return asyncio.run(main_async(args.session, args.explain))


if __name__ == "__main__":
    sys.exit(main())

"""The planner on a machine that is not always on: whenever it runs, it decides on the latest published close whose
trading window is still ahead. Before this, a run at any minute but the scheduled one gave up ("too early"), and the
nights after 2026-12-31 are a holiday and a weekend, so one missed night would have lost the quarter's rebalance."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from test_core_paper import SESSIONS, Clock, policy_file, proposal
from test_core_rebalance_rehearsal import the_real_account, the_real_router
from test_core_resilience import QUARTER_END

from swarm import core_allocator

ISTANBUL = timezone(timedelta(hours=3))


@pytest.fixture(autouse=True)
def the_winter_calendar() -> Iterator[None]:
    backup = list(SESSIONS)
    SESSIONS[:] = QUARTER_END
    yield
    SESSIONS[:] = backup


def istanbul(*at: int) -> datetime:
    return datetime(*at, tzinfo=ISTANBUL).astimezone(UTC)  # type: ignore[misc]


@pytest.fixture
def run_at(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """``main_async`` at a given moment; returns the session it proposed for, or None if it proposed nothing."""
    asked: list[date] = []

    class Alpaca:
        def __init__(self, *_: Any) -> None:
            self.calendar = the_real_account().calendar

        async def aclose(self) -> None: ...

    async def record(alpaca: Any, http: Any, policy: Any, session: date, secret: str, **_: Any) -> dict[str, Any]:
        asked.append(session)
        return {"http_status": 200}

    async def ready(http: Any, **_: Any) -> None: ...

    monkeypatch.setattr(core_allocator, "AsyncAlpaca", Alpaca)
    monkeypatch.setattr(core_allocator, "propose", record)
    monkeypatch.setattr(core_allocator, "wait_for_router", ready)
    for name in ("CORE_PLAN_SECRET", "CORE_ALPACA_KEY_ID", "CORE_ALPACA_SECRET_KEY"):
        monkeypatch.setenv(name, "x")
    monkeypatch.setenv("CORE_ROUTER_URL", "http://router")
    monkeypatch.setenv("CORE_POLICY_PATH", str(policy_file(tmp_path)))

    async def go(moment: datetime, **kw: Any) -> date | None:
        asked.clear()
        assert await core_allocator.main_async(kw.pop("session", None), now=moment, **kw) == 0
        return asked[0] if asked else None
    return go


@pytest.mark.asyncio
@pytest.mark.parametrize("moment", [
    istanbul(2027, 1, 1, 0, 30),       # the scheduled run
    istanbul(2027, 1, 1, 12, 0),       # switched on at noon on the holiday
    istanbul(2027, 1, 3, 22, 0),       # not until Sunday evening
    istanbul(2027, 1, 4, 17, 15),      # five minutes before the window
])
async def test_the_quarters_last_close_is_decided_whenever_the_mac_comes_on(run_at: Any, moment: datetime) -> None:
    assert await run_at(moment) == date(2026, 12, 31)


@pytest.mark.asyncio
async def test_a_start_after_the_window_proposes_nothing_rather_than_a_plan_born_expired(run_at: Any, capsys: Any) -> None:
    assert await run_at(istanbul(2027, 1, 4, 17, 28)) is None
    assert "has passed" in capsys.readouterr().out
    assert await run_at(istanbul(2027, 1, 5, 0, 30)) == date(2027, 1, 4), "the next close is decided as usual"


@pytest.mark.asyncio
async def test_a_session_asked_for_by_name_is_still_obeyed(run_at: Any) -> None:
    assert await run_at(istanbul(2027, 1, 4, 18, 0), session=date(2026, 12, 31)) == date(2026, 12, 31)


@pytest.mark.asyncio
async def test_the_real_router_accepts_a_plan_that_is_two_days_late_and_trades_it(tmp_path: Path) -> None:
    broker, clock = the_real_account(), Clock(istanbul(2027, 1, 2, 12, 0))
    router = the_real_router(tmp_path, broker, clock)
    late = await router.receive_plan(await proposal(router, "2026-12-31"))
    assert (late["status"], late["execute_on"]) == ("approved", "2027-01-04")
    again = await router.receive_plan(await proposal(router, "2026-12-31"))      # the Mac is switched on again on Sunday
    assert again == late
    clock.set("2027-01-04", 9, 22)
    await router.tick()
    assert broker.submitted and all(o["side"] == "sell" for o in broker.submitted)


@pytest.mark.asyncio
async def test_at_login_it_waits_for_the_router_to_come_up() -> None:
    tries = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal tries
        tries += 1
        if tries < 3:
            raise httpx.ConnectError("refused")
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://router") as http:
        await core_allocator.wait_for_router(http, pause=0)
        assert tries == 3
        tries = -100
        await core_allocator.wait_for_router(http, tries=4, pause=0)      # it gives up quietly; the caller then fails aloud
        assert tries == -97

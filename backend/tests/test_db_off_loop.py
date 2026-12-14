"""Background work never waits on the database on the event loop.

A blocking database call made on the loop freezes every request and task while it
waits (a full connection pool, a row lock, SQLite's busy wait), ``/healthz/live``
included. These tests record every SQL statement and fail if one runs in a thread
whose event loop is running.
"""

import asyncio
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import Engine, event
from sqlalchemy.orm import Session

from app.alerts import selfcheck
from app.alerts.selfcheck import SelfMonitor, Watchdog
from app.collectors.hub import EventHub
from app.core.db import make_session_factory
from app.live.rates import LiveRates
from tests import test_alerts
from tests.collectors.test_metrics_endpoint import auth, build
from tests.test_alert_evaluator_states import World
from tests.test_alerts import FakeProm
from tests.test_delivery import (
    Clock,
    FakeNetwork,
    FakeTelegram,
    add_channel,
    clock,
    make_dispatcher,
    network,
    public_test_net,
    tg,
)
from tests.test_delivery import queue as queue_message
from tests.test_live_rates import setup

# Fixtures of the modules the harnesses come from.
db, prom = test_alerts.db, test_alerts.prom
__all__ = ["clock", "network", "public_test_net", "setup", "tg"]


class SqlLog:
    def __init__(self) -> None:
        self.on_loop: list[str] = []
        self.off_loop = 0


@contextmanager
def watch_sql(engine: Engine) -> Iterator[SqlLog]:
    """Record where each statement runs: on a thread with a running event loop, or not."""
    log = SqlLog()

    def record(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            log.off_loop += 1
        else:
            log.on_loop.append(statement.split()[0])

    event.listen(engine, "before_cursor_execute", record)
    try:
        yield log
    finally:
        event.remove(engine, "before_cursor_execute", record)


async def test_evaluator_ticks_use_the_database_off_the_loop(
    engine: Engine, db: Session, prom: FakeProm
) -> None:
    w = World(engine, db, prom)
    with watch_sql(engine) as sql:
        w.value(90)
        await w.tick()  # fires: event + FIRING message
        w.value(None)
        for _ in range(16):  # stale, NO DATA, its message
            await w.tick(30, polled=False)
        w.value(70)
        await w.tick(60)
        await w.tick(60)  # resolves: RESOLVED message
    assert sql.on_loop == []
    assert sql.off_loop > 0
    assert w.texts[0].startswith("FIRING") and w.texts[-1].startswith("RESOLVED")


async def test_delivery_uses_the_database_off_the_loop(
    engine: Engine, db: Session, network: FakeNetwork, tg: FakeTelegram, clock: Clock
) -> None:
    cid = add_channel(db)
    queue_message(db, clock, [cid], "FIRING: x")
    d = make_dispatcher(engine, network, clock)
    with watch_sql(engine) as sql:
        d.start()  # recovers, then claims, sends and records
        await tg.wait_for_calls(1)
        for _ in range(100):
            if d.pending == 0:
                break
            await d.refresh_pending()
            await asyncio.sleep(0.01)
        await d.stop()
    assert sql.on_loop == []
    assert d.pending == 0  # delivered


async def test_live_rates_read_the_dashboard_off_the_loop(
    engine: Engine,
    setup: tuple[LiveRates, EventHub, Clock, Session],
) -> None:
    rates = setup[0]
    with watch_sql(engine) as sql:
        await rates.tick_once()
    assert sql.on_loop == []
    assert sql.off_loop > 0


def test_metrics_scrape_counts_the_queue_off_the_loop(engine: Engine, db_url: str) -> None:
    with build(db_url) as client:
        app_engine: Engine = client.app.state.engine  # type: ignore[attr-defined]
        with watch_sql(app_engine) as sql:
            r = client.get("/metrics", headers=auth())
    assert r.status_code == 200
    assert "vantage_alert_notifications_pending" in r.text
    assert sql.on_loop == []


async def test_publish_from_a_worker_thread_reaches_subscribers_on_the_loop() -> None:
    hub = EventHub()
    sub = hub.subscribe()
    assert sub is not None
    worker = threading.Thread(target=hub.publish, args=({"type": "refresh"},))
    worker.start()
    worker.join()
    assert await asyncio.wait_for(sub.queue.get(), 1) == {"type": "refresh"}


async def test_watchdog_restarts_even_when_the_alert_write_hangs(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(selfcheck, "WRITE_TIMEOUT_SECONDS", 0.05)
    release = threading.Event()

    class Stuck(SelfMonitor):
        def open_alert(self, *args: Any, **kwargs: Any) -> bool:
            release.wait(5)  # the database doesn't answer
            return False

    monitor = Stuck(session_factory=make_session_factory(engine), hub=EventHub(), interval=1)
    restarts = 0

    async def restart() -> None:
        nonlocal restarts
        restarts += 1

    dog = Watchdog(monitor, restart)
    monitor.evaluator_started(monitor.clock() - timedelta(seconds=60))
    beat = asyncio.create_task(asyncio.sleep(0.01))  # the loop keeps running meanwhile
    try:
        with pytest.raises(TimeoutError):
            await dog.check()
        assert beat.done()
        assert restarts == 1
        assert monitor.stalled_at is not None
    finally:
        release.set()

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
from sqlalchemy import Engine, event, select
from sqlalchemy.orm import Session

from app.alerts import selfcheck
from app.alerts.key_monitor import KeyMonitor
from app.alerts.selfcheck import SelfMonitor, Watchdog
from app.collectors.hub import EventHub
from app.core.crypto import SecretBox
from app.core.db import make_session_factory
from app.live.rates import LiveRates
from app.models import AlertEvent, AlertState, NotificationStatus, SystemKind
from tests import test_alerts
from tests.collectors.test_metrics_endpoint import auth, build
from tests.conftest import TEST_MASTER_KEY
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
    one,
    public_test_net,
    tg,
)
from tests.test_delivery import queue as queue_message
from tests.test_key_check import OTHER_KEY, mismatched
from tests.test_live_rates import setup

# Fixtures of the modules the harnesses come from.
db, prom = test_alerts.db, test_alerts.prom
__all__ = ["clock", "mismatched", "network", "public_test_net", "setup", "tg"]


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


async def test_a_stop_keeps_the_record_of_a_sent_message(
    engine: Engine, db: Session, network: FakeNetwork, tg: FakeTelegram, clock: Clock
) -> None:
    """Its bookkeeping queued behind another database call when the dispatcher stops:
    it still runs, so the message isn't sent again after the restart."""
    cid = add_channel(db)
    queue_message(db, clock, [cid], "FIRING: x")
    d = make_dispatcher(engine, network, clock)
    claims = await d._worker().run(d._claim, 1)
    gate = threading.Event()
    busy = asyncio.ensure_future(d._worker().run(gate.wait, 5))  # the thread is busy
    send = asyncio.create_task(d._send(claims[0]))
    await tg.wait_for_calls(1)
    await asyncio.sleep(0.05)  # sent; its bookkeeping waits behind `busy`
    send.cancel()  # what stop() does
    await asyncio.gather(send, return_exceptions=True)
    gate.set()
    await busy
    await d._worker().run(lambda: None)  # everything queued before has run
    db.expire_all()
    assert one(db).status == NotificationStatus.DELIVERED


async def test_evaluator_stop_forgets_open_alerts(
    engine: Engine, db: Session, prom: FakeProm
) -> None:
    """A stopped tick may have stored a change without updating memory: after a stop,
    open alerts are read again from the database."""
    w = World(engine, db, prom)
    w.value(90)
    await w.tick()
    assert w.ev._open  # firing, in memory
    await w.ev.stop()
    assert w.ev._open == {}


async def test_key_mismatch_alert_is_written_again_after_a_failed_write(
    engine: Engine, mismatched: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions = make_session_factory(engine)
    monitor = SelfMonitor(session_factory=sessions, hub=EventHub())
    real = monitor.open_alert
    fails = [True]

    def flaky(*args: Any, **kwargs: Any) -> bool:
        if fails.pop(0) if fails else False:
            raise TimeoutError  # the first write doesn't finish
        return real(*args, **kwargs)

    monkeypatch.setattr(monitor, "open_alert", flaky)

    async def nothing() -> None:
        return None

    keys = KeyMonitor(
        session_factory=sessions,
        secret_box=SecretBox(TEST_MASTER_KEY),
        monitor=monitor,
        pause=nothing,
        resume=nothing,
    )
    with pytest.raises(TimeoutError):
        await keys.check()
    assert not await keys.check()  # tried again
    with sessions() as session:
        (stored,) = session.scalars(select(AlertEvent))
        assert stored.system_kind == SystemKind.KEY_MISMATCH


@pytest.mark.parametrize("kind", [SystemKind.EVALUATOR_STALLED, SystemKind.KEY_MISMATCH])
@pytest.mark.parametrize("late_resolve", [False, True], ids=["late-open", "late-resolve"])
async def test_system_alert_writes_cannot_overtake_a_timed_out_write(
    engine: Engine,
    mismatched: int,
    monkeypatch: pytest.MonkeyPatch,
    kind: SystemKind,
    late_resolve: bool,
) -> None:
    sessions = make_session_factory(engine)
    now = selfcheck.utcnow()
    monitor = SelfMonitor(session_factory=sessions, hub=EventHub(), interval=1, clock=lambda: now)
    monitor.evaluator_started(now - timedelta(seconds=60))
    release = threading.Event()
    method = "resolve_alert" if late_resolve else "open_alert"
    real = getattr(monitor, method)

    def delayed(*args: Any, **kwargs: Any) -> bool:
        assert release.wait(10)
        return bool(real(*args, **kwargs))

    monkeypatch.setattr(monitor, method, delayed)
    restarts = 0

    async def restart() -> None:
        nonlocal restarts
        restarts += 1

    async def nothing() -> None:
        pass

    dog = Watchdog(monitor, restart)
    keys = KeyMonitor(
        session_factory=sessions,
        secret_box=SecretBox(TEST_MASTER_KEY),
        monitor=monitor,
        pause=nothing,
        resume=nothing,
    )
    check = dog.check if kind == SystemKind.EVALUATOR_STALLED else keys.check

    def recover() -> None:
        nonlocal now
        now += timedelta(seconds=1)
        monitor.tick_finished(now)
        monkeypatch.setattr(keys, "_box", SecretBox(OTHER_KEY))

    if late_resolve:
        await check()
        recover()
    monkeypatch.setattr(selfcheck, "WRITE_TIMEOUT_SECONDS", 0.1)
    try:
        with pytest.raises(TimeoutError):
            await check()
        if late_resolve:
            now += timedelta(seconds=60)
            monkeypatch.setattr(keys, "_box", SecretBox(TEST_MASTER_KEY))
        else:
            recover()
        # The condition changed, but the previous write has not reached the database.
        with pytest.raises(TimeoutError):
            await check()
    finally:
        release.set()
    monkeypatch.setattr(selfcheck, "WRITE_TIMEOUT_SECONDS", 5)
    await check()
    if kind == SystemKind.EVALUATOR_STALLED:
        assert restarts == (2 if late_resolve else 1)
    with sessions() as session:
        states = session.scalars(
            select(AlertEvent.state).where(AlertEvent.system_kind == kind).order_by(AlertEvent.id)
        ).all()
        expected = [AlertState.RESOLVED]
        if late_resolve:
            expected.append(AlertState.FIRING)
        assert list(states) == expected

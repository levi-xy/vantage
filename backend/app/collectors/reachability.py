"""Does a device's host answer ping? (maintainer-approved 2026-12-30)

Asked when a device's own connection fails, so its status can say whether the device is
on (the service, port or credentials fail) or off or cut off:

- polled devices: at the end of a failed poll cycle (``scheduler.PollScheduler``);
- scraped devices: when Prometheus' ``up`` for one of their targets is 0
  (:class:`ScrapeReachability`).

The first configured host (a ``host`` / ``*_host`` field, or a ``url`` / ``*_url`` field's
host) gets at most :data:`REACH_PACKETS` echo requests through the guarded ping client,
cut off after :data:`REACH_TOTAL_SECONDS`. Only hosts an admin configured are pinged.
"""

import asyncio
import logging
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool

from app.collectors.store import INSTANCE_ID, MetricsStore, standard_labels
from app.core.net_guard import PING_INTERVAL, GuardedPingClient, NetGuardError, PingError
from app.integrations import instance_config as ic
from app.integrations.base import Integration
from app.integrations.registry import Registry
from app.models import Instance
from app.query.proxy import PrometheusClient, QueryError, QueryRequest

log = logging.getLogger(__name__)

REACH_PACKETS = 2
REACH_REPLY_TIMEOUT = 1.0
REACH_TOTAL_SECONDS = 4.0
# Integrations that ping the host themselves: a second ping would say nothing new.
REACH_SKIP_TYPES = frozenset({"ping_check"})

# Scraped devices: how often Prometheus' up is read, how long that query may take, and
# how many devices are pinged at once.
SCRAPE_CHECK_SECONDS = 60.0
SCRAPE_QUERY_TIMEOUT = 10.0
SCRAPE_CONCURRENCY = 16
# The lowest up per device: 0 when any of its targets failed its last scrape.
UP_QUERY = f'min by ({INSTANCE_ID}) (up{{{INSTANCE_ID}!=""}})'
MAX_UP_SERIES = 10_000


async def ping_host(
    guards: ic.NetGuardFactory,
    cls: type[Integration],
    type_id: str,
    config: Mapping[str, Any],
) -> bool | None:
    """Whether the device's host answered ping. ``None`` when it wasn't checked (an
    integration that pings itself, no host in the config, the guard or ICMP refusing, or
    no packet sent because resolving the host used up the time). Never raises (except on
    cancellation)."""
    if type_id in REACH_SKIP_TYPES:
        return None
    try:
        hosts = ic.configured_hosts(config)
    except ic.HostCheckError:
        return None
    if not hosts:
        return None
    _, host, _, _ = hosts[0]
    try:
        client = GuardedPingClient(
            guards(cls),
            host,
            count=REACH_PACKETS,
            interval=PING_INTERVAL,
            reply_timeout=REACH_REPLY_TIMEOUT,
            total_timeout=REACH_TOTAL_SECONDS,
        )
        result = await client.ping()
    except (NetGuardError, PingError):
        return None
    except Exception:  # last line of defence: the check only adds information
        log.debug("reachability check of a %s host failed", type_id, exc_info=True)
        return None
    if result.sent == 0:
        return None  # the deadline left no time for a packet: nothing was learned
    return result.received > 0


@dataclass(frozen=True)
class _Scraped:
    instance_id: uuid.UUID
    cls: type[Integration]
    type_id: str
    labels: dict[str, str]
    config: dict[str, Any]


class ScrapeReachability:
    """Every minute: read ``up`` per scraped device from Prometheus and ping the hosts of
    those with a failing target. The answers go into the store (status ``reachable`` and
    ``vantage_instance_reachable``); a device whose targets are all up, or that Prometheus
    has no ``up`` for, has none. When Prometheus can't answer, every answer is dropped:
    nothing is known about the scrapes then."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        registry: Registry,
        net_guard_factory: ic.NetGuardFactory,
        prometheus: PrometheusClient,
        store: MetricsStore,
        interval_seconds: float = SCRAPE_CHECK_SECONDS,
        polls: Callable[[type[Integration]], bool],
    ) -> None:
        self._session_factory = session_factory
        self._registry = registry
        self._guards = net_guard_factory
        self._prometheus = prometheus
        self._store = store
        self._interval = interval_seconds
        self._polls = polls
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name="vantage-scrape-reachability")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _loop(self) -> None:
        # The first round waits one interval too: right after a start Prometheus may not
        # have scraped anything yet.
        while True:
            await asyncio.sleep(self._interval)
            try:
                await self.check()
            except Exception as exc:  # check() doesn't raise; keep the loop alive anyway
                log.warning("scraped-device reachability check failed (%s)", type(exc).__name__)

    def _load(self) -> list[_Scraped]:
        with self._session_factory() as db:
            rows: Sequence[Instance] = db.scalars(
                select(Instance).where(Instance.enabled.is_(True))
            ).all()
            found: list[_Scraped] = []
            for row in rows:
                cls = self._registry.get(row.type_id)
                if cls is None or self._polls(cls):
                    continue
                labels = standard_labels(
                    instance_id=row.id, name=row.name, type_id=row.type_id, site=row.site
                )
                found.append(_Scraped(row.id, cls, row.type_id, labels, dict(row.config)))
            return found

    async def _up(self) -> dict[uuid.UUID, float] | None:
        """The lowest ``up`` per device, or None when Prometheus can't answer."""
        try:
            async with asyncio.timeout(SCRAPE_QUERY_TIMEOUT):
                result = await self._prometheus.query(
                    QueryRequest(query=UP_QUERY), max_series=MAX_UP_SERIES
                )
        except (TimeoutError, QueryError):
            return None
        except Exception as exc:
            log.debug("up query failed (%s)", type(exc).__name__)
            return None
        up: dict[uuid.UUID, float] = {}
        for series in result.series:
            try:
                up[uuid.UUID(series.labels[INSTANCE_ID])] = float(series.values[-1][1])
            except (KeyError, IndexError, ValueError):
                continue
        return up

    async def check(self) -> None:
        """One round. Never raises (except on cancellation)."""
        try:
            devices = await run_in_threadpool(self._load)
        except Exception as exc:
            log.warning("scraped devices not loaded (%s)", type(exc).__name__)
            return
        up = await self._up()
        answers: dict[uuid.UUID, tuple[dict[str, str], bool]] = {}
        if up is not None:
            gate = asyncio.Semaphore(SCRAPE_CONCURRENCY)

            async def one(device: _Scraped) -> None:
                async with gate:
                    reachable = await ping_host(
                        self._guards, device.cls, device.type_id, device.config
                    )
                if reachable is not None:
                    answers[device.instance_id] = (device.labels, reachable)

            async with asyncio.TaskGroup() as tasks:
                for device in devices:
                    if up.get(device.instance_id, 1.0) == 0.0:
                        tasks.create_task(one(device))
        self._store.set_scrape_reachability(answers)

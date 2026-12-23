"""Current device readings. Neither device I/O nor caller-supplied PromQL."""

import math
from collections import defaultdict
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from fastapi import HTTPException, Request
from pydantic import BaseModel

from app.alerts.evaluator import SCRAPE_INTERVAL_SECONDS, freshness_window
from app.api.instances import StoreDep
from app.api.query import PrometheusDep, QueryGateDep
from app.collectors.scheduler import PollScheduler
from app.collectors.store import INSTANCE_ID, UP
from app.core.db import utcnow
from app.query.proxy import QueryError, QueryRequest, Series

_SCRAPE_WINDOW = int(freshness_window(SCRAPE_INTERVAL_SECONDS))
# Only these exporter names may cross the boundary, never arbitrary series names,
# addresses, labels, warnings or upstream errors.
_EXPORTER_METRICS = {
    "linux_host": ("node_load1", "node_memory_MemAvailable_bytes", "node_memory_MemTotal_bytes"),
    "pfsense": ("pf_entries", "mem_used_percent"),
    "cloudflared": ("cloudflared_tunnel_ha_connections",),
    "smart_exporter": ("smartctl_device_temperature", "smartctl_device_smart_status"),
}


class Device(BaseModel):
    id: UUID
    name: str
    type_id: str
    site: str | None
    enabled: bool
    status: Literal["online", "offline", "unknown"] = "unknown"
    checked_at: datetime | None = None
    last_success_at: datetime | None = None


class Metric(BaseModel):
    name: str
    value: float


class DeviceMetrics(BaseModel):
    id: UUID
    checked_at: datetime | None
    metrics: list[Metric]


def _scrape_status(device: Device, series: list[Series], now: float) -> None:
    for item in series:
        if item.labels.get("__name__") != "up":
            continue
        for ts, value in item.values:
            if not 0 <= now - ts < _SCRAPE_WINDOW or value not in ("0", "1"):
                continue
            at = datetime.fromtimestamp(ts, UTC)
            if device.checked_at is None or at > device.checked_at:
                device.checked_at = at
                device.status = "online" if value == "1" else "offline"
            if value == "1" and (device.last_success_at is None or at > device.last_success_at):
                device.last_success_at = at


def _exporter_metrics(device: Device, series: list[Series]) -> list[Metric]:
    """Only values from the same scrape as up. Never guess which disk a value means."""
    if device.checked_at is None:
        return []
    metrics = [Metric(name="up", value=float(device.status == "online"))]
    if device.status != "online":
        return metrics
    values: dict[str, list[float]] = defaultdict(list)
    for item in series:
        name = item.labels.get("__name__", "")
        if name not in _EXPORTER_METRICS[device.type_id] or not item.values:
            continue
        # The same SMART family also reports operating limits.
        if (
            name == "smartctl_device_temperature"
            and item.labels.get("temperature_type") != "current"
        ):
            continue
        ts, raw = item.values[-1]
        if ts != device.checked_at.timestamp():
            continue
        try:
            value = float(raw)
        except ValueError:
            continue
        if math.isfinite(value):
            values[name].append(value)
    for name, points in sorted(values.items()):
        if name == "smartctl_device_temperature":
            metrics.append(Metric(name=f"{name}_max", value=max(points)))
        elif name == "smartctl_device_smart_status":
            metrics.append(Metric(name=f"{name}_min", value=min(points)))
        elif len(points) == 1:
            metrics.append(Metric(name=name, value=points[0]))
    return metrics


class Readings:
    def __init__(
        self, request: Request, store: StoreDep, prometheus: PrometheusDep, gate: QueryGateDep
    ) -> None:
        self.poller: PollScheduler = request.app.state.poller
        self.store = store
        self.prometheus = prometheus
        self.gate = gate

    async def _scrapes(
        self, token_id: str, devices: list[Device], metrics: bool
    ) -> dict[str, list[Series]]:
        # A short range selector returns actual scrape timestamps. An instant vector
        # would give us the query time, even for a target that stopped reporting.
        matcher = f'{INSTANCE_ID}!=""'
        names = ["up"]
        if len(devices) == 1:
            matcher = f'{INSTANCE_ID}="{devices[0].id}"'
            if metrics:
                names.extend(_EXPORTER_METRICS[devices[0].type_id])
        query = f'{{__name__=~"{"|".join(names)}",{matcher}}}[{_SCRAPE_WINDOW}s]'
        key = f"external:{token_id}"
        if not self.gate.acquire(key):
            raise HTTPException(429, "too many queries in progress", headers={"Retry-After": "1"})
        try:
            result = await self.prometheus.query(QueryRequest(query=query))
        except QueryError:
            return {}
        finally:
            self.gate.release(key)
        grouped: dict[str, list[Series]] = defaultdict(list)
        for item in result.series:
            grouped[item.labels.get(INSTANCE_ID, "")].append(item)
        return grouped

    async def populate(
        self, token_id: str, devices: list[Device], *, metrics: bool = False
    ) -> list[Metric]:
        """Fill health for a batch, optionally including readings for a single device."""
        scraped = [d for d in devices if d.enabled and d.type_id in _EXPORTER_METRICS]
        series = await self._scrapes(token_id, scraped, metrics) if scraped else {}
        now = utcnow().timestamp()
        for device in scraped:
            items = series.get(str(device.id), [])
            _scrape_status(device, items, now)
            if metrics:
                return _exporter_metrics(device, items)
        for device in devices:
            if not device.enabled:
                continue
            status = self.store.status(device.id)
            if status is None:
                continue
            interval = self.poller.interval_for_type(device.type_id)
            if interval is None:
                continue
            device.checked_at = status.checked_at
            device.last_success_at = status.last_success_at
            window = freshness_window(interval)
            if status.checked_at is None or not 0 <= now - status.checked_at.timestamp() < window:
                continue
            if status.state == "down":
                device.status = "offline"
            elif (
                status.state == "up"
                and status.last_success_at is not None
                and 0 <= now - status.last_success_at.timestamp() < window
            ):
                device.status = "online"
            if metrics and device.status != "unknown":
                return self._polled_metrics(device)
        return []

    def _polled_metrics(self, device: Device) -> list[Metric]:
        metrics = [Metric(name=UP, value=float(device.status == "online"))]
        if device.status != "online":
            return metrics
        for sample in self.store.samples(device.id):
            if sample.labels or not math.isfinite(sample.value):
                continue
            name = sample.name
            if sample.type == "counter" and not name.endswith("_total"):
                name += "_total"
            metrics.append(Metric(name=name, value=sample.value))
        return metrics

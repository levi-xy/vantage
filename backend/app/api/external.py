"""Read-only device and alert snapshots for scoped external API tokens."""

from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func, select

from app.api.api_tokens import require_scope
from app.api.deps import DbDep
from app.api.external_metrics import Device, DeviceMetrics, Readings
from app.core.db import utcnow
from app.models import OPEN_STATES, AlertEvent, AlertState, EventSource, Instance, SystemKind

router = APIRouter(prefix="/external")
ReadingsDep = Annotated[Readings, Depends()]
DevicesToken = Annotated[str, Depends(require_scope("devices"))]


class DeviceCounts(BaseModel):
    total: int
    online: int
    offline: int
    unknown: int


class AlertCounts(BaseModel):
    critical: int
    warning: int
    info: int


class Summary(BaseModel):
    status: Literal["critical", "warning", "unknown", "ok"]
    devices: DeviceCounts
    alerts: AlertCounts
    updated_at: datetime


class Site(Summary):
    name: str | None


class Alert(BaseModel):
    id: int
    device_id: UUID | None
    rule_name: str
    severity: str
    state: AlertState
    source: EventSource
    started_at: datetime


# Explicit projections: these routes never load config, ciphertext, tags, event
# labels, notification text or channel details. Finish each read transaction before
# awaiting Prometheus so an unavailable scraper cannot tie up the connection pool.
_INVENTORY = select(
    Instance.id, Instance.type_id, Instance.name, Instance.site, Instance.enabled
).order_by(Instance.name)


def _devices(db: DbDep) -> list[Device]:
    devices = [Device.model_validate(row) for row in db.execute(_INVENTORY).mappings()]
    db.commit()
    return devices


def _device(id: UUID, db: DbDep) -> Device:
    row = db.execute(_INVENTORY.where(Instance.id == id)).mappings().one_or_none()
    if row is None:
        raise HTTPException(404, "device not found")
    db.commit()
    return Device.model_validate(row)


@dataclass
class _OpenAlerts:
    by_severity: Counter[str] = field(default_factory=Counter)
    has_critical_issue: bool = False


def _counts(db: DbDep) -> dict[UUID | None, _OpenAlerts]:
    counts: dict[UUID | None, _OpenAlerts] = defaultdict(_OpenAlerts)
    columns = (
        AlertEvent.instance_id,
        AlertEvent.severity,
        AlertEvent.state,
        AlertEvent.source,
        AlertEvent.system_kind,
    )
    for device_id, severity, state, source, kind, n in db.execute(
        select(*columns, func.count()).where(AlertEvent.state.in_(OPEN_STATES)).group_by(*columns)
    ):
        alerts = counts[device_id]
        alerts.by_severity[severity] += n
        # As in problems.ts and health.ts, NO DATA always warns and system health
        # depends on the kind, even though every system event is stored as critical.
        if state == AlertState.FIRING and (
            (source == EventSource.RULE and severity == "critical")
            or (source == EventSource.SYSTEM and kind == SystemKind.KEY_MISMATCH)
        ):
            alerts.has_critical_issue = True
    db.commit()
    return counts


CountsDep = Annotated[dict[UUID | None, _OpenAlerts], Depends(_counts)]


def _summary(devices: list[Device], counts: Iterable[_OpenAlerts], now: datetime) -> Summary:
    totals = Counter(d.status for d in devices)
    alerts: Counter[str] = Counter()
    critical = False
    for group in counts:
        alerts.update(group.by_severity)
        critical |= group.has_critical_issue
    status: Literal["critical", "warning", "unknown", "ok"]
    if critical or totals["offline"]:
        status = "critical"
    elif alerts or any(d.enabled and d.status == "unknown" for d in devices):
        status = "warning"
    elif not totals["online"]:
        status = "unknown"
    else:
        status = "ok"
    return Summary(
        status=status,
        devices=DeviceCounts(
            total=len(devices),
            online=totals["online"],
            offline=totals["offline"],
            unknown=totals["unknown"],
        ),
        alerts=AlertCounts(
            critical=alerts["critical"], warning=alerts["warning"], info=alerts["info"]
        ),
        updated_at=now,
    )


@router.get("/status")
async def overall_status(
    token: Annotated[str, Depends(require_scope("status"))],
    readings: ReadingsDep,
    devices: Annotated[list[Device], Depends(_devices)],
    counts: CountsDep,
) -> Summary:
    await readings.populate(token, devices)
    return _summary(devices, counts.values(), utcnow())


@router.get("/devices")
async def list_devices(
    token: DevicesToken, readings: ReadingsDep, devices: Annotated[list[Device], Depends(_devices)]
) -> list[Device]:
    await readings.populate(token, devices)
    return devices


@router.get("/devices/{id}")
async def get_device(
    token: DevicesToken, readings: ReadingsDep, device: Annotated[Device, Depends(_device)]
) -> Device:
    await readings.populate(token, [device])
    return device


@router.get("/devices/{id}/metrics")
async def device_metrics(
    token: Annotated[str, Depends(require_scope("metrics"))],
    readings: ReadingsDep,
    device: Annotated[Device, Depends(_device)],
) -> DeviceMetrics:
    metrics = await readings.populate(token, [device], metrics=True)
    return DeviceMetrics(id=device.id, checked_at=device.checked_at, metrics=metrics)


@router.get("/alerts", dependencies=[Depends(require_scope("alerts"))])
def active_alerts(db: DbDep) -> list[Alert]:
    query = (
        select(
            AlertEvent.id,
            AlertEvent.instance_id.label("device_id"),
            AlertEvent.rule_name,
            AlertEvent.severity,
            AlertEvent.state,
            AlertEvent.source,
            AlertEvent.started_at,
        )
        .where(AlertEvent.state.in_(OPEN_STATES))
        .order_by(AlertEvent.started_at.desc(), AlertEvent.id.desc())
    )
    return [Alert.model_validate(row) for row in db.execute(query).mappings()]


@router.get("/sites")
async def list_sites(
    token: Annotated[str, Depends(require_scope("sites"))],
    readings: ReadingsDep,
    devices: Annotated[list[Device], Depends(_devices)],
    counts: CountsDep,
) -> list[Site]:
    await readings.populate(token, devices)
    groups: dict[str | None, list[Device]] = defaultdict(list)
    for device in devices:
        groups[device.site].append(device)
    now = utcnow()
    sites = []
    for name, members in sorted(groups.items(), key=lambda item: item[0] or ""):
        alerts = (counts[device.id] for device in members)
        sites.append(Site(name=name, **_summary(members, alerts, now).model_dump()))
    return sites

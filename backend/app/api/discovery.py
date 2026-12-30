"""Find devices on a network (maintainer-approved 2026-12-30): ``POST /discovery/scan``.

Admin only, started by hand from Add device. See app.core.network_scan for what is sent.
"""

import asyncio
import uuid
from typing import Annotated

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.api.deps import AdminDep, DbDep
from app.api.instances import GuardFactoryDep
from app.core import audit, network_scan
from app.core.net_guard import IcmpUnavailableError
from app.integrations import instance_config as ic
from app.integrations.builtin.ping_check.integration import PingCheck
from app.models import Instance

router = APIRouter()

TARGET_TYPE = "network_scan"
ICMP_UNAVAILABLE = {
    "detail": "this server may not send ping (ICMP): see the net.ipv4.ping_group_range "
    "sysctl in docs/OPERATIONS.md",
    "reason": "icmp_unavailable",
}


class ScanIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    network: Annotated[str, Field(min_length=1, max_length=64)]


class KnownInstance(BaseModel):
    id: uuid.UUID
    name: str


class FoundOut(BaseModel):
    address: str
    name: str | None
    rtt_ms: float
    instances: list[KnownInstance]


class ScanOut(BaseModel):
    network: str
    scanned: int
    skipped: int
    found: list[FoundOut]


def _lock(request: Request) -> asyncio.Lock:
    lock: asyncio.Lock | None = getattr(request.app.state, "network_scan_lock", None)
    if lock is None:
        lock = request.app.state.network_scan_lock = asyncio.Lock()
    return lock


def _known_hosts(db: Session) -> dict[str, list[KnownInstance]]:
    """Every host (lower case) the saved devices point at, with the devices."""
    known: dict[str, list[KnownInstance]] = {}
    for row in db.scalars(select(Instance).order_by(Instance.name)):
        try:
            hosts = ic.configured_hosts(row.config or {})
        except ic.HostCheckError:
            continue  # a stored URL that no longer parses names no host
        for host in {h.lower().strip("[]") for _, h, _, _ in hosts}:
            known.setdefault(host, []).append(KnownInstance(id=row.id, name=row.name))
    return known


def _audit(db: Session, user_id: int, network: str, found: int) -> None:
    audit.record(
        db,
        actor_type=audit.ActorType.USER,
        action=audit.Action.CREATE,
        target_type=TARGET_TYPE,
        target_id=network,
        user_id=user_id,
        changes={"network": network, "found": found},
    )
    db.commit()


@router.post("/discovery/scan", response_model=ScanOut)
async def scan_network(
    body: ScanIn, request: Request, auth: AdminDep, db: DbDep, factory: GuardFactoryDep
) -> ScanOut | JSONResponse:
    try:
        network = network_scan.parse_range(body.network)
    except network_scan.ScanRangeError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from None
    lock = _lock(request)
    if lock.locked():
        raise HTTPException(status.HTTP_409_CONFLICT, "a scan is already running")
    async with lock:
        # The guard a new ping check would get: same policy, same own addresses.
        guard = factory(PingCheck)
        try:
            result = await network_scan.scan(guard, network, lookup=network_scan.reverse_name)
        except IcmpUnavailableError:
            return JSONResponse(ICMP_UNAVAILABLE, status_code=status.HTTP_503_SERVICE_UNAVAILABLE)
    known = await run_in_threadpool(_known_hosts, db)
    await run_in_threadpool(_audit, db, auth.user.id, str(network), len(result.found))
    return ScanOut(
        network=str(network),
        scanned=result.scanned,
        skipped=result.skipped,
        found=[
            FoundOut(
                address=str(f.address),
                name=f.name,
                rtt_ms=f.rtt_ms,
                instances=_matches(known, str(f.address), f.name),
            )
            for f in result.found
        ],
    )


def _matches(
    known: dict[str, list[KnownInstance]], address: str, name: str | None
) -> list[KnownInstance]:
    seen: dict[uuid.UUID, KnownInstance] = {}
    for key in (address, name):
        for instance in known.get(key, []) if key else []:
            seen.setdefault(instance.id, instance)
    return list(seen.values())

"""Scoped external snapshots use the collector and a fixture-only Prometheus."""

import hashlib
from collections.abc import AsyncIterator
from datetime import timedelta
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.collectors.store import MetricsStore
from app.core.config import Settings, normalize_database_url
from app.core.crypto import SecretBox
from app.core.db import utcnow
from app.integrations.base import Sample
from app.main import create_app
from app.models import AlertEvent, AlertState, ApiToken, EventSource, Instance, Role, SystemKind
from app.query.proxy import PrometheusClient, QueryGate
from tests.test_auth import ADMIN, PASSWORD, add_user
from tests.test_query import PROM_URL, FakePrometheus

API = "/api/v1/external"
TOKEN = "vnt_" + "ab" * 32
PRIVATE = "example-private-value"


@pytest.fixture
def prom() -> FakePrometheus:
    return FakePrometheus()


@pytest.fixture
async def app(
    db_url: str, session: Session, secret_box: SecretBox, prom: FakePrometheus
) -> AsyncIterator[FastAPI]:
    session.add(
        ApiToken(
            name="Example",
            token_hash=hashlib.sha256(TOKEN.encode()).hexdigest(),
            scopes=["status", "devices", "metrics", "sites", "alerts"],
        )
    )
    session.commit()
    async with httpx.AsyncClient(base_url=PROM_URL, transport=httpx.MockTransport(prom)) as http:
        # No lifespan: tests supply polls explicitly and no background task contacts a device.
        app = create_app(
            Settings(database_url=normalize_database_url(db_url)),
            secret_box=secret_box,
            prometheus_client=PrometheusClient(http),
        )
        yield app
        await app.state.alert_prometheus.aclose()
        app.state.engine.dispose()


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async def check_response(response: httpx.Response) -> None:
        await response.aread()
        assert TOKEN not in response.text and PRIVATE not in response.text
        assert response.headers["cache-control"] == "no-store"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://testserver",
        headers={"Authorization": f"Bearer {TOKEN}"},
        event_hooks={"response": [check_response]},
    ) as http:
        yield http


async def test_polled_device_health_and_metrics(
    app: FastAPI, session: Session, client: httpx.AsyncClient, prom: FakePrometheus
) -> None:
    assert (await client.get(f"{API}/status")).json()["status"] == "unknown"
    device = Instance(
        name="Probe",
        type_id="http_check",
        tags=[PRIVATE],
        config={"url": PRIVATE},
        secrets=PRIVATE.encode(),
    )
    session.add(device)
    session.commit()
    path = f"{API}/devices/{device.id}"
    store: MetricsStore = app.state.metrics_store
    store.track(device.id, {})
    assert (await client.get(path)).json()["status"] == "unknown"
    assert (await client.get(f"{API}/status")).json()["status"] == "warning"
    assert (await client.get(f"{API}/sites")).json()[0]["status"] == "warning"
    samples = [
        Sample(name="vantage_http_check_status_code", value=200, type="gauge"),
        Sample(name="vantage_http_check_bytes", value=42, type="counter"),
        Sample(name="vantage_http_check_info", labels={"address": PRIVATE}, value=1, type="gauge"),
        Sample(name="vantage_http_check_duration_seconds", value=float("nan"), type="gauge"),
    ]
    now = utcnow()
    for age, state in ((151, "unknown"), (1, "online")):
        store.record_success(
            device.id,
            device.type_id,
            samples,
            at=now - timedelta(seconds=age),
            duration_seconds=0.2,
        )
        result = (await client.get(path)).json()
        assert result["status"] == state
        assert result["checked_at"] == result["last_success_at"]
        if state == "unknown":
            assert (await client.get(f"{path}/metrics")).json()["metrics"] == []
    assert set(result) == {
        "id",
        "name",
        "type_id",
        "site",
        "enabled",
        "status",
        "checked_at",
        "last_success_at",
    }
    assert (await client.get(f"{API}/devices")).json() == [result]
    assert (await client.get(f"{API}/status")).json()["status"] == "ok"
    assert (await client.get(f"{path}/metrics")).json() == {
        "id": str(device.id),
        "checked_at": result["checked_at"],
        "metrics": [
            {"name": "vantage_instance_up", "value": 1},
            {"name": "vantage_http_check_status_code", "value": 200},
            {"name": "vantage_http_check_bytes_total", "value": 42},
        ],
    }
    for expected in ("online", "online", "offline"):
        store.record_failure(device.id, PRIVATE, at=now, duration_seconds=1)
        assert (await client.get(path)).json()["status"] == expected
    assert (await client.get(f"{API}/status")).json()["status"] == "critical"
    assert (await client.get(f"{API}/sites")).json()[0]["status"] == "critical"
    assert (await client.get(f"{path}/metrics")).json()["metrics"] == [
        {"name": "vantage_instance_up", "value": 0}
    ]
    device.enabled = False
    session.commit()
    assert (await client.get(f"{API}/status")).json()["status"] == "unknown"
    assert (await client.get(f"{API}/sites")).json()[0]["status"] == "unknown"
    assert (await client.get(path)).json()["status"] == "unknown"
    assert (await client.get(f"{path}/metrics")).json() == {
        "id": str(device.id),
        "checked_at": None,
        "metrics": [],
    }
    assert not prom.requests
    for suffix in ("", "/metrics"):
        assert (await client.get(f"{API}/devices/{uuid4()}{suffix}")).status_code == 404


@pytest.mark.parametrize(
    ("severity", "state", "expected"),
    [
        ("critical", AlertState.FIRING, "critical"),
        ("warning", AlertState.FIRING, "warning"),
        ("info", AlertState.FIRING, "warning"),
        ("critical", AlertState.NO_DATA, "warning"),
        ("warning", AlertState.NO_DATA, "warning"),
        ("info", AlertState.NO_DATA, "warning"),
        ("critical", AlertState.RESOLVED, "ok"),
    ],
)
async def test_rule_health_preserves_severity_counts(
    app: FastAPI,
    session: Session,
    client: httpx.AsyncClient,
    severity: str,
    state: AlertState,
    expected: str,
) -> None:
    device = Instance(name="Probe", type_id="http_check", site="Lab")
    disabled = Instance(name="Disabled", type_id="http_check", site="Lab", enabled=False)
    session.add_all([device, disabled])
    session.flush()
    store: MetricsStore = app.state.metrics_store
    store.track(device.id, {})
    store.record_success(device.id, device.type_id, [], at=utcnow(), duration_seconds=0.2)
    session.add(
        AlertEvent(
            rule_name="Device alert",
            severity=severity,
            state=state,
            started_at=utcnow(),
            instance_id=device.id,
            fingerprint=PRIVATE,
        )
    )
    session.commit()
    counts = {"critical": 0, "warning": 0, "info": 0}
    if state != AlertState.RESOLVED:
        counts[severity] = 1
    overall = (await client.get(f"{API}/status")).json()
    (site,) = (await client.get(f"{API}/sites")).json()
    for result in (overall, site):
        assert result["status"] == expected
        assert result["alerts"] == counts
        assert result["devices"] == {"total": 2, "online": 1, "offline": 0, "unknown": 1}


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        (SystemKind.KEY_MISMATCH, "critical"),
        (SystemKind.PROMETHEUS_UNREACHABLE, "warning"),
        (SystemKind.METRICS_NOT_COLLECTED, "warning"),
        (SystemKind.EVALUATOR_STALLED, "warning"),
    ],
)
async def test_system_health_without_devices(
    session: Session, client: httpx.AsyncClient, kind: SystemKind, expected: str
) -> None:
    session.add(
        AlertEvent(
            rule_name="Monitoring",
            severity="critical",
            state=AlertState.FIRING,
            started_at=utcnow(),
            source=EventSource.SYSTEM,
            system_kind=kind,
            fingerprint=PRIVATE,
        )
    )
    session.commit()
    result = (await client.get(f"{API}/status")).json()
    assert result["status"] == expected
    assert result["alerts"] == {"critical": 1, "warning": 0, "info": 0}
    assert (await client.get(f"{API}/sites")).json() == []


async def test_open_alerts_and_site_counts(session: Session, client: httpx.AsyncClient) -> None:
    device = Instance(name="Box", type_id="http_check", site="Lab")
    session.add_all([device, Instance(name="Disabled", type_id="linux_host", enabled=False)])
    session.flush()
    for severity, state, source in [
        ("critical", AlertState.FIRING, EventSource.SYSTEM),
        ("critical", AlertState.NO_DATA, EventSource.RULE),
        ("info", AlertState.FIRING, EventSource.RULE),
        ("critical", AlertState.RESOLVED, EventSource.SYSTEM),
    ]:
        system = source == EventSource.SYSTEM
        session.add(
            AlertEvent(
                rule_name="Monitoring" if system else "Device alert",
                severity=severity,
                state=state,
                started_at=utcnow(),
                source=source,
                system_kind=SystemKind.KEY_MISMATCH if system else None,
                instance_id=None if system else device.id,
                labels={"user": PRIVATE},
                summary=PRIVATE,
                fingerprint=PRIVATE,
            )
        )
    session.commit()
    alerts = (await client.get(f"{API}/alerts")).json()
    assert [a["state"] for a in alerts] == ["firing", "no_data", "firing"]
    assert alerts[1]["device_id"] == str(device.id)
    assert alerts[2]["source"] == "system" and alerts[2]["device_id"] is None
    assert set(alerts[0]) == {
        "id",
        "device_id",
        "rule_name",
        "severity",
        "state",
        "source",
        "started_at",
    }
    result = (await client.get(f"{API}/status")).json()
    assert result["status"] == "critical"
    assert result["alerts"] == {"critical": 2, "warning": 0, "info": 1}
    assert result["devices"] == {"total": 2, "online": 0, "offline": 0, "unknown": 2}
    sites = (await client.get(f"{API}/sites")).json()
    assert [(s["name"], s["status"]) for s in sites] == [(None, "unknown"), ("Lab", "warning")]
    assert sites[1]["alerts"] == {"critical": 1, "warning": 0, "info": 1}
    assert sites[0]["alerts"] == {"critical": 0, "warning": 0, "info": 0}

    # A firing rule and a NO DATA rule with the same stored severity both count.
    session.add(
        AlertEvent(
            rule_name="Another device alert",
            severity="critical",
            state=AlertState.FIRING,
            started_at=utcnow(),
            instance_id=device.id,
            fingerprint=PRIVATE,
        )
    )
    session.commit()
    lab = (await client.get(f"{API}/sites")).json()[1]
    assert lab["status"] == "critical"
    assert lab["alerts"] == {"critical": 2, "warning": 0, "info": 1}


async def test_scrape_timestamps_metrics_and_query_limits(
    app: FastAPI, session: Session, client: httpx.AsyncClient, prom: FakePrometheus
) -> None:
    host = Instance(name="Host", type_id="linux_host")
    disks = Instance(name="Disk health", type_id="smart_exporter")
    session.add_all([host, disks])
    session.commit()
    path = f"{API}/devices/{host.id}"
    now = utcnow().timestamp() - 1

    def point(
        target: Instance, name: str, value: str, age: int = 0, **labels: str
    ) -> dict[str, object]:
        return {
            "metric": {
                "__name__": name,
                "vantage_instance_id": str(target.id),
                "instance": PRIVATE,
                **labels,
            },
            "values": [[now - age, value]],
        }

    series = [
        point(host, "up", "1"),
        point(host, "node_load1", "0.75"),
        point(host, "node_memory_MemTotal_bytes", "123", age=30),
        point(host, "node_memory_MemAvailable_bytes", "NaN"),
        point(host, PRIVATE, "1"),
        point(disks, "node_load1", "99"),
        point(disks, "up", "0"),
        point(disks, "up", "1", age=30),
        point(disks, "smartctl_device_temperature", "32", device="sda", temperature_type="current"),
        point(disks, "smartctl_device_temperature", "45", device="sdb", temperature_type="current"),
        point(
            disks,
            "smartctl_device_temperature",
            "70",
            device="sda",
            temperature_type="op_limit_max",
        ),
        point(disks, "smartctl_device_smart_status", "1", device="sda"),
        point(disks, "smartctl_device_smart_status", "0", device="sdb"),
    ]
    prom.handler = lambda _: httpx.Response(
        200,
        json={
            "status": "success",
            "warnings": [PRIVATE],
            "data": {"resultType": "matrix", "result": series},
        },
    )
    response = await client.get(f"{API}/devices")
    assert [d["status"] for d in response.json()] == ["offline", "online"]
    assert response.json()[0]["checked_at"] > response.json()[0]["last_success_at"]
    assert len(prom.requests) == 1
    assert prom.form()["query"] == '{__name__=~"up",vantage_instance_id!=""}[90s]'
    values = (await client.get(f"{path}/metrics", params={"query": PRIVATE})).json()
    assert values["metrics"] == [{"name": "up", "value": 1}, {"name": "node_load1", "value": 0.75}]
    assert f'vantage_instance_id="{host.id}"' in prom.form()["query"]
    assert PRIVATE not in prom.form()["query"]
    smart = f"{API}/devices/{disks.id}/metrics"
    assert (await client.get(smart)).json()["metrics"] == [{"name": "up", "value": 0}]
    series[6] = point(disks, "up", "1")
    assert (await client.get(smart)).json()["metrics"] == [
        {"name": "up", "value": 1},
        {"name": "smartctl_device_smart_status_min", "value": 0},
        {"name": "smartctl_device_temperature_max", "value": 45},
    ]
    series[0] = point(host, "up", "1", age=91)
    assert (await client.get(path)).json()["status"] == "unknown"
    assert (await client.get(f"{path}/metrics")).json()["metrics"] == []
    prom.handler = lambda _: httpx.Response(503, text=PRIVATE)
    gate = app.state.query_gate = QueryGate(total=1)
    assert (await client.get(path)).json()["status"] == "unknown"
    assert gate.acquire("busy")
    blocked = await client.get(path)
    assert blocked.status_code == 429 and blocked.headers["Retry-After"] == "1"
    gate.release("busy")


async def test_every_route_requires_its_own_scope_even_for_an_admin(
    session: Session, client: httpx.AsyncClient
) -> None:
    device = Instance(name="Example", type_id="http_check")
    session.add(device)
    add_user(session, ADMIN, Role.ADMIN)
    paths = {
        "/status": "status",
        "/devices": "devices",
        f"/devices/{device.id}": "devices",
        f"/devices/{device.id}/metrics": "metrics",
        "/alerts": "alerts",
        "/sites": "sites",
    }
    bearer = client.headers.pop("authorization")
    for path in paths:
        assert (await client.get(API + path)).status_code == 401

    login = await client.post("/api/v1/auth/login", json={"username": ADMIN, "password": PASSWORD})
    assert login.status_code == 200
    assert (await client.get("/api/v1/me")).json()["role"] == "admin"
    for path in paths:
        assert (await client.get(API + path)).status_code == 401

    client.headers["authorization"] = bearer
    token = session.scalars(select(ApiToken)).one()
    for path, required in paths.items():
        token.scopes = sorted(set(paths.values()) - {required})
        session.commit()
        assert (await client.get(API + path)).status_code == 403
        token.scopes = [required]
        session.commit()
        assert (await client.get(API + path)).status_code == 200

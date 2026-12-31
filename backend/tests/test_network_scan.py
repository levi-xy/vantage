"""Find devices on a network: POST /discovery/scan (maintainer-approved 2026-12-30)."""

import asyncio
from collections.abc import Iterator
from ipaddress import IPv4Address, ip_network

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select

from app.api.deps import CSRF_HEADER
from app.core import network_scan
from app.core.db import make_session_factory
from app.core.net_guard import NetGuard, NetPolicy
from app.integrations.base import Integration
from app.models import AuditLog, Role
from tests.integrations.netfake import ECHO_REQUEST, FakeIcmp, fake_guards, fake_resolver
from tests.integrations.netfake import fake_icmp as fake_icmp
from tests.test_auth import add_user, do_setup, login, make_client

API = "/api/v1/discovery/scan"


@pytest.fixture(autouse=True)
def quick_replies(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(network_scan, "REPLY_TIMEOUT", 0.05)


@pytest.fixture
def admin(engine: Engine, db_url: str) -> Iterator[TestClient]:
    with make_client(db_url, net_guard_factory=fake_guards) as c:
        c.headers[CSRF_HEADER] = do_setup(c)["csrf_token"]
        yield c


@pytest.fixture
def names(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    table: dict[str, str] = {}

    async def lookup(address: str) -> str | None:
        return table.get(address)

    monkeypatch.setattr(network_scan, "reverse_name", lookup)
    return table


def test_finds_answering_hosts_with_names_and_known_devices(
    admin: TestClient, fake_icmp: FakeIcmp, names: dict[str, str], engine: Engine
) -> None:
    fake_icmp.answer("10.0.0.1")
    fake_icmp.answer("10.0.0.30")
    names["10.0.0.30"] = "ping.example.internal"
    created = admin.post(
        "/api/v1/instances",
        json={"type_id": "ping_check", "name": "pinger", "config": {"host": "10.0.0.30"}},
    )
    assert created.status_code == 201, created.text
    r = admin.post(API, json={"network": "10.0.0.7/24"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["network"] == "10.0.0.0/24"
    assert (body["scanned"], body["skipped"]) == (254, 0)
    assert [(f["address"], f["name"]) for f in body["found"]] == [
        ("10.0.0.1", None),
        ("10.0.0.30", "ping.example.internal"),
    ]
    assert body["found"][0]["instances"] == []
    assert body["found"][1]["instances"] == [{"id": created.json()["id"], "name": "pinger"}]
    # One echo request per address, nothing else.
    assert all(p.type == ECHO_REQUEST[False] for p in fake_icmp.sent)
    assert sorted(p.address for p in fake_icmp.sent) == sorted(
        str(a) for a in ip_network("10.0.0.0/24").hosts()
    )
    with make_session_factory(engine)() as db:
        entry = db.scalars(select(AuditLog).where(AuditLog.target_type == "network_scan")).one()
    assert (entry.action, entry.target_id) == ("create", "10.0.0.0/24")
    assert entry.changes == {"network": "10.0.0.0/24", "found": 2}


def test_matches_a_device_by_its_dns_name(
    admin: TestClient, fake_icmp: FakeIcmp, names: dict[str, str]
) -> None:
    fake_icmp.answer("10.0.0.30")
    names["10.0.0.30"] = "ping.example.internal"
    created = admin.post(
        "/api/v1/instances",
        json={
            "type_id": "ping_check",
            "name": "by-name",
            "config": {"host": "PING.example.internal"},
        },
    )
    assert created.status_code == 201, created.text
    found = admin.post(API, json={"network": "10.0.0.30"}).json()["found"]
    assert found[0]["instances"] == [{"id": created.json()["id"], "name": "by-name"}]


def test_addresses_the_guard_refuses_are_never_pinged(
    db_url: str, engine: Engine, fake_icmp: FakeIcmp, names: dict[str, str]
) -> None:
    def own_address_guard(cls: type[Integration]) -> NetGuard:
        policy = NetPolicy(own_addresses=frozenset({IPv4Address("10.0.0.2")}))
        return NetGuard(policy, cloud_hosts=cls.cloud_hosts, resolver=fake_resolver)

    with make_client(db_url, net_guard_factory=own_address_guard) as c:
        c.headers[CSRF_HEADER] = do_setup(c)["csrf_token"]
        body = c.post(API, json={"network": "10.0.0.0/30"}).json()
        assert (body["scanned"], body["skipped"]) == (2, 1)
        assert fake_icmp.addresses == ["10.0.0.1"]
        loopback = c.post(API, json={"network": "127.0.0.0/30"}).json()
        assert (loopback["scanned"], loopback["skipped"]) == (2, 2)
        assert fake_icmp.addresses == ["10.0.0.1"]


@pytest.mark.parametrize(
    "network", ["10.0.0.0/23", "0.0.0.0/0", "fd00::/120", "fd00::1", "ten", "10.0.0.0/24,"]
)
def test_refuses_ranges_it_wont_sweep(admin: TestClient, fake_icmp: FakeIcmp, network: str) -> None:
    r = admin.post(API, json={"network": network})
    assert r.status_code == 422, r.text
    assert fake_icmp.opened == []


def test_icmp_not_permitted_is_a_clear_refusal(admin: TestClient, fake_icmp: FakeIcmp) -> None:
    fake_icmp.open_error = PermissionError()
    r = admin.post(API, json={"network": "10.0.0.0/28"})
    assert r.status_code == 503
    assert r.json()["reason"] == "icmp_unavailable"


def test_one_scan_at_a_time(admin: TestClient, fake_icmp: FakeIcmp) -> None:
    lock = asyncio.Lock()
    asyncio.run(lock.acquire())
    admin.app.state.network_scan_lock = lock  # type: ignore[attr-defined]
    r = admin.post(API, json={"network": "10.0.0.0/28"})
    assert r.status_code == 409
    assert fake_icmp.opened == []


def test_viewers_and_missing_csrf_are_refused(
    admin: TestClient, engine: Engine, db_url: str, fake_icmp: FakeIcmp
) -> None:
    with make_session_factory(engine)() as db:
        add_user(db, "viewer1", Role.VIEWER)
    with make_client(db_url, net_guard_factory=fake_guards) as viewer:
        viewer.headers[CSRF_HEADER] = login(viewer, "viewer1")["csrf_token"]
        assert viewer.post(API, json={"network": "10.0.0.0/28"}).status_code == 403
    del admin.headers[CSRF_HEADER]
    assert admin.post(API, json={"network": "10.0.0.0/28"}).status_code == 403
    assert fake_icmp.opened == []


def test_scan_stops_at_its_time_limit(monkeypatch: pytest.MonkeyPatch, fake_icmp: FakeIcmp) -> None:
    fake_icmp.answer("10.0.0.1")
    monkeypatch.setattr(network_scan, "SCAN_TIMEOUT", 0.3)

    async def slow(_address: str) -> str | None:
        await asyncio.sleep(5)
        return "never.example.internal"

    async def run() -> network_scan.ScanResult:
        guard = fake_guards(Integration)  # type: ignore[type-abstract]
        return await network_scan.scan(guard, ip_network("10.0.0.0/30"), lookup=slow)

    result = asyncio.run(run())
    assert [(str(f.address), f.name) for f in result.found] == [("10.0.0.1", None)]


def test_names_are_plain_host_names() -> None:
    assert network_scan.clean_name("NAS.Example.Internal.") == "nas.example.internal"
    assert network_scan.clean_name("host_1") == "host_1"
    for bad in ("<script>", "a b", "x" * 64, "a..b", "", "a." + "b" * 300):
        assert network_scan.clean_name(bad) is None

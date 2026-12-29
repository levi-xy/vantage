"""Settings → Network: upstream reverse proxies and public host names (maintainer-approved
2026-12-28)."""

from collections.abc import Iterator
from ipaddress import IPv4Address, ip_network
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select
from starlette.websockets import WebSocketDisconnect

from app.api.auth import LOGIN_LIMITS
from app.api.deps import CSRF_HEADER, ClientAddressDep
from app.core.client_address import resolve_client_address
from app.core.db import make_session_factory
from app.core.network_settings import (
    SETTING_KEY,
    NetworkSettingsError,
    default_gateways,
    parse_public_hosts,
    parse_upstream_proxies,
)
from app.models import AuditLog, Role, Setting
from tests.test_auth import PASSWORD, add_user, do_setup, login, make_client

API = "/api/v1/settings/network"
NGINX = "192.168.255.242"  # the bundled frontend, VANTAGE_TRUSTED_PROXIES
TRUSTED = (ip_network(f"{NGINX}/32"),)
PROXY = "10.0.0.2"  # the admin's own reverse proxy in front of Vantage
UPSTREAM = (ip_network(f"{PROXY}/32"),)
CLIENT_A, CLIENT_B = "192.0.2.10", "192.0.2.11"


def _resolve(real_ip: str, forwarded_for: list[str], upstream: object = UPSTREAM) -> str:
    return resolve_client_address(
        NGINX,
        [real_ip],
        TRUSTED,
        forwarded_for,
        upstream,  # type: ignore[arg-type]
    )


# --- resolving the client behind an upstream proxy -----------------------------------


def test_client_behind_a_listed_proxy_comes_from_forwarded_for() -> None:
    # nginx appends the proxy's address to what the proxy sent.
    assert _resolve(PROXY, [f"{CLIENT_A}, {PROXY}"]) == CLIENT_A
    # Whatever the client prepended is left of the proxy's entry and never reached.
    assert _resolve(PROXY, [f"203.0.113.9, {CLIENT_A}, {PROXY}"]) == CLIENT_A
    # Two listed proxies in a row are both looked through.
    two = (*UPSTREAM, ip_network("10.0.0.3/32"))
    assert _resolve(PROXY, [f"{CLIENT_A}, 10.0.0.3, {PROXY}"], two) == CLIENT_A
    # IPv6 clients are still identified by their /64.
    assert _resolve(PROXY, [f"2001:db8:1:2::7, {PROXY}"]) == "2001:db8:1:2::/64"


def test_any_doubt_keeps_the_proxy_address() -> None:
    assert _resolve(PROXY, []) == PROXY
    assert _resolve(PROXY, [CLIENT_A, PROXY]) == PROXY  # two headers
    assert _resolve(PROXY, [f"garbage, {PROXY}"]) == PROXY
    assert _resolve(PROXY, [f"{PROXY}"]) == PROXY  # nothing but listed proxies


def test_forwarded_for_is_ignored_unless_the_request_came_through_a_listed_proxy() -> None:
    # A client reaching nginx directly can't pick its address with the header.
    assert _resolve(CLIENT_B, [f"{CLIENT_A}, {CLIENT_B}"]) == CLIENT_B
    # No upstream proxies saved: today's behaviour.
    assert _resolve(PROXY, [f"{CLIENT_A}, {PROXY}"], ()) == PROXY


# --- validating the lists ------------------------------------------------------------


def test_proxy_list_validation() -> None:
    assert parse_upstream_proxies([" 10.0.0.2 ", "10.0.0.2/32", "fd00:db8::/64"]) == (
        ip_network("10.0.0.2/32"),
        ip_network("fd00:db8::/64"),
    )
    for bad in (
        "10.0.0.0/8",
        "0.0.0.0/0",
        "fd00::/16",
        "10.0.0.5/24",
        "proxy",
        "10.0.0.2,10.0.0.3",
    ):
        with pytest.raises(NetworkSettingsError):
            parse_upstream_proxies([bad])
    with pytest.raises(NetworkSettingsError):
        parse_upstream_proxies([f"10.0.0.{i}" for i in range(17)])


def test_host_list_validation() -> None:
    assert parse_public_hosts(["Vantage.Example.Internal", "10.0.0.5:8443", ""]) == (
        "vantage.example.internal",
        "10.0.0.5:8443",
    )
    for bad in ("a b", "host:99999", "user@host", "a,b", "fd00::1"):
        with pytest.raises(NetworkSettingsError):
            parse_public_hosts([bad])


# --- the API ---------------------------------------------------------------------------


def _admin(db_url: str, **settings: object) -> TestClient:
    client = make_client(db_url, peer=NGINX, trusted_proxies=TRUSTED, **settings)

    @client.app.get("/api/v1/_test/client-address")  # type: ignore[attr-defined]
    def address(client: ClientAddressDep) -> dict[str, str]:
        return {"address": client}

    return client


@pytest.fixture
def admin(engine: Engine, db_url: str) -> Iterator[TestClient]:
    with _admin(db_url) as c:
        c.headers[CSRF_HEADER] = do_setup(c)["csrf_token"]
        yield c


def _save(client: TestClient, proxies: list[str], hosts: list[str]) -> int:
    r = client.put(API, json={"upstream_proxies": proxies, "public_hosts": hosts})
    return int(r.status_code)


def test_defaults_are_empty(admin: TestClient) -> None:
    assert admin.get(API).json() == {
        "upstream_proxies": [],
        "public_hosts": [],
        "public_hosts_source": "settings",
        "environment_public_hosts": [],
    }


def test_save_takes_effect_at_once_and_is_audited(admin: TestClient, engine: Engine) -> None:
    seen = {"X-Real-IP": PROXY, "X-Forwarded-For": f"{CLIENT_A}, {PROXY}"}
    assert admin.get("/api/v1/_test/client-address", headers=seen).json()["address"] == PROXY

    assert _save(admin, [PROXY], ["testserver", "vantage.example.internal"]) == 200
    assert admin.get(API).json()["upstream_proxies"] == [f"{PROXY}/32"]
    assert admin.get("/api/v1/_test/client-address", headers=seen).json()["address"] == CLIENT_A
    # The host list applies to /api at once.
    r = admin.get("/api/v1/setup/status", headers={"host": "attacker.example"})
    assert r.status_code == 400 and r.json() == {"detail": "unknown host"}
    assert admin.get("/healthz", headers={"host": "backend:8000"}).status_code == 200

    with make_session_factory(engine)() as db:
        (entry,) = db.scalars(select(AuditLog).where(AuditLog.target_id == SETTING_KEY)).all()
        assert (entry.action, entry.target_type) == ("update", "settings")
        assert entry.changes == {
            "from": {"upstream_proxies": [], "public_hosts": []},
            "to": {
                "upstream_proxies": [f"{PROXY}/32"],
                "public_hosts": ["testserver", "vantage.example.internal"],
            },
        }

    # Saving the same lists again writes nothing.
    assert _save(admin, [PROXY], ["testserver", "vantage.example.internal"]) == 200
    with make_session_factory(engine)() as db:
        assert len(db.scalars(select(AuditLog).where(AuditLog.target_id == SETTING_KEY)).all()) == 1

    # The live socket follows the saved list too: a rebound name is refused.
    cookie = "; ".join(f"{c.name}={c.value}" for c in admin.cookies.jar)
    rebound = {"host": "attacker.example", "origin": "https://attacker.example", "cookie": cookie}
    with pytest.raises(WebSocketDisconnect):
        with admin.websocket_connect("/api/v1/ws", headers=rebound):
            pass

    # Clearing is always allowed and lets every host in again.
    assert _save(admin, [], []) == 200
    assert admin.get("/api/v1/setup/status", headers={"host": "other.example"}).status_code == 200


def test_a_list_without_the_current_name_is_refused(admin: TestClient) -> None:
    r = admin.put(API, json={"upstream_proxies": [], "public_hosts": ["vantage.example.internal"]})
    assert r.status_code == 422 and "lock you out" in r.json()["detail"]
    assert _save(admin, ["10.0.0.0/8"], []) == 422
    assert admin.get(API).json()["public_hosts"] == []


def test_viewers_can_neither_read_nor_save(admin: TestClient, engine: Engine) -> None:
    with make_session_factory(engine)() as db:
        add_user(db, "viewer1", Role.VIEWER)
    viewer = TestClient(admin.app, base_url="https://testserver")
    viewer.headers[CSRF_HEADER] = login(viewer, "viewer1", PASSWORD)["csrf_token"]
    assert viewer.get(API).status_code == 403
    assert viewer.get(f"{API}/check").status_code == 403
    assert _save(viewer, [PROXY], []) == 403


def test_saved_values_load_at_startup(engine: Engine, db_url: str) -> None:
    with make_session_factory(engine)() as db:
        db.add(Setting(key=SETTING_KEY, value={"upstream_proxies": [PROXY], "public_hosts": []}))
        db.commit()
    with _admin(db_url) as c:
        headers = {"X-Real-IP": PROXY, "X-Forwarded-For": f"{CLIENT_A}, {PROXY}"}
        assert c.get("/api/v1/_test/client-address", headers=headers).json()["address"] == CLIENT_A


def test_a_damaged_row_counts_as_empty(engine: Engine, db_url: str) -> None:
    with make_session_factory(engine)() as db:
        db.add(Setting(key=SETTING_KEY, value={"upstream_proxies": ["0.0.0.0/0"]}))
        db.commit()
    with _admin(db_url) as c:
        headers = {"X-Real-IP": PROXY, "X-Forwarded-For": f"{CLIENT_A}, {PROXY}"}
        assert c.get("/api/v1/_test/client-address", headers=headers).json()["address"] == PROXY


def test_the_environment_wins(engine: Engine, db_url: str) -> None:
    with _admin(db_url, public_hosts=("testserver",)) as c:
        c.headers[CSRF_HEADER] = do_setup(c)["csrf_token"]
        # The saved list stays editable (the recovery path), but must let this admin in
        # once the variable is removed.
        assert _save(c, [], ["vantage.example.internal"]) == 422
        assert _save(c, [], ["vantage.example.internal", "testserver"]) == 200
        body = c.get(API).json()
        assert body["public_hosts_source"] == "environment"
        assert body["environment_public_hosts"] == ["testserver"]
        assert body["public_hosts"] == ["vantage.example.internal", "testserver"]
        # Only the variable's list is in effect.
        assert c.get("/api/v1/me").status_code == 200
        r = c.get("/api/v1/setup/status", headers={"host": "vantage.example.internal"})
        assert r.status_code == 400


def test_login_limit_is_per_client_behind_a_listed_proxy(admin: TestClient) -> None:
    assert _save(admin, [PROXY], []) == 200

    def attempt(client: str, i: int) -> int:
        headers = {"X-Real-IP": PROXY, "X-Forwarded-For": f"{client}, {PROXY}"}
        body = {"username": f"nobody{i}", "password": "wrong"}
        return int(admin.post("/api/v1/auth/login", json=body, headers=headers).status_code)

    for i in range(LOGIN_LIMITS["client"]):
        assert attempt(CLIENT_A, i) == 401
    assert attempt(CLIENT_A, 100) == 429
    assert attempt(CLIENT_B, 101) == 401  # another client behind the same proxy


def test_check_reports_what_arrived(admin: TestClient) -> None:
    assert _save(admin, [PROXY], ["testserver"]) == 200
    headers = {
        "X-Real-IP": PROXY,
        "X-Forwarded-For": f"{CLIENT_A}, {PROXY}",
        "X-Forwarded-Proto": "https",
    }
    body = admin.get(f"{API}/check", headers=headers).json()
    assert body == {
        "host": "testserver",
        "host_listed": True,
        "forwarded_proto": "https",
        "proxy_address": PROXY,
        "via_upstream_proxy": True,
        "proxy_is_gateway": False,
        "forwarded_for_count": 2,
        "client_address": CLIENT_A,
        "websocket": None,
    }
    assert "cookie" not in admin.get(f"{API}/check").text.lower()

    # A refused handshake is kept for the check.
    with pytest.raises(WebSocketDisconnect):
        with admin.websocket_connect("/api/v1/ws", headers={"origin": "https://elsewhere.example"}):
            pass
    ws = admin.get(f"{API}/check").json()["websocket"]
    assert ws["last_refusal_reason"] == "Origin doesn't match Host and isn't a listed public host"
    assert (ws["origin_host"], ws["host"]) == ("elsewhere.example", "testserver")


def test_default_gateways_reads_the_route_table(tmp_path: Path) -> None:
    table = tmp_path / "route"
    table.write_text(
        "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\n"
        "eth0\t00000000\tF1FFA8C0\t0003\t0\t0\t0\t00000000\n"  # default via 192.168.255.241
        "eth0\tF0FFA8C0\t00000000\t0001\t0\t0\t0\tF0FFFFFF\n"  # the subnet, no gateway
    )
    assert default_gateways(table) == {IPv4Address("192.168.255.241")}
    assert default_gateways(tmp_path / "missing") == frozenset()


def test_check_flags_the_docker_gateway(admin: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "app.api.network_settings.default_gateways", lambda: frozenset({IPv4Address(PROXY)})
    )
    body = admin.get(f"{API}/check", headers={"X-Real-IP": PROXY}).json()
    assert body["proxy_is_gateway"] is True


@pytest.mark.parametrize(
    ("origin", "shown"),
    [
        ("https://example-user:example-password@testserver", "<malformed>"),
        ("https://[::1", "<malformed>"),
        ("https://testserver:99999", "<malformed>"),
        ("https://testserver:abc", "<malformed>"),
        ("https://", "<malformed>"),
    ],
)
def test_malformed_origins_are_refused_and_never_shown_raw(
    admin: TestClient, origin: str, shown: str, caplog: pytest.LogCaptureFixture
) -> None:
    import app.api.ws as ws_module

    ws_module._last_warned.clear()
    cookie = "; ".join(f"{c.name}={c.value}" for c in admin.cookies.jar)
    with pytest.raises(WebSocketDisconnect):
        with admin.websocket_connect("/api/v1/ws", headers={"origin": origin, "cookie": cookie}):
            pass
    refusal = admin.get(f"{API}/check").json()["websocket"]
    assert refusal["last_refusal_reason"] == "malformed Origin header"
    assert refusal["origin_host"] == shown
    assert "example-password" not in admin.get(f"{API}/check").text
    assert "example-password" not in caplog.text and "example-user" not in caplog.text


def test_host_header_userinfo_is_never_shown(admin: TestClient) -> None:
    cookie = "; ".join(f"{c.name}={c.value}" for c in admin.cookies.jar)
    headers = {
        "origin": "https://elsewhere.example",
        "host": "example-user:example-password@testserver",
        "cookie": cookie,
    }
    with pytest.raises(WebSocketDisconnect):
        with admin.websocket_connect("/api/v1/ws", headers=headers):
            pass
    body = admin.get(f"{API}/check").text
    assert "example-password" not in body and "example-user" not in body

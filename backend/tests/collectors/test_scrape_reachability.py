"""Scraped devices: ping the host when Prometheus' up says a target failed
(maintainer-approved 2026-12-30)."""

import json
import uuid
from typing import Any

import httpx
import pytest
from prometheus_client import generate_latest
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.collectors.reachability import UP_QUERY, ScrapeReachability
from app.collectors.scheduler import polls
from app.collectors.store import MetricsStore, make_registry
from app.core.db import make_session_factory
from app.integrations.registry import Registry
from app.models import Instance
from app.query.proxy import PrometheusClient
from tests.collectors.test_scheduler import Poller, ScrapeOnly, fake_guards
from tests.integrations.netfake import FakeIcmp
from tests.integrations.netfake import fake_icmp as fake_icmp
from tests.promfake import unscoped, without_install_label

REGISTRY = Registry([Poller, ScrapeOnly])


@pytest.fixture
def factory(engine: Engine) -> sessionmaker[Session]:
    return make_session_factory(engine)


def add(
    factory: sessionmaker[Session], type_id: str, host: str, *, enabled: bool = True
) -> uuid.UUID:
    instance_id = uuid.uuid4()
    with factory() as db:
        db.add(
            Instance(
                id=instance_id,
                type_id=type_id,
                name=f"dev-{instance_id.hex[:6]}",
                site="lab",
                enabled=enabled,
                config={"host": host, "port": 9100},
                secrets=None,
            )
        )
        db.commit()
    return instance_id


def prometheus(up: dict[uuid.UUID, str] | None, seen: list[str]) -> PrometheusClient:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(unscoped(httpx.QueryParams(request.content.decode()).get("query", "")))
        if up is None:
            return httpx.Response(503, content=b"unavailable")
        result: list[dict[str, Any]] = [
            {"metric": {"vantage_instance_id": str(i)}, "value": [1767225600, v]}
            for i, v in up.items()
        ]
        body = {"status": "success", "data": {"resultType": "vector", "result": result}}
        return httpx.Response(200, content=json.dumps(body))

    return PrometheusClient(
        httpx.AsyncClient(base_url="http://10.0.0.20:9090", transport=httpx.MockTransport(handler))
    )


def monitor(
    factory: sessionmaker[Session], store: MetricsStore, client: PrometheusClient
) -> ScrapeReachability:
    return ScrapeReachability(
        session_factory=factory,
        registry=REGISTRY,
        net_guard_factory=fake_guards,
        prometheus=client,
        store=store,
        polls=polls,
    )


def reachable_lines(store: MetricsStore) -> list[str]:
    text = without_install_label(generate_latest(make_registry(store)).decode())
    return [line for line in text.splitlines() if line.startswith("vantage_instance_reachable{")]


async def test_only_scraped_devices_with_a_failing_target_are_pinged(
    factory: sessionmaker[Session], fake_icmp: FakeIcmp
) -> None:
    store = MetricsStore()
    failing = add(factory, "scrape_only", "10.0.0.31")
    healthy = add(factory, "scrape_only", "10.0.0.32")
    unseen = add(factory, "scrape_only", "10.0.0.33")  # Prometheus has no up for it
    silent = add(factory, "scrape_only", "10.0.0.34")
    disabled = add(factory, "scrape_only", "10.0.0.35", enabled=False)
    polled = add(factory, "poller", "10.0.0.36")  # polled devices: the scheduler's job
    fake_icmp.answer("10.0.0.31")
    seen: list[str] = []
    up = {failing: "0", healthy: "1", silent: "0", disabled: "0", polled: "0"}
    await monitor(factory, store, prometheus(up, seen)).check()

    assert UP_QUERY in seen[0]
    assert sorted(set(fake_icmp.addresses)) == ["10.0.0.31", "10.0.0.34"]
    assert store.scrape_reachable(failing) is True
    assert store.scrape_reachable(silent) is False
    for other in (healthy, unseen, disabled, polled):
        assert store.scrape_reachable(other) is None
    lines = reachable_lines(store)
    assert len(lines) == 2
    assert any(str(failing) in line and line.endswith(" 1.0") for line in lines)
    assert any(str(silent) in line and line.endswith(" 0.0") for line in lines)


async def test_answers_clear_when_the_target_is_back_or_prometheus_is_away(
    factory: sessionmaker[Session], fake_icmp: FakeIcmp
) -> None:
    store = MetricsStore()
    device = add(factory, "scrape_only", "10.0.0.31")
    fake_icmp.answer("10.0.0.31")
    seen: list[str] = []
    await monitor(factory, store, prometheus({device: "0"}, seen)).check()
    assert store.scrape_reachable(device) is True
    await monitor(factory, store, prometheus({device: "1"}, seen)).check()
    assert store.scrape_reachable(device) is None
    await monitor(factory, store, prometheus({device: "0"}, seen)).check()
    await monitor(factory, store, prometheus(None, seen)).check()
    assert store.scrape_reachable(device) is None
    assert reachable_lines(store) == []


async def test_icmp_not_permitted_leaves_no_answer(factory: sessionmaker[Session]) -> None:
    # The conftest refuses real ICMP, as a host without ping_group_range would.
    store = MetricsStore()
    device = add(factory, "scrape_only", "10.0.0.31")
    await monitor(factory, store, prometheus({device: "0"}, [])).check()
    assert store.scrape_reachable(device) is None


def test_the_instance_api_shows_a_scraped_device_s_answer(db_url: str, engine: Engine) -> None:
    from app.api.deps import CSRF_HEADER
    from tests.test_auth import do_setup, make_client

    with make_client(db_url, registry=REGISTRY, net_guard_factory=fake_guards) as client:
        client.headers[CSRF_HEADER] = do_setup(client)["csrf_token"]
        device = add(make_session_factory(engine), "scrape_only", "10.0.0.31")
        store: MetricsStore = client.app.state.metrics_store  # type: ignore[attr-defined]
        store.set_scrape_reachability({device: ({"vantage_instance_id": str(device)}, False)})
        body = client.get(f"/api/v1/instances/{device}").json()
        assert body["status"] == {
            "state": "unknown",
            "checked_at": None,
            "last_success_at": None,
            "error": None,
            "reachable": False,
        }
        listed = client.get("/api/v1/instances").json()
        assert listed[0]["status"]["reachable"] is False

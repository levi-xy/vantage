#!/usr/bin/env python3
"""API steps of the CI lite-install test (job "lite"), standard library only.

    lite_check.py exposure --base https://127.0.0.1:8443 --token-file prometheus_token
    lite_check.py flow --base https://127.0.0.1:8443 --setup-code ABCD-... \
        --ping-host 192.168.255.242 --prometheus http://127.0.0.1:9090

``exposure`` checks what the lite install's nginx lets through on the HTTPS port: exactly
``/sd/targets`` and ``/metrics``, both refused by the backend without the Prometheus token
(401) and answered with it, and nothing else of the backend's own paths (every probe in
``PROBES`` gets the web app or a 404 from nginx, never a backend answer).
``--bundled`` checks the opposite for the standalone install: the two paths aren't
forwarded at all.

``flow`` runs against the lite stack with a separate Prometheus configured from the
documented snippet: it creates the admin, a ping device and an alert rule, then waits
until the device's samples come back through Vantage's /query (stored by the user's
Prometheus), the rule fires, /about says the history is managed by that Prometheus, and
/healthz is ok. A node_exporter device (at an address where nothing listens) checks
service discovery: its target must show up in that Prometheus under the
``vantage-targets`` job, with Vantage's labels.

All values are obviously fake. The only device pinged is the address given (CI: the
frontend container's fixed address on the stack's own network).
"""

from __future__ import annotations

import argparse
import json
import ssl
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from upgrade_check import Client, Failure, check, wait_healthy, wait_ok

ADMIN = ("lite-admin", "example-admin-password-1")
PING_NAME = "lite-ping"
EXPORTER_NAME = "lite-node"
EXPORTER_HOST = "10.0.0.30"  # RFC 1918; nothing answers, the target just shows as down
RULE_NAME = "lite-ping-answers"
# The ping device answers: fires as soon as a poll with replies reaches the evaluator.
RULE_EXPR = "vantage_ping_check_packets_received > 0"

# Paths that must never reach the backend through nginx. Every backend route outside
# /api/ and /healthz is here (tests/test_lite_compose.py checks it against the app),
# plus ways around the two exact matches: suffixes, prefixes, dot segments and encodings.
PROBES = (
    "/docs",
    "/redoc",
    "/openapi.json",
    "/ws",
    "/sd",
    "/sd/",
    "/sd/targets/",
    "/sd/targets/x",
    "/sd/targetsx",
    "/sd/targets/../../docs",
    "/sd/targets%2F..%2F..%2Fdocs",
    "/sd/targets%3F/../docs",
    "/metrics/",
    "/metrics/x",
    "/metricsx",
    "/metrics/../openapi.json",
    "/metrics%2F..%2Fopenapi.json",
    "/metrics;/../openapi.json",
    "/x/../sd/targets/x",
)
# Routes the backend serves outside /api/ that nginx exposes on purpose: /healthz and
# /healthz/live in every install, the two Prometheus paths only in the lite install.
PUBLIC = ("/healthz", "/healthz/live")
PROMETHEUS_PATHS = ("/sd/targets", "/metrics")


def _raw(base: str, path: str, token: str | None = None) -> tuple[int, str, str]:
    """GET exactly ``path`` (no normalising); returns status, content type, body."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False  # the stack's self-signed certificate
    ctx.verify_mode = ssl.CERT_NONE
    req = urllib.request.Request(base.rstrip("/") + path)  # noqa: S310 (our own https base)
    if token is not None:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=30, context=ctx) as resp:  # noqa: S310
            return resp.status, resp.headers.get("Content-Type", ""), resp.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers.get("Content-Type", ""), exc.read().decode()


def _is_web_app(status: int, ctype: str, body: str) -> bool:
    """nginx's own answer: the web app's index page, or a plain 404/400 page."""
    if status == 200:
        return ctype.startswith("text/html") and '<div id="root"' in body
    return status in (400, 404) and not ctype.startswith("application/json")


def exposure(base: str, token: str | None, bundled: bool) -> None:
    for path in PROBES:
        status, ctype, body = _raw(base, path, token)
        check(_is_web_app(status, ctype, body), f"{path} doesn't reach the backend ({status})")
    for path in PROMETHEUS_PATHS:
        status, ctype, body = _raw(base, path)
        if bundled:
            check(_is_web_app(status, ctype, body), f"{path} isn't forwarded ({status})")
            continue
        check(status == 401 and ctype.startswith("application/json"), f"{path} needs the token")
        status, _, _ = _raw(base, path, "example-wrong-token-" + "0" * 32)
        check(status == 401, f"{path} refuses a wrong token")
    if bundled:
        return
    if token is None:
        raise Failure("the lite install needs the token")
    status, _, body = _raw(base, "/sd/targets", token)
    check(
        status == 200 and isinstance(json.loads(body), list), "/sd/targets answers with the token"
    )
    status, _, body = _raw(base, "/metrics", token)
    check(status == 200 and "vantage_build_info" in body, "/metrics answers with the token")
    # Query strings pass, paths don't: still exactly /metrics.
    status, _, body = _raw(base, "/metrics?x=../docs", token)
    check(status == 200 and "vantage_build_info" in body, "/metrics keeps its fixed path")


def _wait(what: str, probe: Any, seconds: int = 300) -> Any:
    deadline = time.monotonic() + seconds
    while True:
        try:
            got = probe()
        except Failure:
            got = None
        if got:
            check(True, what)
            return got
        if time.monotonic() > deadline:
            raise Failure(f"timed out: {what}")
        time.sleep(5)


def _prometheus_targets(prometheus: str) -> list[dict[str, Any]]:
    url = prometheus.rstrip("/") + "/api/v1/targets?state=active"
    with urllib.request.urlopen(url, timeout=10) as resp:  # noqa: S310 (CI's local Prometheus)
        targets: list[dict[str, Any]] = json.load(resp)["data"]["activeTargets"]
    return targets


def flow(base: str, setup_code: str, ping_host: str, prometheus: str) -> None:
    c = Client(base)
    wait_healthy(c)
    me = c.api(
        "POST",
        "/setup",
        {"username": ADMIN[0], "password": ADMIN[1], "setup_code": setup_code},
        expect=201,
    )
    c.csrf = me["csrf_token"]
    about = c.api("GET", "/about")
    check(
        about["prometheus_mode"] == "external" and about["prometheus_retention"] is None,
        "/about: history managed by your Prometheus",
    )
    check(isinstance(about["prometheus_version"], str), "/about reads the outside Prometheus")
    ping = c.api(
        "POST",
        "/instances",
        {"type_id": "ping_check", "name": PING_NAME, "config": {"host": ping_host}},
        expect=201,
    )

    def samples() -> bool:
        res = c.api("POST", "/query", {"query": "vantage_ping_check_packets_received"})
        return any(
            s["labels"].get("vantage_instance_id") == ping["id"] and float(s["values"][-1][1]) > 0
            for s in res["series"]
        )

    _wait("the ping device's samples come back through /query", samples)

    def status_up() -> bool:
        return bool(c.api("GET", f"/instances/{ping['id']}")["status"]["state"] == "up")

    _wait("the ping device is up", status_up)
    # After the samples exist: a rule scoped to one device is checked against its result.
    rule = c.api(
        "POST",
        "/alerts/rules",
        {"name": RULE_NAME, "expr": RULE_EXPR, "instance_id": ping["id"]},
        expect=201,
    )

    def firing() -> bool:
        events = c.api("GET", "/alerts/events?state=firing")
        return any(e["rule_id"] == rule["id"] for e in events)

    _wait("the alert rule fires", firing)

    node = c.api(
        "POST",
        "/instances",
        {"type_id": "linux_host", "name": EXPORTER_NAME, "config": {"host": EXPORTER_HOST}},
        expect=201,
    )

    def discovered() -> bool:
        for t in _prometheus_targets(prometheus):
            labels = t["labels"]
            if (
                labels.get("job") == "vantage-targets"
                and labels.get("vantage_instance_id") == node["id"]
            ):
                return (
                    bool(labels.get("vantage_install"))
                    and labels.get("vantage_instance") == EXPORTER_NAME
                )
        return False

    _wait("service discovery hands Prometheus the exporter target, with its labels", discovered)
    check(c.api("GET", "/alerts/rules")[0]["error"] is None, "the rule's queries succeed")
    wait_ok(c, "/healthz", {"status": "ok"})
    check(True, "/healthz is ok (metrics collected by the outside Prometheus)")
    if any(ADMIN[1] in body for body in c.bodies):
        raise Failure("a secret value appeared in an API response")


def main(argv: list[str]) -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="step", required=True)
    exp = sub.add_parser("exposure")
    exp.add_argument("--base", required=True)
    exp.add_argument("--token-file")
    exp.add_argument("--bundled", action="store_true")
    fl = sub.add_parser("flow")
    fl.add_argument("--base", required=True)
    fl.add_argument("--setup-code", required=True)
    fl.add_argument("--ping-host", required=True)
    fl.add_argument("--prometheus", required=True)
    args = parser.parse_args(argv)
    try:
        if args.step == "exposure":
            token = Path(args.token_file).read_text().strip() if args.token_file else None
            if not args.bundled and not token:
                raise Failure("--token-file is required for the lite install")
            exposure(args.base, token, args.bundled)
        else:
            flow(args.base, args.setup_code, args.ping_host, args.prometheus)
    except Failure as exc:
        sys.exit(f"FAIL: {exc}")
    print("ok: all checks passed")


if __name__ == "__main__":
    main(sys.argv[1:])

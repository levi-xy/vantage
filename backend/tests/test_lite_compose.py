"""The lite install (your own Prometheus): deploy/compose.lite.yml, the nginx forwarding
of /sd/targets and /metrics, and the scrape config in docs/OPERATIONS.md.

The lite file is the standalone file minus the bundled Prometheus, so it is checked as
exactly that: every difference is listed here. The CI job "lite" runs the real stack
(scripts/lite_smoke.sh); these tests keep the files honest between runs.
"""

from __future__ import annotations

import copy
import importlib.util
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml
from sqlalchemy import Engine

from tests.test_standalone_compose import STANDALONE, _load, _mounts

REPO = Path(__file__).resolve().parents[2]
LITE = REPO / "deploy" / "compose.lite.yml"
ENTRYPOINT = REPO / "frontend" / "docker" / "40-vantage-tls.sh"
NGINX = REPO / "frontend" / "nginx.conf"
BOOTSTRAP = REPO / "deploy" / "prometheus" / "prometheus.yml"


def _script(name: str) -> ModuleType:
    path = REPO / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(path.parent))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(path.parent))
    return module


@pytest.fixture(scope="module")
def lite() -> dict[str, Any]:
    return _load(LITE)


@pytest.fixture(scope="module")
def standalone() -> dict[str, Any]:
    return _load(STANDALONE)


def test_lite_is_the_standalone_stack_without_prometheus(
    lite: dict[str, Any], standalone: dict[str, Any]
) -> None:
    """Apply the lite install's differences to the standalone file: the rest must match,
    so hardening, network, settings and image tags never drift apart."""
    expected = copy.deepcopy(standalone)
    services = expected["services"]
    del services["prometheus"]
    for volume in ("prometheus-config", "prometheus-data"):
        del expected["volumes"][volume]
    services["init"]["command"] = [*services["init"]["command"], "--no-prometheus-config"]
    services["init"]["volumes"] = [
        v for v in services["init"]["volumes"] if not v.startswith("prometheus-config:")
    ]
    env = services["backend"]["environment"]
    del env["VANTAGE_PROMETHEUS_RETENTION"]  # the user's Prometheus keeps the history
    env["VANTAGE_PROMETHEUS_URL"] = lite["services"]["backend"]["environment"][
        "VANTAGE_PROMETHEUS_URL"
    ]
    env["VANTAGE_PROMETHEUS_MODE"] = "external"
    services["frontend"]["environment"]["VANTAGE_PROMETHEUS_ENDPOINTS"] = "true"
    assert lite == expected


def test_prometheus_url_is_required(lite: dict[str, Any]) -> None:
    url = lite["services"]["backend"]["environment"]["VANTAGE_PROMETHEUS_URL"]
    assert re.fullmatch(r"\$\{VANTAGE_PROMETHEUS_URL:\?[^}]+\}", url), url


def test_nothing_mounts_a_prometheus_volume(lite: dict[str, Any]) -> None:
    for name, service in lite["services"].items():
        assert not any(
            v.startswith("prometheus-") and v != "prometheus-token" for v in _mounts(service)
        ), name


def test_the_standalone_install_doesnt_forward_the_prometheus_paths(
    standalone: dict[str, Any],
) -> None:
    for service in standalone["services"].values():
        assert "VANTAGE_PROMETHEUS_ENDPOINTS" not in service.get("environment", {})


# The nginx forwarding, as the entrypoint writes it.


def _run_entrypoint(
    tmp_path: Path, value: str | None, extra: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    script = tmp_path / "entrypoint.sh"
    out = tmp_path / "out"
    script.write_text(ENTRYPOINT.read_text().replace("dir=/tmp/vantage-nginx", f"dir={out}"))
    env = {"PATH": "/usr/bin:/bin", **(extra or {})}
    if value is not None:
        env["VANTAGE_PROMETHEUS_ENDPOINTS"] = value
    sh = shutil.which("sh") or "/bin/sh"
    return subprocess.run(  # noqa: S603 -- fixed argv, our own script
        [sh, str(script)], env=env, capture_output=True, text=True, check=False
    )


@pytest.mark.parametrize("value", [None, "false"])
def test_by_default_nginx_forwards_nothing_new(tmp_path: Path, value: str | None) -> None:
    assert _run_entrypoint(tmp_path, value).returncode == 0
    assert (tmp_path / "out" / "prometheus-endpoints.conf").read_text() == ""


def test_lite_forwards_exactly_the_two_paths_to_fixed_uris(tmp_path: Path) -> None:
    assert _run_entrypoint(tmp_path, "true").returncode == 0
    conf = (tmp_path / "out" / "prometheus-endpoints.conf").read_text()
    locations = re.findall(r"^location (\S+) (\S+) \{", conf, re.MULTILINE)
    assert locations == [("=", "/sd/targets"), ("=", "/metrics")]
    # proxy_pass with the same fixed URI: nginx never passes the raw request path on.
    assert re.findall(r"proxy_pass (\S+);", conf) == [
        "http://backend:8000/sd/targets",
        "http://backend:8000/metrics",
    ]
    assert conf.count("proxy_set_header X-Real-IP $remote_addr;") == 2


def test_plain_http_with_the_endpoints_warns_about_the_token(tmp_path: Path) -> None:
    result = _run_entrypoint(tmp_path, "true", {"VANTAGE_HTTPS": "false"})
    assert result.returncode == 0
    assert "token crosses the network unencrypted" in result.stderr
    assert "unencrypted" not in _run_entrypoint(tmp_path, "true").stderr


@pytest.mark.parametrize("value", ["yes", "TRUE", "1", ""])
def test_any_other_value_stops_the_container(tmp_path: Path, value: str) -> None:
    result = _run_entrypoint(tmp_path, value)
    if value == "":  # unset-equivalent: the shell default applies
        assert result.returncode == 0
        return
    assert result.returncode != 0
    assert "VANTAGE_PROMETHEUS_ENDPOINTS must be true or false" in result.stderr


def test_nginx_includes_the_forwarding_inside_the_server() -> None:
    conf = NGINX.read_text()
    include = "include /tmp/vantage-nginx/prometheus-endpoints.conf;"
    assert conf.count(include) == 1
    assert conf.index("server {") < conf.index(include) < conf.index("location / {")


def test_every_backend_path_outside_the_api_is_probed(engine: Engine, db_url: str) -> None:
    """scripts/lite_check.py probes every backend route nginx must not expose: a new
    route outside /api/ has to be added there (or to its public list)."""
    from tests.test_auth import make_client

    check = _script("lite_check")
    with make_client(db_url) as client:
        paths = {
            getattr(route, "path", "")
            for route in client.app.routes  # type: ignore[attr-defined]
        }
    outside = {p for p in paths if p and not p.startswith("/api/")}
    covered = set(check.PROBES) | set(check.PUBLIC) | set(check.PROMETHEUS_PATHS)
    assert outside - covered == set(), "add these to PROBES in scripts/lite_check.py"


# The documented scrape config (docs/OPERATIONS.md), which CI feeds to its Prometheus.


@pytest.fixture(scope="module")
def scrape() -> dict[str, dict[str, Any]]:
    config = yaml.safe_load(_script("lite_scrape_config").snippet())
    assert set(config) == {"scrape_configs"}
    return {job["job_name"]: job for job in config["scrape_configs"]}


def test_snippet_has_the_recommended_jobs(scrape: dict[str, dict[str, Any]]) -> None:
    assert list(scrape) == ["vantage-targets", "vantage-backend"]


def test_snippet_keeps_the_bundled_scrape_limits(scrape: dict[str, dict[str, Any]]) -> None:
    bundled = {
        job["job_name"]: job for job in yaml.safe_load(BOOTSTRAP.read_text())["scrape_configs"]
    }
    limits = ("sample_limit", "label_limit", "label_value_length_limit", "body_size_limit")
    for key in limits:
        assert scrape["vantage-targets"][key] == bundled["vantage-targets"][key], key


def test_snippet_uses_the_token_and_verifies_tls(scrape: dict[str, dict[str, Any]]) -> None:
    sd = scrape["vantage-targets"]["http_sd_configs"]
    assert len(sd) == 1
    backend = scrape["vantage-backend"]
    assert sd[0]["url"].startswith("https://") and backend["scheme"] == "https"
    for client in (sd[0], backend):
        assert client["authorization"] == {
            "type": "Bearer",
            "credentials_file": "/etc/prometheus/vantage/prometheus_token",
        }
        assert client["tls_config"] == {"ca_file": "/etc/prometheus/vantage/tls_cert"}
    text = _script("lite_scrape_config").snippet()
    for banned in ("insecure_skip_verify", "honor_labels", "relabel_configs", "credentials:"):
        assert banned not in text, banned


def test_snippet_interval_keeps_metrics_fresh(scrape: dict[str, dict[str, Any]]) -> None:
    """Vantage calls metrics 'not collected' once its newest sample is 2 minutes old."""
    for job in scrape.values():
        assert job["scrape_interval"].endswith("s") and int(job["scrape_interval"][:-1]) <= 60


def test_snippet_render_replaces_the_example_values() -> None:
    module = _script("lite_scrape_config")
    out = module.render("10.1.2.3", "/cfg/")
    assert "192.0.2.10" not in out and "/etc/prometheus" not in out
    assert "https://10.1.2.3:8443/sd/targets" in out and "/cfg/prometheus_token" in out
    for bad in ("10.0.0.1/../x", "a b", ""):
        with pytest.raises(ValueError):
            module.render(bad, "/cfg")
    with pytest.raises(ValueError):
        module.render("10.1.2.3", "relative/dir")


def test_readme_points_to_the_lite_install() -> None:
    readme = (REPO / "README.md").read_text()
    assert "compose-lite.yml" in readme
    assert "docs/OPERATIONS.md#bring-your-own-prometheus" in readme

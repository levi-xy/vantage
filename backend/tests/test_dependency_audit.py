"""Which dependencies each audit covers (.github/workflows, .github/dependabot.yml).

Pull requests audit what the images ship; a daily run audits everything, development
tooling included, and opens an issue when it fails. These tests keep the split honest:
the PR audit has to cover exactly what the backend image installs, and the daily one
has to cover the rest.
"""

import re
from pathlib import Path
from typing import Any

import yaml

REPO = Path(__file__).resolve().parents[2]
GITHUB = REPO / ".github"


def load(path: Path) -> dict[Any, Any]:
    data: dict[Any, Any] = yaml.safe_load(path.read_text())
    return data


def steps(workflow: dict[Any, Any], job: str) -> str:
    """Every `run:` of a job, as one text."""
    return "\n".join(step.get("run", "") for step in workflow["jobs"][job]["steps"])


def test_pull_requests_audit_what_the_backend_image_installs() -> None:
    dockerfile = (REPO / "backend/Dockerfile").read_text()
    (installed,) = re.findall(r'pip install "(\.\[[^\]]*\])"', dockerfile)
    ci = steps(load(GITHUB / "workflows/ci.yml"), "backend")
    assert f'install --quiet "{installed}"' in ci  # the same extras, in a venv of its own
    assert "pip-audit -r" in ci and "--no-deps --disable-pip" in ci
    assert "pip-audit --skip-editable" not in ci  # not the dev environment


def test_pull_requests_audit_what_the_frontend_serves() -> None:
    ci = steps(load(GITHUB / "workflows/ci.yml"), "frontend")
    assert "npm audit --omit=dev --audit-level=high" in ci


def test_the_daily_audit_covers_everything_and_reports_failures() -> None:
    audit = load(GITHUB / "workflows/audit.yml")
    on = audit[True]  # YAML 1.1 reads the key `on` as True
    assert on["schedule"] and "workflow_dispatch" in on
    assert 'pip install -e ".[dev,postgres]"' in steps(audit, "backend")
    assert "pip-audit --skip-editable" in steps(audit, "backend")
    frontend = steps(audit, "frontend")
    assert "npm audit --audit-level=high" in frontend and "--omit" not in frontend
    report = audit["jobs"]["report"]
    assert report["needs"] == ["backend", "frontend"]
    assert report["if"] == "always()"  # runs when an audit failed
    assert report["permissions"] == {"issues": "write"}
    script = steps(audit, "report")
    assert "gh issue create" in script and "gh issue comment" in script
    assert "gh issue close" in script


def test_dependabot_groups_never_hold_back_security_updates() -> None:
    config = load(GITHUB / "dependabot.yml")
    ecosystems = {update["package-ecosystem"] for update in config["updates"]}
    assert {"npm", "pip", "github-actions"} <= ecosystems
    for update in config["updates"]:
        assert update["schedule"]["interval"] == "weekly"
        for group in update.get("groups", {}).values():
            assert group["applies-to"] == "version-updates"


def test_dependabot_version_updates_skip_majors_without_touching_security_updates() -> None:
    """Majors are left out with `allow` + `update-types`, documented as affecting version
    updates only; never with `ignore`, whose effect on security updates isn't documented.
    Version-update PRs are capped, so a catch-up run doesn't open (and run CI for) a
    dozen at once."""
    minor_and_patch = ["version-update:semver-minor", "version-update:semver-patch"]
    for update in load(GITHUB / "dependabot.yml")["updates"]:
        assert "ignore" not in update
        assert update["allow"] == [{"dependency-name": "*", "update-types": minor_and_patch}]
        assert update["open-pull-requests-limit"] <= 2
        for group in update.get("groups", {}).values():
            assert "major" not in group.get("update-types", [])

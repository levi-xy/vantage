"""Token admin, bearer-only auth, and separation from browser sessions."""

import hashlib
from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from app.api.deps import CSRF_HEADER
from app.core import key_check, maintenance
from app.core.auth import LoginRateLimiter
from app.core.crypto import SecretBox
from app.core.db import utcnow
from app.models import ApiToken, Role, Setting
from tests.test_auth import add_user, do_setup, login, make_client
from tests.test_key_check import OTHER_KEY, add_channel

TOKENS = "/api/v1/settings/api-tokens"
STATUS = "/api/v1/external/status"
TOKEN = "vnt_" + "ab" * 32
HASH = hashlib.sha256(TOKEN.encode()).hexdigest()
AUTH = {"Authorization": f"Bearer {TOKEN}"}
BODY = {"name": " Example ", "scopes": ["status"], "token": TOKEN}


@pytest.fixture
def admin(engine: Engine, db_url: str) -> Iterator[TestClient]:
    with make_client(db_url) as client:
        client.headers[CSRF_HEADER] = do_setup(client)["csrf_token"]
        yield client


def test_create_use_revoke_and_audit(
    admin: TestClient, session: Session, caplog: pytest.LogCaptureFixture
) -> None:
    expiry = utcnow() + timedelta(days=1)
    created = admin.post(TOKENS, json={**BODY, "expires_at": expiry.isoformat()})
    assert created.status_code == 201
    view = created.json()
    assert set(view) == {"id", "name", "scopes", "created_at", "expires_at", "last_used_at"}
    assert view["name"] == "Example" and view["scopes"] == ["status"]
    assert datetime.fromisoformat(view["expires_at"]) == expiry
    assert view["last_used_at"] is None
    assert session.scalar(select(ApiToken.token_hash)) == HASH
    duplicate = admin.post(TOKENS, json=BODY)
    assert duplicate.status_code == 409
    assert admin.get(TOKENS).json() == [view]

    # A session cannot replace a bearer token, and credentials must be unambiguous.
    for headers in (
        {},
        {"Authorization": f"Basic {TOKEN}"},
        {"Authorization": f"Bearer {HASH}"},
        {"Authorization": "Bearer vnt_" + "0" * 64},
        [*AUTH.items(), *AUTH.items()],
    ):
        denied = admin.get(STATUS, headers=headers)
        assert denied.status_code == 401
        assert denied.headers["www-authenticate"] == "Bearer"
        assert TOKEN not in denied.text and HASH not in denied.text
    assert admin.get("/api/v1/external/devices", headers=AUTH).status_code == 403
    assert admin.get(TOKENS).json() == [view]

    external = TestClient(admin.app, base_url="https://testserver", headers=AUTH)
    assert external.get(TOKENS).status_code == 401
    assert external.get("/api/v1/me").status_code == 401
    assert external.get(STATUS).status_code == 200
    listed = admin.get(TOKENS)
    assert listed.json()[0]["last_used_at"] is not None
    assert external.get(STATUS).status_code == 200
    assert admin.get(TOKENS).json() == listed.json()

    path = f"{TOKENS}/{view['id']}"
    assert admin.delete(path).status_code == 204
    assert external.get(STATUS).status_code == 401
    assert admin.delete(path).status_code == 404
    assert admin.get(TOKENS).json() == []
    audit = admin.get("/api/v1/audit")
    entries = [e for e in audit.json() if e["target_type"] == "api_token"]
    assert [e["action"] for e in entries] == ["delete", "create"]
    assert all(e["target_id"] == view["id"] and e["actor_type"] == "user" for e in entries)
    assert entries[1]["changes"]["token"] == "<changed>"
    for text in (created.text, duplicate.text, listed.text, audit.text, caplog.text):
        assert TOKEN not in text and HASH not in text and "********" not in text


def test_admin_and_csrf_required(admin: TestClient, session: Session) -> None:
    token_id = admin.post(TOKENS, json=BODY).json()["id"]
    path = f"{TOKENS}/{token_id}"
    del admin.headers[CSRF_HEADER]
    assert admin.post(TOKENS, json=BODY).status_code == 403
    assert admin.delete(path).status_code == 403
    admin.cookies.clear()
    assert admin.post(TOKENS, json=BODY).status_code == 401
    assert admin.delete(path).status_code == 401
    add_user(session, "viewer", Role.VIEWER)
    admin.headers[CSRF_HEADER] = login(admin, "viewer")["csrf_token"]
    assert admin.get(TOKENS).status_code == 403
    assert admin.post(TOKENS, json=BODY).status_code == 403
    assert admin.delete(path).status_code == 403
    assert admin.get(STATUS, headers=AUTH).status_code == 200


def test_validation_and_expiry(admin: TestClient, session: Session) -> None:
    invalid: dict[str, Any]
    for invalid in (
        {"name": "   "},
        {"name": "x" * 65},
        {"name": "a\x00b"},
        {"token": TOKEN[:-1]},
        {"token": TOKEN.upper()},
        {"scopes": []},
        {"scopes": ["status", "status"]},
        {"scopes": ["admin"]},
        {"expires_at": "2099-01-01T00:00:00"},
        {"expires_at": utcnow().isoformat()},
        {"role": "admin"},
    ):
        response = admin.post(TOKENS, json={**BODY, **invalid})
        assert response.status_code == 422
        assert TOKEN[:-1] not in response.text and TOKEN.upper() not in response.text
    assert admin.get(TOKENS).json() == []
    token_id = admin.post(TOKENS, json=BODY).json()["id"]
    row = session.get(ApiToken, UUID(token_id))
    assert row is not None
    row.expires_at = utcnow() - timedelta(seconds=1)
    session.commit()
    assert admin.get(STATUS, headers=AUTH).status_code == 401
    assert admin.get(TOKENS).json()[0]["last_used_at"] is None


def test_maintenance_and_key_mismatch(admin: TestClient, session: Session) -> None:
    token_id = admin.post(TOKENS, json=BODY).json()["id"]
    path = f"{TOKENS}/{token_id}"
    heartbeat = admin.app.state.heartbeat  # type: ignore[attr-defined]
    heartbeat.holder = maintenance.Holder.from_value({})
    assert admin.post(TOKENS, json=BODY).status_code == 503
    assert admin.delete(path).status_code == 503
    assert admin.get(STATUS, headers=AUTH).status_code == 200
    assert admin.get(TOKENS).json()[0]["last_used_at"] is None
    heartbeat.holder = None

    add_channel(session, OTHER_KEY)
    check = session.get(Setting, key_check.KEY_CHECK_KEY)
    assert check is not None
    check.value = key_check.seal(SecretBox(OTHER_KEY))
    session.commit()
    # Only a hash is stored, so a key mismatch blocks neither creating nor revoking.
    response = admin.post(TOKENS, json={**BODY, "token": "vnt_" + "c" * 64})
    assert response.status_code == 201
    assert admin.delete(path).status_code == 204
    assert [row["id"] for row in admin.get(TOKENS).json()] == [response.json()["id"]]


def test_limit_invalid_attempts_and_valid_token_use(admin: TestClient) -> None:
    assert admin.post(TOKENS, json=BODY).status_code == 201
    state: Any = admin.app.state  # type: ignore[attr-defined]
    now = 0.0
    state.api_token_limiter = LoginRateLimiter(
        {"client": 2, "id": 1}, window_seconds=60, clock=lambda: now
    )
    assert admin.get(STATUS).status_code == 401
    assert admin.get(STATUS, headers={"Authorization": "Bearer invalid"}).status_code == 401
    limited = admin.get(STATUS, headers=AUTH)
    assert limited.status_code == 429 and int(limited.headers["retry-after"]) > 0
    now += 61
    assert admin.get(STATUS, headers=AUTH).status_code == 200
    assert admin.get(STATUS, headers=AUTH).status_code == 429
    assert admin.get(TOKENS).status_code == 200

"""Admin-managed credentials, accepted only on scoped external read routes."""

import hashlib
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StringConstraints,
    field_validator,
)
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError

from app.api.deps import AdminDep, ClientAddressDep, DbDep
from app.core import audit
from app.core.auth import LoginRateLimiter
from app.core.db import utcnow
from app.models import ApiToken

router = APIRouter(prefix="/settings/api-tokens")
Scope = Literal["status", "devices", "metrics", "alerts", "sites"]
TOKEN_LIMITS = {"client": 120, "id": 60}
_TOKEN = re.compile(r"vnt_[0-9a-f]{64}")
_LAST_USED_RESOLUTION = timedelta(minutes=1)
BearerDep = Annotated[HTTPAuthorizationCredentials | None, Depends(HTTPBearer(auto_error=False))]


class TokenCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    scopes: list[Scope] = Field(min_length=1, max_length=5)
    expires_at: AwareDatetime | None = None
    token: SecretStr

    @field_validator("name")
    @classmethod
    def printable(cls, name: str) -> str:
        if not name.isprintable():
            raise ValueError("invalid name")
        return name

    @field_validator("scopes")
    @classmethod
    def unique_scopes(cls, scopes: list[Scope]) -> list[Scope]:
        if len(set(scopes)) != len(scopes):
            raise ValueError("duplicate scope")
        return scopes

    @field_validator("expires_at")
    @classmethod
    def future(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        try:
            value = value.astimezone(UTC)
        except OverflowError:
            raise ValueError("invalid expiry") from None
        if value <= utcnow():
            raise ValueError("expiry must be in the future")
        return value

    @field_validator("token")
    @classmethod
    def valid_token(cls, token: SecretStr) -> SecretStr:
        if not _TOKEN.fullmatch(token.get_secret_value()):
            raise ValueError("invalid token format")
        return token


class TokenView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    scopes: list[Scope]
    created_at: datetime
    expires_at: datetime | None
    last_used_at: datetime | None


def _digest(value: str) -> str:
    # Generated from 32 random bytes in the browser. Only this digest is persisted.
    return hashlib.sha256(value.encode("ascii")).hexdigest()


@router.get("")
def list_tokens(_auth: AdminDep, db: DbDep) -> list[TokenView]:
    rows = db.scalars(select(ApiToken).order_by(ApiToken.created_at.desc(), ApiToken.id))
    return [TokenView.model_validate(row) for row in rows]


@router.post("", status_code=201)
def create_token(body: TokenCreate, auth: AdminDep, db: DbDep) -> TokenView:
    # Not a secret write: only the token's hash is stored, nothing is encrypted, so a
    # master key mismatch doesn't block it.
    row = ApiToken(
        name=body.name,
        scopes=body.scopes,
        token_hash=_digest(body.token.get_secret_value()),
        expires_at=body.expires_at,
    )
    db.add(row)
    try:
        db.flush()
    except IntegrityError:
        raise HTTPException(409, "token already registered") from None
    audit.record(
        db,
        actor_type=audit.ActorType.USER,
        user_id=auth.user.id,
        action=audit.Action.CREATE,
        target_type="api_token",
        target_id=row.id,
        changes=body,
    )
    db.commit()
    return TokenView.model_validate(row)


@router.delete("/{token_id}", status_code=204)
def revoke_token(token_id: UUID, auth: AdminDep, db: DbDep) -> None:
    name = db.scalar(delete(ApiToken).where(ApiToken.id == token_id).returning(ApiToken.name))
    if name is None:
        raise HTTPException(404, "token not found")
    audit.record(
        db,
        actor_type=audit.ActorType.USER,
        user_id=auth.user.id,
        action=audit.Action.DELETE,
        target_type="api_token",
        target_id=token_id,
        changes={"name": name},
    )
    db.commit()


def _limit(limiter: LoginRateLimiter, key: str) -> None:
    # Every request consumes a slot, even a success. Independent from login attempts.
    wait = limiter.acquire([key])
    if wait is not None:
        raise HTTPException(429, "too many requests", headers={"Retry-After": str(wait)})


def require_scope(scope: Scope) -> Callable[..., str]:
    """Never fall back to session cookies or to the Prometheus scrape credential."""

    def authorize(request: Request, client: ClientAddressDep, bearer: BearerDep, db: DbDep) -> str:
        limiter: LoginRateLimiter = request.app.state.api_token_limiter
        _limit(limiter, f"client:{client}")
        denied = HTTPException(401, "invalid token", headers={"WWW-Authenticate": "Bearer"})
        if (
            bearer is None
            or len(request.headers.getlist("authorization")) != 1
            or not _TOKEN.fullmatch(bearer.credentials)
        ):
            raise denied

        digest = _digest(bearer.credentials)
        row = db.scalar(select(ApiToken).where(ApiToken.token_hash == digest))
        now = utcnow()
        if row is None or (row.expires_at is not None and row.expires_at <= now):
            raise denied
        token_id = str(row.id)
        _limit(limiter, f"id:{token_id}")
        if scope not in row.scopes:
            raise HTTPException(403, "insufficient scope")

        cutoff = now - _LAST_USED_RESOLUTION
        if not request.app.state.heartbeat.maintenance and (
            row.last_used_at is None or row.last_used_at <= cutoff
        ):
            # A concurrent revoke must not resurrect the row, nor a slower request
            # move the timestamp backwards.
            db.execute(
                update(ApiToken)
                .where(
                    ApiToken.id == row.id,
                    ApiToken.last_used_at.is_(None) | (ApiToken.last_used_at <= cutoff),
                )
                .values(last_used_at=now)
            )
        # Return the connection before a handler can await Prometheus (issue #177).
        db.commit()
        return token_id

    return authorize

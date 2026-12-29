"""Settings → Network (maintainer-approved 2026-12-28): reverse proxies and public host names.

``GET/PUT /settings/network`` and ``GET /settings/network/check`` (admin). See
app.core.network_settings for what the values do.
"""

import threading
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from app.api.deps import AdminDep, ClientAddressDep, DbDep, SettingsDep
from app.core import audit
from app.core.client_address import (
    CLIENT_ADDRESS_HEADER,
    FORWARDED_FOR_HEADER,
    is_listed,
    nearest_address,
)
from app.core.config import host_allowed
from app.core.network_settings import (
    MAX_ENTRIES,
    SETTING_KEY,
    NetworkSettingsError,
    NetworkState,
    default_gateways,
    parse,
)
from app.models import Setting

router = APIRouter()
# Saves (transaction + state update) run one at a time, so memory ends on the last commit.
_save_lock = threading.Lock()

_Entry = Annotated[str, Field(max_length=255)]
_MAX_SHOWN = 255


class NetworkIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    upstream_proxies: Annotated[list[_Entry], Field(max_length=MAX_ENTRIES)]
    public_hosts: Annotated[list[_Entry], Field(max_length=MAX_ENTRIES)]


class NetworkOut(BaseModel):
    upstream_proxies: list[str]
    public_hosts: list[str]
    public_hosts_source: Literal["settings", "environment"]
    environment_public_hosts: list[str]


class WebSocketRefusalOut(BaseModel):
    last_refusal_reason: str
    last_refusal_at: datetime
    origin_host: str
    host: str


class NetworkCheck(BaseModel):
    host: str
    # Whether the Host is in the list in effect; null when the list is empty (any Host).
    host_listed: bool | None
    forwarded_proto: str | None
    # The address the request reached Vantage's web server from (the proxy, if any).
    proxy_address: str | None
    via_upstream_proxy: bool
    # The proxy address is the Docker network's gateway, an address many clients share.
    proxy_is_gateway: bool
    forwarded_for_count: int
    client_address: str
    websocket: WebSocketRefusalOut | None


def _network(request: Request) -> NetworkState:
    state: NetworkState = request.app.state.network
    return state


def _view(state: NetworkState) -> NetworkOut:
    values = state.values.to_json()
    return NetworkOut(
        upstream_proxies=values["upstream_proxies"],
        public_hosts=values["public_hosts"],
        public_hosts_source=state.public_hosts_source,
        environment_public_hosts=list(state.environment_public_hosts),
    )


@router.get("/settings/network")
def get_network(request: Request, _auth: AdminDep) -> NetworkOut:
    return _view(_network(request))


@router.put("/settings/network")
def put_network(body: NetworkIn, request: Request, auth: AdminDep, db: DbDep) -> NetworkOut:
    state = _network(request)
    try:
        values = parse(body.upstream_proxies, body.public_hosts)
    except NetworkSettingsError as exc:
        raise HTTPException(422, str(exc)) from None
    host = request.headers.get("host", "")
    # Checked even while VANTAGE_PUBLIC_HOSTS wins: the saved list takes over once the
    # variable is removed, so it must already let this admin in.
    if values.public_hosts and not host_allowed(host, values.public_hosts):
        raise HTTPException(
            422,
            f"the list must include the name you're using now ({host[:64]}), "
            "or saving it would lock you out",
        )
    with _save_lock:
        old = state.values.to_json()
        new = values.to_json()
        if old == new:
            return _view(state)  # nothing changed: no write, no audit entry
        row = db.get(Setting, SETTING_KEY)
        if row is None:
            db.add(Setting(key=SETTING_KEY, value=new))
        else:
            row.value = new
        audit.record(
            db,
            actor_type=audit.ActorType.USER,
            action=audit.Action.UPDATE,
            target_type="settings",
            target_id=SETTING_KEY,
            user_id=auth.user.id,
            changes={"from": old, "to": new},
        )
        db.commit()
        state.values = values
    return _view(state)


@router.get("/settings/network/check")
def check_network(
    request: Request, _auth: AdminDep, settings: SettingsDep, client: ClientAddressDep
) -> NetworkCheck:
    """What this request looked like when it arrived, for the admin to compare with their
    proxy's setup. Only the headers named here; never cookies."""
    state = _network(request)
    host = request.headers.get("host", "")
    allowed = state.public_hosts
    proxy = nearest_address(
        request.client.host if request.client else None,
        request.headers.getlist(CLIENT_ADDRESS_HEADER),
        settings.trusted_proxies,
    )
    forwarded_for = request.headers.getlist(FORWARDED_FOR_HEADER)
    proto = request.headers.get("x-forwarded-proto")
    refusal = state.last_ws_refusal
    return NetworkCheck(
        host=host[:_MAX_SHOWN],
        host_listed=host_allowed(host, allowed) if allowed else None,
        forwarded_proto=proto[:16] if proto else None,
        proxy_address=str(proxy) if proxy is not None else None,
        via_upstream_proxy=proxy is not None and is_listed(proxy, state.upstream_proxies),
        proxy_is_gateway=proxy is not None and proxy in default_gateways(),
        forwarded_for_count=sum(len(v.split(",")) for v in forwarded_for),
        client_address=client,
        websocket=(
            WebSocketRefusalOut(
                last_refusal_reason=refusal.reason,
                last_refusal_at=refusal.at,
                origin_host=refusal.origin_host,
                host=refusal.host,
            )
            if refusal is not None
            else None
        ),
    )

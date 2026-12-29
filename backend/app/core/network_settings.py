"""Reverse-proxy settings an admin edits in Settings → Network (maintainer-approved 2026-12-28).

The ``settings`` row ``network`` = ``{upstream_proxies, public_hosts}``:

- ``upstream_proxies``: the admin's own reverse proxies in front of Vantage. Behind one of
  them the client address comes from ``X-Forwarded-For`` (app.core.client_address). Not
  the bundled nginx: that stays ``VANTAGE_TRUSTED_PROXIES``.
- ``public_hosts``: the names the dashboard is opened by, as ``VANTAGE_PUBLIC_HOSTS``.
  When that variable is set it wins and the row's list is ignored; that is also the way
  back in after saving a wrong list.

The backend runs one process, so :class:`NetworkState` (on ``app.state.network``) holds the
values in memory: loaded at startup, replaced on PUT, effective at once.
"""

import logging
import socket
import struct
from dataclasses import dataclass
from datetime import UTC, datetime
from ipaddress import IPv4Address
from pathlib import Path
from typing import Literal

from sqlalchemy.orm import Session

from app.core.client_address import IPNetwork, TrustedProxiesError, parse_trusted_proxies
from app.core.config import ConfigError, _parse_public_hosts
from app.models import Setting

log = logging.getLogger(__name__)

SETTING_KEY = "network"
MAX_ENTRIES = 16
# Wider ranges would let ordinary clients inside them choose their own address.
MIN_PREFIX = {4: 16, 6: 48}
_MAX_ENTRY_LENGTH = 255


ROUTE_TABLE = Path("/proc/net/route")


def default_gateways(route_table: Path = ROUTE_TABLE) -> frozenset[IPv4Address]:
    """The IPv4 default gateways of the backend's network namespace.

    In the compose stack that is the Docker network's gateway: connections Docker's
    userland proxy forwards to a published port (a browser on the host with
    ``VANTAGE_BIND_ADDRESS=127.0.0.1``, an SSH tunnel, IPv6 clients of an IPv4-only
    network) reach nginx from it, so it is an address many clients share. Empty when the
    table can't be read (not Linux)."""
    try:
        lines = route_table.read_text().splitlines()[1:]
    except OSError:
        return frozenset()
    gateways: set[IPv4Address] = set()
    for line in lines:
        fields = line.split()
        if len(fields) < 3 or fields[1] != "00000000":
            continue
        try:
            raw = struct.pack("<I", int(fields[2], 16))
        except (ValueError, struct.error):
            continue
        gateway = IPv4Address(socket.inet_ntoa(raw))
        if not gateway.is_unspecified:
            gateways.add(gateway)
    return frozenset(gateways)


class NetworkSettingsError(ValueError):
    """A list entry that can't be saved; the message names it and says why."""


@dataclass(frozen=True)
class NetworkValues:
    upstream_proxies: tuple[IPNetwork, ...] = ()
    public_hosts: tuple[str, ...] = ()

    def to_json(self) -> dict[str, list[str]]:
        return {
            "upstream_proxies": [str(n) for n in self.upstream_proxies],
            "public_hosts": list(self.public_hosts),
        }


def _entries(raw: list[str], what: str) -> list[str]:
    entries = [e.strip() for e in raw if e.strip()]
    if len(entries) > MAX_ENTRIES:
        raise NetworkSettingsError(f"at most {MAX_ENTRIES} {what}")
    for entry in entries:
        if len(entry) > _MAX_ENTRY_LENGTH or "," in entry or any(c.isspace() for c in entry):
            raise NetworkSettingsError(f"{what}: {entry[:64]!r} is not one entry")
    return entries


def parse_upstream_proxies(raw: list[str]) -> tuple[IPNetwork, ...]:
    networks: list[IPNetwork] = []
    for entry in _entries(raw, "proxy addresses"):
        try:
            (network,) = parse_trusted_proxies(entry, name="proxy address")
        except TrustedProxiesError:
            raise NetworkSettingsError(
                f"{entry[:64]!r} is not an address or CIDR (or has host bits set; IPv4-mapped "
                "addresses are written as IPv4)"
            ) from None
        if network.prefixlen < MIN_PREFIX[network.version]:
            raise NetworkSettingsError(
                f"{entry!r} is too wide: list the proxy's own address, or at most a "
                f"/{MIN_PREFIX[network.version]}"
            )
        if network not in networks:
            networks.append(network)
    return tuple(networks)


def parse_public_hosts(raw: list[str]) -> tuple[str, ...]:
    hosts: list[str] = []
    for entry in _entries(raw, "host names"):
        try:
            (host,) = _parse_public_hosts(entry)
        except (ConfigError, ValueError):
            raise NetworkSettingsError(f"{entry[:64]!r} is not a host or host:port") from None
        if host not in hosts:
            hosts.append(host)
    return tuple(hosts)


def parse(upstream_proxies: list[str], public_hosts: list[str]) -> NetworkValues:
    return NetworkValues(parse_upstream_proxies(upstream_proxies), parse_public_hosts(public_hosts))


def stored(db: Session) -> NetworkValues:
    """The saved values; empty when there is no row. A damaged row counts as empty (logged),
    which is the behaviour of an install that never saved any."""
    row = db.get(Setting, SETTING_KEY)
    if row is None:
        return NetworkValues()
    value = row.value
    try:
        if not isinstance(value, dict):
            raise NetworkSettingsError("not an object")
        proxies, hosts = value.get("upstream_proxies", []), value.get("public_hosts", [])
        if not (isinstance(proxies, list) and isinstance(hosts, list)):
            raise NetworkSettingsError("not lists")
        if not all(isinstance(e, str) for e in [*proxies, *hosts]):
            raise NetworkSettingsError("not strings")
        return parse(proxies, hosts)
    except NetworkSettingsError:
        log.warning("the saved network settings can't be read; using none until saved again")
        return NetworkValues()


@dataclass(frozen=True)
class WebSocketRefusal:
    reason: str
    at: datetime
    origin_host: str
    host: str


class NetworkState:
    """The values in effect, plus the last refused WebSocket handshake (for the check)."""

    def __init__(self, environment_public_hosts: tuple[str, ...] = ()) -> None:
        self.environment_public_hosts = environment_public_hosts
        self.values = NetworkValues()
        self.last_ws_refusal: WebSocketRefusal | None = None

    def load(self, db: Session) -> None:
        self.values = stored(db)

    @property
    def upstream_proxies(self) -> tuple[IPNetwork, ...]:
        return self.values.upstream_proxies

    @property
    def public_hosts_source(self) -> Literal["settings", "environment"]:
        return "environment" if self.environment_public_hosts else "settings"

    @property
    def public_hosts(self) -> tuple[str, ...]:
        """The list in effect; empty = any Host."""
        return self.environment_public_hosts or self.values.public_hosts

    def note_ws_refusal(self, reason: str, origin_host: str, host: str) -> None:
        self.last_ws_refusal = WebSocketRefusal(
            reason, datetime.now(UTC), origin_host[:255], host[:255]
        )

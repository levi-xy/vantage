"""Find devices on a network (maintainer-approved 2026-12-30, Contract 5 "Network scan").

An admin starts a scan by hand from Add device; it is never scheduled. Every address of
an IPv4 range (/24 to /32) gets one ICMP echo through the guarded ping client, so the
guard checks each address exactly as it would a new device's, and refused addresses are
skipped without a packet. Addresses that answer get a reverse DNS lookup. Nothing else is
sent to the hosts found: no port probes, no SNMP. Nothing is stored.
"""

import asyncio
import re
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network, ip_network

from app.core.net_guard import (
    GuardedPingClient,
    IcmpUnavailableError,
    NetGuard,
    NetGuardError,
    PingError,
)

MIN_PREFIX = 24  # at most 254 host addresses per scan
CONCURRENCY = 32
REPLY_TIMEOUT = 1.0  # seconds to wait for each address's one echo reply
PING_TOTAL_TIMEOUT = 3.0  # per address, in case the socket layer stalls
SCAN_TIMEOUT = 30.0  # the whole scan, names included
NAME_TIMEOUT = 2.0  # per reverse DNS lookup
MAX_NAME = 253

# A host name as DNS returns it: labels of letters, digits, '-' and '_' (which some LANs
# use), dot-separated. Anything else from a PTR record is dropped, not shown.
_LABEL = r"[A-Za-z0-9_][A-Za-z0-9_-]{0,62}"
_NAME = re.compile(rf"^{_LABEL}(?:\.{_LABEL})*$")

ReverseLookup = Callable[[str], Awaitable[str | None]]


class ScanRangeError(ValueError):
    """The requested range can't be scanned; the message says why."""


@dataclass(frozen=True)
class Found:
    address: IPv4Address
    rtt_ms: float
    name: str | None


@dataclass(frozen=True)
class ScanResult:
    network: IPv4Network
    scanned: int
    skipped: int
    found: list[Found]


def parse_range(text: str) -> IPv4Network:
    """The IPv4 network to scan. Host bits are allowed and dropped (``10.0.0.7/24`` is
    ``10.0.0.0/24``); a bare address is a /32."""
    try:
        network = ip_network(text.strip(), strict=False)
    except ValueError:
        raise ScanRangeError(f"{text[:64]!r} is not an IPv4 network such as 10.0.0.0/24") from None
    if not isinstance(network, IPv4Network):
        raise ScanRangeError("only IPv4 networks can be scanned")
    if network.prefixlen < MIN_PREFIX:
        raise ScanRangeError(
            f"{network} is too large: scan at most a /{MIN_PREFIX} (254 addresses) at a time"
        )
    return network


def clean_name(name: str) -> str | None:
    """A reverse DNS answer as shown: a plain host name without the trailing dot, or None."""
    name = name.rstrip(".")
    return name.lower() if len(name) <= MAX_NAME and _NAME.match(name) else None


async def reverse_name(address: str) -> str | None:
    """The PTR name of an address through the system resolver, or None."""
    loop = asyncio.get_running_loop()
    try:
        async with asyncio.timeout(NAME_TIMEOUT):
            host, _ = await loop.getnameinfo((address, 0), socket.NI_NAMEREQD)
    except (OSError, TimeoutError):
        return None
    return clean_name(host)


async def scan(
    guard: NetGuard, network: IPv4Network, *, lookup: ReverseLookup = reverse_name
) -> ScanResult:
    """Ping every host address of ``network`` once, through ``guard``.

    Raises :class:`IcmpUnavailableError` when this process may not send ICMP at all.
    Addresses still unanswered when :data:`SCAN_TIMEOUT` runs out count as silent.
    """
    addresses = list(network.hosts())
    gate = asyncio.Semaphore(CONCURRENCY)
    answered: dict[IPv4Address, float] = {}
    names: dict[IPv4Address, str | None] = {}
    skipped = 0

    async def probe(address: IPv4Address) -> None:
        nonlocal skipped
        async with gate:
            client = GuardedPingClient(
                guard,
                str(address),
                count=1,
                reply_timeout=REPLY_TIMEOUT,
                total_timeout=PING_TOTAL_TIMEOUT,
            )
            try:
                result = await client.ping()
            except NetGuardError:
                skipped += 1  # refused by the guard: never pinged
                return
            except IcmpUnavailableError:
                raise
            except PingError:
                return  # e.g. no route: counts as silent
            if result.rtt_min is not None:
                answered[address] = round(result.rtt_min * 1000, 2)

    async def name(address: IPv4Address) -> None:
        async with gate:
            names[address] = await lookup(str(address))

    try:
        async with asyncio.timeout(SCAN_TIMEOUT):
            try:
                async with asyncio.TaskGroup() as tasks:
                    for address in addresses:
                        tasks.create_task(probe(address))
            except* IcmpUnavailableError as group:
                raise group.exceptions[0] from None
            async with asyncio.TaskGroup() as tasks:
                for address in answered:
                    tasks.create_task(name(address))
    except TimeoutError:
        pass  # report what was found in time
    found = [Found(address=a, rtt_ms=answered[a], name=names.get(a)) for a in sorted(answered)]
    return ScanResult(network=network, scanned=len(addresses), skipped=skipped, found=found)

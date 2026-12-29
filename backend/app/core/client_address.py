"""The address of the client behind a request, honouring trusted reverse proxies (M1.7).

Trust is decided only by the direct TCP peer. When the peer is in
``VANTAGE_TRUSTED_PROXIES``, the client address is read from the single
``X-Real-IP`` header, which the bundled nginx *overwrites* with ``$remote_addr``.
``X-Forwarded-For`` is read only behind an *upstream* proxy: a reverse proxy the admin
runs in front of Vantage and lists in Settings → Network (the ``settings`` row
``network``). When the address found above is one of them, the header (the one nginx
sends, with the proxy's address appended) is walked from the right, skipping listed
proxies, and the first other entry is the client. Clients can prepend anything to it, so
only entries added by listed proxies are believed.

Every part of the app that needs the client address uses :func:`resolve_client_address`
(through ``get_client_address`` in ``app.api.deps``), so the login limiter and anything
else that records an address agree. An IPv6 client is identified by its /64, because
one host usually controls a whole /64 and could otherwise rotate through its addresses.
"""

from collections.abc import Iterable, Sequence
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_address, ip_network

IPNetwork = IPv4Network | IPv6Network
IPAddress = IPv4Address | IPv6Address

# The one header read from a trusted proxy. nginx sets it with
# `proxy_set_header X-Real-IP $remote_addr;`, which replaces any value the client sent.
CLIENT_ADDRESS_HEADER = "x-real-ip"

# Read only behind an upstream proxy (see the module docstring).
FORWARDED_FOR_HEADER = "x-forwarded-for"

# Used when the server gives no peer address at all (not seen with uvicorn over TCP).
UNKNOWN_CLIENT = "unknown"

# IPv6 clients are identified by this prefix length.
IPV6_CLIENT_PREFIX = 64


class TrustedProxiesError(ValueError):
    """``VANTAGE_TRUSTED_PROXIES`` holds something that isn't a CIDR or an address."""


def parse_trusted_proxies(raw: str, name: str = "VANTAGE_TRUSTED_PROXIES") -> tuple[IPNetwork, ...]:
    """Parse a comma- or whitespace-separated list of CIDRs (a bare address is a /32 or /128).

    Empty means "trust nobody". Host bits set (``10.0.0.5/24``) are refused, since that's
    usually a typo for a narrower range.
    """
    networks: list[IPNetwork] = []
    for position, entry in enumerate(raw.replace(",", " ").split(), start=1):
        try:
            network = ip_network(entry, strict=True)
        except ValueError:
            raise TrustedProxiesError(
                f"{name} entry {position} is not a valid CIDR or address "
                "(or has host bits set); use e.g. 192.168.255.242/32"
            ) from None
        if isinstance(network, IPv6Network) and network.network_address.ipv4_mapped is not None:
            # Peers are compared in their IPv4 form, so this entry would never match.
            raise TrustedProxiesError(
                f"{name} entry {position}: write IPv4-mapped addresses as IPv4"
            )
        networks.append(network)
    return tuple(networks)


def _parse_address(value: str) -> IPAddress | None:
    """A valid IP address in one canonical form.

    IPv4-mapped IPv6 (``::ffff:192.0.2.1``) becomes IPv4, and an IPv6 zone
    (``fe80::1%eth0``) is dropped, so one client can't show up under many spellings.
    """
    try:
        address = ip_address(value.strip())
    except ValueError:
        return None
    if isinstance(address, IPv6Address):
        mapped = address.ipv4_mapped
        return mapped if mapped is not None else IPv6Address(int(address))
    return address


def _client_id(address: IPAddress) -> str:
    """IPv4 as the address, IPv6 as its /64 (``2001:db8:1:2::/64``)."""
    if isinstance(address, IPv6Address):
        return str(IPv6Network((address, IPV6_CLIENT_PREFIX), strict=False))
    return str(address)


def _is_trusted(peer: IPAddress, trusted: Iterable[IPNetwork]) -> bool:
    return any(peer.version == net.version and peer in net for net in trusted)


def _behind_upstream(
    proxy: IPAddress, forwarded_for: Sequence[str], upstream: Sequence[IPNetwork]
) -> IPAddress:
    """The client behind the listed upstream proxy ``proxy``: the right-most entry of the
    single ``X-Forwarded-For`` header that isn't a listed proxy. Any doubt (no header,
    several, an entry that isn't an address, nothing but listed proxies) keeps ``proxy``."""
    if len(forwarded_for) != 1:
        return proxy
    for entry in reversed(forwarded_for[0].split(",")):
        address = _parse_address(entry)
        if address is None:
            return proxy
        if not _is_trusted(address, upstream):
            return address
    return proxy


def nearest_address(
    peer: str | None, header_values: Sequence[str], trusted: Sequence[IPNetwork]
) -> IPAddress | None:
    """The address the request came from, before any upstream proxy is looked through:
    ``X-Real-IP`` when the peer is a trusted proxy and it holds exactly one valid address,
    else the peer. None when the peer isn't an IP address."""
    peer_address = _parse_address(peer) if peer is not None else None
    if peer_address is None:
        return None
    if trusted and _is_trusted(peer_address, trusted) and len(header_values) == 1:
        forwarded = _parse_address(header_values[0])
        if forwarded is not None:
            return forwarded
    return peer_address


def is_listed(address: IPAddress, networks: Sequence[IPNetwork]) -> bool:
    return _is_trusted(address, networks)


def resolve_client_address(
    peer: str | None,
    header_values: Sequence[str],
    trusted: Sequence[IPNetwork],
    forwarded_for: Sequence[str] = (),
    upstream: Sequence[IPNetwork] = (),
) -> str:
    """The client address for a request whose direct TCP peer is ``peer``.

    ``header_values`` are every ``X-Real-IP`` value on the request. They are used only
    when the peer is a trusted proxy and there is exactly one valid IP address among
    them (one header, one value); anything else falls back to the peer. When the address
    found that way is in ``upstream``, ``forwarded_for`` (every ``X-Forwarded-For`` value)
    names the client behind it (see :func:`_behind_upstream`).

    Returned in canonical text form: an IPv4 address (IPv4-mapped IPv6 included), or
    an IPv6 client's /64 network. The trust checks use full addresses.
    """
    if peer is None:
        return UNKNOWN_CLIENT
    address = nearest_address(peer, header_values, trusted)
    if address is None:
        # Not an IP (e.g. a Unix socket path, or the test client): never a trusted proxy.
        return peer
    if upstream and _is_trusted(address, upstream):
        address = _behind_upstream(address, forwarded_for, upstream)
    return _client_id(address)

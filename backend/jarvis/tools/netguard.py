"""SSRF guard for web_fetch (ADR-0009).

Only http/https to public addresses. Every connection, including each redirect hop, is
resolved here, checked, and then made *to the checked IP* (the TLS name stays the
hostname), so a DNS answer can't change between the check and the connect (rebinding).
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable, Iterable
from urllib.parse import urlsplit

import httpcore

IP = ipaddress.IPv4Address | ipaddress.IPv6Address
Resolver = Callable[[str, int], Awaitable[list[str]]]
IPPolicy = Callable[[IP], bool]

_CGNAT = ipaddress.ip_network("100.64.0.0/10")


class BlockedURL(ValueError):
    """The URL or the address it resolves to is not allowed."""


def is_public_ip(ip: IP) -> bool:
    """True only for globally routable unicast addresses."""
    if isinstance(ip, ipaddress.IPv6Address):
        mapped = ip.ipv4_mapped or ip.sixtofour or (ip.teredo[1] if ip.teredo else None)
        if mapped is not None:
            return is_public_ip(mapped)
    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT:
        return False
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def check_url(url: str) -> tuple[str, str, int]:
    """Scheme, host and port of an allowed URL, or BlockedURL."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as e:
        raise BlockedURL(f"not a valid URL ({e})") from e
    if parts.scheme not in ("http", "https"):
        raise BlockedURL(f"only http and https URLs can be read, not {parts.scheme or 'none'}:")
    host = parts.hostname
    if not host:
        raise BlockedURL("the URL has no host")
    if parts.username or parts.password:
        raise BlockedURL("URLs with a username or password are not allowed")
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        raise BlockedURL(f"{host} is a local address")
    return parts.scheme, host, port or (443 if parts.scheme == "https" else 80)


async def system_resolver(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(
        host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP
    )
    return list(dict.fromkeys(info[4][0] for info in infos))


async def allowed_addresses(
    host: str, port: int, resolver: Resolver, policy: IPPolicy
) -> list[str]:
    """Resolve `host`; refuse if any address is not public (no mixed answers)."""
    try:
        literal = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        literal = None
    if literal is not None:
        addrs: Iterable[str] = [str(literal)]
    else:
        try:
            addrs = await resolver(host, port)
        except OSError as e:
            raise BlockedURL(f"couldn't resolve {host}") from e
    out = []
    for a in addrs:
        ip = ipaddress.ip_address(a.split("%", 1)[0])
        if not policy(ip):
            raise BlockedURL(f"{host} points to a private or reserved address ({ip})")
        out.append(str(ip))
    if not out:
        raise BlockedURL(f"couldn't resolve {host}")
    return out


class GuardedBackend(httpcore.AsyncNetworkBackend):
    """httpcore network backend that connects only to checked, public addresses."""

    def __init__(self, resolver: Resolver, policy: IPPolicy) -> None:
        self._inner = httpcore.AnyIOBackend()
        self._resolver = resolver
        self._policy = policy

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109 (httpcore interface)
        local_address: str | None = None,
        socket_options=None,
    ) -> httpcore.AsyncNetworkStream:
        addrs = await allowed_addresses(host, port, self._resolver, self._policy)
        last: Exception | None = None
        for a in addrs:
            try:
                return await self._inner.connect_tcp(
                    a,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout, OSError) as e:
                last = e
        raise httpcore.ConnectError(str(last) if last else f"couldn't connect to {host}")

    async def connect_unix_socket(self, *args, **kwargs):  # pragma: no cover
        raise httpcore.ConnectError("unix sockets are not allowed")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)

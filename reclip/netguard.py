"""Guard against download targets that point back inside the network.

ReClip hands a user-supplied URL to yt-dlp, so without a check a caller could
ask the server to fetch ``http://169.254.169.254/`` (cloud metadata),
``http://localhost:6379/`` or any other internal service and read the response
back through the title/error fields.

The check resolves the host and rejects it when *any* address is not globally
routable, which also defeats the simple DNS-rebinding trick of answering with a
public address first and a private one later. yt-dlp resolves the name again
when it connects, so this is defence in depth rather than a hermetic guarantee:
the real fix is not exposing the port, which is why authentication exists too.
"""

from __future__ import annotations

import ipaddress
import socket
import threading
import time
from urllib.parse import urlsplit

from .errors import InvalidRequest

_RESOLUTION_TTL = 60.0
_cache: dict[str, tuple[float, tuple]] = {}
_lock = threading.Lock()


class UnsafeTarget(InvalidRequest):
    code = "unsafe_target"


def _resolve(host, port):
    """Resolve a host to its addresses, briefly caching the answer."""
    key = f"{host}:{port}"
    now = time.monotonic()
    with _lock:
        cached = _cache.get(key)
        if cached is not None and now - cached[0] < _RESOLUTION_TTL:
            return cached[1]
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise UnsafeTarget(f"Could not resolve host: {exc.strerror or host}") from None
    addresses = tuple({info[4][0] for info in infos})
    with _lock:
        if len(_cache) > 1024:
            _cache.clear()
        _cache[key] = (now, addresses)
    return addresses


def _is_public(address):
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return False
    # An IPv6 address that embeds an IPv4 one must be judged by the IPv4 part.
    if parsed.version == 6 and parsed.ipv4_mapped is not None:
        parsed = parsed.ipv4_mapped
    return parsed.is_global and not (parsed.is_multicast or parsed.is_reserved)


def check_target(url, *, allow_private=False):
    """Raise :class:`UnsafeTarget` when *url* points inside the network."""
    if allow_private:
        return url
    try:
        parts = urlsplit(url)
    except ValueError:
        raise UnsafeTarget("Invalid URL") from None
    host = parts.hostname
    if not host:
        raise UnsafeTarget("Invalid URL")
    port = parts.port or (443 if parts.scheme == "https" else 80)

    # A literal address needs no lookup; judge it directly.
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        addresses = _resolve(host, port)
    else:
        addresses = (str(literal),)

    if not addresses:
        raise UnsafeTarget("Could not resolve host")
    for address in addresses:
        if not _is_public(address):
            raise UnsafeTarget(
                "This address is on a private network; set RECLIP_ALLOW_PRIVATE_HOSTS=1 "
                "to permit it"
            )
    return url


def clear_cache():
    with _lock:
        _cache.clear()

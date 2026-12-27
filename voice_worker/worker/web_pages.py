"""Opens a web address that a visitor has pasted, without letting it reach our own network."""

import asyncio
import ipaddress
import socket
from urllib.parse import urljoin, urlsplit

import httpx

from purti_shared.document_ai import UnreadableDocument

MAX_BYTES = 10 * 1024 * 1024
_SECONDS = 15
_MOST_REDIRECTS = 3
_PORTS = {"http": 80, "https": 443}
_REFUSED = "That address cannot be opened. Please paste a public link to a notice."


async def fetch_page(url: str) -> tuple[bytes, str]:
    """Return what is at a public address, and its media type."""
    try:
        async with asyncio.timeout(_SECONDS):
            for _ in range(_MOST_REDIRECTS + 1):
                answer = await _get(url)
                if isinstance(answer, tuple):
                    return answer
                url = urljoin(url, answer)
    except (TimeoutError, httpx.HTTPError, OSError, ValueError):
        raise UnreadableDocument("That page did not open. Please check the link.") from None
    raise UnreadableDocument(_REFUSED)


async def _get(url: str) -> tuple[bytes, str] | str:
    """One request. Returns the next address if the page has moved."""
    parts = urlsplit(url.strip())
    port = _PORTS.get(parts.scheme)
    if not port or not parts.hostname or parts.port not in (None, port) or parts.username:
        raise UnreadableDocument(_REFUSED)
    address = await _public_address(parts.hostname, port)
    host = f"[{address}]" if ":" in address else address
    # Connects to the very address that was checked. Looked up again, the name could by now point
    # somewhere else.
    pinned = parts._replace(netloc=host, fragment="").geturl()
    headers = {"Host": parts.netloc, "User-Agent": "Mozilla/5.0 (compatible; Purti)"}
    async with (
        httpx.AsyncClient(timeout=10, trust_env=False) as client,
        client.stream(
            "GET", pinned, headers=headers, extensions={"sni_hostname": parts.hostname}
        ) as response,
    ):
        if response.is_redirect:
            return response.headers["location"]
        response.raise_for_status()
        body = bytearray()
        async for part in response.aiter_bytes():
            body += part
            if len(body) > MAX_BYTES:
                raise UnreadableDocument("That file is too large. The limit is 10 MB.")
    return bytes(body), response.headers.get("content-type", "").partition(";")[0].strip().lower()


async def _public_address(name: str, port: int) -> str:
    found = await asyncio.get_running_loop().getaddrinfo(name, port, type=socket.SOCK_STREAM)
    addresses = [entry[4][0] for entry in found]
    if not addresses or not all(_is_public(address) for address in addresses):
        raise UnreadableDocument(_REFUSED)
    return addresses[0]


def _is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.partition("%")[0])
    # Some IPv6 addresses lead to an IPv4 address inside them.
    inner = getattr(ip, "ipv4_mapped", None) or getattr(ip, "sixtofour", None)
    if inner and not _is_public(str(inner)):
        return False
    if ip in ipaddress.ip_network("64:ff9b::/96"):
        return False
    return ip.is_global and not ip.is_multicast

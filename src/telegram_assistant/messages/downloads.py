"""Download remote ``file_urls`` to temp files before sending.

Instead of handing ``http``/``https`` URLs to Telethon and letting it fetch
them itself, the send path downloads each URL to a local temp file first and
passes the local path. This gives one place to enforce **size, time, and SSRF
limits** and to surface unreachable/oversize/timeout/disallowed-host failures
as a clear :class:`DownloadError`, rather than an opaque Telethon error
mid-send.

The temp file belongs to the caller: :func:`~telegram_assistant.messages.service.send_message`
removes it in a ``finally`` once the send completes or fails. ``fetcher`` is
injectable so tests can drive download/size/timeout behaviour without real
network traffic.
"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import socket
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import suppress
from typing import Any
from urllib.parse import urljoin, urlparse

# Bounds for a single ``file_urls`` download. Generous enough for typical media
# while still bounding memory/time on a stalled or hostile URL.
DEFAULT_MAX_BYTES = 50 * 1024 * 1024  # 50 MB
DEFAULT_TIMEOUT_SECONDS = 30.0
_CHUNK_SIZE = 64 * 1024
_MAX_REDIRECTS = 5
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_NAT64_WELL_KNOWN = ipaddress.IPv6Network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.IPv6Network("64:ff9b:1::/48")

# A fetcher yields the response body of ``url`` in chunks, honouring ``timeout``.
Fetcher = Callable[[str, float], AsyncIterator[bytes]]
# A downloader turns one URL into a local temp-file path (caller cleans it up).
Downloader = Callable[[str], Awaitable[str]]


class DownloadError(ValueError):
    """A ``file_urls`` download failed: disallowed target, unreachable, oversize, timeout, or empty."""


def _is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True only for globally routable unicast IP addresses."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return _is_public_ip(ip.ipv4_mapped)
        if ip.sixtofour is not None and not _is_public_ip(ip.sixtofour):
            return False
        if ip.teredo is not None:
            server, client = ip.teredo
            if not _is_public_ip(server) or not _is_public_ip(client):
                return False
        if ip in _NAT64_WELL_KNOWN or ip in _NAT64_LOCAL:
            return False
    return (
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_multicast
        and not ip.is_reserved
        and not ip.is_unspecified
    )


def _try_parse_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    cleaned = host.strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    # Strip IPv6 zone identifier (e.g. fe80::1%eth0).
    if "%" in cleaned:
        cleaned = cleaned.split("%", 1)[0]
    try:
        return ipaddress.ip_address(cleaned)
    except ValueError:
        return None


def _normalize_host_key(host: str) -> str:
    """Normalize a hostname (including Unicode IDNs) to ASCII punycode for pin lookup."""
    cleaned = host.strip().rstrip(".").lower()
    if not cleaned or _try_parse_ip(cleaned) is not None:
        return cleaned
    try:
        return cleaned.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return cleaned


def _parse_and_validate_url_static(url: str) -> tuple[str, int]:
    """Validate URL scheme, hostname, port, and literal IP/localhost rules without DNS."""
    if not isinstance(url, str) or not url.strip():
        raise DownloadError("file URL must be a non-empty http(s) URL")
    parsed = urlparse(url.strip())
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise DownloadError(f"disallowed URL scheme {scheme!r}; only http and https are allowed")
    hostname = parsed.hostname
    if not hostname or not hostname.strip():
        raise DownloadError("file URL must include a valid hostname")
    try:
        raw_port = parsed.port
    except ValueError as exc:
        raise DownloadError(f"invalid URL port in {url!r}") from exc
    port = raw_port if raw_port is not None else (443 if scheme == "https" else 80)
    if port <= 0 or port > 65535:
        raise DownloadError(f"invalid URL port {port} in {url!r}")

    normalized_host = hostname.rstrip(".").lower()
    if not normalized_host:
        raise DownloadError("file URL must include a valid hostname")
    if normalized_host == "localhost" or normalized_host.endswith(".localhost"):
        raise DownloadError(f"disallowed download target host: {hostname!r}")

    literal_ip = _try_parse_ip(normalized_host)
    if literal_ip is not None and not _is_public_ip(literal_ip):
        raise DownloadError(f"disallowed non-public IP address: {literal_ip}")

    return hostname, port


async def validate_download_url(url: str) -> list[str]:
    """Validate ``url`` scheme/host and resolve DNS, rejecting any non-public IP.

    Returns the deduplicated list of validated IP strings for the URL's host.
    """
    hostname, port = _parse_and_validate_url_static(url)
    literal_ip = _try_parse_ip(hostname)
    if literal_ip is not None:
        if not _is_public_ip(literal_ip):
            raise DownloadError(f"disallowed non-public IP address: {literal_ip}")
        return [str(literal_ip)]

    try:
        infos = await asyncio.to_thread(
            socket.getaddrinfo,
            hostname,
            port,
            type=socket.SOCK_STREAM,
        )
    except OSError as exc:
        raise DownloadError(f"failed to resolve host {hostname!r}: {exc}") from exc

    resolved_ips: list[str] = []
    seen: set[str] = set()
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        raw_ip = str(sockaddr[0])
        parsed_ip = _try_parse_ip(raw_ip)
        if parsed_ip is None:
            raise DownloadError(f"host {hostname!r} resolved to invalid address {raw_ip!r}")
        if not _is_public_ip(parsed_ip):
            raise DownloadError(
                f"disallowed non-public IP address {parsed_ip} resolved for host {hostname!r}"
            )
        ip_str = str(parsed_ip)
        if ip_str not in seen:
            seen.add(ip_str)
            resolved_ips.append(ip_str)

    if not resolved_ips:
        raise DownloadError(f"host {hostname!r} resolved to no usable IP addresses")
    return resolved_ips


def _make_pinned_transport(pinned_ips: dict[str, list[str]]) -> Any:
    """Build an httpx AsyncHTTPTransport whose TCP dials only pre-validated IPs.

    Using a custom httpcore network backend preserves the original hostname for
    HTTP ``Host`` headers and TLS SNI/certificate verification while preventing
    DNS rebinding between validation and socket connect.
    """
    import httpcore
    import httpx

    class _PinnedDNSNetworkBackend(httpcore.AnyIOBackend):
        async def connect_tcp(
            self,
            host: str,
            port: int,
            timeout: float | None = None,
            local_address: str | None = None,
            socket_options: Iterable[Any] | None = None,
        ) -> httpcore.AsyncNetworkStream:
            candidates = pinned_ips.get(_normalize_host_key(host))
            if not candidates:
                host_for_url = (
                    f"[{host}]" if ":" in host and not host.startswith("[") else host
                )
                candidates = await validate_download_url(f"http://{host_for_url}:{port}")
            last_exc: Exception | None = None
            for ip in candidates:
                try:
                    return await super().connect_tcp(
                        ip,
                        port,
                        timeout=timeout,
                        local_address=local_address,
                        socket_options=socket_options,
                    )
                except Exception as exc:
                    last_exc = exc
            assert last_exc is not None
            raise last_exc

    transport = httpx.AsyncHTTPTransport(trust_env=False)
    pool = getattr(transport, "_pool", None)
    if pool is not None and hasattr(pool, "_network_backend"):
        pool._network_backend = _PinnedDNSNetworkBackend()
    return transport


async def _httpx_fetcher(
    url: str,
    timeout: float,
    *,
    transport: Any | None = None,
) -> AsyncIterator[bytes]:
    """Default fetcher — validate host/IPs, follow bounded redirects safely, and stream."""
    import httpx

    pinned_ips: dict[str, list[str]] = {}
    active_transport = (
        transport if transport is not None else _make_pinned_transport(pinned_ips)
    )
    current_url = url.strip()

    async with httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=False,
        transport=active_transport,
        trust_env=False,
    ) as client:
        for hop in range(_MAX_REDIRECTS + 1):
            ips = await validate_download_url(current_url)
            parsed = urlparse(current_url)
            assert parsed.hostname is not None
            pinned_ips[_normalize_host_key(parsed.hostname)] = ips

            async with client.stream("GET", current_url) as response:
                if response.status_code in _REDIRECT_STATUSES:
                    location = response.headers.get("location")
                    if not location or not location.strip():
                        raise DownloadError(
                            f"redirect response missing Location header: {current_url}"
                        )
                    if hop >= _MAX_REDIRECTS:
                        raise DownloadError(
                            f"too many redirects (max {_MAX_REDIRECTS}): {url}"
                        )
                    current_url = urljoin(current_url, location.strip())
                    continue

                if response.status_code >= 400:
                    raise DownloadError(
                        f"HTTP {response.status_code} while downloading {current_url}"
                    )

                async for chunk in response.aiter_bytes(_CHUNK_SIZE):
                    yield chunk
                return


def _suffix_for(url: str) -> str:
    """Best-effort file extension from the URL path, for a tidy temp name."""
    name = os.path.basename(urlparse(url).path)
    _, ext = os.path.splitext(name)
    return ext if 0 < len(ext) <= 16 else ""


def _remove(path: str) -> None:
    with suppress(OSError):
        os.unlink(path)


async def download_url_to_temp(
    url: str,
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    fetcher: Fetcher | None = None,
    transport: Any | None = None,
) -> str:
    """Stream ``url`` to a temp file and return its path; the caller deletes it.

    Enforces SSRF protections (http/https only, non-public/loopback/private/
    link-local IPs rejected including after redirects), ``max_bytes`` (raises
    :class:`DownloadError` as soon as the body exceeds it, without buffering the
    whole response), and ``timeout_seconds`` (a whole-download deadline). Any
    fetch/IO failure, an oversize body, a timeout, or an empty download is
    surfaced as :class:`DownloadError`. On any failure the partial temp file is
    removed before raising.
    """
    if max_bytes <= 0:
        raise ValueError("max_bytes must be positive")
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")

    _parse_and_validate_url_static(url)

    if fetcher is not None:
        active_fetcher = fetcher
    elif transport is not None:

        def active_fetcher(target_url: str, target_timeout: float) -> AsyncIterator[bytes]:
            return _httpx_fetcher(target_url, target_timeout, transport=transport)

    else:
        active_fetcher = _httpx_fetcher

    fd, path = tempfile.mkstemp(prefix="tg-attach-", suffix=_suffix_for(url))
    os.close(fd)
    written = 0

    async def _stream() -> None:
        nonlocal written
        with open(path, "wb") as fh:
            async for chunk in active_fetcher(url, timeout_seconds):
                written += len(chunk)
                if written > max_bytes:
                    raise DownloadError(
                        f"download exceeded the {max_bytes}-byte limit: {url}"
                    )
                fh.write(chunk)

    try:
        await asyncio.wait_for(_stream(), timeout=timeout_seconds)
    except DownloadError:
        _remove(path)
        raise
    except TimeoutError as exc:
        _remove(path)
        raise DownloadError(
            f"download timed out after {timeout_seconds}s: {url}"
        ) from exc
    except Exception as exc:
        _remove(path)
        raise DownloadError(f"failed to download {url}: {exc}") from exc

    if written <= 0:
        _remove(path)
        raise DownloadError(f"downloaded file is empty: {url}")
    return path


def make_url_downloader(
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    fetcher: Fetcher | None = None,
    transport: Any | None = None,
) -> Downloader:
    """Build a :data:`Downloader` bound to the given limits and fetcher.

    Surfaces pass the result to ``send_message`` so each ``file_urls`` entry is
    downloaded to a temp file before reaching Telethon.
    """

    async def _download(url: str) -> str:
        return await download_url_to_temp(
            url,
            max_bytes=max_bytes,
            timeout_seconds=timeout_seconds,
            fetcher=fetcher,
            transport=transport,
        )

    return _download


__all__ = [
    "DEFAULT_MAX_BYTES",
    "DEFAULT_TIMEOUT_SECONDS",
    "Downloader",
    "DownloadError",
    "Fetcher",
    "download_url_to_temp",
    "make_url_downloader",
    "validate_download_url",
]

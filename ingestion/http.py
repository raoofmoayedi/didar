"""Bounded HTTP fetching with DNS-pinned, same-origin requests.

No ambient proxies, cookies, credentials or automatic redirects are used. Every
redirect is checked before connecting, and the connection uses the address that
was checked rather than resolving the hostname a second time.
"""

import http.client
import ipaddress
import socket
import ssl
import time
import zlib
from urllib.parse import quote, urljoin, urlsplit

from .crawl_window import require_crawl_window
from .traffic import TrafficLimitReached, record_completed_response, reserve_request


class CrawlError(ValueError):
    pass


class CrossOriginRedirect(CrawlError):
    """A blocked redirect, exposed for separately verified discovery probes.

    The client never contacts this destination. Configured crawls continue to
    reject it; merchant discovery can inspect an eligible canonical origin with
    a new client and its own DNS and robots checks.
    """

    def __init__(self, from_url, target_url):
        self.from_url = from_url
        self.target_url = target_url
        super().__init__("URL must have the same scheme, host and port as source.base_url")


class HTTPStatusError(CrawlError):
    def __init__(self, status_code, url):
        self.status_code = self.status = status_code
        super().__init__(f"HTTP {status_code} for {url}")


def bounded_gzip(payload, maximum):
    try:
        decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
        result = decoder.decompress(payload, maximum + 1)
    except zlib.error as exc:
        raise CrawlError("Invalid gzip response") from exc
    if len(result) > maximum or decoder.unconsumed_tail:
        raise CrawlError("Decompressed response exceeds configured size limit")
    if not decoder.eof or decoder.unused_data:
        raise CrawlError("Incomplete or concatenated gzip response")
    return result


def _origin(url):
    if (
        not isinstance(url, str)
        or any(ord(char) < 32 or ord(char) == 127 for char in url)
        or "\\" in url
    ):
        raise CrawlError("Malformed source URL")
    try:
        parts = urlsplit(url)
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except (ValueError, TypeError) as exc:
        raise CrawlError("Malformed source URL") from exc
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise CrawlError("Only explicit http/https URLs are supported")
    if parts.username or parts.password:
        raise CrawlError("URLs containing credentials are forbidden")
    return parts, (parts.scheme, parts.hostname.lower().rstrip("."), port)


def validate_source_url(source, url, *, resolve=True):
    parts, origin = _origin(url)
    _, allowed = _origin(source.base_url)
    if origin != allowed:
        raise CrawlError("URL must have the same scheme, host and port as source.base_url")
    if not resolve:
        return parts, []
    try:
        addresses = list(
            dict.fromkeys(
                result[4][0]
                for result in socket.getaddrinfo(origin[1], origin[2], type=socket.SOCK_STREAM)
            )
        )
    except OSError as exc:
        raise CrawlError(f"Source hostname cannot be resolved: {origin[1]}") from exc
    if not addresses:
        raise CrawlError("Source hostname has no addresses")
    if not source.allow_private_hosts:
        for address in addresses:
            ip = ipaddress.ip_address(address.split("%", 1)[0])
            if not ip.is_global:
                raise CrawlError(
                    "Private, loopback, link-local and reserved addresses are forbidden"
                )
    return parts, addresses


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host, port, address, timeout):
        super().__init__(host, port=port, timeout=timeout)
        self.address = address

    def connect(self):
        self.sock = socket.create_connection((self.address, self.port), self.timeout)


class _PinnedHTTPSConnection(_PinnedHTTPConnection):
    def connect(self):
        super().connect()
        self.sock = ssl.create_default_context().wrap_socket(self.sock, server_hostname=self.host)


class SafeHTTPClient:
    def __init__(self, source):
        self.source = source
        self.last_url = None
        config = source.config
        try:
            self.timeout = float(config.get("timeout_seconds", 10))
            self.max_bytes = int(config.get("max_response_bytes", 2 * 1024 * 1024))
            self.max_wire_bytes = int(config.get("max_wire_bytes", self.max_bytes))
            self.retries = int(config.get("retries", 2))
        except (TypeError, ValueError) as exc:
            raise CrawlError("Invalid HTTP policy configuration") from exc
        if not 0.1 <= self.timeout <= 30:
            raise CrawlError("timeout_seconds must be between 0.1 and 30")
        if not 1024 <= self.max_bytes <= 10 * 1024 * 1024:
            raise CrawlError("max_response_bytes must be between 1024 and 10485760")
        if not 1024 <= self.max_wire_bytes <= self.max_bytes:
            raise CrawlError("max_wire_bytes must be within max_response_bytes")
        if not 0 <= self.retries <= 3:
            raise CrawlError("retries must be between 0 and 3")

    def get(self, url, *, content_types=None, url_guard=None, binary=False):
        self.last_url = None
        for attempt in range(self.retries + 1):
            require_crawl_window(self.timeout)
            try:
                if binary:
                    return self._get(
                        url, content_types=content_types, url_guard=url_guard, binary=True
                    )
                if content_types is None and url_guard is None:
                    return self._get(url)
                return self._get(url, content_types=content_types, url_guard=url_guard)
            except (OSError, http.client.HTTPException, TimeoutError) as exc:
                if attempt == self.retries:
                    raise CrawlError(
                        f"HTTP request failed after {attempt + 1} attempt(s): {exc}"
                    ) from exc
                time.sleep(min(0.25 * (2**attempt), 1))
        raise AssertionError("Unreachable")

    def _get(self, url, *, content_types=None, url_guard=None, binary=False):
        accepted_types = content_types or ("text/html", "application/xhtml+xml")
        deadline = time.monotonic() + self.timeout
        for _ in range(4):
            require_crawl_window(self.timeout)
            validate_source_url(self.source, url, resolve=False)
            if url_guard is not None:
                url_guard(url)
            require_crawl_window(self.timeout)
            try:
                ticket = reserve_request(self.max_wire_bytes + 1)
            except TrafficLimitReached as exc:
                raise CrawlError(str(exc)) from None
            parts, addresses = validate_source_url(self.source, url)
            port = parts.port or (443 if parts.scheme == "https" else 80)
            connection_type = (
                _PinnedHTTPSConnection if parts.scheme == "https" else _PinnedHTTPConnection
            )
            remaining = deadline - time.monotonic()
            window_remaining = require_crawl_window()
            if window_remaining is not None:
                remaining = min(remaining, window_remaining)
            if remaining <= 0:
                raise TimeoutError("HTTP request time limit exceeded")
            connection = connection_type(parts.hostname, port, addresses[0], remaining)
            try:
                path = parts.path or "/"
                if parts.query:
                    path += "?" + parts.query
                path = quote(path, safe="/%?:@!$&'()*+,;=-._~")
                connection.request(
                    "GET",
                    path,
                    headers={
                        "User-Agent": "DigitalMarketBot/1.0 (configured product pages)",
                        "Accept": ",".join(accepted_types),
                        "Accept-Encoding": "identity" if binary else "gzip",
                    },
                )
                response = connection.getresponse()
                if response.status in {301, 302, 303, 307, 308}:
                    location = response.getheader("Location")
                    if not location:
                        raise CrawlError("Redirect without Location")
                    target = urljoin(url, location)
                    _, target_origin = _origin(target)
                    _, allowed_origin = _origin(self.source.base_url)
                    if target_origin != allowed_origin:
                        raise CrossOriginRedirect(url, target)
                    url = target
                    continue
                if response.status == 429 or 500 <= response.status <= 599:
                    raise OSError(f"HTTP {response.status}")
                if response.status != 200:
                    raise HTTPStatusError(response.status, url)
                content_type = response.getheader("Content-Type", "").lower()
                if content_type and content_type.split(";", 1)[0].strip() not in accepted_types:
                    message = (
                        "Expected an HTML response"
                        if content_types is None
                        else "Unexpected response Content-Type"
                    )
                    raise CrawlError(message)
                length = response.getheader("Content-Length")
                if length:
                    try:
                        declared_size = int(length)
                    except ValueError as exc:
                        raise CrawlError("Invalid response Content-Length") from exc
                    if declared_size < 0:
                        raise CrawlError("Invalid response Content-Length")
                    if declared_size > self.max_wire_bytes:
                        raise CrawlError("Response exceeds configured size limit")
                chunks = []
                received = 0
                while True:
                    require_crawl_window()
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("HTTP response time limit exceeded")
                    if connection.sock is not None:
                        connection.sock.settimeout(remaining)
                    chunk = response.read1(min(65536, self.max_wire_bytes + 1 - received))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    received += len(chunk)
                    if received > self.max_wire_bytes:
                        raise CrawlError("Response exceeds configured size limit")
                payload = b"".join(chunks)
                record_completed_response(ticket, received)
                if response.getheader("Content-Encoding", "").lower() == "gzip" or (
                    parts.path.endswith(".xml.gz") and payload.startswith(b"\x1f\x8b")
                ):
                    payload = bounded_gzip(payload, self.max_bytes)
                if binary:
                    self.last_url = url
                    return payload
                encoding = response.headers.get_content_charset() or "utf-8"
                try:
                    text = payload.decode(encoding, errors="replace")
                except LookupError as exc:
                    raise CrawlError("Unknown response encoding") from exc
                self.last_url = url
                return text
            finally:
                connection.close()
        raise CrawlError("Too many redirects")

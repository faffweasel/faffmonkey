from __future__ import annotations

import http.client
import ipaddress
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from html.parser import HTMLParser

from faffmonkey import __version__
from faffmonkey.runtime.retry import run_with_timeout
from faffmonkey.types import ToolResult

MAX_FETCH_BYTES = 50 * 1024
MAX_HTML_BYTES = 5 * 1024 * 1024
MAX_SAVE_BYTES = 100 * 1024 * 1024
FETCH_TIMEOUT = 30
MAX_REDIRECTS = 5
DNS_TIMEOUT = 5


@dataclass
class FetchedResponse:
    data: bytes
    content_type: str
    final_url: str
    redirected: bool


class _ReadableHTML(HTMLParser):
    _DISCARD = frozenset({"head", "script", "style", "template", "svg"})
    _BLOCKS = frozenset({
        "address", "article", "aside", "blockquote", "br", "caption", "dd",
        "div", "dl", "dt", "footer", "header", "hr", "li", "main", "nav",
        "ol", "p", "pre", "section", "table", "tr", "ul",
        "h1", "h2", "h3", "h4", "h5", "h6",
    })

    def __init__(self, url: str) -> None:
        super().__init__(convert_charrefs=True)
        self._url = url
        self._parts: list[str] = []
        self._discard = ""
        self._discard_depth = 0
        self._link = ""
        self._has_cell = False
        self._in_cell = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "body" and self._discard == "head":
            self._discard = ""
            self._discard_depth = 0
        if self._discard:
            if tag == self._discard:
                self._discard_depth += 1
            return
        if tag in self._DISCARD:
            self._discard = tag
            self._discard_depth = 1
            return
        if tag == "tr":
            self._has_cell = False
            self._in_cell = False
        if tag in self._BLOCKS:
            self._parts.append(" " if self._in_cell else "\n")
        if tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            self._parts.append("#" * int(tag[1]) + " ")
        elif tag == "li":
            self._parts.append("- ")
        elif tag in {"td", "th"}:
            if self._has_cell:
                self._parts.append(" | ")
            self._has_cell = True
            self._in_cell = True
        elif tag == "a":
            self._link = ""
            href = dict(attrs).get("href")
            if not href or href.startswith("#"):
                return
            try:
                target = urllib.parse.urljoin(self._url, href)
                parsed = urllib.parse.urlsplit(target)
                if parsed.scheme in {"http", "https"} and parsed.hostname:
                    self._link = target
            except ValueError:
                pass

    def handle_endtag(self, tag: str) -> None:
        if self._discard:
            if tag == self._discard:
                self._discard_depth -= 1
                if self._discard_depth == 0:
                    self._discard = ""
            return
        if tag in {"td", "th", "tr"}:
            self._in_cell = False
        if tag == "a" and self._link:
            self._parts.append(f" ({self._link})")
            self._link = ""
        if tag in self._BLOCKS:
            self._parts.append(" " if self._in_cell else "\n")

    def handle_data(self, data: str) -> None:
        if not self._discard:
            self._parts.append(re.sub(r"\s+", " ", data))

    def text(self) -> str:
        """Keep block boundaries while collapsing HTML formatting whitespace."""
        lines = (re.sub(r"\s+", " ", line).strip() for line in "".join(self._parts).splitlines())
        return "\n".join(line for line in lines if line)


def _getaddrinfo_with_timeout(hostname: str, port: int, timeout: float = DNS_TIMEOUT) -> list:
    return run_with_timeout(
        lambda: socket.getaddrinfo(hostname, port, proto=socket.IPPROTO_TCP),
        timeout,
        "DNS resolution",
    )


_BLOCKED_HOSTNAMES = frozenset({
    "localhost",
    "metadata.google.internal",
    "metadata.internal",
    "instance-data",
})


def _validate_fetch_url(url: str) -> tuple[str | None, list[str]]:
    """Return (error_reason, resolved_ips).

    error_reason is not None when the URL targets a private/reserved address.
    resolved_ips contains validated IP address strings from DNS resolution.
    """
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return "invalid URL", []

    if parsed.scheme not in ("http", "https"):
        return f"scheme {parsed.scheme!r} is not allowed", []

    hostname = parsed.hostname
    if not hostname:
        return "missing hostname", []

    if hostname.lower().rstrip(".") in _BLOCKED_HOSTNAMES:
        return f"hostname {hostname!r} is blocked", []

    try:
        addrinfos = _getaddrinfo_with_timeout(hostname, parsed.port or 80)
    except socket.gaierror:
        return f"cannot resolve hostname {hostname!r}", []
    except TimeoutError:
        return f"DNS resolution timed out for {hostname!r}", []

    resolved_ips: list[str] = []
    for family, _, _, _, sockaddr in addrinfos:
        ip = ipaddress.ip_address(sockaddr[0])
        check_ips = [ip]
        if isinstance(ip, ipaddress.IPv6Address):
            if ip.ipv4_mapped is not None:
                check_ips.append(ip.ipv4_mapped)
            elif ip in ipaddress.ip_network("64:ff9b::/96"):
                check_ips.append(ipaddress.IPv4Address(ip.packed[-4:]))
        for check_ip in check_ips:
            if not check_ip.is_global or check_ip.is_multicast:
                return f"resolved IP {sockaddr[0]} is blocked: not a public address", []
        resolved_ips.append(sockaddr[0])

    if not resolved_ips:
        return f"no addresses resolved for {hostname!r}", []

    port = parsed.port
    if port is not None and port not in (80, 443, 8080, 8443):
        return f"port {port} is not allowed", []

    return None, resolved_ips


def _make_pinned_connection(resolved_ip: str):
    """Create HTTP/HTTPS connection classes pinned to a pre-resolved IP."""

    class PinnedHTTPConnection(http.client.HTTPConnection):
        def connect(self):
            self.sock = socket.create_connection(
                (resolved_ip, self.port), self.timeout,
            )

    class PinnedHTTPSConnection(http.client.HTTPSConnection):
        def connect(self):
            sock = socket.create_connection(
                (resolved_ip, self.port), self.timeout,
            )
            self.sock = self._context.wrap_socket(
                sock, server_hostname=self.host,
            )

    return PinnedHTTPConnection, PinnedHTTPSConnection


class _PinnedHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, conn_class):
        super().__init__()
        self._conn_class = conn_class

    def http_open(self, req):
        return self.do_open(self._conn_class, req)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, conn_class):
        super().__init__()
        self._conn_class = conn_class

    def https_open(self, req):
        return self.do_open(self._conn_class, req)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def http_error_302(self, req, fp, code, msg, headers):
        # Keep the raw Location for per-hop validation, including non-HTTP URLs.
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)

    http_error_301 = http_error_302
    http_error_303 = http_error_302
    http_error_307 = http_error_302
    http_error_308 = http_error_302


def _open_fetch(
    call_id: str, url: str, wrap_output: Callable[[str], str],
) -> tuple[http.client.HTTPResponse, str, bool] | ToolResult:
    redirects = 0
    while True:
        url = url.strip()
        try:
            parsed = urllib.parse.urlsplit(url)
            if parsed.hostname and not parsed.hostname.isascii():
                userinfo, at, hostport = parsed.netloc.rpartition("@")
                host, colon, port = hostport.partition(":")
                authority = f"{userinfo}{at}{host.encode('idna').decode('ascii')}{colon}{port}"
                url = urllib.parse.urlunsplit(parsed._replace(netloc=authority))
            url = urllib.parse.quote(url, safe=":/?#[]@!$&'()*+,;=%")
        except ValueError:
            blocked_reason, resolved_ips = "invalid URL", []
        else:
            blocked_reason, resolved_ips = _validate_fetch_url(url)
        if blocked_reason is not None:
            target = f"redirect to {wrap_output(url)}: " if redirects else ""
            return ToolResult(
                id=call_id,
                content=(
                    f"web_fetch blocked: {target}{wrap_output(blocked_reason)}. "
                    "Only public HTTP/HTTPS URLs are allowed."
                ),
                is_error=True,
            )

        http_conn, https_conn = _make_pinned_connection(resolved_ips[0])
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _PinnedHTTPHandler(http_conn),
            _PinnedHTTPSHandler(https_conn),
            _NoRedirectHandler,
        )
        req = urllib.request.Request(url, headers={"User-Agent": f"faffmonkey/{__version__}"})
        try:
            return opener.open(req, timeout=FETCH_TIMEOUT), url, redirects > 0
        except urllib.error.HTTPError as e:
            if e.code not in (301, 302, 303, 307, 308):
                raise
            with e:
                location = e.headers.get("Location")
                if location is None:
                    return ToolResult(
                        id=call_id,
                        content=f"HTTP {e.code}: redirect without a Location header",
                        is_error=True,
                    )
                if redirects == MAX_REDIRECTS:
                    return ToolResult(
                        id=call_id,
                        content=f"too many redirects (more than {MAX_REDIRECTS})",
                        is_error=True,
                    )
                # HTTP headers are decoded as Latin-1, even when servers send UTF-8.
                try:
                    location = location.encode("latin-1").decode("utf-8")
                except UnicodeError:
                    pass
                url = urllib.parse.urljoin(url, location)
                redirects += 1


def fetch(
    call_id: str, url: str, *, save: bool, wrap_output: Callable[[str], str],
) -> FetchedResponse | ToolResult:
    """Return inline text or bounded raw bytes for the registry to save."""
    try:
        opened = _open_fetch(call_id, url, wrap_output)
        if isinstance(opened, ToolResult):
            return opened
        response, final_url, redirected = opened
        with response as resp:
            content_type = resp.headers.get("Content-Type", "")
            if save:
                declared_length = resp.length
                if declared_length is not None and declared_length > MAX_SAVE_BYTES:
                    return ToolResult(id=call_id, content="response over 100 MB; not saved", is_error=True)
                data = resp.read(MAX_SAVE_BYTES + 1)
                if len(data) > MAX_SAVE_BYTES:
                    return ToolResult(id=call_id, content="response over 100 MB; not saved", is_error=True)
                if declared_length is not None and len(data) < declared_length:
                    raise http.client.IncompleteRead(data, declared_length - len(data))
            else:
                media_type = content_type.split(";", 1)[0].strip().lower()
                is_html = media_type in ("text/html", "application/xhtml+xml")
                download_limit = MAX_HTML_BYTES if is_html else MAX_FETCH_BYTES
                data = resp.read(download_limit + 1)
                is_text = (
                    media_type.startswith("text/")
                    or media_type in ("application/json", "application/xml", "application/javascript")
                    or media_type.endswith(("+json", "+xml"))
                    or (not content_type and b"\x00" not in data[:8192])
                )
                if not is_text:
                    return ToolResult(
                        id=call_id,
                        content=f"binary content ({wrap_output(content_type or 'unknown')}) not shown; pass save_to to save it",
                    )
                if is_html:
                    parser = _ReadableHTML(final_url)
                    parser.feed(data[:MAX_HTML_BYTES].decode("utf-8", errors="replace"))
                    parser.close()
                    text = parser.text().encode("utf-8")
                    body = text[:MAX_FETCH_BYTES].decode("utf-8", errors="ignore")
                    if len(data) > MAX_HTML_BYTES:
                        body += "\n\n[Downloaded HTML truncated at 5 MiB]"
                    if len(text) > MAX_FETCH_BYTES:
                        body += "\n\n[Extracted text truncated at 50 KiB]"
                else:
                    body = data[:MAX_FETCH_BYTES].decode("utf-8", errors="replace")
                    if len(data) > MAX_FETCH_BYTES:
                        body += "\n\n[Content truncated at 50 KB]"
                if redirected:
                    body += f"\n\n[Redirected to {final_url}]"
                return ToolResult(id=call_id, content=wrap_output(body))

        return FetchedResponse(data=data, content_type=content_type, final_url=final_url, redirected=redirected)
    except urllib.error.HTTPError as e:
        return ToolResult(id=call_id, content=f"HTTP {e.code}: {wrap_output(str(e.reason))}", is_error=True)
    except urllib.error.URLError as e:
        return ToolResult(id=call_id, content=f"fetch error: {wrap_output(str(e.reason))}", is_error=True)
    except (TimeoutError, OSError, http.client.HTTPException) as e:
        return ToolResult(id=call_id, content=f"fetch error: {wrap_output(str(e))}", is_error=True)

"""Reaching your original site at a fixed IP address.

When the original site's domain already points to this server (often the
case once DNS has been switched, or when the new host's own DNS answers for
the domain), every request to it would land on this server instead of the
old one. This module finds that out and, once the old server's IP is known,
sends every request for the original site there while keeping the domain
name for the Host header, TLS SNI and certificate checks.

* :func:`pinned_create_connection` is used by the Python HTTP client.
* :class:`PinProxy` is a tiny local proxy for the transfer engine (it honours
  ``ALL_PROXY``). It only opens tunnels to the pinned names, and only for
  callers that know its random password.
"""

from __future__ import annotations

import base64
import http.client
import ipaddress
import json
import os
import secrets
import select
import socket
import ssl
import threading
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Mapping

Logger = Callable[[str], None]

# Public DNS-over-HTTPS resolvers, asked for the domain's address as the rest
# of the world sees it. Both answer the JSON format.
PUBLIC_DNS = (
    "https://cloudflare-dns.com/dns-query?name={name}&type=A",
    "https://dns.google/resolve?name={name}&type=A",
)


# -- names ---------------------------------------------------------------------

def host_of(url: str) -> str:
    return (urllib.parse.urlsplit(url).hostname or "").lower().rstrip(".")


def name_variants(host: str) -> list[str]:
    """The host and its www or bare form (both live on the same old server)."""
    host = host.lower().rstrip(".")
    if not host or is_ip(host):
        return [host] if host else []
    other = host[4:] if host.startswith("www.") else f"www.{host}"
    return [host, other]


def pins_for(url: str, ip: str | None) -> dict[str, str]:
    """The name-to-IP map for an original site at ``url`` reached at ``ip``."""
    if not ip:
        return {}
    return {name: ip for name in name_variants(host_of(url))}


def is_ip(text: str) -> bool:
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return False
    return True


def clean_ip(text: str) -> str | None:
    """A valid IP address from what a person typed, or None."""
    text = (text or "").strip().strip("[]")
    try:
        return str(ipaddress.ip_address(text))
    except ValueError:
        return None


# -- connecting ---------------------------------------------------------------

def pinned_create_connection(pins: Mapping[str, str]):
    """A drop-in for ``socket.create_connection`` that dials pinned names at their IP."""

    def create(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None, *args, **kwargs):  # type: ignore[attr-defined]
        host, port = address
        target = pins.get(str(host).lower().rstrip("."), host)
        return socket.create_connection((target, port), timeout, source_address, *args, **kwargs)

    return create


class _PinnedHTTPConnection(http.client.HTTPConnection):
    pins: Mapping[str, str] = {}

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._create_connection = pinned_create_connection(self.pins)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    pins: Mapping[str, str] = {}

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._create_connection = pinned_create_connection(self.pins)


def pinned_handlers(pins: Mapping[str, str], context: ssl.SSLContext) -> list[urllib.request.BaseHandler]:
    """urllib handlers that send pinned names to their IP (no proxies)."""
    http_class = type("PinnedHTTP", (_PinnedHTTPConnection,), {"pins": dict(pins)})
    https_class = type("PinnedHTTPS", (_PinnedHTTPSConnection,), {"pins": dict(pins)})

    class HTTPHandler(urllib.request.HTTPHandler):
        def http_open(self, req):
            return self.do_open(http_class, req)

    class HTTPSHandler(urllib.request.HTTPSHandler):
        def __init__(self) -> None:
            super().__init__(context=context)

        def https_open(self, req):
            return self.do_open(https_class, req, context=context)

    return [urllib.request.ProxyHandler({}), HTTPHandler(), HTTPSHandler()]


# -- the local proxy for the transfer engine -------------------------------------

class PinProxy:
    """A local HTTP proxy that tunnels the original site's names to the pinned IP.

    Use as a context manager; :attr:`url` goes into ``ALL_PROXY``. HTTPS goes
    through ``CONNECT`` tunnels, so TLS stays end to end with the real domain
    name. Plain HTTP requests are forwarded with their request line rewritten.
    """

    def __init__(self, pins: Mapping[str, str], log: Logger | None = None, connect_timeout: float = 20.0) -> None:
        self.pins = {name.lower(): ip for name, ip in pins.items()}
        self.log = log or (lambda message: None)
        self.connect_timeout = connect_timeout
        self.password = secrets.token_urlsafe(18)
        self._expected = "Basic " + base64.b64encode(f"wpmigrate:{self.password}".encode()).decode()
        self._server: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.port = 0

    @property
    def url(self) -> str:
        return f"http://wpmigrate:{self.password}@127.0.0.1:{self.port}"

    def child_env(self) -> dict[str, str]:
        """Environment for the transfer engine: everything through this proxy."""
        url = self.url
        return {
            "ALL_PROXY": url, "all_proxy": url, "HTTPS_PROXY": url, "https_proxy": url, "http_proxy": url,
            "NO_PROXY": "", "no_proxy": "",
        }

    def __enter__(self) -> "PinProxy":
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()

    def start(self) -> None:
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", 0))
        server.listen(16)
        server.settimeout(0.5)
        self._server = server
        self.port = server.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, name="wpmigrate-pin-proxy", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._server is not None:
            try:
                self._server.close()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=2)

    def _serve(self) -> None:
        assert self._server is not None
        while not self._stop.is_set():
            try:
                client, _ = self._server.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            threading.Thread(target=self._handle, args=(client,), daemon=True).start()

    @staticmethod
    def _read_head(sock: socket.socket) -> tuple[bytes, bytes]:
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
            if len(data) > 262144:
                break
        head, _, rest = data.partition(b"\r\n\r\n")
        return head, rest

    def _refuse(self, client: socket.socket, status: str) -> None:
        try:
            client.sendall(f"HTTP/1.1 {status}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode())
        except OSError:
            pass

    def _handle(self, client: socket.socket) -> None:
        upstream: socket.socket | None = None
        try:
            client.settimeout(60)
            head, rest = self._read_head(client)
            lines = head.decode("latin-1").split("\r\n")
            if not lines or len(lines[0].split(" ")) < 3:
                return self._refuse(client, "400 Bad Request")
            method, target, version = lines[0].split(" ", 2)
            headers = lines[1:]
            auth = next((line.split(":", 1)[1].strip() for line in headers if line.lower().startswith("proxy-authorization:")), "")
            if not secrets.compare_digest(auth, self._expected):
                return self._refuse(client, "407 Proxy Authentication Required\r\nProxy-Authenticate: Basic realm=\"wpmigrate\"")
            if method.upper() == "CONNECT":
                host, _, port_text = target.rpartition(":")
                host = host.strip("[]").lower().rstrip(".")
                port = int(port_text or 443)
                ip = self.pins.get(host)
                if ip is None:
                    self.log(f"pin proxy: refused a tunnel to {host}:{port} (not the original site)")
                    return self._refuse(client, "403 Forbidden")
                upstream = socket.create_connection((ip, port), timeout=self.connect_timeout)
                client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                if rest:
                    upstream.sendall(rest)
            else:
                parts = urllib.parse.urlsplit(target)
                host = (parts.hostname or "").lower().rstrip(".")
                ip = self.pins.get(host)
                if parts.scheme != "http" or ip is None:
                    return self._refuse(client, "403 Forbidden")
                upstream = socket.create_connection((ip, parts.port or 80), timeout=self.connect_timeout)
                path = parts.path or "/"
                if parts.query:
                    path += "?" + parts.query
                kept = [line for line in headers if not line.lower().startswith(("proxy-authorization:", "proxy-connection:"))]
                upstream.sendall(("\r\n".join([f"{method} {path} {version}", *kept]) + "\r\n\r\n").encode("latin-1") + rest)
            self._splice(client, upstream)
        except (OSError, ValueError) as error:
            self.log(f"pin proxy: {error}")
            self._refuse(client, "502 Bad Gateway")
        finally:
            for sock in (client, upstream):
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass

    def _splice(self, a: socket.socket, b: socket.socket) -> None:
        a.settimeout(None)
        b.settimeout(None)
        sockets = [a, b]
        while not self._stop.is_set():
            readable, _, broken = select.select(sockets, [], sockets, 1.0)
            if broken:
                return
            for sock in readable:
                try:
                    data = sock.recv(262144)
                except OSError:
                    return
                if not data:
                    return
                (b if sock is a else a).sendall(data)


# -- finding out where the address leads --------------------------------------

def resolve_all(host: str, resolver=socket.getaddrinfo) -> list[str]:
    """Every address the local resolver gives for ``host`` (IPv4 first)."""
    try:
        records = resolver(host, None, 0, socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return []
    found: list[str] = []
    for record in sorted(records, key=lambda r: 0 if r[0] == socket.AF_INET else 1):
        ip = record[4][0].split("%", 1)[0]
        if ip not in found:
            found.append(ip)
    return found


def local_addresses(system=None) -> list[str]:
    """Addresses this machine is known by: its interfaces and outgoing address."""
    found: list[str] = []

    def add(ip: str) -> None:
        ip = (ip or "").split("%", 1)[0].split("/", 1)[0].strip()
        if is_ip(ip) and ip not in found:
            found.append(ip)

    for family, probe in ((socket.AF_INET, "192.0.2.1"), (socket.AF_INET6, "2001:db8::1")):
        try:
            with socket.socket(family, socket.SOCK_DGRAM) as udp:
                udp.connect((probe, 9))  # no packet is sent for UDP connect
                add(udp.getsockname()[0])
        except OSError:
            pass
    for name in {socket.gethostname(), socket.getfqdn()}:
        for ip in resolve_all(name):
            add(ip)
    if system is not None:
        tool = system.which("hostname")
        if tool:
            try:
                result = system.run([tool, "-I"], timeout=10)
                if result.returncode == 0:
                    for ip in result.stdout.split():
                        add(ip)
            except OSError:
                pass
    return found


def is_this_machine(ip: str, mine: Iterable[str]) -> bool:
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return address.is_loopback or address.is_unspecified or ip in set(mine)


def public_dns(host: str, *, timeout: float = 8.0, log: Logger | None = None, urls: Iterable[str] = PUBLIC_DNS) -> list[str]:
    """The domain's IPv4 addresses as public DNS (not this server's resolver) sees them."""
    found: list[str] = []
    for template in urls:
        url = template.format(name=urllib.parse.quote(host))
        request = urllib.request.Request(url, headers={"Accept": "application/dns-json", "User-Agent": "wpmigrate"})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                data = json.loads(response.read(200_000).decode("utf-8", "replace"))
        except (OSError, ValueError) as error:
            if log:
                log(f"public DNS {url.split('/')[2]} failed: {error}")
            continue
        for answer in data.get("Answer") or []:
            if answer.get("type") == 1 and is_ip(str(answer.get("data", ""))) and answer["data"] not in found:
                found.append(answer["data"])
    return found


@dataclass
class Probe:
    """What one request to the original site at a given IP showed."""

    ok: bool
    wordpress: bool = False
    status: int = 0
    error: str = ""
    redirect: str = ""
    headers: dict[str, str] = field(default_factory=dict)


def probe(url: str, ip: str | None, *, path: str = "/wp-login.php", timeout: float = 15.0, verify: bool = True) -> Probe:
    """Fetch ``path`` of the site at ``url``, optionally dialling ``ip`` directly.

    HTTPS keeps the domain for SNI and the certificate check, so a successful
    answer proves the server at ``ip`` really holds that site's certificate.
    """
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    port = parts.port or (443 if parts.scheme == "https" else 80)
    base = (parts.path or "").rstrip("/")
    if parts.scheme == "https":
        context = ssl.create_default_context()
        if not verify:
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        connection: http.client.HTTPConnection = http.client.HTTPSConnection(host, port, timeout=timeout, context=context)
    else:
        connection = http.client.HTTPConnection(host, port, timeout=timeout)
    if ip:
        connection._create_connection = pinned_create_connection({host.lower(): ip})  # type: ignore[attr-defined]
    try:
        connection.request("GET", base + path, headers={"Host": parts.netloc, "User-Agent": "Mozilla/5.0 (wpmigrate check)", "Accept": "text/html,*/*"})
        response = connection.getresponse()
        body = response.read(300_000).decode("utf-8", "replace")
        headers = {key.lower(): value for key, value in response.getheaders()}
    except ssl.SSLCertVerificationError as error:
        return Probe(False, error=f"certificate: {error.verify_message}")
    except (OSError, http.client.HTTPException) as error:
        return Probe(False, error=str(error) or error.__class__.__name__)
    finally:
        connection.close()
    location = headers.get("location", "")
    wordpress = (
        "wp-content" in body or "wp-includes" in body or 'name="log"' in body or "user_login" in body
        or "wp-login.php" in location or "wordpress_test_cookie" in headers.get("set-cookie", "")
    )
    return Probe(True, wordpress=wordpress, status=response.status, redirect=location, headers=headers)


def folder_serves_address(folder: Path, folder_url: str, ip: str | None = None, *, timeout: float = 8.0, ports: tuple[tuple[str, int], ...] = (("http", 80), ("https", 443))) -> bool:
    """Whether ``folder_url`` (as this server resolves it) is served from ``folder``.

    Writes a small random file into the folder, asks for it over the web, and
    removes it again. Used to see whether the original site's address leads
    straight back to the folder the copy is going into.
    """
    token = secrets.token_hex(16)
    name = f".wpmigrate-check-{token[:12]}.txt"
    marker = folder / name
    try:
        marker.write_text(token, encoding="utf-8")
        os.chmod(marker, 0o644)
    except OSError:
        return False
    try:
        parts = urllib.parse.urlsplit(folder_url)
        path = (parts.path or "").rstrip("/") + "/" + name
        for scheme, port in ports:
            if scheme == "https":
                context = ssl.create_default_context()
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE  # only reading back our own random file
                connection: http.client.HTTPConnection = http.client.HTTPSConnection(parts.hostname or "", port, timeout=timeout, context=context)
            else:
                connection = http.client.HTTPConnection(parts.hostname or "", port, timeout=timeout)
            if ip:
                connection._create_connection = pinned_create_connection({(parts.hostname or "").lower(): ip})  # type: ignore[attr-defined]
            try:
                connection.request("GET", path, headers={"Host": parts.hostname or "", "User-Agent": "wpmigrate check"})
                response = connection.getresponse()
                body = response.read(1000).decode("utf-8", "replace")
                if response.status == 200 and body.strip() == token:
                    return True
            except (OSError, http.client.HTTPException):
                pass
            finally:
                connection.close()
        return False
    finally:
        try:
            marker.unlink()
        except OSError:
            pass

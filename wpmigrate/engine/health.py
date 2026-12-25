"""Does the copy really work? Checks a finished copy the way a visitor sees it.

Two kinds of check, both without changing anything by themselves:

* :func:`audit_dropins` looks at WordPress drop-ins (``wp-content/object-cache.php``
  and friends). A drop-in is loaded on every request, before any plugin, so
  one left behind by a caching plugin (or by the old host) whose plugin or
  cache server is not here breaks the whole site with an error 500.
* :func:`check_site` opens the home page and the login page on *this*
  server, dialling its IP address directly, so the check works before the
  domain's DNS points here. It reports server errors (5xx), PHP fatal
  errors, database connection errors, a leftover maintenance mode and blank
  pages.

The stage that acts on the results is :func:`wpmigrate.engine.stages_check.stage_check`.
"""

from __future__ import annotations

import http.client
import os
import re
import ssl
import time
import urllib.parse
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

from wpmigrate import constants
from wpmigrate.engine.pinning import name_variants, pinned_create_connection

# Drop-ins that WordPress loads on every request, in the order they are tried
# when the site is broken (the object cache is by far the most common culprit).
DROPINS = ("object-cache.php", "advanced-cache.php", "db.php")

# Which plugin writes which drop-in: (pattern in the file, plugin folder, name).
# The first match wins, so the more specific patterns come first.
DROPIN_OWNERS: tuple[tuple[str, str, str], ...] = (
    (r"Object Cache Pro|RedisCachePro", "object-cache-pro", "Object Cache Pro"),
    (r"Redis Object Cache|rhubarbgroup|Till Kr(?:ü|u)ss", "redis-cache", "Redis Object Cache"),
    (r"Plugin Name:\s*WP Redis|pantheon-systems/wp-redis", "wp-redis", "WP Redis"),
    (r"Docket Cache", "docket-cache", "Docket Cache"),
    (r"SiteGround|SG_CachePress|sg-cachepress|SiteGround_Optimizer", "sg-cachepress", "SiteGround Speed Optimizer"),
    (r"W3 Total Cache|W3TC", "w3-total-cache", "W3 Total Cache"),
    (r"LiteSpeed|LSCWP", "litespeed-cache", "LiteSpeed Cache"),
    (r"WP Rocket|WP_ROCKET", "wp-rocket", "WP Rocket"),
    (r"WP Super Cache|WPCACHEHOME|wp-super-cache", "wp-super-cache", "WP Super Cache"),
    (r"WP Fastest Cache|WpFastestCache", "wp-fastest-cache", "WP Fastest Cache"),
    (r"WP-Optimize|WPO_CACHE", "wp-optimize", "WP-Optimize"),
    (r"Hummingbird|WP_Hummingbird|wphb", "hummingbird-performance", "Hummingbird"),
    (r"Cache Enabler|cache-enabler", "cache-enabler", "Cache Enabler"),
    (r"Comet Cache|comet-cache", "comet-cache", "Comet Cache"),
    (r"Breeze|breeze", "breeze", "Breeze"),
    (r"Swift Performance|swift-performance", "swift-performance", "Swift Performance"),
    (r"Powered Cache|powered-cache", "powered-cache", "Powered Cache"),
    (r"Query Monitor|QM_DB", "query-monitor", "Query Monitor"),
)

# Drop-ins installed by a managed host rather than a plugin. On another
# server they have nothing to talk to.
HOST_DROPIN_MARKERS: tuple[tuple[str, str], ...] = (
    (r"WP ?Engine|wpengine|WPE_", "WP Engine"),
    (r"Kinsta", "Kinsta"),
    (r"Pressable", "Pressable"),
    (r"GoDaddy|gd-system-plugin|WPaaS", "GoDaddy"),
    (r"Pantheon", "Pantheon"),
    (r"Flywheel", "Flywheel"),
    (r"Pagely", "Pagely"),
    (r"Cloudways|Breeze_Varnish", "Cloudways"),
)

# What a drop-in needs from PHP to reach its cache server.
BACKENDS: tuple[tuple[str, str], ...] = (
    (r"new\s+\\?Redis\b|\\?Redis::|Predis|phpredis|Relay\\Relay", "Redis"),
    (r"new\s+\\?Memcached\b|\\?Memcached::", "Memcached"),
    (r"new\s+\\?Memcache\b", "Memcache"),
    (r"apcu_fetch|apc_fetch", "APCu"),
)


@dataclass
class DropIn:
    """One drop-in found in ``wp-content``."""

    name: str
    path: Path
    owner: str = ""  # plugin folder that writes it, when known
    owner_label: str = ""  # its human name, or the old host's name
    host_made: bool = False
    backend: str = ""  # Redis, Memcached, ... when it talks to a cache server
    plugins_referenced: list[str] = field(default_factory=list)
    orphaned: bool = False
    reason: str = ""  # why it is orphaned, in plain words

    def describe(self) -> str:
        who = f" ({self.owner_label})" if self.owner_label else ""
        return f"wp-content/{self.name}{who}"


def identify_dropin(text: str) -> tuple[str, str, bool]:
    """(plugin folder, name, made by a host) of the plugin or host that wrote a drop-in."""
    head = text[:20_000]
    for pattern, slug, label in DROPIN_OWNERS:
        if re.search(pattern, head):
            return slug, label, False
    for pattern, label in HOST_DROPIN_MARKERS:
        if re.search(pattern, head, re.I):
            return "", label, True
    match = re.search(r"(?im)^[\s*#/]*Plugin Name:\s*(.+?)\s*(?:\*/)?\s*$", head)
    return "", (match.group(1) if match else ""), False


def plugins_referenced(text: str) -> list[str]:
    """Plugin folders a drop-in loads its code from (``.../plugins/<folder>/...``)."""
    found: list[str] = []
    for name in re.findall(r"plugins/([A-Za-z0-9_.-]+)/", text):
        if name not in found and name not in (".", ".."):
            found.append(name)
    return found


def backend_of(text: str) -> str:
    for pattern, name in BACKENDS:
        if re.search(pattern, text):
            return name
    return ""


def content_dir(folder: Path, config_text: str = "") -> Path:
    """The site's wp-content folder (WP_CONTENT_DIR when wp-config.php moves it under the folder)."""
    match = re.search(r"""define\(\s*['"]WP_CONTENT_DIR['"]\s*,\s*(?:__DIR__\s*\.\s*|dirname\(__FILE__\)\s*\.\s*)?['"]([^'"]+)['"]""", config_text)
    if match:
        value = match.group(1)
        candidate = Path(value) if value.startswith("/") and Path(value).is_dir() else folder / value.lstrip("/")
        if candidate.is_dir():
            return candidate
    return folder / "wp-content"


def audit_dropins(wp_content: Path, plugin_states: Mapping[str, str] | None = None) -> list[DropIn]:
    """Every drop-in in ``wp_content``, with the ones that cannot work here marked orphaned.

    ``plugin_states`` maps plugin folders to their WP-CLI status (active,
    inactive, ...). Without it, only the plugin folders on disk are looked at.
    A drop-in is orphaned when it was made by the old host, when the plugin
    that wrote it is missing or switched off, or when it loads code from a
    plugin folder that is not there.
    """
    plugins_dir = wp_content / "plugins"
    must_use = wp_content / "mu-plugins"

    def present(plugin: str) -> bool:
        if (plugins_dir / plugin).is_dir():
            return True
        return must_use.is_dir() and any(entry.startswith(plugin) for entry in os.listdir(must_use))

    found: list[DropIn] = []
    for name in DROPINS:
        path = wp_content / name
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        owner, label, host_made = identify_dropin(text)
        item = DropIn(name, path, owner, label, host_made, backend_of(text), plugins_referenced(text))
        missing = [plugin for plugin in item.plugins_referenced if not present(plugin)]
        if host_made:
            item.orphaned, item.reason = True, "it belongs to your old host and has nothing to talk to here"
        elif owner and not present(owner):
            item.orphaned, item.reason = True, "its plugin is not on the copy"
        elif owner and plugin_states is not None and (plugins_dir / owner).is_dir() and plugin_states.get(owner) not in ("active", "active-network", "must-use"):
            item.orphaned, item.reason = True, "its plugin is switched off"
        elif missing:
            item.orphaned, item.reason = True, f"it loads code from the plugin folder {missing[0]}, which is not on the copy"
        found.append(item)
    return found


def set_aside(path: Path, store: Path) -> Path:
    """Move a file out of the site into ``store`` (kept, never deleted). Returns where it went."""
    store.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(store, 0o700)
    except OSError:
        pass
    target = store / path.name
    counter = 1
    while target.exists():
        counter += 1
        target = store / f"{path.name}.{counter}"
    if path.parent.stat().st_dev == store.stat().st_dev:
        os.replace(path, target)
    else:
        import shutil

        shutil.copy2(path, target)
        path.unlink()
    return target


# -- opening pages ---------------------------------------------------------------

# What a broken WordPress shows instead of the page. Matched case-insensitively.
PAGE_PROBLEMS: tuple[tuple[str, str], ...] = (
    (r"There has been a critical error on (?:this|your) website", "WordPress stopped with a critical error, a PHP fatal error"),
    (r"<b>\s*(?:PHP )?Fatal error\s*</b>\s*:|^\s*(?:PHP )?Fatal error:\s", "PHP stopped with a fatal error"),
    (r"<b>\s*Parse error\s*</b>\s*:|^\s*(?:PHP )?Parse error:\s", "PHP could not read one of the site's files (parse error)"),
    (r"Error establishing a database connection", "WordPress cannot connect to its database"),
    (r"Briefly unavailable for scheduled maintenance", "the site is stuck in maintenance mode"),
    (r"One or more database tables are unavailable", "some database tables are missing or damaged"),
)


@dataclass
class PageCheck:
    """What opening one page of the copy showed."""

    path: str
    url: str
    status: int = 0
    ok: bool = False
    broken: bool = False  # a real failure (5xx, fatal error, blank page)
    problem: str = ""  # plain-language reason when not ok
    detail: str = ""  # the first error line seen in the page, if any
    # What sort of failure, because each needs another remedy: "php" (error or
    # blank page), "missing" (404), "denied" (other 4xx), "loop" (redirects in
    # a circle), "silent" (no answer), "empty" (blank next to the original),
    # "elsewhere" (sends visitors back to the original).
    kind: str = ""
    redirect: str = ""
    body: str = field(default="", repr=False)  # kept for comparing with the original

    @property
    def by_wordpress(self) -> bool:
        """Whether WordPress made this answer (and not the web server by itself)."""
        return looks_like_wordpress(self.body)

    def fail(self, kind: str, problem: str) -> None:
        self.ok, self.broken, self.kind, self.problem = False, True, kind, problem

    def accept(self, note: str) -> None:
        """Not a fault of the copy after all; ``note`` says why."""
        self.ok, self.broken, self.kind, self.problem = True, False, "", note

    def summary(self) -> str:
        shown = f"HTTP {self.status}" if self.status else "no answer"
        return f"{self.path} → {shown}" + (f" ({self.problem})" if self.problem else "")


def looks_like_wordpress(body: str) -> bool:
    return bool(re.search(r"wp-content|wp-includes|wp-json|wp-die-message|\"code\":\"rest_", body))


# Pages that a firewall or bot check shows instead of the site.
_CHALLENGE = re.compile(
    r"_cf_chl_opt|/\.well-known/(?:sg)?captcha|sgcaptcha|<title>\s*(?:Just a moment|Attention Required! \| Cloudflare|Robot Challenge Screen|One moment, please)", re.I,
)


def is_challenge(status: int, body: str) -> bool:
    """Whether a firewall or bot check answered, which says nothing about the site itself."""
    return status in (202, 429) or bool(_CHALLENGE.search(body[:20_000]))


class RedirectLoop(http.client.HTTPException):
    """The site keeps sending the visitor on without ever showing a page."""

    def __init__(self, status: int, url: str) -> None:
        super().__init__(f"redirects in a circle at {url}")
        self.status = status
        self.url = url


# Larger than any normal page: cutting a page short would falsify the comparison.
MAX_PAGE_BYTES = 8_000_000


def _decoded(data: bytes, encoding: str) -> str:
    """Some servers compress although it was not asked for."""
    if encoding.lower() in ("gzip", "x-gzip", "deflate"):
        try:
            data = zlib.decompressobj(zlib.MAX_WBITS | 32).decompress(data)
        except zlib.error:
            pass
    return data.decode("utf-8", "replace")


def page_problem(status: int, body: str, *, expect_login: bool = False) -> tuple[bool, str, str]:
    """(broken, reason, detail) for one answer. ``broken`` False with a reason is only a note."""
    for pattern, reason in PAGE_PROBLEMS:
        match = re.search(pattern, body, re.I | re.M)
        if match:
            line = "" if "critical error" in reason else _error_line(body, match.start())
            return True, reason, line
    if status >= 500:
        return True, f"the server answered with error {status}", ""
    if status == 200 and not body.strip():
        return True, "the page is completely blank (often a PHP error that is not shown)", ""
    if expect_login and status == 200 and not re.search(r'name="log"|id="user_login"|wp-submit', body):
        return False, "no login form there (a security plugin may have moved the login page)", ""
    if expect_login and status in (403, 404):
        return False, "the login page is hidden (a security plugin may have moved it)", ""
    if status >= 400:
        return True, f"the server answered with error {status}", ""
    return False, "", ""


def _error_line(body: str, start: int) -> str:
    text = re.sub(r"<[^>]+>", "", body[start:start + 600])
    text = re.sub(r"\s+", " ", text).strip()
    return text[:240]


def fetch(url: str, ip: str | None, path: str, *, timeout: float = 20.0, max_redirects: int = 8, headers: Mapping[str, str] | None = None) -> tuple[int, str, str, str]:
    """(status, body, final url, last off-site redirect) for ``path`` of the site at ``url``.

    The request goes to ``ip`` when one is given, keeping the domain for the
    Host header and TLS SNI. Certificates are not checked: the copy is on
    this server and often has no certificate for its domain yet. Redirects
    within the site's own names are followed, still at ``ip`` and with the
    cookies set on the way, like a browser; RedirectLoop when they never end.
    """
    parts = urllib.parse.urlsplit(url)
    names = name_variants((parts.hostname or "").lower())
    current = urllib.parse.urlunsplit((parts.scheme, parts.netloc, (parts.path or "").rstrip("/") + path, "", ""))
    status, body = 0, ""
    cookies: dict[str, str] = {}
    seen: set[tuple] = set()
    for _ in range(max_redirects + 1):
        target = urllib.parse.urlsplit(current)
        host = (target.hostname or "").lower()
        port = target.port or (443 if target.scheme == "https" else 80)
        if target.scheme == "https":
            context = ssl.create_default_context()
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE  # our own copy, on this server
            connection: http.client.HTTPConnection = http.client.HTTPSConnection(host, port, timeout=timeout, context=context)
        else:
            connection = http.client.HTTPConnection(host, port, timeout=timeout)
        if ip:
            connection._create_connection = pinned_create_connection({name: ip for name in names})  # type: ignore[attr-defined]
        try:
            request_path = target.path or "/"
            if target.query:
                request_path += "?" + target.query
            connection.request("GET", request_path, headers={
                # A browser's name: security plugins turn unknown programs away.
                "Host": target.netloc, "User-Agent": constants.USER_AGENT,
                "Accept": "text/html,*/*", "Cache-Control": "no-cache",
                **({"Cookie": "; ".join(f"{name}={value}" for name, value in cookies.items())} if cookies else {}),
                **(headers or {}),
            })
            response = connection.getresponse()
            status = response.status
            body = _decoded(response.read(MAX_PAGE_BYTES), response.getheader("Content-Encoding") or "")
            location = response.getheader("Location") or ""
            for line in response.headers.get_all("Set-Cookie") or []:
                name, _, value = line.split(";", 1)[0].partition("=")
                cookies[name.strip()] = value.strip()
        finally:
            connection.close()
        if 300 <= status < 400 and location:
            following = urllib.parse.urljoin(current, location)
            if (urllib.parse.urlsplit(following).hostname or "").lower() not in names:
                return status, body, current, following
            # The same address with the same cookies gives the same answer again.
            step = (current, tuple(sorted(cookies)))
            if step in seen:
                raise RedirectLoop(status, current)
            seen.add(step)
            current = urllib.parse.urldefrag(following).url
            continue
        return status, body, current, ""
    raise RedirectLoop(status, current)


def check_page(url: str, ip: str | None, path: str, *, expect_login: bool = False, timeout: float = 20.0) -> PageCheck:
    page = PageCheck(path, url.rstrip("/") + path)
    try:
        status, body, final, away = fetch(url, ip, path, timeout=timeout)
    except RedirectLoop as error:
        page.status, page.url = error.status, error.url
        page.fail("loop", "it sends visitors round in a circle (too many redirects)")
        return page
    except ssl.SSLError as error:
        page.problem = f"a secure connection could not be made ({error.reason or error})"
        return page
    except (OSError, http.client.HTTPException) as error:
        page.problem = f"no answer ({error or error.__class__.__name__})"
        return page
    page.status, page.url, page.body = status, final, body
    if away:
        page.redirect = away
        page.ok = True
        page.problem = f"it sends visitors on to {away}"
        return page
    page.broken, page.problem, page.detail = page_problem(status, body, expect_login=expect_login)
    page.ok = not page.broken
    if page.broken:
        plain = page.problem.startswith("the server answered with error 4")
        page.kind = ("missing" if status in (404, 410) else "denied") if plain else "php"
    return page


# The pages a visitor and the site owner need first.
PAGES: tuple[tuple[str, bool], ...] = (("/", False), ("/wp-login.php", True))


def check_site(url: str, ip: str | None, *, timeout: float = 20.0, extra: tuple[str, ...] | list[str] = ()) -> list[PageCheck]:
    """The home page, the login page and ``extra`` paths (for example a few posts)."""
    wanted = list(PAGES) + [(path, False) for path in extra if path not in {p for p, _ in PAGES}]
    return [check_page(url, ip, path, expect_login=login, timeout=timeout) for path, login in wanted]


def site_broken(pages: list[PageCheck]) -> bool:
    return any(page.broken for page in pages)


def site_reached(pages: list[PageCheck]) -> bool:
    return any(page.status for page in pages)


# -- asking PHP what went wrong -----------------------------------------------------

CHECK_HEADER = "X-Wpmigrate-Check"


def debug_block(token: str) -> str:
    """PHP for the top of wp-config.php: shows errors only to a request that
    carries ``token`` in the X-Wpmigrate-Check header. Visitors see nothing."""
    return (
        "/* wpmigrate site check (removed again within seconds) */ "
        f"if ( isset( $_SERVER['HTTP_X_WPMIGRATE_CHECK'] ) && $_SERVER['HTTP_X_WPMIGRATE_CHECK'] === '{token}' ) {{ "
        "define( 'WP_DEBUG', true ); define( 'WP_DEBUG_DISPLAY', true ); define( 'WP_DEBUG_LOG', false ); "
        "define( 'WP_DISABLE_FATAL_ERROR_HANDLER', true ); @ini_set( 'display_errors', '1' ); @ini_set( 'html_errors', '0' ); } "
        "/* end of wpmigrate site check */\n"
    )


def with_debug_block(config_text: str, token: str) -> str | None:
    """wp-config.php with :func:`debug_block` right after its opening tag, or None."""
    match = re.match(r"\A(\ufeff?<\?php[ \t]*\r?\n?)", config_text)
    if not match:
        return None
    return config_text[: match.end()] + debug_block(token) + config_text[match.end():]


def without_debug_block(config_text: str) -> str:
    """wp-config.php without a :func:`debug_block` left by an interrupted check."""
    return re.sub(r"/\* wpmigrate site check \(.*?/\* end of wpmigrate site check \*/\n?", "", config_text, flags=re.S)


def displayed_errors(body: str) -> list[str]:
    """PHP fatal and parse errors printed in a page (display_errors on)."""
    text = re.sub(r"<[^>]+>", "", body)
    found: list[str] = []
    for match in re.finditer(r"(?:PHP )?(Fatal error|Parse error):\s*(.+?)(?:\n\s*Stack trace:|\n\s*thrown in|\n\n|$)", text, re.S):
        line = re.sub(r"\s+", " ", f"{match.group(1)}: {match.group(2)}").strip()[:400]
        if line not in found:
            found.append(line)
    return found


# -- error logs ------------------------------------------------------------------

def error_log_files(folder: Path, wp_content: Path) -> list[Path]:
    """Where hosts and WordPress usually write PHP errors for a site in ``folder``."""
    candidates = [
        folder / "error_log", folder / "php_errorlog", folder / "php_error.log",
        wp_content / "debug.log", wp_content / "error_log",
        folder.parent / "logs" / "error_log", folder.parent / "logs" / "php_errorlog",
    ]
    return [path for path in candidates if path.is_file()]


def recent_fatal_errors(files: list[Path], since: float, *, limit: int = 3) -> list[str]:
    """The last PHP fatal or parse errors written to ``files`` since ``since`` (a timestamp)."""
    found: list[str] = []
    for path in files:
        try:
            if path.stat().st_mtime < since - 2:
                continue
            with open(path, "rb") as handle:
                handle.seek(0, os.SEEK_END)
                size = handle.tell()
                handle.seek(max(0, size - 65_536))
                tail = handle.read().decode("utf-8", "replace")
        except OSError:
            continue
        for line in tail.splitlines():
            if re.search(r"PHP (?:Fatal|Parse) error|Uncaught", line) and line.strip() not in found:
                found.append(re.sub(r"^\[[^\]]*\]\s*", "", line.strip())[:300])
    return found[-limit:]


def now() -> float:
    return time.time()


# -- comparing with the original -----------------------------------------------------

# Two pages count as the same when the copy's visible text is within this share
# of the original's (dates, "latest posts" and cache differences move it a bit).
TOLERANCE = 0.10
# Below this share of the original's text or HTML, the page is broken (blank,
# or only the theme's frame without the content).
BROKEN_BELOW = 0.50
# More text than this suggests PHP warnings or error messages on the page.
MORE_THAN = 1.25
# Pages with less visible text than this are compared by size only.
MIN_TEXT = 200

_INVISIBLE = re.compile(r"<(head|script|style|noscript|template|svg)\b[^>]*>.*?</\1\s*>", re.S | re.I)
_PHP_NOTICES = re.compile(r"\b(?:Warning|Deprecated|Notice|Fatal error)\s*:\s+\S.*? in /\S+ on line \d+", re.S)


def visible_text(html: str) -> str:
    import html as html_module

    text = _INVISIBLE.sub(" ", html)
    text = re.sub(r"<!--.*?-->", " ", text, flags=re.S)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", html_module.unescape(text)).strip()


def page_title(html: str) -> str:
    import html as html_module

    match = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
    return re.sub(r"\s+", " ", html_module.unescape(match.group(1))).strip() if match else ""


def image_count(html: str) -> int:
    return len(re.findall(r"<img\b", _INVISIBLE.sub(" ", html), re.I))


def with_new_address(html: str, old_url: str, new_url: str) -> str:
    """The original's HTML with its address written as the copy's, so sizes compare fairly."""
    old_url, new_url = old_url.rstrip("/"), new_url.rstrip("/")
    if not old_url or old_url == new_url:
        return html
    old_host = urllib.parse.urlsplit(old_url).netloc
    new_host = urllib.parse.urlsplit(new_url).netloc
    old_rest = old_url.split("://", 1)[-1]
    new_rest = new_url.split("://", 1)[-1]
    for old, new in ((old_rest, new_rest), (old_rest.replace("/", "\\/"), new_rest.replace("/", "\\/")), (old_host, new_host)):
        if old:
            html = html.replace(old, new)
    return html


@dataclass
class Comparison:
    """How one page of the copy compares with the same page of the original."""

    path: str
    verdict: str = "same"  # same, different, broken, skipped
    reasons: list[str] = field(default_factory=list)
    facts: dict = field(default_factory=dict)

    def summary(self) -> str:
        return f"{self.path}: {self.verdict}" + (f" ({'; '.join(self.reasons)})" if self.reasons else "")


def compare_pages(path: str, original: str, copy: str, old_url: str, new_url: str) -> Comparison:
    """Compare the copy's page with the original's: visible text, HTML size, images, title."""
    original = with_new_address(original, old_url, new_url)
    o_text, c_text = visible_text(original), visible_text(copy)
    o_bytes, c_bytes = len(original.encode("utf-8")), len(copy.encode("utf-8"))
    o_images, c_images = image_count(original), image_count(copy)
    o_title, c_title = page_title(original), page_title(copy)
    result = Comparison(path, facts={
        "text": [len(o_text), len(c_text)], "bytes": [o_bytes, c_bytes], "images": [o_images, c_images], "title": [o_title, c_title],
    })
    text_share = len(c_text) / len(o_text) if len(o_text) >= MIN_TEXT else None
    byte_share = c_bytes / o_bytes if o_bytes >= 2000 else None
    broken, different = [], []
    if text_share is not None and text_share < BROKEN_BELOW:
        broken.append(f"it shows {len(c_text):,} characters of text, the original {len(o_text):,} ({text_share:.0%})")
    elif text_share is not None and text_share < 1 - TOLERANCE:
        different.append(f"{1 - text_share:.0%} less text than the original")
    if byte_share is not None and byte_share < BROKEN_BELOW:
        # With the text all there, a smaller page usually only means that the
        # original has styles written into the page by an optimisation plugin.
        (broken if text_share is None or broken else different).append(f"the page is {byte_share:.0%} of the original's size ({c_bytes:,} bytes against {o_bytes:,})")
    notices = [m.group(0) for m in _PHP_NOTICES.finditer(c_text)] if not _PHP_NOTICES.search(o_text) else []
    if notices:
        different.append("PHP warnings are printed on the page: " + re.sub(r"\s+", " ", notices[0])[:160])
    elif text_share is not None and text_share > MORE_THAN:
        different.append(f"{text_share - 1:.0%} more text than the original")
    if o_images and c_images < o_images - max(1, int(o_images * TOLERANCE)):
        different.append(f"{c_images} images instead of {o_images}")
    if o_title and c_title.casefold() != o_title.casefold():
        different.append(f"the title is \"{c_title[:80]}\" instead of \"{o_title[:80]}\"")
    if broken:
        result.verdict, result.reasons = "broken", broken + different
    elif different:
        result.verdict, result.reasons = "different", different
    return result

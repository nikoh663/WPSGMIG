"""Inspecting and preparing the destination folder and database."""

from __future__ import annotations

import http.client
import ipaddress
import json
import os
import re
import socket
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from wpmigrate.engine.system import System

# Entries that make up a WordPress install in its root folder.
_WORDPRESS_NAMES = {"wp-admin", "wp-includes", "wp-content", "index.php", "license.txt", "readme.html", "xmlrpc.php", ".htaccess", "licens.html", "liesmich.html"}
_WORDPRESS_PATTERN = re.compile(r"^wp-[a-z0-9_.-]+\.php$")


def is_wordpress_entry(name: str) -> bool:
    """Whether a top-level name belongs to a WordPress install."""
    return name in _WORDPRESS_NAMES or bool(_WORDPRESS_PATTERN.match(name))


# Things a hosting account puts in a web folder by itself. They do not get in
# WordPress's way (and .well-known is needed for SSL certificates), so they
# are left where they are without asking.
_HOST_NAMES = {".well-known", "cgi-bin", ".ftpquota", "default.html", "default.htm"}


def is_host_entry(name: str) -> bool:
    return name.lower() in _HOST_NAMES


def shadows_wordpress(name: str) -> bool:
    """A page that web servers usually show instead of WordPress's index.php."""
    return name.lower() in ("index.html", "index.htm")


def has_wordpress(folder: Path) -> bool:
    return (folder / "wp-config.php").is_file() and (folder / "wp-includes").is_dir() or (
        (folder / "wp-includes").is_dir() and (folder / "wp-admin").is_dir()
    )


def list_entries(folder: Path, *, exclude: Sequence[Path] = ()) -> list[str]:
    """Top-level names in ``folder`` (sorted), skipping excluded paths."""
    if not folder.is_dir():
        return []
    excluded = {str(path.resolve()) for path in exclude}
    names = []
    for name in sorted(os.listdir(folder)):
        if str((folder / name).resolve()) in excluded:
            continue
        names.append(name)
    return names


def split_entries(folder: Path, *, exclude: Sequence[Path] = ()) -> tuple[list[str], list[str]]:
    """(WordPress entries, other entries) in ``folder``."""
    wordpress, other = [], []
    for name in list_entries(folder, exclude=exclude):
        (wordpress if is_wordpress_entry(name) else other).append(name)
    return wordpress, other


def is_inside(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def site_domain(site_url: str) -> str:
    """``https://www.example.com/blog`` -> ``example.com``."""
    host = (urllib.parse.urlsplit(site_url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def old_site_folder_guess(chosen: Path, domain: str) -> Path:
    """Folder of the subdomain old.<domain>, next to the domain's own folder.

    With the layout ``<base>/<domain>/<web root>[/sub/folder]`` this is
    ``<base>/old.<domain>/<web root>``, also when ``chosen`` is a subfolder.
    Without a recognisable layout it falls back to two levels up.
    """
    parts = Path(os.path.normpath(chosen)).parts
    for index in range(len(parts) - 1, 1, -1):
        if parts[index] in WEB_ROOT_NAMES and _DOMAIN_NAME.match(parts[index - 1]):
            return Path(*parts[: index - 1]) / f"old.{domain}" / parts[index]
    return Path(os.path.normpath(chosen / ".." / ".." / f"old.{domain}" / "public_html"))


def human_size(byte_count: int) -> str:
    value = float(byte_count)
    for unit in ("bytes", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:,.0f} {unit}" if unit == "bytes" else f"{value:,.1f} {unit}"
        value /= 1024
    return f"{byte_count} bytes"


# -- MySQL checks via PHP (no Python MySQL driver in the standard library) -----

_DB_PROBE = r"""
$c = json_decode(stream_get_contents(STDIN), true);
mysqli_report(MYSQLI_REPORT_OFF);
$host = $c['host']; $port = null; $socket = null;
if (preg_match('/^(.*):(\/.*)$/', $host, $m)) { $host = $m[1]; $socket = $m[2]; }
elseif (preg_match('/^(.*):(\d+)$/', $host, $m)) { $host = $m[1]; $port = (int) $m[2]; }
$link = @mysqli_connect($host, $c['user'], $c['password'], $c['name'], $port, $socket);
if (!$link) { echo json_encode(array('ok' => false, 'errno' => mysqli_connect_errno(), 'error' => mysqli_connect_error())); exit(0); }
$like = mysqli_real_escape_string($link, addcslashes($c['prefix'], '\\_%')) . '%';
$tables = array();
$result = mysqli_query($link, "SHOW TABLES LIKE '" . $like . "'");
if ($result) { while ($row = mysqli_fetch_row($result)) { $tables[] = $row[0]; } }
$all = 0;
$result = mysqli_query($link, 'SHOW TABLES');
if ($result) { $all = mysqli_num_rows($result); }
echo json_encode(array('ok' => true, 'version' => mysqli_get_server_info($link), 'prefix_tables' => $tables, 'table_count' => $all));
"""


@dataclass(frozen=True)
class DatabaseCheck:
    ok: bool
    error: str = ""
    errno: int = 0
    version: str = ""
    prefix_tables: tuple[str, ...] = ()
    table_count: int = 0


def check_database(system: System, php: str, *, host: str, name: str, user: str, password: str, prefix: str) -> DatabaseCheck:
    """Connect with the given credentials and list tables that would be replaced."""
    payload = json.dumps({"host": host, "name": name, "user": user, "password": password, "prefix": prefix})
    result = system.run([php, "-d", "display_errors=stderr", "-r", _DB_PROBE], stdin_text=payload, timeout=60)
    lines = [line for line in result.stdout.splitlines() if line.strip().startswith("{")]
    if not lines:
        return DatabaseCheck(False, error=(result.stderr.strip() or "no answer from the database check")[:300])
    data = json.loads(lines[-1])
    if not data.get("ok"):
        return DatabaseCheck(False, error=str(data.get("error", "")), errno=int(data.get("errno") or 0))
    return DatabaseCheck(True, version=str(data.get("version", "")), prefix_tables=tuple(data.get("prefix_tables", [])), table_count=int(data.get("table_count", 0)))


# One script for the other database jobs around the import. Input (JSON on
# stdin): the connection details, an "action" and its arguments.
_DB_TASK = r"""
$c = json_decode(stream_get_contents(STDIN), true);
mysqli_report(MYSQLI_REPORT_OFF);
$host = $c['host']; $port = null; $socket = null;
if (preg_match('/^(.*):(\/.*)$/', $host, $m)) { $host = $m[1]; $socket = $m[2]; }
elseif (preg_match('/^(.*):(\d+)$/', $host, $m)) { $host = $m[1]; $port = (int) $m[2]; }
$link = @mysqli_connect($host, $c['user'], $c['password'], $c['name'], $port, $socket);
if (!$link) { echo json_encode(array('ok' => false, 'errno' => mysqli_connect_errno(), 'error' => mysqli_connect_error())); exit(0); }
$out = array('ok' => true, 'version' => mysqli_get_server_info($link));
if ($c['action'] === 'support') {
    $rows = array();
    $result = mysqli_query($link, 'SHOW COLLATION');
    if (!$result) { echo json_encode(array('ok' => false, 'errno' => mysqli_errno($link), 'error' => mysqli_error($link))); exit(0); }
    while ($row = mysqli_fetch_assoc($result)) { $rows[] = array($row['Collation'], $row['Charset'], $row['Default']); }
    $out['collations'] = $rows;
} elseif ($c['action'] === 'position') {
    $out['offset'] = null;
    $like = mysqli_real_escape_string($link, addcslashes($c['prefix'], '\\_%')) . '%';
    $result = mysqli_query($link, "SHOW TABLES LIKE '" . $like . "'");
    while ($result && ($row = mysqli_fetch_row($result))) {
        $position = mysqli_query($link, 'SELECT `file_byte_offset` FROM `' . str_replace('`', '``', $row[0]) . '` WHERE `id` = 1');
        if ($position && ($value = mysqli_fetch_row($position)) && $value[0] !== null) { $out['offset'] = (int) $value[0]; }
    }
} elseif ($c['action'] === 'forget_position') {
    $like = mysqli_real_escape_string($link, addcslashes($c['prefix'], '\\_%')) . '%';
    $result = mysqli_query($link, "SHOW TABLES LIKE '" . $like . "'");
    $tables = array();
    while ($result && ($row = mysqli_fetch_row($result))) { $tables[] = $row[0]; }
    foreach ($tables as $table) {
        if (!mysqli_query($link, 'DROP TABLE IF EXISTS `' . str_replace('`', '``', $table) . '`')) {
            echo json_encode(array('ok' => false, 'errno' => mysqli_errno($link), 'error' => mysqli_error($link))); exit(0);
        }
    }
    $out['dropped'] = count($tables);
} elseif ($c['action'] === 'run') {
    $done = 0;
    foreach ($c['statements'] as $index => $statement) {
        if (!mysqli_query($link, $statement)) {
            $out = array('ok' => false, 'errno' => mysqli_errno($link), 'error' => mysqli_error($link), 'index' => $index, 'done' => $done);
            break;
        }
        $done++;
    }
    if ($out['ok']) { $out['done'] = $done; }
}
echo json_encode($out);
"""


@dataclass(frozen=True)
class DatabaseTask:
    ok: bool
    data: dict
    error: str = ""
    errno: int = 0


def database_task(system: System, php: str, *, host: str, name: str, user: str, password: str, action: str, **arguments: object) -> DatabaseTask:
    """Run one of the jobs in _DB_TASK against the destination database."""
    payload = json.dumps({"host": host, "name": name, "user": user, "password": password, "action": action, **arguments})
    result = system.run([php, "-d", "display_errors=stderr", "-d", "memory_limit=512M", "-r", _DB_TASK], stdin_text=payload, timeout=3600)
    lines = [line for line in result.stdout.splitlines() if line.strip().startswith("{")]
    if not lines:
        return DatabaseTask(False, {}, error=(result.stderr.strip() or "no answer from the database")[:300])
    data = json.loads(lines[-1])
    if not data.get("ok"):
        return DatabaseTask(False, data, error=str(data.get("error", "")), errno=int(data.get("errno") or 0))
    return DatabaseTask(True, data)


def explain_database_error(check: DatabaseCheck) -> str:
    """Plain-language reason for a failed connection."""
    if check.errno == 1045:
        return "The database user name or password was not accepted."
    if check.errno == 1044 or check.errno == 1049:
        return "The database does not exist, or this user has no access to it."
    if check.errno in (2002, 2003, 2005):
        return "The database server could not be reached at that host name."
    return f"The database refused the connection ({check.error})."


def normalize_db_host(host: str) -> str:
    host = host.strip().lower()
    if host in ("localhost", "127.0.0.1", "::1", "localhost:3306", "127.0.0.1:3306"):
        return "localhost"
    return host.removesuffix(":3306")


def split_host_port(host: str) -> tuple[str, str | None]:
    """``db:3307`` -> ``("db", "3307")``; sockets stay in the host."""
    match = re.match(r"^(.*):(\d+)$", host)
    if match and not host.startswith("["):
        return match.group(1), match.group(2)
    return host, None


_WP_BLOCK = re.compile(r"(# BEGIN WordPress\b.*?# END WordPress)", re.S)


def set_rewrite_base(htaccess: str, url_path: str) -> str:
    """Point the standard WordPress rewrite rules at url_path ("/" or "/blog/").

    Only the "# BEGIN WordPress" ... "# END WordPress" block is changed, and
    only its RewriteBase line and its final rule to index.php.
    """
    base = "/" + url_path.strip("/") + "/" if url_path.strip("/") else "/"

    def fix(match: re.Match) -> str:
        block = re.sub(r"(?m)^(\s*RewriteBase\s+)\S+", lambda m: m.group(1) + base, match.group(1))
        return re.sub(r"(?m)^(\s*RewriteRule\s+\.\s+)\S*index\.php(\s+\[L\])", lambda m: m.group(1) + base + "index.php" + m.group(2), block)

    return _WP_BLOCK.sub(fix, htaccess)


# Folder names that web servers commonly use as a site's web root.
WEB_ROOT_NAMES = ("public_html", "htdocs", "httpdocs")
_DOMAIN_NAME = re.compile(r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}$", re.I)


def address_for_folder(folder: Path) -> str | None:
    """Guess the web address a folder is served at, from a <domain>/<web root>/... path.

    ``/home/u/www/example.com/public_html/new`` gives ``https://example.com/new``.
    Returns None when the path does not follow that layout.
    """
    parts = Path(os.path.normpath(folder)).parts
    for index in range(len(parts) - 1, 0, -1):
        if parts[index] in WEB_ROOT_NAMES and _DOMAIN_NAME.match(parts[index - 1]):
            below = "/".join(urllib.parse.quote(part) for part in parts[index + 1:])
            return "https://" + parts[index - 1].lower() + ("/" + below if below else "")
    return None


# A stand-in address used while moving a site to a subfolder of its own domain.
# The ".invalid" top-level domain is reserved, so it can never be a real site.
TEMPORARY_ADDRESS = "https://wpmigrate-new-address.invalid"


def address_rewrite_steps(source_api_url: str, new_url: str) -> list[list[str]]:
    """The URL replacements for the database, as lists of --rewrite-url arguments.

    Normally this is one step from the old origin (http and https) to the new
    address. When the new address still contains the old one, for example
    https://example.com to https://example.com/new, the transfer engine
    rewrites some links twice inside post content and gives
    https://example.com/new/new/page/. Going through a temporary address
    first avoids that, because neither step's target then contains its source.
    """
    parts = urllib.parse.urlsplit(source_api_url)
    origins = [f"https://{parts.netloc}", f"http://{parts.netloc}"]
    new_url = new_url.rstrip("/")
    if not any(origin.lower() in new_url.lower() for origin in origins) and f"//{parts.netloc.lower()}" not in new_url.lower():
        return [[arg for origin in origins for arg in ("--rewrite-url", origin, new_url)]]
    return [
        [arg for origin in origins for arg in ("--rewrite-url", origin, TEMPORARY_ADDRESS)],
        ["--rewrite-url", TEMPORARY_ADDRESS, new_url],
    ]


def temporary_address_replacements(new_url: str) -> list[tuple[str, str]]:
    """Plain search and replace pairs that turn the temporary address into the new one.

    The order matters: full addresses first, then the JSON-escaped form, then
    the bare host name for anything else (protocol-relative or encoded links).
    """
    new_url = new_url.rstrip("/")
    parts = urllib.parse.urlsplit(new_url)
    temporary_host = urllib.parse.urlsplit(TEMPORARY_ADDRESS).netloc
    return [
        (TEMPORARY_ADDRESS, new_url),
        (TEMPORARY_ADDRESS.replace("/", "\\/"), new_url.replace("/", "\\/")),
        (temporary_host, parts.netloc + parts.path),
    ]


def old_address_replacements(old_host: str, target: str) -> list[tuple[str, str]]:
    """Search and replace pairs that turn the old site's address into ``target``.

    Both schemes, and the JSON-escaped form used in block attributes. The bare
    host name is not replaced, so e-mail addresses at the old domain stay.
    """
    target = target.rstrip("/")
    pairs = []
    for scheme in ("https", "http"):
        old = f"{scheme}://{old_host}"
        pairs.append((old, target))
        pairs.append((old.replace("/", "\\/"), target.replace("/", "\\/")))
    return pairs


# WP-CLI's search-replace leaves tables without a primary key alone. This
# fixed snippet (run with "wp eval-file" from the private folder, never
# built from downloaded content)
# does the same replacement there: each distinct value that contains the
# temporary address is rewritten, keeping serialized data valid, and written
# back with an exact-match UPDATE. The pairs arrive as a JSON argument.
NO_PRIMARY_KEY_REPLACE = r"""
global $wpdb;
$pairs = json_decode($args[0], true);
$needle = $args[1];
$fix = function ($value) use (&$fix, $pairs) {
    if (is_string($value)) {
        $data = @unserialize($value, array('allowed_classes' => false));
        if ($data !== false || $value === 'b:0;') {
            return serialize($fix($data));
        }
        foreach ($pairs as $pair) { $value = str_replace($pair[0], $pair[1], $value); }
        return $value;
    }
    if (is_array($value)) {
        $out = array();
        foreach ($value as $key => $item) { $out[$key] = $fix($item); }
        return $out;
    }
    if (is_object($value)) {
        foreach (get_object_vars($value) as $key => $item) { $value->$key = $fix($item); }
    }
    return $value;
};
$changed = 0;
foreach ($wpdb->get_col('SHOW TABLES') as $table) {
    $columns = $wpdb->get_results("SHOW COLUMNS FROM `$table`");
    $has_key = false;
    foreach ($columns as $column) { if ($column->Key === 'PRI') { $has_key = true; } }
    if ($has_key) { continue; }
    foreach ($columns as $column) {
        if (!preg_match('/char|text|blob|json/i', $column->Type)) { continue; }
        $name = $column->Field;
        $values = $wpdb->get_col($wpdb->prepare("SELECT DISTINCT `$name` FROM `$table` WHERE `$name` LIKE %s", '%' . $wpdb->esc_like($needle) . '%'));
        foreach ($values as $old) {
            $new = $fix($old);
            if ($new !== $old) {
                $changed += (int) $wpdb->query($wpdb->prepare("UPDATE `$table` SET `$name` = %s WHERE BINARY `$name` = %s", $new, $old));
            }
        }
    }
}
echo "changed $changed\n";
"""


def human_duration(seconds: float) -> str:
    """A short duration such as ``45s``, ``2m 28s`` or ``1h 5m``."""
    seconds = int(round(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60}s"
    return f"{seconds // 3600}h {seconds % 3600 // 60}m"


def timing_summary(timings: dict[str, float]) -> str | None:
    """The steps that took a noticeable time, longest first."""
    steps = sorted(((spent, label) for label, spent in timings.items() if spent >= 5), reverse=True)
    if not steps:
        return None
    return "Where the time went: " + ", ".join(f"{label} {human_duration(spent)}" for spent, label in steps) + "."


_PLUGIN_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,99}$")


def parse_plugin_list(text: str) -> list[str]:
    """Plugins to install after the copy, from a comma or space separated list.

    Each one is a plugin's slug from the WordPress.org directory, a zip file on
    this server, or an https:// address of a zip. Anything else is refused, so
    nothing can be passed to WP-CLI as an option.
    """
    plugins: list[str] = []
    for item in re.split(r"[,\s]+", text.strip()):
        if not item:
            continue
        is_zip = item.lower().endswith(".zip") and (item.startswith("https://") or item.startswith("/") or item.startswith("~/"))
        if not (_PLUGIN_SLUG.match(item) or is_zip):
            raise ValueError(f"{item} is not a plugin slug (such as hello-dolly), a .zip path or an https:// address of a .zip")
        item = os.path.expanduser(item) if item.startswith("~/") else item
        if item not in plugins:
            plugins.append(item)
    return plugins


# -- the server's own address, for a hosts-file line ---------------------------

def hosts_names(site_url: str) -> list[str]:
    """The names for a hosts-file line: the domain and its www form."""
    host = (urllib.parse.urlsplit(site_url).hostname or "").lower().rstrip(".")
    if not host or _is_ip(host):
        return []
    bare = host[4:] if host.startswith("www.") else host
    return [bare, f"www.{bare}"]


def hosts_line(ip: str, site_url: str) -> str | None:
    names = hosts_names(site_url)
    return f"{ip} {' '.join(names)}" if names else None


def _is_ip(text: str) -> bool:
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return False
    return True


def _is_public_ipv4(text: str) -> bool:
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return False
    return address.version == 4 and address.is_global


def sites_base_folder(folder: Path) -> Path | None:
    """The folder that holds one folder per domain, from ``<base>/<domain>/<web root>/...``."""
    parts = Path(os.path.normpath(folder)).parts
    for index in range(len(parts) - 1, 1, -1):
        if parts[index] in WEB_ROOT_NAMES and _DOMAIN_NAME.match(parts[index - 1]):
            return Path(*parts[: index - 1])
    return None


def resolve_ipv4(name: str, resolver=socket.getaddrinfo) -> list[str]:
    try:
        records = resolver(name, None, socket.AF_INET, socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return []
    return sorted({record[4][0] for record in records})


def server_ip_candidates(system: System, resolver=socket.getaddrinfo) -> list[str]:
    """This server's public IPv4 address, the same as ``dig +short $(hostname)``.

    Asks DNS with ``dig`` when it is installed, because the local hosts file
    often maps the machine's own name to a private address. Without ``dig``,
    the system resolver is used for the host name and the full host name.
    """
    names = [socket.gethostname(), socket.getfqdn()]
    ordered: list[str] = []
    dig = system.which("dig")
    if dig:
        for name in names:
            result = system.run([dig, "+short", name], timeout=20)
            if result.returncode == 0:
                for line in result.stdout.split():
                    if _is_public_ipv4(line) and line not in ordered:
                        ordered.append(line)
            if ordered:
                return ordered
    for name in names:
        for ip in resolve_ipv4(name, resolver):
            if _is_public_ipv4(ip) and ip not in ordered:
                ordered.append(ip)
    return ordered


def serves_site(ip: str, site_url: str, timeout: float = 8.0) -> bool:
    """Whether the web server at ``ip`` answers for the site's domain.

    Plain HTTP on port 80 with the site's Host header, so no certificate is
    involved (a fresh copy often has none for its domain yet). A WordPress
    answer, or a redirect to the site's own address, counts.
    """
    names = hosts_names(site_url)
    host = urllib.parse.urlsplit(site_url).hostname or (names[0] if names else "")
    path = (urllib.parse.urlsplit(site_url).path.rstrip("/") or "") + "/"
    connection = http.client.HTTPConnection(ip, 80, timeout=timeout)
    try:
        connection.request("GET", path, headers={"Host": host, "User-Agent": "wpmigrate"})
        response = connection.getresponse()
        body = response.read(200_000).decode("utf-8", "replace")
        location = response.getheader("Location") or ""
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()
    if 300 <= response.status < 400:
        target = (urllib.parse.urlsplit(location).hostname or "").lower()
        return target in names
    return response.status == 200 and ("wp-content" in body or "wp-includes" in body)

"""The WordPress rewrite rules in a site's .htaccess.

Without them only the home page opens: every other address answers 404,
because the web server looks for a file with that name. A copy can end up
without them although the original works:

* the original runs on nginx (or keeps WordPress in its own folder), so there
  is no .htaccess next to its WordPress files to copy;
* a .htaccess that was already in the folder was left there;
* a plugin activated on the copy created the file and wrote only its own rules
  (SiteGround Speed Optimizer does), or the block between WordPress's markers
  is empty.

WordPress itself writes them only from a web request on Apache, never from the
command line, so nothing else repairs this.
"""

from __future__ import annotations

import os
import re
import urllib.parse
from pathlib import Path

from wpmigrate.engine import wpconfig
from wpmigrate.engine.destination import set_rewrite_base
from wpmigrate.engine.system import LocalSystem

BEGIN, END = "# BEGIN WordPress", "# END WordPress"
_BLOCK = re.compile(r"^[ \t]*# BEGIN WordPress[ \t]*\r?$.*?^[ \t]*# END WordPress[ \t]*\r?$", re.S | re.M)
_STRAY_MARKER = re.compile(r"^[ \t]*# (?:BEGIN|END) WordPress[ \t]*\r?\n?", re.M)
# A rule that hands an address over to index.php (not "index.php -", which leaves it alone).
_TO_INDEX = re.compile(r"^[ \t]*RewriteRule[ \t]+(\S+)[ \t]+\"?[^\s\"]*index\.php(?:[/?][^\s\"]*)?\"?(?:[ \t]+\[[^\]]*\])?[ \t]*\r?$", re.M | re.I)
_CATCH_ALL = {".", "./?", ".*", ".+", "^", "^.*$", "^.+$", "(.*)", "(.+)", "^(.*)$", "^(.+)$", "^(.*)", "^(.+)", "^.*", "^."}
_FALLBACK = re.compile(r"^[ \t]*FallbackResource[ \t]+\S*index\.php", re.M | re.I)


def has_rules(text: str) -> bool:
    """Whether this .htaccess sends unknown addresses to WordPress (comments do not count)."""
    return bool(_FALLBACK.search(text)) or any(match.group(1).strip('"') in _CATCH_ALL for match in _TO_INDEX.finditer(text))


def multisite_kind(config_text: str) -> str:
    """``""``, ``"subdomains"`` or ``"subfolders"``, from wp-config.php."""
    def switched_on(name: str) -> bool:
        span = wpconfig.find_define(config_text, name)
        return span is not None and config_text[span.start:span.end].strip().strip("'\"").lower() in ("true", "1")

    if not switched_on("MULTISITE"):
        return ""
    return "subdomains" if switched_on("SUBDOMAIN_INSTALL") else "subfolders"


def default_block(url_path: str, multisite: str = "") -> str:
    """The rules WordPress writes for a site at ``url_path`` ("/" or "/blog")."""
    base = "/" + url_path.strip("/") + "/" if url_path.strip("/") else "/"
    lines = [
        BEGIN,
        "<IfModule mod_rewrite.c>",
        "RewriteEngine On",
        "RewriteRule .* - [E=HTTP_AUTHORIZATION:%{HTTP:Authorization}]",
        f"RewriteBase {base}",
        r"RewriteRule ^index\.php$ - [L]",
    ]
    if multisite:
        folder = multisite == "subfolders"
        site, first, second = ("([_0-9a-zA-Z-]+/)?", "$1", "$2") if folder else ("", "", "$1")
        lines += [
            f"RewriteRule ^{site}wp-admin$ {first}wp-admin/ [R=301,L]",
            "RewriteCond %{REQUEST_FILENAME} -f [OR]",
            "RewriteCond %{REQUEST_FILENAME} -d",
            "RewriteRule ^ - [L]",
            f"RewriteRule ^{site}(wp-(content|admin|includes).*) {second} [L]",
            rf"RewriteRule ^{site}(.*\.php)$ {second} [L]",
            "RewriteRule . index.php [L]",
        ]
    else:
        lines += [
            "RewriteCond %{REQUEST_FILENAME} !-f",
            "RewriteCond %{REQUEST_FILENAME} !-d",
            f"RewriteRule . {base}index.php [L]",
        ]
    return "\n".join([*lines, "</IfModule>", END])


def with_rules(text: str, url_path: str, multisite: str = "") -> str:
    """``text`` with WordPress's rules for ``url_path``; every other line stays as it is.

    Rules that are there already only get the right path. An empty WordPress
    block is filled; without a block the rules go at the end, after the rules
    of caching and security plugins, where WordPress puts them too.
    """
    if has_rules(text):
        return set_rewrite_base(text, url_path)
    block = default_block(url_path, multisite)
    if _BLOCK.search(text):
        return _BLOCK.sub(lambda match: block, text, count=1)
    # Half a marker pair would make WordPress overwrite the lines after it later.
    rest = _STRAY_MARKER.sub("", text).rstrip()
    return (rest + "\n\n" if rest else "") + block + "\n"


def make_readable(folder: Path) -> list[Path]:
    """Let the web server read every .htaccess under ``folder``; returns the ones that were changed.

    Apache answers 403 for a whole folder when it cannot read the .htaccess in
    it. Versions before 1.8.2 left such files (mode 0600) behind when a
    plugin created them while the tool ran.
    """
    changed = []
    for directory, _, files in os.walk(folder):
        if ".htaccess" in files:
            file = Path(directory) / ".htaccess"
            if file.is_symlink():
                continue
            mode = file.stat().st_mode & 0o777
            if mode & 0o044 != 0o044:
                os.chmod(file, mode | 0o044)
                changed.append(file)
    return changed


def ensure_rules(folder: Path, site_url: str) -> str:
    """Make ``folder/.htaccess`` right for ``site_url``.

    Returns what was done: ``""`` (nothing), ``"created"``, ``"added"`` or
    ``"adjusted"`` (the path only). Raises OSError when the file cannot be
    read or written.
    """
    file = folder / ".htaccess"
    exists = file.is_file()
    # latin-1 maps every byte to itself, so lines in any encoding survive.
    text = file.read_bytes().decode("latin-1") if exists else ""
    config = folder / "wp-config.php"
    kind = multisite_kind(config.read_text(encoding="utf-8", errors="replace")) if config.is_file() else ""
    fixed = with_rules(text, urllib.parse.urlsplit(site_url).path or "/", kind)
    if fixed == text:
        return ""
    LocalSystem.write_bytes(file, fixed.encode("latin-1"), (os.stat(file).st_mode & 0o777 | 0o044) if exists else 0o644)
    if not exists:
        return "created"
    return "adjusted" if has_rules(text) else "added"

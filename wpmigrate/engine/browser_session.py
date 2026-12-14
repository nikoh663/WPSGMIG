"""Reading a signed-in browser session that the person pastes.

When the login page of the original site has a CAPTCHA or two-step login,
the person signs in in their own browser and pastes one request copied from
the browser's developer tools ("Copy as cURL", bash or cmd flavour, or
"Copy as PowerShell"), or just the request's Cookie header. From that this
module takes the site's cookies and the browser's User-Agent. Nothing here
talks to the network.
"""

from __future__ import annotations

import codecs
import re
import shlex
import urllib.parse
from dataclasses import dataclass, field


class PasteNotUnderstood(ValueError):
    """The pasted text holds no usable WordPress sign-in."""


# Tracking and consent cookies are of no use to the tool; leave them out.
_TRACKING_PREFIXES = (
    "_ga", "_gid", "_gat", "_gcl", "_fbp", "_fbc", "__utm", "_hj", "_clck", "_clsk", "_uet", "_pk_", "_tt_", "_ttp",
    "mp_", "ajs_", "intercom-", "hubspotutk", "__hs", "cookielawinfo", "cookieyes", "cmplz_", "euconsent", "borlabs-cookie",
    "_pin_", "_scid", "_rdt", "muid", "_lfa", "__stripe",
)


@dataclass
class BrowserSession:
    cookies: list[tuple[str, str]] = field(default_factory=list)
    user_agent: str | None = None
    url: str | None = None

    @property
    def host(self) -> str | None:
        return (urllib.parse.urlsplit(self.url).hostname or "").lower() or None if self.url else None

    def login_cookie_names(self) -> list[str]:
        return [name for name, _ in self.cookies if name.startswith(("wordpress_logged_in_", "wordpress_sec_")) or re.fullmatch(r"wordpress_[0-9a-f]{32}", name)]


def looks_unfinished(text: str) -> bool:
    """Whether a pasted command continues on the next line (bash \\, cmd ^, PowerShell `)."""
    stripped = text.rstrip("\r\n")
    if not stripped.strip():
        return True
    return stripped.rstrip().endswith(("\\", "^", "`"))


def _decode_ansi_c(match: re.Match[str]) -> str:
    body = match.group(1)
    try:
        decoded = codecs.decode(body.encode("latin-1", "backslashreplace"), "unicode_escape")
    except (UnicodeDecodeError, ValueError):
        decoded = body
    return shlex.quote(decoded)


def _split_command(text: str) -> list[str]:
    if re.search(r"\^\s*$", text, re.M) or '^"' in text:
        # Windows cmd flavour: ^ escapes the next character and ends lines.
        text = re.sub(r"\^\r?\n", " ", text)
        text = re.sub(r"\^(.)", r"\1", text)
        try:
            return shlex.split(text, posix=True)
        except ValueError:
            return [part.strip('"') for part in re.findall(r'"[^"]*"|\S+', text)]
    text = re.sub(r"\\\r?\n", " ", text)
    text = re.sub(r"\$'((?:[^'\\]|\\.)*)'", _decode_ansi_c, text)
    try:
        return shlex.split(text, posix=True)
    except ValueError as error:
        raise PasteNotUnderstood("The pasted command is cut off (a quote is not closed).") from error


def parse_cookie_header(value: str) -> list[tuple[str, str]]:
    cookies = []
    for part in value.split(";"):
        name, sep, cookie_value = part.strip().partition("=")
        if sep and name.strip():
            cookies.append((name.strip(), cookie_value.strip()))
    return cookies


def _from_powershell(text: str, session: BrowserSession) -> None:
    for name, value in re.findall(r'System\.Net\.Cookie\(\s*"((?:[^"`]|`.)*)"\s*,\s*"((?:[^"`]|`.)*)"', text):
        session.cookies.append((name.replace("`", ""), value.replace("`", "")))
    agent = re.search(r'UserAgent\s*=\s*"((?:[^"`]|`.)*)"', text)
    if agent:
        session.user_agent = agent.group(1).replace("`", "")
    url = re.search(r'-Uri\s+"([^"]+)"', text)
    if url:
        session.url = url.group(1)
    cookie_header = re.search(r'"cookie"\s*=\s*"((?:[^"`]|`.)*)"', text, re.I)
    if cookie_header:
        session.cookies += parse_cookie_header(cookie_header.group(1).replace("`", ""))


_CURL_VALUE_OPTIONS = {
    "-X", "--request", "-d", "--data", "--data-raw", "--data-binary", "--data-urlencode", "--data-ascii", "-e", "--referer",
    "-u", "--user", "-o", "--output", "-x", "--proxy", "-F", "--form", "-T", "--upload-file", "-r", "--range", "-w", "--write-out",
    "-m", "--max-time", "--connect-timeout", "--resolve", "--cacert", "--cert", "--key", "--http-version",
}


def _from_curl(tokens: list[str], session: BrowserSession) -> None:
    index = 1
    while index < len(tokens):
        token = tokens[index]
        value = tokens[index + 1] if index + 1 < len(tokens) else ""
        if token in ("-H", "--header"):
            name, _, header_value = value.partition(":")
            if name.strip().lower() == "cookie":
                session.cookies += parse_cookie_header(header_value)
            elif name.strip().lower() == "user-agent":
                session.user_agent = header_value.strip()
            index += 2
        elif token in ("-b", "--cookie"):
            session.cookies += parse_cookie_header(value)
            index += 2
        elif token in ("-A", "--user-agent"):
            session.user_agent = value.strip()
            index += 2
        elif token == "--url":
            session.url = session.url or value
            index += 2
        elif token in _CURL_VALUE_OPTIONS:
            index += 2
        else:
            if token.lower().startswith(("http://", "https://")) and session.url is None:
                session.url = token
            index += 1


def parse_paste(text: str) -> BrowserSession:
    """Read cookies and User-Agent from the pasted text. Raises :class:`PasteNotUnderstood`."""
    text = (text or "").strip().lstrip("﻿")
    session = BrowserSession()
    if not text:
        raise PasteNotUnderstood("Nothing was pasted.")
    if "System.Net.Cookie" in text or "Invoke-WebRequest" in text:
        _from_powershell(text, session)
    elif re.match(r"curl(\.exe)?\s", text, re.I):
        _from_curl(_split_command(text), session)
    else:
        line = text.splitlines()[0] if "\n" in text and text.lower().startswith("cookie:") else text
        if line.lower().startswith("cookie:"):
            line = line.split(":", 1)[1]
        session.cookies = parse_cookie_header(" ".join(line.split()))
    kept, seen = [], set()
    for name, value in session.cookies:
        if name.lower().startswith(_TRACKING_PREFIXES) or name in seen or not re.fullmatch(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+", name):
            continue
        seen.add(name)
        kept.append((name, value))
    session.cookies = kept
    if not session.login_cookie_names():
        raise PasteNotUnderstood("The pasted text has no WordPress sign-in cookie in it.")
    if not any(name.startswith("wordpress_logged_in_") for name in session.login_cookie_names()):
        raise PasteNotUnderstood("The pasted text has only part of the WordPress sign-in (the wordpress_logged_in_ cookie is missing).")
    return session

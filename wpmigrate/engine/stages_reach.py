"""Making sure "your original site" really is the original site.

When the domain already points to this server (DNS switched early, or the
new host's own DNS answers for it), the original site's address leads back
here and the tool would talk to itself. This check finds that out before
logging in, and asks for the old server's IP so that every request for the
original site goes there, with the domain name kept for HTTPS.
"""

from __future__ import annotations

import json
import os
import urllib.parse
from pathlib import Path

from wpmigrate.engine import destination as dest
from wpmigrate.engine import pinning
from wpmigrate.engine.context import Context
from wpmigrate.engine.errors import MigrationError
from wpmigrate.engine.system import LocalSystem
from wpmigrate.engine.prompts import Choice, ChoiceQuestion, NoAnswerAvailable, TextQuestion

MAX_IP_ATTEMPTS = 3
SOURCE_STAGES = ("login", "plugin", "authorize")


def _this_server(ctx: Context) -> list[str]:
    mine = pinning.local_addresses(ctx.system)
    try:
        for ip in dest.server_ip_candidates(ctx.system):
            if ip not in mine:
                mine.append(ip)
    except OSError:
        pass
    if ctx.options.server_ip and ctx.options.server_ip not in mine:
        mine.append(ctx.options.server_ip)
    return mine


def _same_path(a: str, b: str) -> bool:
    return (urllib.parse.urlsplit(a).path or "").rstrip("/") == (urllib.parse.urlsplit(b).path or "").rstrip("/")


def _with_host(url: str, host: str) -> str:
    parts = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((parts.scheme, host, parts.path, "", ""))


def original_files_here(start_dir: Path, source_url: str) -> Path | None:
    """The original site's own folder on this server, if it is here too (same-host copies)."""
    base = dest.sites_base_folder(start_dir)
    if base is None:
        return None
    path = (urllib.parse.urlsplit(source_url).path or "").strip("/")
    for name in pinning.name_variants(pinning.host_of(source_url)):
        for root in dest.WEB_ROOT_NAMES:
            folder = base / name / root / path if path else base / name / root
            has_config = (folder / "wp-config.php").exists() or (not path and (folder.parent / "wp-config.php").exists())
            if has_config and os.path.normpath(folder) != os.path.normpath(start_dir):
                return folder
    return None


def where_address_leads(ctx: Context, source_url: str) -> str:
    """``"elsewhere"``, ``"here"`` (to this server) or ``"this-folder"`` (to the copy's own folder)."""
    host = pinning.host_of(source_url)
    resolved = pinning.resolve_all(host)
    ctx.log(f"reach check: {host} resolves to {resolved or 'nothing'} here")
    if not resolved:
        return "elsewhere"  # the login step explains an address that does not resolve
    start_dir = Path(ctx.options.start_dir)
    folder_url = dest.address_for_folder(start_dir)
    if folder_url and pinning.host_of(folder_url) in pinning.name_variants(host) and start_dir.is_dir():
        probe_url = _with_host(folder_url, host)
        if pinning.folder_serves_address(start_dir, probe_url):
            ctx.log(f"reach check: {probe_url} is served from {start_dir}")
            if _same_path(probe_url, source_url):
                return "this-folder"
            return "here"
    mine = _this_server(ctx)
    ctx.log(f"reach check: this server's addresses {mine}")
    if any(pinning.is_this_machine(ip, mine) for ip in resolved):
        return "here"
    return "elsewhere"


def _old_servers_file(ctx: Context) -> Path:
    return ctx.system.home() / ".wpmigrate" / "old-servers.json"


def remembered_ips(ctx: Context) -> list[str]:
    """Old-server addresses that worked for earlier copies on this server, newest first."""
    try:
        data = json.loads(_old_servers_file(ctx).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [str(item.get("ip")) for item in data if isinstance(item, dict) and pinning.clean_ip(str(item.get("ip", "")))]


def remember_ip(ctx: Context, ip: str, host: str) -> None:
    path = _old_servers_file(ctx)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        data = [item for item in data if isinstance(item, dict) and item.get("ip") != ip]
    except (OSError, ValueError):
        data = []
    data.insert(0, {"ip": ip, "last_site": host})
    try:
        LocalSystem.make_private_dir(path.parent)
        LocalSystem.write_private_file(path, json.dumps(data[:10], indent=2))
    except OSError as error:
        ctx.log(f"could not remember the old server's address: {error}")


def suggest_old_ip(ctx: Context, source_url: str, mine: list[str]) -> tuple[str, str] | None:
    """(address, where it came from) for an old server that passes every check, or None.

    Tried in order: what public DNS says for the domain and for the names
    that usually stay with the old host (mail, webmail, ftp, cpanel and the
    mail servers), then old-server addresses that worked for earlier copies
    on this server (several sites often move from the same old host). Each
    one must pass every check in :func:`_check_ip`.
    """
    host = pinning.host_of(source_url)
    public = [(ip, name) for ip, name in pinning.old_host_candidates(host, log=ctx.log) if not pinning.is_this_machine(ip, mine)]
    ctx.log(f"reach check: public DNS candidates {public or 'none'}")
    tried: list[str] = []
    options = [(ip, f"public DNS ({name})") for ip, name in public[:8]] + [(ip, "earlier copies") for ip in remembered_ips(ctx)[:4]]
    for ip, origin in options:
        if ip in tried:
            continue
        tried.append(ip)
        if _check_ip(ctx, source_url, ip, mine) is None:
            return ip, origin
    return None


def _is_this_server_by_marker(ctx: Context, source_url: str, ip: str) -> bool:
    """Whether ``ip`` serves the folder the tool runs in, which only this server can do.

    Catches this server's own public address even when it is not on any of
    its network interfaces (shared hosting behind NAT).
    """
    start_dir = Path(ctx.options.start_dir)
    if not start_dir.is_dir():
        return False
    host = pinning.host_of(source_url)
    urls = []
    folder_url = dest.address_for_folder(start_dir)
    if folder_url:
        urls.append(folder_url)
        if pinning.host_of(folder_url) in pinning.name_variants(host):
            urls.append(_with_host(folder_url, host))
    for url in dict.fromkeys(urls):
        if pinning.folder_serves_address(start_dir, url, ip):
            ctx.log(f"reach check: {ip} serves {start_dir} ({url}), so it is this server")
            return True
    return False


def _check_ip(ctx: Context, source_url: str, ip: str, mine: list[str]) -> str | None:
    """None when the original site answers at ``ip``, otherwise what went wrong, in plain words.

    Checks, in order: the address is not one of this server's own (its network
    addresses, its host name's address, and whether it serves the folder the
    tool runs in); the server there has a valid HTTPS certificate for the
    domain; and a WordPress site answers there for the domain.
    """
    if pinning.is_this_machine(ip, mine) or _is_this_server_by_marker(ctx, source_url, ip):
        return f"{ip} is this server's own address, so it would lead back here again. I need the address of the old server."
    result = pinning.probe(source_url, ip)
    ctx.log(f"reach check: {ip} -> ok={result.ok} wordpress={result.wordpress} status={result.status} {result.error}")
    host = pinning.host_of(source_url)
    if not result.ok:
        if result.error.startswith("certificate"):
            return f"The server at {ip} answered, but not with a valid HTTPS certificate for {host} ({result.error.split(': ', 1)[-1]}). It is probably not the server your site is on."
        return f"I could not reach {host} at {ip} ({result.error})."
    if not result.wordpress:
        return f"The server at {ip} answered for {host} (HTTP {result.status}), but I don't see a WordPress site there."
    if not result.own_site:
        other = f" ({result.links_to})" if result.links_to else ""
        return f"The server at {ip} answers with a different WordPress site{other}, not {host}. It is probably not the server your site is on."
    return None


def _ask_for_ip(ctx: Context, source_url: str, mine: list[str]) -> str:
    host = pinning.host_of(source_url)
    ctx.info("Looking for your old server's address...")
    suggested = suggest_old_ip(ctx, source_url, mine)
    suggestion = suggested[0] if suggested else None
    help_text = (
        "If you use a hosts file on your computer to see the old site, it's the IP written there. "
        "Your old host also shows it in its control panel."
    )
    if suggested:
        where = f"Your earlier copies on this server used {suggestion}" if suggested[1] == "earlier copies" else f"I found {suggestion} through {suggested[1]}"
        help_text = (
            f"{where}. I checked it: it is not this server, it has a valid HTTPS certificate for {host}, "
            "and your WordPress site answers there, so pressing Enter should be right. " + help_text
        )
    for attempt in range(1, MAX_IP_ATTEMPTS + 1):
        try:
            answer = ctx.prompter.ask_text(
                TextQuestion("source_ip", "What is the IP address of the server your original site is on?", default=suggestion, help=help_text)
            )
        except NoAnswerAvailable:
            raise MigrationError(
                f"{host} leads back to this server, and I don't know the IP address of the old server yet.",
                "Run me again in an open terminal and I'll ask for it, or give it with --source-ip=IP (or WPMIGRATE_SOURCE_IP).",
                code="SOURCE_POINTS_HERE",
            ) from None
        ip = pinning.clean_ip(answer)
        if ip is None:
            problem = "I need the old server's IP address to go on (it looks like 203.0.113.10)." if not answer.strip() else f"\"{answer.strip()}\" is not an IP address (it looks like 203.0.113.10)."
        else:
            problem = _check_ip(ctx, source_url, ip, mine)
        if problem is None:
            return ip  # type: ignore[return-value]
        if attempt < MAX_IP_ATTEMPTS:
            ctx.warn(problem + " Let's try that again.")
        else:
            raise MigrationError(problem, "Check the old server's IP address, then run me again (you can also give it with --source-ip=IP).", code="SOURCE_IP_WRONG")
    raise AssertionError("unreachable")


def _use_ip(ctx: Context, ip: str) -> None:
    """Remember the old server's IP. Steps done before it was known reached this
    server instead of the original site, so they are done again."""
    state = ctx.st
    state.set("source_ip", ip)
    redo = [name for name in SOURCE_STAGES if state.stage_done(name)]
    for name in SOURCE_STAGES:
        state.reset_stage(name)
    state.set("authorized", False)
    cookies = getattr(ctx.p, "cookie_file", None) if getattr(ctx, "paths", None) is not None else None
    if cookies is not None and cookies.exists():
        cookies.unlink()
    if redo:
        ctx.log(f"reach check: redoing {redo}, which reached this server instead of the original site")


def check_source_address(ctx: Context) -> None:
    """Make sure requests for the original site reach the old server, not this one."""
    state = ctx.st
    source_url = state.get("source_url") or ""
    host = pinning.host_of(source_url)
    if not host or pinning.is_ip(host) or state.stage_done("cleanup_source"):
        return
    given = ctx.options.source_ip
    if given:
        if given != state.get("source_ip"):
            problem = _check_ip(ctx, source_url, given, _this_server(ctx))
            if problem:
                raise MigrationError(problem, "Check the address given with --source-ip (or WPMIGRATE_SOURCE_IP) and run me again.", code="SOURCE_IP_WRONG")
            _use_ip(ctx, given)
        ctx.info(f"I'll reach your original site at {given}, as you asked (it is not this server, it has a valid certificate, and the WordPress site there is your site).")
        return
    if state.get("source_ip"):
        ctx.info(f"Reaching your original site at {state.get('source_ip')}, the old server's address you gave me.")
        return
    leads = where_address_leads(ctx, source_url)
    if leads == "elsewhere":
        return
    start_dir = Path(ctx.options.start_dir)
    if leads == "this-folder" and (start_dir / "wp-config.php").exists():
        # The address is answered by the WordPress site in this very folder: almost
        # always an earlier copy or a placeholder, not the original.
        choice = ctx.prompter.ask_choice(
            ChoiceQuestion(
                "source_on_this_server",
                f"{host} is answered by the WordPress site in this folder ({start_dir}), on this server. "
                "That is usually an earlier copy or a placeholder, not your original site. Where is your original site?",
                [
                    Choice("elsewhere", "On the old server. I'll give you its IP address."),
                    Choice("here", "It really is the site in this folder. Carry on."),
                ],
                default="elsewhere",
            )
        )
        if choice == "here":
            return
    if leads == "here":
        here = original_files_here(Path(ctx.options.start_dir), source_url)
        if here:
            ctx.log(f"reach check: the original site's files are on this server too ({here}); talking to it as usual")
            return
        reached = pinning.probe(source_url, None)
        ctx.log(f"reach check: as resolved here -> ok={reached.ok} wordpress={reached.wordpress} status={reached.status} {reached.error}")
        if reached.ok and reached.wordpress:
            choice = ctx.prompter.ask_choice(
                ChoiceQuestion(
                    "source_on_this_server",
                    f"{host} points to this server. Is your original site on this server too?",
                    [
                        Choice("here", "Yes, it's on this server. Carry on."),
                        Choice("elsewhere", "No, it's still on the old server. I'll give you its IP address."),
                    ],
                    default="here",
                )
            )
            if choice == "here":
                return
    mine = _this_server(ctx)
    ctx.note(
        f"Before I log in: {host} leads back to this server right now, not to your original site. "
        "That usually means the domain already points here, or this server's own DNS thinks it does. "
        "No problem at all: I just need the old server's IP address, and I'll talk to it directly, still using the name "
        f"{host} so HTTPS works as usual. Nothing on your domain's DNS needs to change."
    )
    ip = _ask_for_ip(ctx, source_url, mine)
    _use_ip(ctx, ip)
    remember_ip(ctx, ip, host)
    ctx.info(
        f"Got it. I checked {ip}: it is not this server, it has a valid HTTPS certificate for {host}, and the WordPress site there is {host}. "
        "I'll reach your original site there."
    )

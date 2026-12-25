"""``--check``: check and repair a copy that is already in place.

For copies made by an earlier version of the tool, or changed since. It adds
WordPress's rules to .htaccess when they are missing and opens the site the
way the last step of a copy does. Nothing is copied, and the original site is
only read (to compare pages), never changed.
"""

from __future__ import annotations

import json
import shutil
import time
import urllib.parse
from pathlib import Path

from wpmigrate import constants
from wpmigrate.engine import destination as dest
from wpmigrate.engine.context import Context
from wpmigrate.engine.errors import DestinationFailed, MigrationError, RequirementsFailed
from wpmigrate.engine.events import Status
from wpmigrate.engine.php import choose_php
from wpmigrate.engine.stages_check import stage_check
from wpmigrate.engine.stages_source import private_root
from wpmigrate.engine.state import RunLock, SitePaths, StateStore, site_slug
from wpmigrate.engine.system import LocalSystem
from wpmigrate.engine.wpcli import WpCli

# What an earlier run knew about the original, needed to compare pages with it.
_FROM_COPY = ("source_url", "source_home_url", "source_ip")


def earlier_copy(sites: Path, folder: Path) -> dict:
    """The original site's details from the run that put a copy in ``folder`` (the latest one), or {}."""
    found: list[tuple[float, dict]] = []
    for file in sites.glob("*/state.json"):
        try:
            data = json.loads(file.read_text(encoding="utf-8"))
            values = data["data"]
            if values.get("dest_folder") and Path(values["dest_folder"]).resolve() == folder:
                found.append((file.stat().st_mtime, values))
        except (OSError, ValueError, KeyError, AttributeError, TypeError):
            continue
    if not found:
        return {}
    values = max(found, key=lambda item: item[0])[1]
    return {key: values[key] for key in _FROM_COPY if values.get(key)}


def run_check(ctx: Context, folder: Path) -> int:
    """Check the site in ``folder``. Returns the process exit code."""
    ctx.current_stage = "check"
    try:
        return _run(ctx, folder.resolve())
    except MigrationError as error:
        ctx.emit(Status.FAILED, error.what, action_required=error.next_step, code=error.code)
        return error.exit_code


def _run(ctx: Context, folder: Path) -> int:
    if not dest.has_wordpress(folder):
        raise DestinationFailed(f"There is no WordPress site in {folder}.", "Go to the copied site's folder (the one with wp-config.php) and run this again, or give the folder with --folder.")
    root = private_root(ctx)
    LocalSystem.make_private_dir(root)
    LocalSystem.make_private_dir(root / "checks")
    ctx.paths = SitePaths(root / "checks" / site_slug(str(folder)))
    ctx.paths.create()
    ctx.lock = RunLock(ctx.paths)
    ctx.lock.acquire()
    ctx.state = StateStore(ctx.paths)
    php = choose_php(ctx.system, ctx.options.php_binary).chosen
    if php is None:
        raise RequirementsFailed("No suitable PHP was found on this server.", "Give the path of a PHP program with --php.")
    cli = WpCli.locate(ctx.system, php.path, ctx.p.tools, ctx.options.user_agent)
    url = (ctx.options.new_site_url or cli.option_get(folder, "home") or "").strip().splitlines()[-1:]
    if not url or not urllib.parse.urlsplit(url[0]).hostname:
        raise DestinationFailed(f"I could not read the address of the site in {folder}.", "Give it with --new-url, for example --new-url https://example.com.")
    ctx.st.update({
        **{key: None for key in _FROM_COPY}, **earlier_copy(root / "sites", folder),
        "php_path": php.path, "dest_folder": str(folder), "new_site_url": url[0].rstrip("/"), "site_check": None, "rewrite_rules": None, "set_aside": [],
    })
    if ctx.options.source_url:
        ctx.st.update({"source_url": ctx.options.source_url, "source_home_url": None, "source_ip": ctx.options.source_ip})
    ctx.info(f"Checking the site in {folder} ({ctx.st.get('new_site_url')}).")
    htaccess = folder / ".htaccess"
    if htaccess.is_file():
        kept = ctx.p.backups / time.strftime("htaccess-%Y%m%d-%H%M%S.txt")
        shutil.copy2(htaccess, kept)
        ctx.log(f"kept a copy of .htaccess in {kept}")
    stage_check(ctx)
    status = (ctx.st.get("site_check") or {}).get("status")
    if htaccess.is_file() and ctx.st.get("rewrite_rules") in ("added", "adjusted"):
        ctx.info(f"The .htaccess from before is kept in {kept}.")
    for item in ctx.st.get("set_aside") or []:
        ctx.info(f"To put {item['file']} back: mv {item['kept']} {item['file']}")
    if status == "broken":
        return constants.ExitCode.SITE_NOT_WORKING
    ctx.emit(Status.DONE, "The site works." if status == "ok" else "Done, but I could not open the site to check it.")
    return constants.ExitCode.SUCCESS

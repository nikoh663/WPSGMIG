"""Stages 9 and 10: tidy up the source, then summarize."""

from __future__ import annotations

from pathlib import Path

from wpmigrate.engine import destination as dest
from wpmigrate.engine import pinning
from wpmigrate.engine.destination import human_size, site_domain, timing_summary
from wpmigrate.engine.context import Context
from wpmigrate.engine.errors import MigrationError, SourceStepFailed
from wpmigrate.engine.events import Status
from wpmigrate.engine.prompts import ConfirmQuestion, NoAnswerAvailable
from wpmigrate.engine.source import SourceSite
from wpmigrate.engine.stages_source import ensure_signed_in, source_site
from wpmigrate.engine.system import LocalSystem


def _manual_cleanup_steps(ctx: Context, reason: str) -> None:
    state = ctx.st
    admin = state.get("source_url").rstrip("/") + "/wp-admin/"
    steps = [f"Open {admin} and log in."]
    if state.get("auth_scheme") == "connection-token":
        steps.append("Go to Tools → Reprint Server, empty the Connection token box and click Save connection token.")
    else:
        ids = [state.get("enrolled_key_id") or state.get("key_id")]
        ids += [key for key in state.get("earlier_key_ids") or [] if key not in ids]
        ids = [str(key) for key in ids if key]
        steps.append(f"Go to Tools → Reprint Server, open Manage client access, and click Remove Migration Token next to the ID{'s' if len(ids) > 1 else ''} {', '.join(ids)}.")
    steps.append("Go to Plugins, click Deactivate under Reprint, then Delete.")
    ctx.emit(Status.ACTION_REQUIRED, f"Your original site could not be tidied up automatically ({reason}). Please do this yourself:", action_required="\n".join(f"{n}. {s}" for n, s in enumerate(steps, 1)))
    state.set("source_cleanup", "manual")


def sign_out(ctx: Context, site: SourceSite) -> None:
    """Log the tool's session out of the source, so that sign-in stops working.

    WordPress then forgets the session, which matters most for a sign-in
    pasted from the browser (that browser is signed out there too).
    """
    from_browser = ctx.st.get("signed_in_with") == "browser"
    try:
        signed_out = site.logout()
    except (SourceStepFailed, MigrationError, OSError) as error:
        ctx.log(f"sign-out failed: {error}")
        signed_out = False
    site.client.clear_cookies()
    if from_browser and signed_out:
        ctx.info("Signed out of your original site, so the browser sign-in you pasted no longer works (that browser is signed out there too).")
    elif from_browser:
        ctx.note("I could not sign out of your original site. The browser sign-in you pasted stays valid until it expires (at most 14 days), or until you click Log Out in that browser.")
    if from_browser:
        ctx.st.update({"signed_in_with": None, "browser_user_agent": None})


def stage_cleanup_source(ctx: Context) -> None:
    """Remove this server's access and the helper plugin from the source.

    The plugin is removed also when it was there before this run (for
    example left by an earlier attempt or installed by hand): it is only
    needed for the copy.
    """
    state = ctx.st
    what = "this disconnects this server from it and removes the helper plugin"
    try:
        agree = ctx.prompter.confirm(ConfirmQuestion("cleanup_source", f"The copy is finished. Shall I tidy up your original site now? ({what[0].upper() + what[1:]}.)", default=True))
    except NoAnswerAvailable:
        agree = True
    if not agree:
        ctx.note("Your original site was left as it is. You can remove this server's access later under Tools → Reprint Server on your original site.")
        state.set("source_cleanup", "skipped")
        sign_out(ctx, source_site(ctx))
        return
    site = source_site(ctx)
    try:
        ensure_signed_in(ctx, site)
        if state.get("auth_scheme") == "connection-token":
            site.clear_connection_token()
            ctx.info("Cleared the connection token on your original site.")
        else:
            key_id = state.get("enrolled_key_id") or state.get("key_id")
            removed = site.remove_migration_token(key_id) if key_id else False
            ctx.info("Disconnected this server from your original site." if removed else "This server's access was already gone from your original site.")
        # Access granted by an earlier attempt that was started over.
        for earlier in state.get("earlier_key_ids") or []:
            if earlier == (state.get("enrolled_key_id") or state.get("key_id")):
                continue
            if site.remove_migration_token(earlier):
                ctx.info("Also removed the access left over from the earlier attempt.")
        found = site.find_reprint_plugin()
        plugin = found.plugin if found else None
        if plugin:
            site.deactivate_and_delete(plugin.removesuffix(".php"))
            ctx.info("Removed the helper plugin from your original site.")
        else:
            ctx.info("The helper plugin was already gone from your original site.")
        state.set("source_cleanup", "done")
        sign_out(ctx, site)
    except (SourceStepFailed, MigrationError, NoAnswerAvailable) as error:
        _manual_cleanup_steps(ctx, getattr(error, "reason", None) or getattr(error, "what", None) or str(error))


def stage_summary(ctx: Context) -> None:
    """Delete temporary data and tell the person what to check next."""
    state = ctx.st
    if not ctx.options.keep_downloads:
        if ctx.p.sql_dump.exists():
            ctx.p.sql_dump.unlink()
        for leftover in (ctx.p.root / "database-to-fix.sql", ctx.p.root / "database-after-import.json"):
            if leftover.exists():
                leftover.unlink()
        if ctx.p.cookie_file.exists():
            ctx.p.cookie_file.unlink()
        if ctx.p.assemble.exists():
            LocalSystem.remove(ctx.p.assemble)
        ctx.info("Cleaned up the temporary download and sign-in files.")
        if state.get("source_cleanup") == "done":
            # Reprint's own saved state keeps the destination database password
            # in plain text. Once the source no longer trusts our key, nothing
            # in it is needed, so keep only its audit log.
            audit = ctx.p.reprint_state / "audit.log"
            if audit.exists():
                LocalSystem.move(audit, ctx.p.root / "reprint-audit.log")
            LocalSystem.remove(ctx.p.reprint_state)
            LocalSystem.remove(ctx.p.download)
            ctx.info("Removed the working files.")
    folder = state.get("dest_folder")
    new_url = state.get("new_site_url")
    lines = [
        f"Your copy lives in {folder} and uses the address {new_url}.",
        f"Its database is {state.get('dest_db', {}).get('name')} on {state.get('dest_db', {}).get('host')}.",
    ]
    check = state.get("site_check") or {}
    same_address = new_url.rstrip("/") == (state.get("source_home_url") or state.get("source_url")).rstrip("/")
    if same_address and state.get("source_ip"):
        lines.append(
            f"This server already sends {site_domain(new_url)} to itself, so the copy is what you see from here. "
            f"Visitors may still reach the old server at {state.get('source_ip')} until the domain's public DNS points to this hosting account everywhere. "
            "To preview the copy from your computer, use the hosts-file line below (and remove the old one that points to the old server)."
        )
    elif same_address:
        lines.append("The domain still points to the old server. To make visitors see the copy, switch the domain's DNS (or its nameservers) to this hosting account. Until then you can preview it with the hosts-file line below.")
    elif check.get("status") == "broken":
        pass  # said above
    elif state.get("new_site_answers"):
        lines.append(f"It is live now. Open it: {new_url}")
    else:
        lines.append(f"It does not answer at {new_url} yet. Make sure the domain {site_domain(new_url)} points to this hosting account.")
    if check.get("status") == "broken":
        why = "; ".join(problem[0].lower() + problem[1:] for problem in check.get("problems") or check.get("pages") or [])
        error = (check.get("errors") or [""])[0]
        lines.insert(0, f"Good to know: the copy does not work yet. {why[0].upper() + why[1:]}." + (f" PHP says: {error}" if error else "") + f" {check.get('advice') or 'Fix that (often the PHP version in your hosting panel, or one plugin).'} Then run me again and I will check once more.")
    elif check.get("status") == "ok":
        lines.append(f"I opened it on this server: {check.get('opened') or len(check.get('pages') or [])} page(s) opened without errors, the home page among them.")
    elif check.get("status") == "unreached":
        lines.append("Good to know: I could not open it on this server to check it. Once the domain is set up here, open the home page and the login page in a browser.")
    for item in state.get("set_aside") or []:
        name = item["file"][len(folder) + 1:] if folder and item["file"].startswith(folder + "/") else item["file"]
        lines.append(f"Good to know: I set aside {name}, because {item['reason']}. It is kept in {item['kept']}; to put it back, run: mv {item['kept']} {item['file']}")
    if state.get("excluded_count"):
        lines.append(f"Leftover backups were not copied ({state.get('excluded_count'):,} file(s), {human_size(state.get('excluded_bytes') or 0)}). They are still on your original site.")
    lines.append("Have a look around: the home page, a few posts and pages, images, the admin login, contact forms, and any shop checkout.")
    lines.append("Good to know: the copy is a real, working site. It can send e-mails (to customers too), take payments and run scheduled tasks. Switch off anything that must not happen twice.")
    results = state.get("plugin_results") or []
    good = [item for item in results if item.get("result") == "ok"]
    bad = [item for item in results if item.get("result") != "ok"]
    if good:
        lines.append("Plugins: " + "; ".join(f"{item.get('name', item['plugin'])} {item.get('outcome')}" for item in good) + ".")
    if bad:
        lines.append(f"Good to know: these plugins are not in place: {', '.join(item['plugin'] for item in bad)}. Run in {folder}: wp plugin install {' '.join(item['plugin'] for item in bad)} --activate")
    if not results and not state.get("plugins_wanted"):
        lines.append("No plugins were installed on the copy (none were chosen).")
    disabled = state.get("disabled_plugins") or []
    if disabled:
        lines.append(f"{len(disabled)} plugin(s) were switched off because WordPress could not start with them; check them in Plugins.")
    if state.get("existing_action") == "keep":
        answered = "answered" if state.get("old_site_answered") else "did not answer yet"
        lines.append(f"The old site is kept at {state.get('old_site_url')}, in the folder {state.get('old_site_folder')}. When checked, {state.get('old_site_url')} {answered} ({state.get('old_site_answer_detail')}). Search engines are asked not to index it.")
    other = state.data["destructive"].get("other_files")
    if other and other.get("backup"):
        lines.append(f"Files that were in the folder before were moved to {other['backup']}.")
    if other and other.get("target"):
        lines.append(f"Files that were in the folder before were moved to {other['target']}.")
    if state.get("source_cleanup") in ("skipped", "manual"):
        lines.append("Your original site still has the transfer plugin (Reprint) and this server's access. Remove them when you no longer need them.")
    if ctx.p.reprint_state.exists():
        lines.append(f"The working files in {ctx.p.reprint_state} include the new database password (readable only by your account). Delete that folder when you no longer need to copy the site again.")
    timing = timing_summary(state.get("timings") or {})
    if timing:
        lines.append(timing)
    lines.append(f"The log of this copy is kept in {ctx.p.root}.")
    hosts = _hosts_entry(ctx, Path(folder), new_url)
    if check.get("status") == "broken":
        ctx.emit(Status.DONE, "Your site has been copied, but it does not work yet.", action_required="\n".join(f"- {line}" for line in lines), site_problem=True, **hosts)
    else:
        ctx.emit(Status.DONE, "All done! Your site has been copied.", action_required="\n".join(f"- {line}" for line in lines), **hosts)
    own = state.get("tool_location")
    if own and folder and Path(own).exists() and str(Path(own).resolve()).startswith(str(Path(folder).resolve()) + "/"):
        try:
            remove = ctx.prompter.confirm(ConfirmQuestion("remove_tool_files", f"This tool's own files are inside the website folder ({own}). Remove them now?", default=True))
        except NoAnswerAvailable:
            remove = False
        if remove:
            LocalSystem.remove(Path(own))
            ctx.info(f"Removed {own}.")


def _hosts_entry(ctx: Context, folder: Path, new_url: str) -> dict:
    """A hosts-file line that shows the copy on this server, before DNS is switched."""
    state = ctx.st
    if not dest.hosts_names(new_url):
        return {}
    if ctx.options.server_ip:
        candidates = [ctx.options.server_ip]
    else:
        ctx.info("Finding this server's IP address...")
        candidates = dest.server_ip_candidates(ctx.system)
    # Niko's rule: the line's IP is always this server's own (dig +short
    # $(hostname)), never an address the domain resolves to, and never the old
    # server's. 1.6.6 broke this by also trying where the domain resolves.
    old_ip = state.get("source_ip")
    candidates = [ip for ip in candidates if ip != old_ip]

    def serves_copy(ip: str) -> bool:
        # Best proof: a random file put in the copy's folder comes back from that IP.
        if folder.is_dir() and pinning.folder_serves_address(folder, new_url, ip):
            return True
        return dest.serves_site(ip, new_url)

    confirmed = next((ip for ip in candidates[:6] if serves_copy(ip)), None)
    ip = confirmed or (candidates[0] if candidates else None)
    state.update({"server_ip": ip, "server_ip_confirmed": bool(confirmed)})
    ctx.log(f"server IP candidates {candidates}; confirmed {confirmed}")
    if ip is None:
        return {"hosts_line": dest.hosts_line("<this server's IP>", new_url), "hosts_note": "I could not work out this server's IP address. Run dig +short $(hostname) here, or look in your hosting panel, and put it at the start of this line:"}
    note = "To see the copy before you switch DNS, add this line to the hosts file on your computer:"
    if not confirmed:
        note += f" (I could not confirm that {ip} serves the site; check the IP address in your hosting panel.)"
    return {"hosts_line": dest.hosts_line(ip, new_url), "hosts_note": note}

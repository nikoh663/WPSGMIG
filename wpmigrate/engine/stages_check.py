"""Checking that the copy works, the way a visitor would see it.

Runs after the copy is in place (and after its plugins are installed):

0. WordPress's rules are added to .htaccess when they are missing: without
   them every page except the home page answers 404.
1. A maintenance-mode file left over from an update, and drop-ins that cannot
   work here (``wp-content/object-cache.php`` and friends whose plugin, cache
   server or old host is missing), are set aside: moved into this site's
   private folder, never deleted, so they can be put back.
2. The home page, the login page and a few posts and pages are opened on this
   server, at its own IP address, so this works before the domain points here.
   A page counts as broken only when the original does better: the same answer
   from the original (a members-only page, a coming-soon page) is not a fault
   of the copy.
3. If a page is broken (error 500, PHP fatal error, blank page) the remaining
   drop-ins are set aside one at a time; one that turns out to be the cause
   stays aside, the others go back.
4. Whatever is still wrong is reported plainly, with the PHP error from the
   site's error log when there is one. The run then ends with exit code 17;
   running the tool again checks again.
"""

from __future__ import annotations

import http.client
import itertools
import json
import os
import secrets
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

from wpmigrate.engine import caches, health, pinning, rewrite
from wpmigrate.engine import destination as dest
from wpmigrate.engine.context import Context
from wpmigrate.engine.errors import DestinationFailed
from wpmigrate.engine.system import LocalSystem


def _cli(ctx: Context):
    from wpmigrate.engine.stages_destination import wp_cli

    try:
        return wp_cli(ctx)
    except DestinationFailed as error:
        ctx.log(f"site check: no WP-CLI: {error}")
        return None


def clear_caches(ctx: Context, folder: Path) -> None:
    """Clear the copy's caches (caching plugins, page builders' generated CSS, the object cache)."""
    cli = _cli(ctx)
    if cli is None:
        return
    script_file = ctx.p.root / "clear-caches.php"
    LocalSystem.write_private_file(script_file, caches.script())
    try:
        result = cli.run(folder, ["eval-file", str(script_file)], skip_plugins=False, timeout=600)
    finally:
        script_file.unlink(missing_ok=True)
    cleared, failed = caches.parse(result.stdout)
    ctx.log(f"clearing caches: exit {result.returncode}; cleared {cleared}; failed {failed}; {(result.stderr or '').strip()[-400:]}")
    ctx.st.set("caches_cleared", cleared)
    if result.returncode != 0 and not cleared:
        ctx.log("clearing caches did not run (WordPress did not load with its plugins from the command line)")
        return
    if cleared:
        ctx.info(f"Cleared the copy's caches ({', '.join(cleared)}), so I see it as a first visitor will.")
    else:
        ctx.info("Cleared the copy's caches, so I see it as a first visitor will.")
    if failed:
        ctx.log(f"cache clearing problems: {failed}")


# How many posts and pages besides the home page are compared with the original.
SAMPLE_PAGES = 3


def _json_list(output: str) -> list | None:
    """The JSON list in WP-CLI's output (plugins may print other lines before it)."""
    for line in reversed(output.strip().splitlines()):
        if line.lstrip().startswith("["):
            try:
                found = json.loads(line)
            except ValueError:
                continue
            if isinstance(found, list):
                return found
    return None


def sample_paths(ctx: Context, folder: Path, url: str) -> list[str]:
    """Paths of a few recently changed posts and pages (the same paths exist on the original)."""
    cli = _cli(ctx)
    if cli is None:
        return []
    arguments = ["post", "list", "--post_type=page,post", "--post_status=publish", "--orderby=modified", "--order=DESC",
                 f"--posts_per_page={SAMPLE_PAGES * 4}", "--fields=url,post_type", "--format=json"]
    # With plugins first: some change the addresses (languages, custom permalinks).
    items = None
    for skip in (False, True):
        result = cli.run(folder, arguments, skip_plugins=skip)
        items = _json_list(result.stdout)
        if items is not None:
            break
        ctx.log(f"site check: no post list (plugins {'off' if skip else 'on'}): {(result.stderr or result.stdout).strip()[:300]}")
    if items is None:
        return []
    try:
        # Pages and posts in turn: their addresses follow different rules.
        kinds = [[str(item["url"]) for item in items if (item.get("post_type") == "page") == page] for page in (True, False)]
    except (TypeError, KeyError, AttributeError):
        return []
    urls = [found for pair in itertools.zip_longest(*kinds) for found in pair if found]
    paths: list[str] = []
    for item in urls:
        # Only the address itself counts: a plugin may give https:// or www. here.
        parts = urllib.parse.urlsplit(item)
        base = urllib.parse.urlsplit(url)
        if (parts.hostname or "").removeprefix("www.") == (base.hostname or "").removeprefix("www.") and not parts.query \
                and (parts.path + "/").startswith(base.path.rstrip("/") + "/"):
            path = parts.path[len(base.path.rstrip("/")):] or "/"
            if path not in ("/", "") and path not in paths:
                paths.append(path)
    return paths[:SAMPLE_PAGES]


@dataclass
class Original:
    """What the original site answers at one address."""

    status: int
    body: str
    away: str = ""  # where it sends visitors, when that is another site


def _source_address(ctx: Context) -> str:
    return (ctx.st.get("source_home_url") or ctx.st.get("source_url") or "").rstrip("/")


def original_is_this_copy(ctx: Context, folder: Path) -> bool:
    """Whether the original's address already leads to the copy, so that there is nothing to compare."""
    state = ctx.st
    source = _source_address(ctx)
    if state.get("source_ip") or source.split("://")[-1] != (state.get("new_site_url") or "").rstrip("/").split("://")[-1]:
        return False
    return pinning.folder_serves_address(folder, source)


def fetch_originals(ctx: Context, paths: list[str], folder: Path) -> dict[str, Original]:
    """The original site's answers at ``paths``, without those from a firewall or bot check."""
    state = ctx.st
    source = _source_address(ctx)
    if not source:
        return {}
    if original_is_this_copy(ctx, folder):
        ctx.log("site check: the original's address already leads to this copy; nothing to compare with")
        return {}
    found: dict[str, Original] = {}
    for path in paths:
        try:
            status, body, _, away = health.fetch(source, state.get("source_ip"), path)
        except (OSError, http.client.HTTPException) as error:
            ctx.log(f"original {path}: no answer ({error})")
            continue
        blocked = health.is_challenge(status, body)
        ctx.log(f"original {path}: HTTP {status}, {len(body):,} characters" + (f", sends on to {away}" if away else "") + (", from a firewall or bot check: not used" if blocked else ""))
        if not blocked:
            found[path] = Original(status, body, away)
    return found


def judge(ctx: Context, pages: list[health.PageCheck], originals: dict[str, Original]) -> None:
    """Correct the first impression of each page with what the original answers there."""
    source_host = (urllib.parse.urlsplit(_source_address(ctx)).hostname or "").lower()
    main = {path for path, _ in health.PAGES}
    answered = any(page.status for page in pages)
    for page in pages:
        original = originals.get(page.path)
        if not page.status:
            if answered:
                page.fail("silent", f"it does not answer, while other pages do ({page.problem})")
        elif page.redirect:
            to = (urllib.parse.urlsplit(page.redirect).hostname or "").lower()
            if page.path == "/" and source_host and to in pinning.name_variants(source_host) and not (original and original.away):
                page.fail("elsewhere", f"it sends visitors to your original site ({page.redirect})")
        elif page.broken and original is not None:
            if page.kind in ("missing", "denied") and original.status == page.status:
                page.accept(f"error {page.status}, the same as on your original site")
            elif page.kind == "php" and page.status in (200, 503):
                # Words like "Fatal error:" in an article, or a coming-soon page.
                # A real failure (500) stays one, also when the original has it.
                same, reason, _ = health.page_problem(original.status, original.body)
                if same and reason == page.problem and original.status == page.status:
                    page.accept("the same as on your original site")
        elif page.broken and page.kind == "denied" and page.path not in main:
            page.accept(f"error {page.status}: probably only for signed-in visitors")


def compare_with_original(ctx: Context, pages: list[health.PageCheck], originals: dict[str, Original], url: str) -> list[health.Comparison]:
    """Compare pages with the original; a page that looks blank next to it counts as broken."""
    source = _source_address(ctx)
    results = []
    for page in pages:
        original = originals.get(page.path)
        if page.path == "/wp-login.php":
            continue  # plugins change its looks; its form is what counts
        if page.broken or page.status != 200 or page.redirect or original is None or original.status != 200 or original.away:
            continue
        result = health.compare_pages(page.path, original.body, page.body, source, url)
        ctx.log(f"compare {result.summary()} {result.facts}")
        results.append(result)
        if result.verdict == "broken":
            page.fail("empty", "it looks blank or nearly empty next to the original")
    return results


def _plugin_states(ctx: Context, folder: Path) -> dict[str, str] | None:
    # Imported here: stages_destination is large and imports a lot.
    from wpmigrate.engine.stages_destination import _plugin_states as states, wp_cli

    try:
        cli = wp_cli(ctx)
    except DestinationFailed as error:
        ctx.log(f"site check: no WP-CLI for the plugin list: {error}")
        return None
    return states(cli, folder)


def find_copy_ip(ctx: Context, folder: Path, url: str) -> str | None:
    """An address of this server that serves ``folder`` for ``url``.

    Proven by putting a random file in the folder and reading it back over
    the web at that address. Tries --server-ip, this server's public address
    (``dig +short $(hostname)``), its local addresses (some hosts cannot
    reach their own public address from inside), then where the domain
    already leads.
    """
    candidates: list[str] = []
    if ctx.options.server_ip:
        candidates.append(ctx.options.server_ip)
    remembered = ctx.st.get("site_check_ip")
    if remembered:
        candidates.append(remembered)
    try:
        candidates += dest.server_ip_candidates(ctx.system)[:4]
    except OSError:
        pass
    candidates += ["127.0.0.1", *pinning.local_addresses(ctx.system)[:4]]
    # Where the domain leads from here (only for this check, never for the
    # hosts-file line): the random file proves it is this folder.
    candidates += pinning.resolve_all(pinning.host_of(url))[:4]
    old_ip = ctx.st.get("source_ip")
    secure = urllib.parse.urlsplit(url).scheme == "https" and not urllib.parse.urlsplit(url).port
    without_https = None
    seen: list[str] = []
    for ip in candidates:
        if not ip or ip in seen or ip == old_ip:
            continue
        seen.append(ip)
        if pinning.folder_serves_address(folder, url, ip, timeout=6):
            # Without a certificate for the domain, https:// often shows another
            # site of the server, which must not be mistaken for the copy.
            if secure and not pinning.folder_serves_address(folder, url, ip, timeout=6, ports=(("https", 443),)):
                ctx.log(f"site check: {ip} serves {folder} over http:// only")
                without_https = without_https or ip
                continue
            ctx.log(f"site check: {ip} serves {folder}")
            ctx.st.set("site_check_no_https", False)
            return ip
    ctx.st.set("site_check_no_https", without_https is not None)
    ctx.log(f"site check: none of {seen} serves {folder}" + (" over https://" if without_https else ""))
    return None


def _set_aside(ctx: Context, path: Path, folder: Path, reason: str) -> dict:
    store = ctx.p.root / "set-aside" / time.strftime("%Y%m%d-%H%M%S")
    kept = health.set_aside(path, store)
    entry = {"file": str(path), "kept": str(kept), "reason": reason, "at": time.time()}
    items = list(ctx.st.get("set_aside") or [])
    items.append(entry)
    ctx.st.set("set_aside", items)
    ctx.log(f"site check: set aside {path} -> {kept} ({reason})")
    return entry


def _put_back(ctx: Context, entry: dict) -> None:
    os.replace(entry["kept"], entry["file"])
    items = [item for item in (ctx.st.get("set_aside") or []) if item.get("kept") != entry["kept"]]
    ctx.st.set("set_aside", items)
    ctx.log(f"site check: put back {entry['file']}")


def _relative(path: Path, folder: Path) -> str:
    try:
        return str(path.relative_to(folder))
    except ValueError:
        return str(path)


def tidy_leftovers(ctx: Context, folder: Path, wp_content: Path) -> None:
    """Set aside a leftover maintenance file and drop-ins that cannot work here."""
    maintenance = folder / ".maintenance"
    if maintenance.is_file():
        _set_aside(ctx, maintenance, folder, "the site was copied in the middle of an update, so it would only show a maintenance message")
        ctx.warn("Your site was copied in the middle of an update, so it would only show \"Briefly unavailable for scheduled maintenance\". I switched maintenance mode off.")
    if not any((wp_content / name).is_file() for name in health.DROPINS):
        return
    states = _plugin_states(ctx, folder)
    for item in health.audit_dropins(wp_content, states):
        ctx.log(f"site check: drop-in {item.name}: owner={item.owner or item.owner_label or '?'} backend={item.backend or '-'} orphaned={item.orphaned} {item.reason}")
        if not item.orphaned:
            continue
        _set_aside(ctx, item.path, folder, item.reason)
        ctx.warn(
            f"I set aside the leftover {item.describe()}, because {item.reason}. "
            "A cache file like this is a common cause of error 500 after a move; the site works without it, just without that cache."
        )


def site_content_dir(folder: Path) -> Path:
    config = folder / "wp-config.php"
    config_text = config.read_text(encoding="utf-8", errors="replace") if config.is_file() else ""
    return health.content_dir(folder, config_text)


def try_without_dropins(ctx: Context, folder: Path, wp_content: Path, works, reason: str):
    """Set the drop-ins aside one at a time until ``works()`` says yes.

    Returns (the drop-in that was the cause, what ``works`` returned last).
    A drop-in that does not help is put back straight away.
    """
    result = None
    for item in health.audit_dropins(wp_content, None):
        entry = _set_aside(ctx, item.path, folder, reason)
        good, result = works()
        if good:
            return item, result
        _put_back(ctx, entry)
    return None, result


DEBUG_PAUSES = (0, 3)


def ask_php_why(ctx: Context, folder: Path, url: str, ip: str, pages: list[health.PageCheck]) -> list[str]:
    """The PHP error behind broken pages, shown only to this check.

    For a few seconds wp-config.php switches error display on for requests
    that carry a random token (visitors see nothing different), the broken
    pages are opened again with that token, and wp-config.php is restored.
    """
    config = folder / "wp-config.php"
    if not config.is_file():
        return []
    original = health.without_debug_block(config.read_text(encoding="utf-8", errors="replace"))
    token = secrets.token_hex(16)
    changed = health.with_debug_block(original, token)
    if changed is None:
        return []
    mode = config.stat().st_mode & 0o777
    found: list[str] = []
    try:
        LocalSystem.write_file(config, changed, mode)
        # PHP's OPcache may keep the old wp-config.php for a couple of
        # seconds (opcache.revalidate_freq), so ask again after a pause.
        for pause in DEBUG_PAUSES:
            time.sleep(pause)
            for page in pages:
                try:
                    _, body, _, _ = health.fetch(url, ip, page.path, headers={health.CHECK_HEADER: token})
                except (OSError, http.client.HTTPException) as error:
                    ctx.log(f"site check: asking PHP about {page.path} failed: {error}")
                    continue
                for line in health.displayed_errors(body):
                    if line not in found:
                        found.append(line)
            if found:
                break
    finally:
        LocalSystem.write_file(config, original, mode)
    ctx.log(f"site check: PHP says {found or 'nothing'}")
    return found


def _page_name(page: health.PageCheck) -> str:
    return {"/": "home page", "/wp-login.php": "login page", "/wp-json/": "pages other than the home page"}.get(page.path, page.path)


def links_probe(url: str, ip: str) -> health.PageCheck | None:
    """Whether addresses that are not files reach WordPress, for a site without posts or pages to try.

    Returns a broken page when the web server itself says "not found".
    """
    page = health.check_page(url, ip, "/wp-json/")
    if page.kind == "missing" and not page.by_wordpress:
        return page
    return None


def refresh_links(ctx: Context, folder: Path) -> bool:
    """Make WordPress build its list of addresses again (on the next visit, with all plugins there)."""
    cli = _cli(ctx)
    if cli is None:
        return False
    result = cli.run(folder, ["option", "delete", "rewrite_rules"])
    ctx.log(f"site check: rewrite_rules deleted: exit {result.returncode} {(result.stderr or '').strip()[:200]}")
    return result.returncode == 0


def advice(pages: list[health.PageCheck], folder: Path) -> str:
    """What to do about the broken pages, by sort of failure."""
    kinds = {page.kind for page in pages if page.broken}
    lines = []
    if kinds & {"php", "empty"}:
        lines.append("Common fixes: choose the same PHP version as the old site in your hosting panel, "
                     "or switch off the plugin or theme named in the error (rename its folder in wp-content/plugins or wp-content/themes).")
    missing = [page for page in pages if page.kind == "missing"]
    if any(not page.by_wordpress for page in missing):
        lines.append(f"The web server says \"not found\" without asking WordPress, although {folder / '.htaccess'} has WordPress's rules. "
                     "This server does not seem to use that file: ask your host to allow .htaccess (AllowOverride All, with mod_rewrite), or on nginx to send unknown addresses to index.php.")
    elif missing:
        lines.append("WordPress is reached but does not know those addresses. Open Settings › Permalinks on the copy and click Save Changes.")
    if "denied" in kinds:
        lines.append(f"The server refuses those pages. Look for blocking rules in {folder / '.htaccess'} and in the settings of a security plugin.")
    if "loop" in kinds:
        lines.append(f"Redirects in a circle usually come from two https or www rules that disagree: one in {folder / '.htaccess'}, the other in a plugin or your hosting panel. Switch one of them off.")
    if "elsewhere" in kinds:
        lines.append(f"Look for a redirect to the old address in {folder / '.htaccess'}, in a redirect plugin, and in Settings › General.")
    if "silent" in kinds:
        lines.append("A page that never answers is often a plugin waiting for another server. The error log in your hosting panel may name it.")
    return " ".join(lines)


def describe_problems(pages: list[health.PageCheck]) -> list[str]:
    """One line per distinct problem: "The home page and the login page: ..." """
    groups: dict[str, list[str]] = {}
    for page in pages:
        if page.broken:
            reason = page.problem + (f" (HTTP {page.status})" if page.status and str(page.status) not in page.problem else "")
            groups.setdefault(reason, []).append(_page_name(page))
    lines = []
    for reason, names in groups.items():
        named = [f"the {name}" if not name.startswith("/") else name for name in names]
        who = named[0] if len(named) == 1 else ", ".join(named[:-1]) + " and " + named[-1]
        lines.append(f"{who[0].upper()}{who[1:]}: {reason}")
    return lines


def _describe_pages(pages: list[health.PageCheck]) -> str:
    return "; ".join(page.summary() for page in pages)


def _owner_hint(item: health.DropIn) -> str:
    if item.owner and not item.orphaned:
        return f" Its plugin ({item.owner_label}) is still installed: check its cache settings, or it may put the file back."
    return ""


def stage_check(ctx: Context) -> None:
    """Make sure the copy opens without errors; fix leftover drop-ins; report the rest."""
    state = ctx.st
    folder = Path(state.get("dest_folder"))
    url = state.get("new_site_url").rstrip("/")
    wp_content = site_content_dir(folder)

    tidy_leftovers(ctx, folder, wp_content)
    with ctx.timed("clearing caches"):
        clear_caches(ctx, folder)
    # Last, because plugins write to .htaccess when they start or clear their caches.
    from wpmigrate.engine.stages_destination import ensure_rewrite_rules

    ensure_rewrite_rules(ctx, folder)
    try:
        unreadable = rewrite.make_readable(folder)
    except OSError as error:
        unreadable = []
        ctx.log(f"site check: could not look at the .htaccess files: {error}")
    if unreadable:
        ctx.log(f"site check: made readable for the web server: {[str(file) for file in unreadable]}")
        ctx.info(f"The web server could not read {len(unreadable)} .htaccess file(s), which can block the whole site (error 403). I corrected their permissions.")

    ctx.info("Opening your copy to make sure it works...")
    with ctx.timed("checking the copy"):
        ip = find_copy_ip(ctx, folder, url)
        if ip is None and state.get("site_check_no_https"):
            state.set("site_check", {"status": "unreached", "at": time.time(), "reason": "https"})
            ctx.warn(
                f"I could not check the copy: its folder is set up on this server, but only for http://, not for {url}. "
                "Create an SSL certificate for the domain in your hosting panel, then open the home page, the login page and another page in a browser."
            )
            return
        if ip is None:
            state.set("site_check", {"status": "unreached", "at": time.time()})
            ctx.warn(
                f"I could not open {url} on this server to look at it (it may not be set up in your hosting panel yet). "
                "WordPress itself starts fine. Once the domain is set up here, open the home page and the login page in a browser."
            )
            return
        state.set("site_check_ip", ip)
        extra = sample_paths(ctx, folder, url)
        originals = fetch_originals(ctx, [path for path, _ in health.PAGES] + extra, folder)
        started = health.now()

        def look():
            found = health.check_site(url, ip, extra=extra)
            if any(page.status for page in found):
                # The first visit after clearing the caches can be slow: give a silent page a second chance.
                found = [page if page.status else health.check_page(url, ip, page.path, expect_login=page.path == "/wp-login.php", timeout=60) for page in found]
                if not extra:
                    links = links_probe(url, ip)
                    found += [links] if links else []
            judge(ctx, found, originals)
            compared = compare_with_original(ctx, found, originals, url)
            ctx.log(f"site check at {ip}: {_describe_pages(found)}")
            return found, compared

        pages, comparisons = look()

        if any(page.kind == "missing" and page.by_wordpress for page in pages) and refresh_links(ctx, folder):
            pages, comparisons = look()
            if not any(page.kind == "missing" for page in pages):
                ctx.info("Some pages were not found at first. I made WordPress rebuild its list of addresses, and they open now.")

        # Drop-ins can cause errors and blank pages, but not a 404 or a redirect.
        if health.site_broken([page for page in pages if page.kind in ("php", "empty")]):
            # Try without each drop-in that is still there, most likely culprit first.
            first = next(page for page in pages if page.broken)
            before = first.problem + (f", HTTP {first.status}" if first.status and str(first.status) not in first.problem else "")

            def works():
                retry = look()
                return not health.site_broken([page for page in retry[0] if page.kind in ("php", "empty")]), retry

            item, retry = try_without_dropins(ctx, folder, wp_content, works, "the site showed an error with it and works without it")
            if item is not None:
                pages, comparisons = retry
                ctx.warn(f"Your copy showed an error ({before}) because of the leftover {item.describe()}. I set that file aside and the site works now.{_owner_hint(item)}")

    reached = [page for page in pages if page.status]
    broken = [page for page in pages if page.broken]
    if not reached:
        state.set("site_check", {"status": "unreached", "at": time.time(), "pages": [page.summary() for page in pages]})
        ctx.warn(f"I could not open {url} on this server to look at it ({pages[0].problem}). Open the home page and the login page in a browser to check them.")
        return
    if not broken:
        different = [item for item in comparisons if item.verdict == "different"]
        state.set("site_check", {
            "status": "ok", "at": time.time(), "pages": [page.summary() for page in pages],
            "compared": len(comparisons), "different": [f"{url}{item.path}: {'; '.join(item.reasons)}" for item in different],
        })
        if state.get("new_site_answers") is False:
            # It answered with an error before the fix; ask its address again.
            from wpmigrate.engine.stages_destination import check_address

            answered, detail = check_address(ctx, url)
            state.update({"new_site_answers": answered and detail[5:6] in ("2", "3"), "new_site_answer_detail": detail})
        notes = [f"{page.path}: {page.problem}" for page in pages if page.problem]
        opened = [page for page in pages if page.status == 200 and not page.redirect]
        named = [f"{_page_name(page)} ✓" for page in opened if page.path in ("/", "/wp-login.php")]
        more = len(opened) - len(named)
        ctx.info("Your copy opens without errors: " + ", ".join(named + ([f"{more} more page(s) ✓"] if more else [])) + "." if opened else "Your copy answers without errors.")
        state.set("site_check", {**state.get("site_check"), "opened": len(opened)})
        same = [item for item in comparisons if item.verdict == "same"]
        if comparisons and not different:
            ctx.info(f"It looks the same as your original site ({len(same)} page(s) compared: text, size, images and title).")
        elif different:
            ctx.warn(f"{len(different)} of {len(comparisons)} page(s) look different from your original site. Please have a look at them.")
            ctx.note("\n".join(f"• {url}{item.path}: {'; '.join(item.reasons)}" for item in different))
        elif not originals:
            ctx.log("site check: the original site's pages could not be fetched; nothing compared")
        for note in notes:
            ctx.log(f"site check note: {note}")
        for page in pages:
            if page.redirect:
                ctx.warn(f"{url}{page.path} sends visitors on to {page.redirect}. If that is not where the copy should be, check the address in Settings › General.")
        login = next((page for page in pages if page.path == "/wp-login.php"), None)
        home = next((page for page in pages if page.path == "/"), None)
        if home and home.problem and not home.redirect:
            ctx.info(f"About the home page: {home.problem}.")
        if login and login.problem and not login.redirect:
            ctx.info(f"About the login page: {login.problem}.")
        return

    errors: list[str] = []
    by_php = [page for page in broken if page.kind in ("php", "empty")]
    for line in [page.detail for page in broken if page.detail] + (ask_php_why(ctx, folder, url, ip, by_php) if by_php else []) \
            + health.recent_fatal_errors(health.error_log_files(folder, wp_content), started):
        if line not in errors:
            errors.append(line)
    problems = describe_problems(pages)
    state.set("site_check", {
        "status": "broken", "at": time.time(), "ip": ip,
        "pages": [page.summary() for page in pages], "problems": problems, "errors": errors[:3],
    })
    lines = [f"• {problem}" for problem in problems]
    for line in errors[:2]:
        lines.append(f"• PHP says: {line}")
    if any("blank or nearly empty" in page.problem for page in broken):
        lines.append("• Those pages answer normally but show almost nothing of what the original shows. That is often a page builder or theme "
                     "that does not run here (check that its plugin is active and its license allows the new address).")
    if not errors and by_php:
        lines.append("• PHP did not say why. The error log in your hosting panel shows the reason.")
    ctx.note("Your copy does not work yet. This is what I saw when I opened it:\n" + "\n".join(lines))
    home = next((page for page in pages if page.path == "/"), None)
    what_to_do = advice(pages, folder)
    state.set("site_check", {**state.get("site_check"), "advice": what_to_do, "home_works": bool(home and not home.broken)})
    ctx.warn(
        ("Part of the copy is not working. " if home and not home.broken else "The copy is not working. ") + what_to_do + " "
        "Then run me again and I will check once more."
    )

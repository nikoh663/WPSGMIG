"""Stages 1-5: questions, requirements, and your original site."""

from __future__ import annotations

import http.client
import json
import secrets as random_tokens
import sys
import time
import urllib.parse
from pathlib import Path

from wpmigrate import constants
from wpmigrate.engine import php as php_module
from wpmigrate.engine.context import Context
from wpmigrate.engine.errors import AuthorizationNeeded, Cancelled, LoginFailed, MigrationError, RequirementsFailed, SourceStepFailed
from wpmigrate.engine.events import Status
from wpmigrate.engine.http import HttpClient
from wpmigrate.engine.prompts import Choice, ChoiceQuestion, ConfirmQuestion, NoAnswerAvailable, SecretQuestion, TextQuestion
from wpmigrate.engine.pinning import pins_for
from wpmigrate.engine.reprint import ReprintRunner
from wpmigrate.engine import destination as dest_module
from wpmigrate.engine.destination import address_for_folder
from wpmigrate.engine.browser_session import PasteNotUnderstood, parse_paste
from wpmigrate.engine.source import BrowserSessionRejected, SourceSite, WrongPassword, normalize_site_url, reprint_api_url
from wpmigrate.engine.wpparse import PageKind
from wpmigrate.engine.state import RunLock, SitePaths, StateStore, site_slug
from wpmigrate.engine.system import LocalSystem
from wpmigrate.engine.wpcli import download, sha256


def private_root(ctx: Context) -> Path:
    return ctx.system.home() / ".wpmigrate"


# -- shared helpers ------------------------------------------------------------

def http_client(ctx: Context) -> HttpClient:
    return HttpClient(
        cookie_file=ctx.p.cookie_file,
        # A sign-in pasted from the browser keeps working with that browser's name.
        user_agent=ctx.st.get("browser_user_agent") or ctx.options.user_agent,
        allow_http=ctx.options.allow_http,
        log=ctx.log,
        sleep=ctx.options.sleep,
        pins=source_pins(ctx),
    )


def source_pins(ctx: Context) -> dict[str, str]:
    """The original site's names and the old server's IP, when its domain points elsewhere."""
    return pins_for(ctx.st.get("source_url", ""), ctx.st.get("source_ip"))


def source_site(ctx: Context) -> SourceSite:
    return SourceSite(http_client(ctx), ctx.st.get("source_url"), ctx.log)


def reprint_runner(ctx: Context) -> ReprintRunner:
    runner = ReprintRunner(
        system=ctx.system,
        php=ctx.st.get("php_path"),
        phar=Path(ctx.st.get("reprint_phar")),
        state_dir=ctx.p.reprint_state,
        fs_root=ctx.p.download,
        api_url=reprint_api_url(ctx.st.get("source_url")),
        emit=ctx.emit_event,
        log=ctx.log,
        insecure=ctx.options.allow_http and ctx.st.get("source_url", "").startswith("http:"),
        sleep=ctx.options.sleep,
        pins=source_pins(ctx),
    )
    token_file = ctx.p.connection_token_file
    if token_file.exists():
        runner.connection_token = token_file.read_text(encoding="utf-8").strip() or None
        ctx.redactor.add(runner.connection_token)
    return runner


def admin_password(ctx: Context) -> str:
    """The source admin password, asked for when needed and kept in memory."""
    if not ctx.secrets.admin_password:
        ctx.secrets.admin_password = ctx.prompter.ask_secret(
            SecretQuestion("admin_password", f"And the password for \"{ctx.st.get('admin_user')}\"?")
        )
        ctx.redactor.add(ctx.secrets.admin_password)
    return ctx.secrets.admin_password


def open_site_state(ctx: Context, source_url: str) -> None:
    """Create the private directory for this source site and load its state."""
    root = private_root(ctx)
    LocalSystem.make_private_dir(root)
    LocalSystem.make_private_dir(root / "sites")
    ctx.paths = SitePaths(root / "sites" / site_slug(source_url))
    ctx.paths.create()
    lock = RunLock(ctx.paths)
    lock.acquire()
    ctx.lock = lock
    try:
        ctx.state = StateStore(ctx.paths)
    except MigrationError:
        if not ctx.options.fresh:
            raise
        # Starting fresh anyway: put the damaged file aside and begin empty.
        ctx.paths.state_file.rename(ctx.paths.root / time.strftime("state-damaged-%Y%m%d-%H%M%S.json"))
        ctx.state = StateStore(ctx.paths)
    ctx.log(f"--- run started in {ctx.options.start_dir} for {source_url}")


def _source_leftovers(old: StateStore) -> dict:
    """What an earlier attempt left on the original site that the next run must tidy up.

    Without this, starting over would forget that the helper plugin was added
    by this tool, and that an earlier Migration Token still grants access.
    """
    if old.get("source_cleanup") == "done":
        return {}
    carry: dict = {}
    if old.get("plugin_installed_by_tool"):
        carry["plugin_installed_by_tool"] = True
    keys = [str(key) for key in (old.get("earlier_key_ids") or [])]
    if old.get("authorized") and old.get("auth_scheme", "key") == "key":
        key = old.get("enrolled_key_id") or old.get("key_id")
        if key and str(key) not in keys:
            keys.append(str(key))
    if keys:
        carry["earlier_key_ids"] = keys
    return carry


def earlier_changes(old: StateStore) -> list[str]:
    """Plain-language list of what an earlier attempt already changed on this server."""
    done = old.data.get("destructive", {})
    lines: list[str] = []
    moved = done.get("old_site_moved")
    if moved:
        lines.append(f"The site that was in {moved.get('source')} was moved to {moved.get('target')}" + ("." if moved.get("done") else " (the move did not finish)."))
    removed = done.get("existing_site_removed")
    if removed:
        lines.append(f"The site that was in {removed.get('folder')} was removed.")
    other = done.get("other_files")
    if other:
        action = other.get("action")
        if action == "backup" and other.get("backup"):
            lines.append(f"Other files from the site's folder were moved to {other.get('backup')}.")
        elif action == "move" and other.get("target"):
            lines.append(f"Other files from the site's folder were moved to {other.get('target')}.")
        elif action == "remove":
            lines.append("Other files in the site's folder were removed.")
    tables = done.get("tables_replaced")
    if tables:
        lines.append(f"The database {tables.get('database')} was filled with the copy. The new import will replace those tables.")
    return lines


def unfinished_copy(ctx: Context, old: StateStore) -> tuple[Path, list[str]] | None:
    """The folder and the WordPress files an earlier attempt put there, if they are surely its own.

    Only when the folder had no site before, or the site that was there had
    been moved away or removed completely, can the WordPress files in it now
    have come from the copy. Other files (host files, anything else) are never included.
    """
    folder = old.get("dest_folder")
    if not folder or not old.stage_done("destination"):
        return None
    action = old.get("existing_action")
    own = action == "none" or (action == "keep" and old.destructive_done("old_site_moved")) or (
        action == "remove" and old.destructive_done("existing_site_removed")
    )
    if not own:
        return None
    exclude = [ctx.p.root] + ([Path(old.get("tool_location"))] if old.get("tool_location") else [])
    wordpress, _ = dest_module.split_entries(Path(folder), exclude=exclude)
    return (Path(folder), wordpress) if wordpress else None


def offer_to_clear_copy(ctx: Context, found: tuple[Path, list[str]]) -> None:
    """Ask whether to remove the unfinished copy an earlier attempt left in the site's folder."""
    folder, entries = found
    shown = ", ".join(entries[:5]) + (" ..." if len(entries) > 5 else "")
    choice = ctx.prompter.ask_choice(
        ChoiceQuestion(
            "clear_earlier_copy",
            f"The earlier attempt left an unfinished copy in {folder} ({shown}). Shall I remove it now, so we start with a clean folder?",
            [
                Choice("remove", "Yes, remove the unfinished copy. (Other files in the folder stay.)"),
                Choice("leave", "No, leave it for now. I will ask about it again when we set up the folder."),
            ],
            default="leave",
        )
    )
    if choice != "remove":
        return
    for name in entries:
        if (folder / name).exists() or (folder / name).is_symlink():
            LocalSystem.remove(folder / name)
    ctx.log(f"removed the earlier attempt's unfinished copy from {folder}: {entries}")
    ctx.info(f"Removed the unfinished copy from {folder}.")


def start_over(ctx: Context, *, fresh: bool = False) -> StateStore:
    """Forget an earlier copy of this site so it can be copied from the very beginning.

    Only the tool's own private data is forgotten: saved answers and progress,
    the download, the transfer engine's working folder, login cookies and the
    downloaded tools. Nothing in the website folder, in the database or on the
    original site is touched here. Backups of moved files and the log stay.
    """
    paths = ctx.p
    old = ctx.st
    carry = _source_leftovers(old)
    if paths.state_file.exists():
        label = "abandoned" if fresh else "finished"
        paths.state_file.rename(paths.root / time.strftime(f"state-{label}-%Y%m%d-%H%M%S.json"))
    leftovers = [paths.reprint_state, paths.download, paths.assemble, paths.runtime, paths.cookie_file, paths.connection_token_file]
    if fresh:
        # A damaged download of the tools could be why the attempt failed.
        leftovers.append(paths.tools)
    for leftover in leftovers:
        if leftover.exists() or leftover.is_symlink():
            LocalSystem.remove(leftover)
    paths.create()
    ctx.state = StateStore(paths)
    if carry:
        ctx.state.update(carry)
    ctx.log("--- starting over: " + ("forgetting the earlier, unfinished attempt" if fresh else "the earlier copy had finished") + (f" (still to tidy up on the source: {sorted(carry)})" if carry else ""))
    return ctx.state


def remember_last_run(ctx: Context) -> None:
    """Record which site a run from this folder belongs to, for resuming."""
    pointer = private_root(ctx) / "runs.json"
    try:
        runs = json.loads(pointer.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        runs = {}
    runs[str(ctx.options.start_dir)] = ctx.st.get("source_url")
    LocalSystem.write_private_file(pointer, json.dumps(runs, indent=2))


def unfinished_run_for(ctx: Context, start_dir: Path) -> str | None:
    pointer = private_root(ctx) / "runs.json"
    try:
        runs = json.loads(pointer.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    source_url = runs.get(str(start_dir))
    if not source_url:
        return None
    state_file = private_root(ctx) / "sites" / site_slug(source_url) / "state.json"
    try:
        state = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if state.get("stages", {}).get("summary", {}).get("status") == "done":
        return None
    return source_url


# -- stage 1 ------------------------------------------------------------------

def stage_collect(ctx: Context) -> None:
    """Ask for the source address, the admin account and the new address."""
    source_url = ctx.options.source_url
    fresh = ctx.options.fresh
    decided = False
    previous = None if source_url else unfinished_run_for(ctx, ctx.options.start_dir)
    if previous and not fresh:
        choice = ctx.prompter.ask_choice(
            ChoiceQuestion(
                "previous_run",
                f"You started copying {previous} from this folder earlier, and it did not finish. What would you like to do?",
                [
                    Choice("continue", "Continue where we left off."),
                    Choice("fresh", "Start again from the very beginning, and forget everything from the earlier attempt."),
                    Choice("other", "Copy a different site."),
                ],
                default="continue",
            )
        )
        if choice != "other":
            source_url = previous
            fresh = choice == "fresh"
            decided = True
    if not source_url:
        if fresh and previous:
            question = TextQuestion("source_url", "Which site would you like to copy?", default=previous, help=f"Press Enter to copy {previous} again from the beginning, or type another address.")
        else:
            question = TextQuestion("source_url", "Which site would you like to copy?", help="Type its address, for example https://example.com")
        source_url = ctx.prompter.ask_text(question)
    source_url = normalize_site_url(source_url)
    open_site_state(ctx, source_url)
    state = ctx.st
    if state.stage_done("summary"):
        if not fresh:
            where = state.get("dest_folder") or "this server"
            again = ctx.prompter.confirm(ConfirmQuestion("copy_again", f"{source_url} was already copied to {where}. Copy it again from the start?", default=True))
            if not again:
                raise Cancelled("Nothing was changed.", "Run the tool again when you want a fresh copy.")
        state = start_over(ctx)
    elif state.data.get("stages") or state.data.get("data"):
        if not fresh and not decided:
            choice = ctx.prompter.ask_choice(
                ChoiceQuestion(
                    "continue_or_fresh",
                    f"You started copying {source_url} earlier, and it did not finish. What would you like to do?",
                    [
                        Choice("continue", "Continue where we left off."),
                        Choice("fresh", "Start again from the very beginning, and forget everything from the earlier attempt."),
                    ],
                    default="continue",
                )
            )
            fresh = choice == "fresh"
        if fresh:
            changes = earlier_changes(state)
            copy_left = unfinished_copy(ctx, state)
            state = start_over(ctx, fresh=True)
            ctx.info(f"Starting fresh. I have forgotten the earlier attempt to copy {source_url}: its answers, progress and download.")
            if changes:
                ctx.note(
                    "The earlier attempt had already changed a few things on this server. I leave them as they are:\n"
                    + "\n".join(f"• {line}" for line in changes)
                )
            if copy_left:
                offer_to_clear_copy(ctx, copy_left)
    if state.stage_done("collect") and state.get("source_url") == source_url:
        ctx.info(f"Welcome back. Picking up the copy of {source_url} where it stopped.")
        if ctx.options.admin_user and ctx.options.admin_user != state.get("admin_user"):
            state.set("admin_user", ctx.options.admin_user)
        return
    admin_user = ctx.options.admin_user or ctx.prompter.ask_text(TextQuestion("admin_user", "What is your admin username (or e-mail) on that site?", help="The one you use to sign in at wp-admin."))
    admin_user = admin_user.strip()
    if not admin_user:
        raise MigrationError("No administrator username was entered.", "Run the tool again and enter the username you use to log in to wp-admin.")
    state.update({"source_url": source_url, "admin_user": admin_user, "start_dir": str(ctx.options.start_dir)})
    if not ctx.options.manual_source_steps:
        admin_password(ctx)
    # A folder such as <domain>/public_html/new is served at https://<domain>/new,
    # so that is the address to suggest; otherwise keep the source's address.
    guessed = address_for_folder(Path(ctx.options.start_dir))
    if guessed and guessed.rstrip("/") != source_url.rstrip("/"):
        question = TextQuestion(
            "new_site_url",
            "What address should the copy use?",
            default=guessed,
            help=f"This folder looks like it is served at {guessed}. To keep the old address instead (and point the domain here later), type {source_url}",
        )
    else:
        question = TextQuestion(
            "new_site_url",
            "What address should the copy use?",
            default=source_url,
            help="Press Enter to keep the same address. You can point the domain to this server afterwards.",
        )
    new_site_url = ctx.options.new_site_url or ctx.prompter.ask_text(question)
    new_site_url = normalize_site_url(new_site_url)
    if new_site_url.startswith("http:") and not ctx.options.allow_http:
        raise MigrationError(f"The new address {new_site_url} does not use HTTPS.", "Use an https:// address, or run the tool with --allow-http if the new site really has no HTTPS.")
    state.update({"new_site_url": new_site_url})
    remember_last_run(ctx)


# -- stage 2 ------------------------------------------------------------------

def engine_version(ctx: Context, php: php_module.PhpBinary, phar: Path) -> str | None:
    """The version ``phar`` reports, or None when it does not run."""
    result = ctx.system.run([php.path, str(phar), "--version"], timeout=60)
    if result.returncode != 0 or not result.stdout.strip():
        return None
    return result.stdout.strip().splitlines()[-1]


def given_engine(path: str) -> Path:
    """The file meant by ``--reprint-phar``; a folder that holds it is fine too."""
    phar = Path(path).expanduser().resolve()
    if phar.is_dir():
        if not (phar / "reprint.phar").is_file():
            raise RequirementsFailed(
                f"--reprint-phar was given the folder {phar}, but it needs the reprint.phar file itself.",
                "Leave --reprint-phar out so the tool downloads the file, or give the full path of the file, ending in reprint.phar.",
            )
        phar = phar / "reprint.phar"
    if not phar.exists():
        raise RequirementsFailed(f"{phar} does not exist.", "Check the path given with --reprint-phar.")
    return phar


def transfer_engine(ctx: Context, php: php_module.PhpBinary) -> tuple[Path, str]:
    """A reprint.phar that runs with ``php``, and its version.

    Uses the file from ``--reprint-phar`` or the tool's own copy, and otherwise
    downloads it from the first official address that gives a working file.
    """
    if ctx.options.reprint_phar:
        phar = given_engine(ctx.options.reprint_phar)
        version = engine_version(ctx, php, phar)
        if version is None:
            # Never advise deleting: this path is the person's, not the tool's.
            raise RequirementsFailed(
                f"The file given with --reprint-phar ({phar}) does not run with PHP {php.version_text}.",
                "Leave --reprint-phar out so the tool downloads the file itself, or try another PHP with --php.",
            )
        return phar, version

    phar = ctx.p.tools / "reprint.phar"
    if phar.exists():
        version = engine_version(ctx, php, phar)
        if version is not None:
            return phar, version
        ctx.log(f"the saved {phar} does not run; downloading it again")
    ctx.info("Getting things ready...")
    problems = []
    for url in constants.REPRINT_PHAR_URLS:
        host = urllib.parse.urlsplit(url).hostname
        try:
            download(url, phar, user_agent=ctx.options.user_agent)
        except (OSError, http.client.HTTPException) as error:
            problems.append(f"{host}: {error}")
        else:
            version = engine_version(ctx, php, phar)
            if version is not None:
                return phar, version
            problems.append(f"{host}: the file does not run with PHP {php.version_text}")
        ctx.log(f"transfer engine from {url} failed: {problems[-1]}")
    raise RequirementsFailed(
        f"I could not get a working transfer engine ({'; '.join(problems)}).",
        f"Download {constants.REPRINT_PHAR_URLS[-1]} on your computer, upload it to your home folder on this server, "
        f"and run the tool with --reprint-phar={ctx.system.home() / 'reprint.phar'}. If it still does not run, try another PHP with --php.",
    )


def stage_requirements(ctx: Context) -> None:
    """Check Python, PHP, disk space and folders; get reprint.phar."""
    if sys.version_info < (3, 10):
        raise RequirementsFailed(f"This tool needs Python 3.10 or newer; this server has {sys.version.split()[0]}.", "Ask your host how to run a newer python3, then try again.")
    choice = php_module.choose_php(ctx.system, ctx.options.php_binary)
    if choice.chosen is None:
        if ctx.options.php_binary:
            raise RequirementsFailed(f"The PHP program {ctx.options.php_binary} could not be used.", "Check the path given with --php, or leave it out so the tool can look for PHP itself.")
        if not choice.considered:
            raise RequirementsFailed("No command-line PHP was found on this server.", "Ask your host to enable PHP for SSH sessions, then run the tool again.")
        newest = max(choice.considered, key=lambda binary: binary.version)
        missing = newest.missing_extensions()
        if newest.version[:2] < constants.PHP_MINIMUM:
            raise RequirementsFailed(
                f"The newest command-line PHP found is {newest.version_text} ({newest.path}); the tool needs PHP 7.4 or newer.",
                "Ask your host how to use a newer PHP in SSH, or pass its path with --php.",
            )
        raise RequirementsFailed(
            f"PHP {newest.version_text} ({newest.path}) is missing these extensions: {', '.join(missing)}.",
            "Enable them for command-line PHP in your hosting panel, or ask your host, then run the tool again.",
        )
    chosen = choice.chosen
    ctx.info(f"Using PHP {chosen.version_text} at {chosen.path}.")
    if choice.below_preferred:
        ctx.warn(f"PHP {chosen.version_text} works, but transfers run best on PHP 8.2 or newer. If your host offers a newer PHP for SSH, pass it with --php.")
    free = LocalSystem.disk_free(ctx.p.root)
    if free < constants.MIN_FREE_BYTES:
        raise RequirementsFailed(
            f"Only {free // 1_048_576} MB of disk space is free in your home folder.",
            "Free up space (at least about twice the size of the site) and run the tool again.",
        )
    for directory in (ctx.p.root, ctx.p.reprint_state, ctx.p.download, ctx.p.tools):
        if not LocalSystem.is_writable_dir(directory):
            raise RequirementsFailed(f"The folder {directory} cannot be written to.", "Check the folder's permissions in your hosting panel's file manager.")
    phar, reprint_version = transfer_engine(ctx, chosen)
    ctx.info("Everything needed is in place.", engine_version=reprint_version)
    ctx.st.update({
        "php_path": chosen.path,
        "php_version": chosen.version_text,
        "reprint_phar": str(phar),
        "reprint_version": reprint_version,
        "reprint_phar_sha256": sha256(phar),
    })


# -- stages 3-5 with the manual fallback ---------------------------------------

# Login problems a person can get past in their own browser. A blocked IP or
# rate limit is about this server, so a browser sign-in would not help.
BROWSER_SIGN_IN_KINDS = frozenset({
    PageKind.CAPTCHA, PageKind.TWO_FACTOR, PageKind.LOGIN_PAGE_MISSING, PageKind.BOT_CHALLENGE,
    PageKind.CLOUDFLARE_CHALLENGE, PageKind.UNKNOWN,
})
BROWSER_PASTE_ATTEMPTS = 3


def browser_sign_in(ctx: Context, site: SourceSite, problem: SourceStepFailed) -> None:
    """Let the person sign in in their browser and paste that sign-in here.

    Raises ``SourceStepFailed`` (the manual route) when it cannot be done.
    """
    what = getattr(problem, "what", None) or problem.reason
    ctx.warn(what)
    steps = [
        f"In your browser, open {site.admin_url} and sign in as usual (solve the check or enter the code there).",
        "Press F12 (on a Mac: Cmd+Option+I) to open the developer tools, and choose the Network tab.",
        "Reload the page. A list of requests appears.",
        "Right-click the first one (the page itself) and choose Copy → Copy as cURL. Any flavour works (bash, cmd or PowerShell).",
    ]
    if ctx.st.get("source_ip"):
        domain = (site.site_url.split("://", 1)[-1].split("/", 1)[0])
        steps.insert(1, f"  If that opens your new hosting instead of the old one, add the line \"{ctx.st.get('source_ip')} {domain}\" to your computer's hosts file first.")
    ctx.emit(
        Status.ACTION_REQUIRED,
        "No problem, we can sign in through your browser instead. It takes about a minute:",
        action_required=numbered(steps),
    )
    ctx.note("I only use that sign-in for your original site, keep it in a private file, and sign it out again when the copy is finished.")
    for attempt in range(1, BROWSER_PASTE_ATTEMPTS + 1):
        try:
            text = ctx.prompter.ask_secret(SecretQuestion(
                "browser_session",
                "Paste it here and press Enter (it is not shown). To do the steps on your original site by hand instead, just press Enter.",
                multiline=True,
            ))
        except NoAnswerAvailable as error:
            raise SourceStepFailed(problem.reason, code=problem.code) from error
        if not (text or "").strip():
            raise SourceStepFailed("You chose to do the steps on your original site by hand; the instructions follow.", code="MANUAL_REQUESTED")
        try:
            session = parse_paste(text)
        except PasteNotUnderstood as error:
            ctx.warn(f"{error} Please copy the request of a wp-admin page with Copy → Copy as cURL, and paste the whole thing.")
            continue
        for _, value in session.cookies:
            if len(value) >= 8:
                ctx.redactor.add(value)
        ctx.log(f"browser sign-in: cookies {', '.join(name for name, _ in session.cookies)}; user agent given: {bool(session.user_agent)}")
        try:
            site.use_browser_session(session)
        except BrowserSessionRejected as error:
            ctx.warn(f"{error.what} {error.next_step}")
            continue
        ctx.st.update({"signed_in_with": "browser", "browser_user_agent": session.user_agent})
        ctx.info("Signed in to your original site with your browser's sign-in.")
        return
    raise SourceStepFailed(what + " Signing in through the browser did not work either.", code="BROWSER_SESSION_FAILED")


def ensure_signed_in(ctx: Context, site: SourceSite) -> None:
    """Sign in to the source: saved session, then password, then the browser."""
    site.discover()
    if site.is_logged_in():
        ctx.info("Still signed in to your original site.")
        return
    try:
        site.check_login_page()
    except SourceStepFailed as problem:
        if problem.code not in BROWSER_SIGN_IN_KINDS:
            raise
        browser_sign_in(ctx, site, problem)
        return
    attempts = 0
    while True:
        attempts += 1
        try:
            site.login(ctx.st.get("admin_user"), admin_password(ctx))
            ctx.st.set("signed_in_with", "password")
            break
        except SourceStepFailed as problem:
            if problem.code not in BROWSER_SIGN_IN_KINDS:
                raise
            browser_sign_in(ctx, site, problem)
            break
        except WrongPassword as error:
            ctx.st.set("failed_logins", int(ctx.st.get("failed_logins", 0)) + 1)
            ctx.secrets.admin_password = None
            if attempts >= constants.MAX_LOGIN_ATTEMPTS:
                raise LoginFailed(
                    f"Your original site did not accept the username and password ({attempts} tries). The tool stopped so the account does not get locked.",
                    "Check the login in a browser, then run the tool again. If you cannot log in automatically, run it with --manual to do the source steps yourself.",
                    code="WRONG_PASSWORD",
                ) from error
            ctx.warn(f"{error.what} {error.next_step}")
            try:
                user = ctx.prompter.ask_text(TextQuestion("admin_user_retry", "Admin username", default=ctx.st.get("admin_user")))
                ctx.st.set("admin_user", user.strip() or ctx.st.get("admin_user"))
                admin_password(ctx)
            except NoAnswerAvailable:
                raise LoginFailed(error.what, "Check the username and password, then run the tool again.", code="WRONG_PASSWORD") from error
    ctx.st.set("failed_logins", 0)


def stage_login(ctx: Context) -> None:
    """Sign in to wp-admin of the source and check the account is an administrator."""
    if ctx.options.manual_source_steps or ctx.st.get("manual_source_steps"):
        raise SourceStepFailed("You chose to do the source steps yourself.", code="MANUAL_REQUESTED")
    site = source_site(ctx)
    ensure_signed_in(ctx, site)
    site.check_administrator()
    if ctx.st.get("signed_in_with") != "browser":
        ctx.info("Signed in to your original site.")


def stage_plugin(ctx: Context) -> None:
    """Install and activate the Reprint plugin on the source, unless it is already active."""
    site = source_site(ctx)
    found = site.find_reprint_plugin()
    if found and found.status in ("active", "network-active"):
        ctx.info("The transfer plugin is already active on your original site.")
        ctx.st.update({"reprint_plugin": found.plugin, "plugin_installed_by_tool": bool(ctx.st.get("plugin_installed_by_tool", False))})
        return
    if found:
        ctx.info("Activating the transfer plugin on your original site...")
        site.activate(found)
        ctx.st.update({"reprint_plugin": found.plugin, "plugin_installed_by_tool": bool(ctx.st.get("plugin_installed_by_tool", False))})
        return
    ctx.info("Adding a small helper plugin to your original site...")
    installed = site.install_and_activate()
    ctx.st.update({"reprint_plugin": installed.plugin, "plugin_installed_by_tool": True})
    ctx.info("Added a small helper plugin to your original site (it is removed again at the end).")


def ensure_key(ctx: Context, runner: ReprintRunner) -> tuple[str, str]:
    """Return (key id, Migration Token); create the key only if none exists."""
    metadata = runner.run(runner.base_args("pull-metadata", fs_root=False), stage=ctx.current_stage)
    record = metadata.data_record(lambda record: "key" in record and "hasCompletedOnce" in record)
    key = (record or {}).get("key")
    if key and key.get("publicKey"):
        return str(key["id"]), str(key["publicKey"])
    if ctx.st.get("key_id"):
        raise MigrationError(
            "The saved private key for this site is missing, but a key was already authorized on the source.",
            f"Restore {ctx.p.reprint_state} from a backup, or remove the old Migration Token in Tools → Reprint Server on the source and delete key_id from {ctx.p.state_file}.",
        )
    result = runner.run(runner.base_args("keygen", fs_root=False), stage=ctx.current_stage)
    if result.exit_code != 0 or not result.report or not result.report.get("public_key"):
        raise MigrationError(f"The transfer engine could not create a key ({result.error}).", f"See {ctx.p.log_file} for details and run the tool again.")
    key_id = str(result.report.get("key_id"))
    ctx.st.set("key_id", key_id)
    return key_id, str(result.report["public_key"])


def stage_authorize(ctx: Context) -> None:
    """Create the Migration Token and authorize it in Tools → Reprint Server."""
    runner = reprint_runner(ctx)
    if ctx.st.get("authorized") and (ctx.st.get("key_id") or runner.connection_token):
        ctx.info("Your original site already trusts this server.")
        return
    site = source_site(ctx)
    _, page = site.reprint_page()
    if page.enroll_form is not None:
        key_id, public_key = ensure_key(ctx, runner)
        enrolled = site.enroll_migration_token(public_key)
        ctx.st.update({"key_id": key_id, "enrolled_key_id": enrolled or key_id, "authorized": True, "auth_scheme": "key"})
        ctx.info("Your original site and this server are now connected.")
        return
    if page.connection_token_form is not None:
        ctx.info("The source server has no OpenSSL, so it uses a shared connection token instead of a Migration Token.")
        token = runner.connection_token or random_tokens.token_hex(32)
        ctx.redactor.add(token)
        site.save_connection_token(token)
        LocalSystem.write_private_file(ctx.p.connection_token_file, token)
        ctx.st.update({"authorized": True, "auth_scheme": "connection-token"})
        ctx.info("Saved a new connection token on your original site.")
        return
    if page.managed_by_file:
        raise SourceStepFailed("The source host manages Reprint access itself (public-keys.php or secret.php), so the settings screen cannot authorize this server.", code="HOST_MANAGED")
    raise SourceStepFailed("The Tools → Reprint Server screen on the source did not show an authorization form.", code="NO_AUTH_FORM")


def verify_authorized(ctx: Context, runner: ReprintRunner) -> tuple[bool, str]:
    """Run preflight to see whether the source now accepts this server."""
    result = runner.run([*runner.base_args("preflight"), *[]], stage=ctx.current_stage, secret_args=runner.credential_args())
    if result.exit_code == 0:
        return True, ""
    return False, result.error or "the source did not answer"


def numbered(steps: list[str]) -> str:
    """Number the steps; lines starting with two spaces are notes to the step above."""
    lines, number = [], 0
    for step in steps:
        if step.startswith("  "):
            lines.append("   " + step.strip())
        else:
            number += 1
            lines.append(f"{number}. {step}")
    return "\n".join(lines)


def manual_fallback(ctx: Context, reason: str) -> None:
    """Show the Migration Token and click-by-click steps, then wait for the person."""
    runner = reprint_runner(ctx)
    ctx.emit(Status.WARNING, reason)
    site_url = ctx.st.get("source_url")
    admin = site_url.rstrip("/") + "/wp-admin/"
    _, public_key = ensure_key(ctx, runner)
    instructions = [
        f"Open {admin} in your browser and log in as an administrator.",
        "In the left menu choose Plugins → Add New Plugin (Add New on older sites).",
        "Type Reprint in the search box. On the Reprint plugin by WordPress Contributors, click Install Now, then Activate.",
        "  If the site does not allow installing plugins, ask your host or developer to install the Reprint plugin, then continue below.",
        "In the left menu choose Tools → Reprint Server.",
        "Under \"Authorize a client to copy this site\", click into the Migration Token box and paste the token shown below.",
        "Click Authorize client. The page should then say \"Client authorized\".",
        "If the screen shows a Connection token box instead: click Generate new token, then Save connection token, then click the eye icon to show it and copy it. You will paste it here.",
    ]
    ctx.emit(
        Status.ACTION_REQUIRED,
        "Please finish these steps on your original site yourself:",
        action_required=numbered(instructions),
        display_token=public_key,
    )
    for attempt in range(1, 6):
        try:
            answer = ctx.prompter.ask_secret(
                SecretQuestion(
                    "manual_done",
                    "Press Enter when the page says \"Client authorized\". If it asked for a connection token, paste that token and press Enter (it is not shown).",
                )
            )
        except NoAnswerAvailable as error:
            raise AuthorizationNeeded(
                "Your original site has to authorize this server before the copy can start.",
                "Follow the steps above, then run the tool again; it continues from here.",
            ) from error
        answer = (answer or "").strip()
        if answer:
            ctx.redactor.add(answer)
            LocalSystem.write_private_file(ctx.p.connection_token_file, answer)
            runner.connection_token = answer
        ok, error_text = verify_authorized(ctx, runner)
        if ok:
            ctx.st.update({"authorized": True, "manual_source_steps": True, "auth_scheme": "connection-token" if answer else "key"})
            ctx.info("Your original site now accepts this server.")
            return
        ctx.warn(f"Your original site does not accept this server yet ({error_text}). Check that the plugin is active and that you clicked Authorize client.")
    raise AuthorizationNeeded(
        "Your original site still does not accept this server.",
        "Check the steps above in the browser, then run the tool again; it continues from here.",
    )

"""Importing the database: fitting the dump to this server, and help when it fails."""

from __future__ import annotations

import getpass
import json
import os
import socket
from pathlib import Path

from wpmigrate.engine import destination as dest
from wpmigrate.engine import sqldump
from wpmigrate.engine.context import Context
from wpmigrate.engine.errors import DestinationFailed
from wpmigrate.engine.prompts import Choice, ChoiceQuestion, NoAnswerAvailable, TextQuestion
from wpmigrate.engine.reprint import ReprintResult, ReprintRunner
from wpmigrate.engine.system import LocalSystem


def _database(ctx: Context) -> dict:
    from wpmigrate.engine.stages_destination import db_password

    database = ctx.st.get("dest_db")
    return {"host": database["host"], "name": database["name"], "user": database["user"], "password": db_password(ctx)}


def editable_copy(ctx: Context) -> Path:
    """Where the person can read and fix the database file (private folder)."""
    return ctx.p.root / "database-to-fix.sql"


def deferred_file(ctx: Context) -> Path:
    return ctx.p.root / "database-after-import.json"


def server_support(ctx: Context) -> sqldump.ServerSupport | None:
    task = dest.database_task(ctx.system, ctx.st.get("php_path"), action="support", **_database(ctx))
    if not task.ok:
        ctx.log(f"could not list the database server's collations ({task.error}); leaving them as they are")
        return None
    return sqldump.ServerSupport.from_rows(task.data.get("collations") or [], str(task.data.get("version") or ""))


def describe_fixes(report: sqldump.FixReport, user: str) -> list[str]:
    """Plain sentences about what was changed, for the person."""
    lines = []
    if report.collations or report.charsets:
        pairs = {}
        for counter in (report.collations, report.charsets):
            for pair, count in counter.items():
                pairs[pair] = pairs.get(pair, 0) + count
        shown = ", ".join(pair.replace(" -> ", " → ") for pair in list(pairs)[:4]) + (" and more" if len(pairs) > 4 else "")
        lines.append(f"Changed collations and character sets this database server does not have to the closest ones it has ({shown}).")
    if report.database_statements:
        count = len(report.database_statements)
        lines.append(f"Left out {count} statement{'s' if count != 1 else ''} that would create or switch to another database ({', '.join(sorted(set(report.database_statements)))}); everything goes into the database you chose.")
    if report.definers:
        lines.append(f"Made {report.definers} view{'s' if report.definers != 1 else ''}, trigger{'s' if report.definers != 1 else ''} or routine{'s' if report.definers != 1 else ''} belong to the database user {user} (they named a user that does not exist here).")
    if report.admin_settings:
        lines.append(f"Left out {report.admin_settings} replication setting{'s' if report.admin_settings != 1 else ''} (SQL_LOG_BIN, GTID_PURGED) that only the server's administrator may change.")
    if report.deferred:
        lines.append(f"{report.deferred} trigger{'s' if report.deferred != 1 else ''} or routine{'s' if report.deferred != 1 else ''} will be added after the tables are in.")
    return lines


def _forget_position(ctx: Context) -> None:
    """Make the next import start at the top of the file."""
    task = dest.database_task(ctx.system, ctx.st.get("php_path"), action="forget_position", prefix=sqldump.POSITION_TABLE_PREFIX, **_database(ctx))
    if not task.ok:
        raise DestinationFailed(
            f"Could not reset the import in the database: {task.error}",
            f"Check that the database user may drop tables, then run the tool again. Details are in {ctx.p.log_file}.",
        )


def _rewrite_dump(ctx: Context, source: Path, *, preamble: str | None) -> sqldump.FixReport:
    """Write the fixed version of ``source`` as the file the import reads."""
    support = server_support(ctx)
    target = ctx.p.sql_dump.with_name("db.sql.fixing")
    report = sqldump.prepare_dump(source, target, support, deferred_file=deferred_file(ctx), preamble=preamble)
    os.chmod(target, 0o600)
    os.replace(target, ctx.p.sql_dump)
    ctx.log(f"prepared the database file from {source}: {json.dumps(report.as_dict())}")
    for name in sorted(report.unknown):
        ctx.log(f"no stand-in for {name} on this server")
    return report


def prepare(ctx: Context) -> None:
    """Fix the downloaded dump for this server once, before the first import."""
    state = ctx.st
    if state.get("db_prepared") or not ctx.p.sql_dump.exists():
        return
    with ctx.timed("preparing the database"):
        ctx.info("Checking the database file against this server...")
        report = _rewrite_dump(ctx, ctx.p.sql_dump, preamble=None)
        # The import starts from the top of the changed file.
        _forget_position(ctx)
    state.set("db_prepared", report.as_dict())
    lines = describe_fixes(report, state.get("dest_db")["user"])
    if lines:
        ctx.note("I adjusted the database so it fits this server:\n" + "\n".join(f"• {line}" for line in lines))
    else:
        ctx.info("The database file fits this server as it is.")


def use_fixed_copy(ctx: Context, path: Path) -> None:
    """Import ``path`` (a dump the person fixed or supplied) instead of the download."""
    if not path.is_file() or path.stat().st_size == 0:
        raise DestinationFailed(f"There is no database file at {path}.", "Check the path and run the tool again.")
    setup = ctx.p.reprint_state / "db-session-setup.sql"
    preamble = setup.read_text(encoding="utf-8", errors="replace") if setup.exists() else None
    ctx.info(f"Reading {path}...")
    report = _rewrite_dump(ctx, path, preamble=preamble)
    if report.statements == 0:
        raise DestinationFailed(f"{path} does not contain any SQL statements.", "Check that it is the database file, then run the tool again.")
    _forget_position(ctx)
    # The import changes addresses only in rows written the way the download
    # writes them, so the deploy stage changes the rest afterwards.
    ctx.st.update({"db_source_file": str(path), "db_prepared": report.as_dict(), "db_address_from_file": True, "db_file_address_done": False})
    lines = describe_fixes(report, ctx.st.get("dest_db")["user"])
    if lines:
        ctx.note("I adjusted your file so it fits this server:\n" + "\n".join(f"• {line}" for line in lines))


def run_deferred(ctx: Context) -> None:
    """Add the triggers and routines that could not go through the import."""
    file = deferred_file(ctx)
    if not file.exists() or ctx.st.get("db_deferred_done"):
        return
    statements = json.loads(file.read_text(encoding="utf-8"))
    task = dest.database_task(ctx.system, ctx.st.get("php_path"), action="run", statements=statements, **_database(ctx))
    if not task.ok:
        index = task.data.get("index")
        statement = statements[index][:300] if isinstance(index, int) and index < len(statements) else ""
        ctx.log(f"trigger/routine failed: {task.error} | {statement}")
        ctx.warn(
            f"{len(statements) - int(task.data.get('done') or 0)} of {len(statements)} trigger(s) or routine(s) could not be added ({task.error}). "
            f"The site's tables are all in. They are listed in {file}, so you can add them in phpMyAdmin."
        )
        ctx.st.set("db_deferred_done", True)
        return
    ctx.info(f"Added {len(statements)} trigger(s) or routine(s).")
    ctx.st.set("db_deferred_done", True)
    file.unlink()


# -- when the import fails --------------------------------------------------------

def diagnose(ctx: Context, error: str) -> sqldump.Diagnosis:
    position = dest.database_task(ctx.system, ctx.st.get("php_path"), action="position", prefix=sqldump.POSITION_TABLE_PREFIX, **_database(ctx))
    offset = position.data.get("offset") if position.ok else None
    diagnosis = sqldump.locate_failure(ctx.p.sql_dump, offset, error)
    ctx.log(f"database import failed at offset {offset}: {error}")
    return diagnosis


def _download_command(path: Path) -> str:
    try:
        user = getpass.getuser()
    except Exception:  # noqa: BLE001 - only used for a hint
        user = "you"
    host = socket.getfqdn()
    if not host or host.startswith("localhost"):
        host = socket.gethostname() or "this-server"
    return f"scp {user}@{host}:{path} ."


def explain_failure(ctx: Context, diagnosis: sqldump.Diagnosis, copy: Path, *, earlier: bool = False) -> str:
    """The note shown when the import fails (``earlier``: on the last run)."""
    lines = ["Last time, the database could not be imported." if earlier else "The database could not be imported.", ""]
    said = " ".join(diagnosis.message.split())
    lines.append(f"What the database server said: {said[:300]}")
    lines.append(f"What it means: {diagnosis.cause}")
    if diagnosis.line:
        where = f"line {diagnosis.line:,} of {copy}" + (f" (table {diagnosis.table})" if diagnosis.table else "")
        lines.append(f"Where: {where}")
        for number, text in diagnosis.excerpt:
            pointer = "▶" if number == diagnosis.line else " "
            lines.append(f"  {pointer} {number:>8} | {text}")
    lines.append(f"How to fix it: {diagnosis.fix}")
    lines.append("")
    size = dest.human_size(copy.stat().st_size) if copy.exists() else ""
    lines.append(f"I saved the database as a file you can fix ({size}, with my automatic fixes already in it): {copy}")
    lines.append("Edit it here on the server:")
    lines.append(f"  $ nano +{diagnosis.line or 1} {copy}")
    lines.append("Or download it to your computer (run this there; use the address you connect to by SSH):")
    lines.append(f"  $ {_download_command(copy)}")
    lines.append("Upload the fixed file anywhere on this server (or fix it in place), then choose to import it. A .sql or .sql.gz file works, also one exported with phpMyAdmin or mysqldump.")
    return "\n".join(lines)


def _can_ask(ctx: Context) -> bool:
    prompter = ctx.prompter
    terminal = getattr(prompter, "t", None)
    return bool(getattr(prompter, "interactive", True)) and not getattr(terminal, "detached", False)


def _has_answer(ctx: Context, key: str) -> bool:
    check = getattr(ctx.prompter, "has_answer", None)
    return bool(check and check(key))


def show_failure(ctx: Context, diagnosis: sqldump.Diagnosis, *, first_time: bool) -> Path:
    """Save the file to fix and explain the problem. Returns the file's path."""
    copy = editable_copy(ctx)
    if first_time or not copy.exists():
        sqldump.write_plain_copy(ctx.p.sql_dump, copy)
        os.chmod(copy, 0o600)
    ctx.note(explain_failure(ctx, diagnosis, copy, earlier=not first_time))
    return copy


def ask_after_failure(ctx: Context, diagnosis: sqldump.Diagnosis, *, first_time: bool) -> Path | None:
    """Show what went wrong and ask what to do. Returns a file to import, or None to retry."""
    copy = show_failure(ctx, diagnosis, first_time=first_time)
    stop = DestinationFailed(
        f"The database could not be imported: {' '.join(diagnosis.message.split())[:200]}",
        f"Fix {copy}" + (f" around line {diagnosis.line:,}" if diagnosis.line else "") + ", then run the tool again and choose to import it "
        "(or give it with --db-file). Everything else is kept, so it continues from here.",
        code="DB_IMPORT",
    )
    if not (_can_ask(ctx) or _has_answer(ctx, "db_import_failed")):
        raise stop
    try:
        choice = ctx.prompter.ask_choice(ChoiceQuestion("db_import_failed", "What would you like to do?", [
            Choice("file", "Import a fixed copy of the database (I will ask where it is)."),
            Choice("retry", "Try the same import again (for example after a change in your hosting panel)."),
            Choice("stop", "Stop here for now. Run me again when the file is fixed; I continue from here."),
        ], default="file"))
    except NoAnswerAvailable:
        raise stop from None
    if choice == "stop":
        raise stop
    if choice == "retry":
        return None
    for _ in range(3):
        answer = ctx.prompter.ask_text(TextQuestion("db_fixed_file", "Where is the fixed database file?", default=str(copy))).strip()
        path = Path(os.path.expanduser(answer or str(copy)))
        if not path.is_absolute():
            path = ctx.options.start_dir / path
        if path.is_file() and path.stat().st_size > 0:
            return path
        ctx.warn(f"There is no database file at {path}. Give the full path, for example {copy}.")
        if _has_answer(ctx, "db_fixed_file"):
            break
    raise stop


def is_already_done(result: ReprintResult) -> bool:
    return "already completed" in (result.error or "")


def import_database(ctx: Context, run_import) -> None:
    """Run the import until it works, helping the person when it fails.

    ``run_import`` runs the importer once and returns its result.
    """
    state = ctx.st
    given = ctx.options.db_file
    problem = state.get("db_import_problem")
    if given and (state.get("db_source_file") != str(given) or problem):
        use_fixed_copy(ctx, Path(given))
        problem = None
    else:
        prepare(ctx)
    if problem:
        # The last run stopped at an import error: show it again and ask
        # first, because importing the same file again would fail the same way.
        diagnosis = sqldump.Diagnosis(**{**problem, "excerpt": [tuple(item) for item in problem.get("excerpt", [])]})
        replacement = ask_after_failure(ctx, diagnosis, first_time=False)
        if replacement is not None:
            use_fixed_copy(ctx, replacement)
    tried: set[str] = set()
    while True:
        result: ReprintResult = run_import()
        if result.exit_code == 0 or is_already_done(result):
            break
        error = result.error or (result.stderr_tail[-1:] or ["no details"])[0]
        diagnosis = diagnose(ctx, error)
        state.set("db_import_problem", {
            "message": diagnosis.message, "cause": diagnosis.cause, "fix": diagnosis.fix, "line": diagnosis.line,
            "excerpt": [list(item) for item in diagnosis.excerpt], "table": diagnosis.table,
        })
        source = state.get("db_source_file") or "download"
        if _has_answer(ctx, "db_import_failed") and source in tried:
            # An answer given as an option would only repeat the same failure.
            copy = show_failure(ctx, diagnosis, first_time=True)
            raise DestinationFailed(
                f"The database could not be imported: {' '.join(diagnosis.message.split())[:200]}",
                f"Fix {copy} around line {diagnosis.line or 1:,}, then run the tool again with --db-file pointing to the fixed file.",
                code="DB_IMPORT",
            )
        tried.add(source)
        replacement = ask_after_failure(ctx, diagnosis, first_time=True)
        if replacement is not None:
            use_fixed_copy(ctx, replacement)
    state.set("db_import_problem", None)
    run_deferred(ctx)
    copy = editable_copy(ctx)
    if copy.exists():
        LocalSystem.remove(copy)

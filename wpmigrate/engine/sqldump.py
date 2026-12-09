"""Making a database dump fit the destination server before it is imported.

The transfer engine writes the dump as ordinary SQL in "groups": each group is
followed by a marker comment that holds a resume cursor. This module reads
such a dump (or a plain dump from another tool, such as one the person fixed
by hand), and writes a copy in which

* collations and character sets the destination does not know are replaced
  by the closest ones it does know (``utf8mb4_0900_ai_ci`` from MySQL 8 on
  MariaDB, for example),
* ``CREATE DATABASE``, ``ALTER DATABASE``, ``DROP DATABASE`` and ``USE``
  statements are left out, because the copy goes into the database that was
  chosen, under that name, whatever the dump says,
* ``DEFINER=user@host`` in views, triggers, routines and events becomes
  ``DEFINER=CURRENT_USER``, the destination database user. Creating an object
  for another user needs privileges a hosting account does not have.

Rows (INSERT, UPDATE and so on) are never changed. Only statements that
define things are looked at, and only outside quoted text.

It also finds the statement and line behind an import error, and turns MySQL's
message into a plain explanation.
"""

from __future__ import annotations

import base64
import gzip
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Iterator

# Written by the transfer engine after each group; the cursor follows it.
GROUP_MARKER = "-- REPRINT SQL GROUP 82d10e87-ec1b-4aa2-a522-963dc82b6bb1 "
# A cursor for groups made here. "next_table" tells the importer that a
# stopped group can always be repeated from its start.
NEW_GROUP_CURSOR = base64.b64encode(json.dumps({"state": "next_table"}).encode()).decode()
# Plain dumps are cut into groups of about this size (statements stay whole).
GROUP_BYTES = 1_000_000
# The importer keeps its resume position in tables that start with this.
POSITION_TABLE_PREFIX = "__reprint_db_pull_progress_"

ENCODING = {"encoding": "utf-8", "errors": "surrogateescape", "newline": ""}


# -- what the destination server supports ---------------------------------------

# Preferred stand-ins for collations a server does not have, best first. They
# are tried with the collation's own character set in place of "{cs}".
_INSENSITIVE = ("{cs}_unicode_520_ci", "{cs}_unicode_ci", "{cs}_general_ci")
_SENSITIVE = ("{cs}_bin",)


@dataclass
class ServerSupport:
    """Collations and character sets the destination database server knows."""

    collations: set[str]
    charsets: dict[str, str]  # character set -> its default collation
    version: str = ""

    @classmethod
    def from_rows(cls, collations: list[list[str]], version: str = "") -> "ServerSupport":
        """From ``SHOW COLLATION`` rows: (Collation, Charset, Default)."""
        names: set[str] = set()
        charsets: dict[str, str] = {}
        for row in collations:
            name, charset = str(row[0]).lower(), str(row[1]).lower()
            names.add(name)
            if len(row) > 2 and str(row[2]).strip().lower() == "yes":
                charsets[charset] = name
            else:
                charsets.setdefault(charset, "")
        return cls(names, charsets, version)

    def charset_of(self, collation: str) -> str | None:
        """The character set a collation name belongs to (the longest known prefix)."""
        collation = collation.lower()
        known = set(self.charsets) | {"utf8mb3", "utf8mb4", "utf8", "latin1", "ascii", "binary"}
        best = None
        for charset in known:
            if collation == charset or collation.startswith(charset + "_"):
                if best is None or len(charset) > len(best):
                    best = charset
        return best

    def charset(self, name: str) -> str | None:
        """A character set this server knows for ``name``; None when there is none."""
        lowered = name.lower()
        if lowered in self.charsets:
            return name
        if lowered == "utf8mb3" and "utf8" in self.charsets:
            return "utf8"
        if lowered == "utf8" and "utf8mb3" in self.charsets:
            return "utf8mb3"
        return None

    def collation(self, name: str) -> str | None:
        """A collation this server knows for ``name``; None when there is none."""
        lowered = name.lower()
        if lowered in self.collations:
            return name
        charset = self.charset_of(lowered)
        if charset is None:
            return None
        rest = lowered[len(charset):]
        target = self.charset(charset)
        if target is None:
            return None
        target = target.lower()
        if target != charset and target + rest in self.collations:
            return target + rest  # utf8mb3_general_ci -> utf8_general_ci
        # _cs, _as_cs and _bin compare exactly; everything else ignores case.
        sensitive = rest.endswith("_bin") or rest.endswith("_cs")
        for pattern in (_SENSITIVE if sensitive else _INSENSITIVE):
            candidate = pattern.format(cs=target)
            if candidate in self.collations:
                return candidate
        default = self.charsets.get(target)
        return default or None


# -- reading statements ---------------------------------------------------------

_QUOTED = {
    "'": re.compile(r"'(?:[^'\\]|\\.|'')*'", re.S),
    '"': re.compile(r'"(?:[^"\\]|\\.|"")*"', re.S),
    "`": re.compile(r"`(?:[^`]|``)*`", re.S),
}
# The rest of a quoted text that began on an earlier line.
_QUOTED_REST = {
    "'": re.compile(r"(?:[^'\\]|\\.|'')*'", re.S),
    '"': re.compile(r'(?:[^"\\]|\\.|"")*"', re.S),
    "`": re.compile(r"(?:[^`]|``)*`", re.S),
}
_DELIMITER_LINE = re.compile(r"^\s*DELIMITER\s+(\S+)\s*$", re.I)


@dataclass
class Statement:
    sql: str  # without its delimiter
    line: int  # line its first code is on (1-based, counting from the start of the text read)
    delimiter: str = ";"
    first_line: int = 0  # line that sql[0] is on


@dataclass
class Marker:
    line_text: str  # the whole marker line, newline included
    line: int


@dataclass
class Trailing:
    text: str  # comments or blank lines with no statement after them


class StatementReader:
    """Splits SQL text into statements, keeping group markers apart.

    Understands quoted text and identifiers, ``--``/``#``/``/* */`` comments,
    MySQL's executable ``/*! ... */`` comments and the ``DELIMITER`` command of
    the mysql client (so dumps with triggers and routines can be read).
    """

    def __init__(self, handle: IO[str]) -> None:
        self.handle = handle
        self.delimiters_seen = 0

    def __iter__(self) -> Iterator[Statement | Marker | Trailing]:
        delimiter = ";"
        buffer: list[str] = []
        has_code = False
        start_line = 0
        buffer_line = 1
        quote: str | None = None
        in_comment = False
        line_number = 0
        for line in self.handle:
            line_number += 1
            if quote is None and not in_comment and not has_code:
                if line.startswith(GROUP_MARKER):
                    if buffer:
                        yield Trailing("".join(buffer))
                        buffer = []
                    yield Marker(line, line_number)
                    continue
                match = _DELIMITER_LINE.match(line)
                if match:
                    delimiter = match.group(1)
                    self.delimiters_seen += 1
                    if buffer:
                        yield Trailing("".join(buffer))
                        buffer = []
                    continue
            position = 0
            length = len(line)
            while position < length:
                if in_comment:
                    end = line.find("*/", position)
                    if end < 0:
                        position = length
                        break
                    position = end + 2
                    in_comment = False
                    continue
                if quote is not None:
                    match = _QUOTED_REST[quote].match(line, position)
                    if not match:
                        position = length
                        break
                    position = match.end()
                    quote = None
                    continue
                # Find the next character that matters.
                next_position = _next_special(line, position, delimiter)
                if next_position < 0:
                    if line[position:].strip():
                        if not has_code:
                            has_code, start_line = True, line_number
                    position = length
                    break
                if line[position:next_position].strip() and not has_code:
                    has_code, start_line = True, line_number
                char = line[next_position]
                if line.startswith(delimiter, next_position):
                    if not buffer:
                        buffer_line = line_number
                    if has_code:
                        buffer.append(line[:next_position])
                        yield Statement("".join(buffer), start_line, delimiter, buffer_line)
                    elif buffer or line[:next_position].strip():
                        yield Trailing("".join(buffer) + line[:next_position])
                    buffer, has_code = [], False
                    line = line[next_position + len(delimiter):]
                    length = len(line)
                    position = 0
                    if not line.strip():
                        line = ""
                        length = 0
                    continue
                if char in _QUOTED:
                    if not has_code:
                        has_code, start_line = True, line_number
                    match = _QUOTED[char].match(line, next_position)
                    if match:
                        position = match.end()
                    else:
                        quote = char
                        position = length
                    continue
                if char == "/":  # "/*" but not "/*!"
                    in_comment = True
                    position = next_position + 2
                    continue
                # "--" or "#": the rest of the line is a comment.
                position = length
            if line:
                if not buffer:
                    buffer_line = line_number
                buffer.append(line)
        if buffer:
            text = "".join(buffer)
            if has_code:
                yield Statement(text, start_line, delimiter, buffer_line)
            elif text:
                yield Trailing(text)


_SPECIAL_CACHE: dict[str, re.Pattern[str]] = {}


def _next_special(line: str, start: int, delimiter: str) -> int:
    pattern = _SPECIAL_CACHE.get(delimiter)
    if pattern is None:
        pattern = re.compile(r"['\"`#]|--(?=[ \t\r\n]|$)|/\*(?!!)|" + re.escape(delimiter))
        _SPECIAL_CACHE[delimiter] = pattern
    match = pattern.search(line, start)
    return match.start() if match else -1


# -- looking at one statement ---------------------------------------------------

_LEADING = re.compile(r"\s+|--[^\n]*(?:\n|$)|#[^\n]*(?:\n|$)|/\*(?!!).*?\*/", re.S)
_VERSIONED = re.compile(r"/\*!\d*\s*")
_WORD = re.compile(r"[A-Za-z_]+")


def leading_words(sql: str, count: int = 3) -> list[str]:
    """The first keywords of a statement, upper case, skipping comments.

    Words inside executable comments (``/*!40000 DROP DATABASE ...*/``) count.
    """
    words: list[str] = []
    position = 0
    length = len(sql)
    while position < length and len(words) < count:
        match = _LEADING.match(sql, position)
        if match:
            position = match.end()
            continue
        match = _VERSIONED.match(sql, position)
        if match:
            position = match.end()
            continue
        if sql.startswith("*/", position):
            position += 2
            continue
        match = _WORD.match(sql, position)
        if not match:
            break
        words.append(match.group(0).upper())
        position = match.end()
    return words


_DATA = {"INSERT", "REPLACE", "UPDATE", "DELETE", "DO", "SELECT", "LOAD", "CALL", "HANDLER"}
_DATABASE_WORDS = {"DATABASE", "SCHEMA"}


def is_database_statement(words: list[str]) -> bool:
    """CREATE/ALTER/DROP DATABASE and USE: they name a database of their own."""
    if not words:
        return False
    if words[0] == "USE":
        return True
    return words[0] in ("CREATE", "ALTER", "DROP") and len(words) > 1 and words[1] in _DATABASE_WORDS


_PROGRAM_WORDS = {"VIEW", "TRIGGER", "PROCEDURE", "FUNCTION", "EVENT"}


def defines_program(sql: str, words: list[str]) -> bool:
    """A view, trigger, routine or event, which can carry a DEFINER."""
    if not words or words[0] not in ("CREATE", "ALTER"):
        return False
    head = sql[:4000].upper()
    return any(re.search(r"\b" + word + r"\b", head) for word in _PROGRAM_WORDS)


_IDENT = r"(?:`(?:[^`]|``)*`|'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"|[\w.$-]+)"
_HOST = r"(?:`(?:[^`]|``)*`|'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"|[\w.%$:-]+)"
_DEFINER = re.compile(r"\bDEFINER\s*=\s*(" + _IDENT + r"(?:\s*@\s*" + _HOST + r")?(?:\s*\(\s*\))?)", re.I)


def replace_definers(sql: str) -> tuple[str, int]:
    """``DEFINER=`x`@`y``` -> ``DEFINER=CURRENT_USER``. Returns the new text and the count."""
    changed = 0

    def fix(match: re.Match[str]) -> str:
        nonlocal changed
        if re.fullmatch(r"CURRENT_USER(?:\s*\(\s*\))?", match.group(1), re.I):
            return match.group(0)
        changed += 1
        return "DEFINER=CURRENT_USER"

    return _DEFINER.sub(fix, sql), changed


# Collation and character set clauses, applied to text outside quotes.
_COLLATE = re.compile(r"(\bCOLLATE\b\s*=?\s*)([A-Za-z0-9_]+)", re.I)
_CHARSET = re.compile(r"(\b(?:CHARSET|CHARACTER\s+SET)\b\s*=?\s*)([A-Za-z0-9_]+)", re.I)
_NAMES = re.compile(r"(\bNAMES\s+)([A-Za-z0-9_]+)", re.I)
_COLLATION_VARIABLE = re.compile(r"(\bcollation_(?:connection|server|database)\s*=\s*)([A-Za-z0-9_]+)", re.I)
_CHARSET_VARIABLE = re.compile(r"(\bcharacter_set_(?:client|results|connection|server|database)\s*=\s*)([A-Za-z0-9_]+)", re.I)
_INTRODUCER = re.compile(r"(?<![\w$])_([A-Za-z0-9]+)(\s*)$")
_ANY_QUOTED = re.compile(r"'(?:[^'\\]|\\.|'')*'|\"(?:[^\"\\]|\\.|\"\")*\"|`(?:[^`]|``)*`", re.S)
_HINT = re.compile(r"COLLAT|CHARSET|CHARACTER|NAMES|_[A-Za-z0-9]+\s*$", re.I)


@dataclass
class FixReport:
    collations: Counter = field(default_factory=Counter)  # "old -> new" -> times
    charsets: Counter = field(default_factory=Counter)
    unknown: set = field(default_factory=set)  # collations/charsets with no stand-in
    database_statements: list = field(default_factory=list)  # first words of each one removed
    definers: int = 0
    admin_settings: int = 0  # SET @@SQL_LOG_BIN / GTID_PURGED left out
    deferred: int = 0  # statements run after the import (triggers and routines with DELIMITER)
    statements: int = 0
    groups: int = 0

    @property
    def changed(self) -> bool:
        return bool(self.collations or self.charsets or self.database_statements or self.definers or self.deferred or self.admin_settings)

    def as_dict(self) -> dict:
        return {
            "collations": dict(self.collations), "charsets": dict(self.charsets), "unknown": sorted(self.unknown),
            "database_statements": len(self.database_statements), "definers": self.definers, "admin_settings": self.admin_settings, "deferred": self.deferred,
            "statements": self.statements,
        }


def _fix_names(text: str, support: ServerSupport, report: FixReport) -> str:
    def collation(match: re.Match[str]) -> str:
        name = match.group(2)
        if name.upper() in ("DEFAULT", "BINARY"):
            return match.group(0)
        better = support.collation(name)
        if better is None:
            report.unknown.add(name)
            return match.group(0)
        if better.lower() != name.lower():
            report.collations[f"{name} -> {better}"] += 1
            return match.group(1) + better
        return match.group(0)

    def charset(match: re.Match[str]) -> str:
        name = match.group(2)
        if name.upper() in ("DEFAULT", "BINARY"):
            return match.group(0)
        better = support.charset(name)
        if better is None:
            report.unknown.add(name)
            return match.group(0)
        if better.lower() != name.lower():
            report.charsets[f"{name} -> {better}"] += 1
            return match.group(1) + better
        return match.group(0)

    text = _COLLATE.sub(collation, text)
    text = _COLLATION_VARIABLE.sub(collation, text)
    text = _CHARSET.sub(charset, text)
    text = _NAMES.sub(charset, text)
    text = _CHARSET_VARIABLE.sub(charset, text)

    def introducer(match: re.Match[str]) -> str:
        name = match.group(1)
        if name.lower() not in ("utf8mb3", "utf8"):
            return match.group(0)
        better = support.charset(name)
        if better is None or better.lower() == name.lower():
            return match.group(0)
        report.charsets[f"{name} -> {better}"] += 1
        return "_" + better + match.group(2)

    return _INTRODUCER.sub(introducer, text)


def fix_names_outside_quotes(sql: str, support: ServerSupport, report: FixReport) -> str:
    """Fix collation and character set names, leaving quoted text alone."""
    if not _HINT.search(sql):
        return sql
    parts: list[str] = []
    position = 0
    for match in _ANY_QUOTED.finditer(sql):
        parts.append(_fix_names(sql[position:match.start()], support, report))
        parts.append(match.group(0))
        position = match.end()
    parts.append(_fix_names(sql[position:], support, report))
    return "".join(parts)


_VERSION_DIGITS = re.compile(r"\d*")


def unwrap_versioned(sql: str) -> str | None:
    """``/*!40101 SET NAMES utf8 */`` -> ``SET NAMES utf8``, for statements made only of such comments.

    The importer skips a statement that is entirely inside executable
    comments, as mysqldump writes its settings and views. Parts meant for
    MySQL 8.0 and later (``/*!80016 ...*/``) are left out, as an older server
    would. Returns None when the statement has code outside such comments.
    """
    parts: list[str] = []
    position, length = 0, len(sql)
    found = False
    while position < length:
        match = _LEADING.match(sql, position)
        if match:
            position = match.end()
            continue
        if not sql.startswith("/*!", position):
            return None
        version = _VERSION_DIGITS.match(sql, position + 3)
        digits = version.group(0)
        cursor = version.end()
        start = cursor
        while True:
            next_quote = min((index for index in (sql.find(q, cursor) for q in "'\"`") if index >= 0), default=-1)
            end = sql.find("*/", cursor)
            if end < 0:
                return None
            if 0 <= next_quote < end:
                quoted = _QUOTED[sql[next_quote]].match(sql, next_quote)
                if not quoted:
                    return None
                cursor = quoted.end()
                continue
            break
        if not digits or int(digits[:5]) < 80000:
            parts.append(sql[start:end].strip())
        found = True
        position = end + 2
    if not found:
        return None
    return " ".join(part for part in parts if part)


_ADMIN_SETTING = re.compile(r"@@(?:GLOBAL\.|SESSION\.)?(?:GTID_PURGED|SQL_LOG_BIN)\b", re.I)


def fix_statement(sql: str, support: ServerSupport | None, report: FixReport) -> str | None:
    """The statement as it should be imported here, or None to leave it out."""
    words = leading_words(sql)
    if words and words[0] in _DATA:
        return sql
    if is_database_statement(words):
        report.database_statements.append(" ".join(words[:2]))
        return None
    if words and words[0] == "SET" and _ADMIN_SETTING.search(sql):
        # Replication settings in mysqldump files; only an administrator may set them.
        report.admin_settings += 1
        return None
    if len(words) > 1 and words[0] in ("LOCK", "UNLOCK") and words[1] == "TABLES":
        # Table locks from a plain dump would stop the importer from saving
        # its own progress; the import does not need them.
        return None
    if defines_program(sql, words):
        sql, count = replace_definers(sql)
        report.definers += count
    if support is not None:
        sql = fix_names_outside_quotes(sql, support, report)
    return sql


# Groups that contain none of these cannot need a change (a fast path for
# rows). The transfer engine writes table definitions as the server shows
# them, with keywords in capitals, so ordinary text in rows rarely matches.
_HINT_WORDS = ("SQL_LOG_BIN", "GTID_PURGED", "COLLATE", "CHARSET", "CHARACTER SET", "DEFINER", "DATABASE", "SCHEMA", "NAMES", "DELIMITER", "collation_", "character_set_", "_utf8")
_USE_LINE = re.compile(r"^\s*(?:/\*!\d*\s*)?USE\b", re.M)


def might_need_fix(group: str) -> bool:
    """False when a group certainly needs no change (plain substring tests are fast)."""
    if any(word in group for word in _HINT_WORDS):
        return True
    return "USE" in group and _USE_LINE.search(group) is not None


# -- writing a fixed dump -------------------------------------------------------

def open_dump(path: Path) -> IO[str]:
    """Open a dump for reading; .gz files are unpacked on the fly."""
    with open(path, "rb") as probe:
        magic = probe.read(2)
    if magic == b"\x1f\x8b":
        return gzip.open(path, "rt", **ENCODING)
    return open(path, "r", **ENCODING)


def has_group_markers(path: Path, *, look_at: int = 4_000_000) -> bool:
    """Whether the dump came from the transfer engine (it has group markers)."""
    with open_dump(path) as handle:
        seen = 0
        for line in handle:
            if line.startswith(GROUP_MARKER):
                return True
            seen += len(line)
            if seen > look_at:
                return False
    return False


def prepare_dump(
    source: Path,
    target: Path,
    support: ServerSupport | None,
    *,
    deferred_file: Path | None = None,
    preamble: str | None = None,
) -> FixReport:
    """Write a fixed copy of ``source`` to ``target`` in the importer's group format.

    A dump with group markers keeps its groups (a group left empty gets a
    statement that does nothing, because the importer needs one). A plain dump
    is cut into groups at statement boundaries, after ``preamble`` (session
    settings) when given. Statements that were written between ``DELIMITER``
    commands (triggers and routines with a body) cannot go through the
    importer; they are saved to ``deferred_file`` as a JSON list instead, to be
    run once the tables are in.
    """
    report = FixReport()
    grouped = has_group_markers(source)
    deferred: list[str] = []
    with open_dump(source) as handle, open(target, "w", **ENCODING) as out:
        if not grouped and preamble:
            out.write(preamble.rstrip("\n") + "\n" + GROUP_MARKER + NEW_GROUP_CURSOR + "\n")
            report.groups += 1
        if grouped:
            _copy_groups(handle, out, support, report, deferred)
        else:
            _write_groups(handle, out, support, report, deferred)
    if deferred_file is not None:
        if deferred:
            deferred_file.write_text(json.dumps(deferred), encoding="utf-8")
        elif deferred_file.exists():
            deferred_file.unlink()
    report.deferred = len(deferred)
    return report


def _fixed_items(items, support, report, deferred) -> Iterator[str]:
    """Fixed statement texts, each ending with ";\\n" (comments kept)."""
    for item in items:
        if isinstance(item, Trailing):
            continue
        report.statements += 1
        fixed = fix_statement(item.sql, support, report)
        if fixed is None:
            continue
        if item.delimiter != ";":
            # A trigger or routine body with ";" inside: run it after the import.
            deferred.append(fixed.strip())
            continue
        if "/*!" in fixed:
            unwrapped = unwrap_versioned(fixed)
            if unwrapped is not None:
                if not unwrapped:
                    continue
                fixed = unwrapped
        yield fixed.rstrip() + ";\n"


def _copy_groups(handle: IO[str], out: IO[str], support, report: FixReport, deferred: list[str]) -> None:
    pending: list[str] = []
    for line in handle:
        if not line.startswith(GROUP_MARKER):
            pending.append(line)
            continue
        group = "".join(pending)
        pending = []
        report.groups += 1
        if not might_need_fix(group):
            out.write(group)
            report.statements += 1
        else:
            from io import StringIO

            texts = list(_fixed_items(StatementReader(StringIO(group, newline="")), support, report, deferred))
            out.write("".join(texts) if texts else "DO 0;\n")
        out.write(line)
    if "".join(pending).strip():
        # Text after the last marker cannot be resumed; keep it as a group of its own.
        from io import StringIO

        texts = list(_fixed_items(StatementReader(StringIO("".join(pending), newline="")), support, report, deferred))
        if texts:
            out.write("".join(texts) + GROUP_MARKER + NEW_GROUP_CURSOR + "\n")
            report.groups += 1


def _write_groups(handle: IO[str], out: IO[str], support, report: FixReport, deferred: list[str]) -> None:
    size = 0
    open_group = False
    for text in _fixed_items(StatementReader(handle), support, report, deferred):
        out.write(text)
        size += len(text)
        open_group = True
        words = leading_words(text, 1)
        # Keep table definitions in groups of their own, and rows in groups of about GROUP_BYTES.
        if size >= GROUP_BYTES or not words or words[0] not in _DATA:
            out.write(GROUP_MARKER + NEW_GROUP_CURSOR + "\n")
            report.groups += 1
            size, open_group = 0, False
    if open_group:
        out.write(GROUP_MARKER + NEW_GROUP_CURSOR + "\n")
        report.groups += 1


def write_plain_copy(source: Path, target: Path) -> None:
    """A copy without group markers, for a person to read and edit."""
    with open_dump(source) as handle, open(target, "w", **ENCODING) as out:
        for line in handle:
            if not line.startswith(GROUP_MARKER):
                out.write(line)


# -- explaining an import error -------------------------------------------------

@dataclass
class Diagnosis:
    message: str  # the database server's own words
    cause: str  # what it means, in plain words
    fix: str  # what usually fixes it
    line: int | None = None  # in the plain copy (without group markers)
    excerpt: list[tuple[int, str]] = field(default_factory=list)  # (line, text) around it
    table: str | None = None


_MYSQL_PREFIX = re.compile(r"^.*?(?:The target database \w+ failed: |SQL execution error at statement \d+: )", re.S)


def database_message(error: str) -> str:
    """MySQL's own message out of the importer's error text."""
    text = _MYSQL_PREFIX.sub("", error or "").strip()
    return text.split(" | query=")[0].strip() or (error or "").strip()


_CAUSES: list[tuple[re.Pattern[str], str, str]] = [
    (re.compile(r"Unknown collation:? '?([\w]+)'?", re.I),
     "The database server here does not know the collation {0}. It probably comes from a newer MySQL or MariaDB version than this one.",
     "Replace {0} with a collation this server has, such as utf8mb4_unicode_520_ci or utf8mb4_unicode_ci."),
    (re.compile(r"Unknown character set:? '?([\w]+)'?", re.I),
     "The database server here does not know the character set {0}.",
     "Replace {0} with utf8mb4 (or utf8)."),
    (re.compile(r"(?:SUPER|SET_USER_ID|SET_ANY_DEFINER|ALLOW_NONEXISTENT_DEFINER)|definer", re.I),
     "A view, trigger or routine is set to belong to a database user that does not exist here, and only the server's administrator may create it for someone else.",
     "Change its DEFINER=... part to DEFINER=CURRENT_USER, or remove that part."),
    (re.compile(r"Access denied for user .* to database '([^']+)'", re.I),
     "The file tries to use the database {0}, but the database user here may only use the database you chose.",
     "Remove the CREATE DATABASE and USE lines from the file."),
    (re.compile(r"Specified key was too long; max key length is (\d+) bytes", re.I),
     "An index is longer than this older database server allows ({0} bytes).",
     "Shorten that index, for example change (191) or (250) after a column name to a smaller number, or ask your host for a newer MySQL or MariaDB."),
    (re.compile(r"Row size too large", re.I),
     "A table has more or wider columns than this server allows in one row.",
     "Add ROW_FORMAT=DYNAMIC to that CREATE TABLE statement, or change some VARCHAR columns to TEXT."),
    (re.compile(r"Unknown (?:storage engine|table engine) '?([\w]+)'?", re.I),
     "The table uses the storage engine {0}, which this server does not have.",
     "Change ENGINE={0} to ENGINE=InnoDB in that CREATE TABLE statement."),
    (re.compile(r"max_allowed_packet|server has gone away|Got a packet bigger", re.I),
     "One statement is bigger than this database server accepts in one go.",
     "Split that INSERT statement into smaller ones, or ask your host to raise max_allowed_packet."),
    (re.compile(r"Table '([^']+)' doesn't exist", re.I),
     "The statement uses the table {0}, which is not in the database (yet).",
     "If it is a view, move its CREATE VIEW to the end of the file; otherwise make sure the table is created before it is used."),
    (re.compile(r"Duplicate entry '([^']*)' for key", re.I),
     "Two rows have the same value ({0}) where the table allows only one.",
     "Remove the duplicate row, or check that the table is not filled twice."),
    (re.compile(r"Incorrect (?:datetime|date) value", re.I),
     "A date in the file is not valid for this server's settings (often 0000-00-00).",
     "Replace that date with a real one, or with NULL if the column allows it."),
    (re.compile(r"no complete statement", re.I),
     "A part of the file has no statement that can be run, only comments (or a statement without its closing semicolon).",
     "Make sure each statement there ends with a semicolon, or remove that part."),
    (re.compile(r"You have an error in your SQL syntax", re.I),
     "The database server cannot read a statement in the file. It may use something only another MySQL or MariaDB version understands, or the file was cut off or changed by mistake.",
     "Look at the statement around that line and correct it, or remove it if it is not needed."),
]


def explain(error: str) -> tuple[str, str]:
    """(what it means, what usually fixes it) for a database error message."""
    for pattern, cause, fix in _CAUSES:
        match = pattern.search(error)
        if match:
            values = match.groups() or ("",)
            return cause.format(*values), fix.format(*values)
    return ("The database server refused a statement in the file.",
            "Look at the statement around that line and correct it, or remove it if it is not needed.")


_QUOTED_IN_ERROR = re.compile(r"'([^']{2,200})'|`([^`]{1,200})`")
_NEAR = re.compile(r"near '(.{1,80}?)' at line (\d+)", re.S)
_AT_LINE = re.compile(r"at line (\d+)")
_TABLE_HEADER = re.compile(r"(?:CREATE\s+(?:TABLE|(?:\w+\s+)*VIEW)|INSERT\s+INTO|DROP\s+TABLE(?:\s+IF\s+EXISTS)?)\s+`?([^`\s(]+)`?", re.I)


def locate_failure(dump: Path, start_offset: int | None, error: str, *, context: int = 3) -> Diagnosis:
    """Find the statement behind ``error`` in ``dump``, starting from the failed group.

    ``start_offset`` is where the failed group starts in the file (the
    importer's saved position), or None when unknown. Line numbers are those of
    the plain copy made by :func:`write_plain_copy` (markers left out).
    """
    message = database_message(error)
    cause, fix = explain(message)
    diagnosis = Diagnosis(message, cause, fix)
    if not dump.exists():
        return diagnosis
    with open(dump, "rb") as raw:
        offset = max(0, min(start_offset or 0, dump.stat().st_size))
        lines_before = 0
        markers_before = 0
        marker = GROUP_MARKER.encode()
        at_line_start = True
        remaining = offset
        while remaining > 0:
            chunk = raw.read(min(remaining, 1 << 20))
            if not chunk:
                break
            remaining -= len(chunk)
            lines_before += chunk.count(b"\n")
            markers_before += chunk.count(b"\n" + marker)
            if at_line_start and chunk.startswith(marker):
                markers_before += 1
            at_line_start = chunk.endswith(b"\n")
        # Markers split across chunk boundaries are rare and only shift the line by one.
    import io

    with open(dump, "r", **ENCODING) as handle:
        handle.seek(offset)
        group_lines: list[str] = []
        for line in handle:
            if line.startswith(GROUP_MARKER) or len(group_lines) > 200_000:
                break
            group_lines.append(line)
    statements = [item for item in StatementReader(io.StringIO("".join(group_lines), newline="")) if isinstance(item, Statement)]
    if not statements:
        return diagnosis
    chosen = None
    tokens = [a or b for a, b in _QUOTED_IN_ERROR.findall(message)]
    near = _NEAR.search(message)
    fragment = near.group(1).split("\n")[0][:30].strip() if near else ""
    if fragment:
        chosen = next((item for item in statements if fragment in item.sql), None)
    if chosen is None:
        for token in tokens:
            chosen = next((item for item in statements if token in item.sql), None)
            if chosen is not None:
                break
    if chosen is None:
        chosen = next((item for item in statements if (leading_words(item.sql, 1) or ["SET"])[0] not in ("SET", "DO")), statements[0])
    sql_lines = chosen.sql.split("\n")
    lead = max(0, chosen.line - chosen.first_line)  # first line with code
    inner = lead
    at_line = _AT_LINE.search(message)
    guess = min(len(sql_lines) - 1, lead + int(at_line.group(1)) - 1) if at_line else lead
    matches = [index for index, text in enumerate(sql_lines) if fragment and fragment[:20] in text]
    if matches:
        inner = min(matches, key=lambda index: abs(index - guess))
    elif at_line:
        inner = min(len(sql_lines) - 1, lead + int(at_line.group(1)) - 1)
    else:
        for token in tokens:
            found = next((index for index, text in enumerate(sql_lines) if token in text), None)
            if found is not None:
                inner = found
                break
    # Line 1 of the group is the line the offset is on.
    file_line = lines_before + chosen.first_line + inner
    plain_line = file_line - markers_before
    diagnosis.line = plain_line
    table = _TABLE_HEADER.search(chosen.sql)
    diagnosis.table = table.group(1) if table else None
    first = max(0, inner - context)
    last = min(len(sql_lines), inner + context + 1)
    for index in range(first, last):
        text = sql_lines[index].rstrip("\r")
        if len(text) > 160:
            text = text[:157] + "..."
        diagnosis.excerpt.append((plain_line + (index - inner), text))
    return diagnosis

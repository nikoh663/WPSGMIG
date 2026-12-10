"""Running reprint.phar and turning its JSONL output into engine events."""

from __future__ import annotations

import json
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

from wpmigrate import constants
from wpmigrate.engine.events import Event, Status
from wpmigrate.engine.system import System

# Loaded before reprint.phar when the original site must be reached at a fixed
# IP (its domain points elsewhere, see engine/pinning.py). Shared hosts may not
# allow a local proxy (listen() is refused), so instead every curl handle the
# transfer engine creates gets CURLOPT_RESOLVE for the original site's names:
# the "phar" stream wrapper is replaced by one that, when PHP includes a file
# from the archive, rewrites its curl_init( calls to wpmigrate_curl_init(.
# Everything else is passed to PHP's own phar wrapper unchanged. The domain
# name still goes into Host, SNI and the certificate check.
PIN_SHIM = r"""
$wpm_resolve = json_decode((string) getenv('WPMIGRATE_RESOLVE'), true);
if (is_array($wpm_resolve) && $wpm_resolve) {
    $GLOBALS['wpmigrate_resolve'] = array_values($wpm_resolve);
    function wpmigrate_curl_init($url = null) {
        $ch = $url === null ? curl_init() : curl_init($url);
        if ($ch) { curl_setopt($ch, CURLOPT_RESOLVE, $GLOBALS['wpmigrate_resolve']); }
        return $ch;
    }
    class WpmigratePharWrapper {
        public $context;
        private $h;
        private static function real($f) {
            stream_wrapper_restore('phar');
            try { return $f(); } finally { stream_wrapper_unregister('phar'); stream_wrapper_register('phar', __CLASS__); }
        }
        // The path PHP's own phar wrapper would report: no "..", and the
        // archive named by its real file instead of its alias, so __DIR__
        // works in child processes too.
        private static function normalize($path) {
            $rest = substr($path, 7);
            $absolute = substr($rest, 0, 1) === '/';
            $parts = array();
            foreach (explode('/', $rest) as $part) {
                if ($part === '..') { if (count($parts) > 1) { array_pop($parts); } }
                elseif ($part !== '.' && $part !== '') { $parts[] = $part; }
            }
            if (!$absolute && $parts && !empty($GLOBALS['wpmigrate_phar']) && !is_file('/' . $parts[0])) {
                $real = realpath($GLOBALS['wpmigrate_phar']);
                if ($real !== false) { $parts[0] = ltrim($real, '/'); $absolute = true; }
            }
            return ($absolute ? 'phar:///' : 'phar://') . implode('/', $parts);
        }
        public function stream_open($path, $mode, $options, &$opened) {
            if (($options & 128) && substr($path, -4) === '.php') {
                $path = self::normalize($path);
                $opened = $path;
                $code = self::real(function () use ($path) { return @file_get_contents($path); });
                if ($code === false) { return false; }
                $code = preg_replace('/(?<![\w>:$\\\\])\\\\?curl_init\s*\(/', '\\wpmigrate_curl_init(', $code);
                $this->h = fopen('php://memory', 'r+');
                fwrite($this->h, $code);
                rewind($this->h);
                return true;
            }
            $context = $this->context;
            $this->h = self::real(function () use ($path, $mode, $options, $context) {
                $use = (bool) ($options & STREAM_USE_PATH);
                return $context ? @fopen($path, $mode, $use, $context) : @fopen($path, $mode, $use);
            });
            return $this->h !== false;
        }
        public function stream_read($n) { return fread($this->h, $n); }
        public function stream_write($d) { return fwrite($this->h, $d); }
        public function stream_eof() { return feof($this->h); }
        public function stream_tell() { return ftell($this->h); }
        public function stream_seek($o, $w) { return fseek($this->h, $o, $w) === 0; }
        public function stream_stat() { return fstat($this->h); }
        public function stream_flush() { return fflush($this->h); }
        public function stream_lock($op) { return $op ? flock($this->h, $op) : true; }
        public function stream_truncate($size) { return ftruncate($this->h, $size); }
        public function stream_set_option($o, $a, $b) { return false; }
        public function stream_close() { if ($this->h) { fclose($this->h); } }
        public function url_stat($path, $flags) {
            return self::real(function () use ($path, $flags) {
                $link = $flags & STREAM_URL_STAT_LINK;
                if ($flags & STREAM_URL_STAT_QUIET) { return $link ? @lstat($path) : @stat($path); }
                return $link ? lstat($path) : stat($path);
            });
        }
        public function stream_metadata($path, $option, $value) {
            return self::real(function () use ($path, $option, $value) {
                if ($option === STREAM_META_TOUCH) { return touch($path, ...((array) $value)); }
                if ($option === STREAM_META_ACCESS) { return chmod($path, $value); }
                if ($option === STREAM_META_OWNER || $option === STREAM_META_OWNER_NAME) { return chown($path, $value); }
                return chgrp($path, $value);
            });
        }
        public function dir_opendir($path, $options) {
            $this->h = self::real(function () use ($path) { return @opendir($path); });
            return $this->h !== false;
        }
        public function dir_readdir() { return readdir($this->h); }
        public function dir_rewinddir() { rewinddir($this->h); return true; }
        public function dir_closedir() { closedir($this->h); return true; }
        public function unlink($p) { return self::real(function () use ($p) { return unlink($p); }); }
        public function rename($a, $b) { return self::real(function () use ($a, $b) { return rename($a, $b); }); }
        public function mkdir($p, $m, $o) { return self::real(function () use ($p, $m, $o) { return mkdir($p, $m, (bool) ($o & STREAM_MKDIR_RECURSIVE)); }); }
        public function rmdir($p, $o) { return self::real(function () use ($p) { return rmdir($p); }); }
    }
    stream_wrapper_unregister('phar');
    stream_wrapper_register('phar', 'WpmigratePharWrapper');
}
"""

# Fixed launcher run with `php -r`. It reads extra arguments (secrets such as
# --target-pass or --secret) from stdin as a JSON list, appends them to argv
# and loads reprint.phar. This keeps secrets out of the process list.
LAUNCHER = PIN_SHIM + (
    "$extra = json_decode(stream_get_contents(STDIN), true);"
    " if (!is_array($extra)) { $extra = array(); }"
    " $phar = $argv[1]; $GLOBALS['wpmigrate_phar'] = $phar;"
    " $argv = array_merge(array($phar), array_slice($argv, 2), $extra);"
    " $argc = count($argv); $_SERVER['argv'] = $argv; $_SERVER['argc'] = $argc;"
    " require $phar;"
)


def resolve_entries(pins: dict[str, str], api_url: str = "") -> list[str]:
    """CURLOPT_RESOLVE entries ("name:port:ip") for the pinned names."""
    ports = {80, 443}
    port = urllib.parse.urlsplit(api_url).port if api_url else None
    if port:
        ports.add(port)
    entries = []
    for name, ip in pins.items():
        address = f"[{ip}]" if ":" in ip else ip
        entries.extend(f"{name}:{p}:{address}" for p in sorted(ports))
    return entries


def pinned_env(pins: dict[str, str], api_url: str = "") -> dict[str, str]:
    """Child environment that pins the original site's names and turns proxies off."""
    return {
        "WPMIGRATE_RESOLVE": json.dumps(resolve_entries(pins, api_url)),
        "ALL_PROXY": "", "all_proxy": "", "HTTPS_PROXY": "", "https_proxy": "", "http_proxy": "",
        "NO_PROXY": "*", "no_proxy": "*",
    }


@dataclass
class ReprintResult:
    """One invocation's outcome, read from its final command report."""

    exit_code: int
    report: dict[str, Any] | None
    records: list[dict[str, Any]] = field(default_factory=list)
    stderr_tail: list[str] = field(default_factory=list)

    @property
    def status(self) -> str | None:
        return (self.report or {}).get("status")

    @property
    def error(self) -> str | None:
        report = self.report or {}
        return report.get("error") or report.get("message")

    @property
    def error_code(self) -> str | None:
        return (self.report or {}).get("error_code")

    def data_record(self, predicate: Callable[[dict[str, Any]], bool]) -> dict[str, Any] | None:
        for record in self.records:
            if predicate(record):
                return record
        return None


def parse_jsonl_line(line: str) -> dict[str, Any] | None:
    """Decode one whole line as a JSON object; ignore anything else."""
    line = line.strip()
    if not line.startswith("{"):
        return None
    try:
        value = json.loads(line)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def is_final_report(record: dict[str, Any]) -> bool:
    return record.get("type") == "reprint_report" and record.get("schema_version") == 1


def progress_percent(record: dict[str, Any]) -> float | None:
    """Percent complete from a record's nested ``progress`` object."""
    progress = record.get("progress")
    if not isinstance(progress, dict):
        return None
    byte_counts = progress.get("bytes") or {}
    done, total = byte_counts.get("done"), byte_counts.get("total")
    if isinstance(done, (int, float)) and isinstance(total, (int, float)) and total > 0:
        return max(0.0, min(100.0, 100.0 * done / total))
    items = progress.get("items") or {}
    done, total = items.get("done"), items.get("total")
    if isinstance(done, (int, float)) and isinstance(total, (int, float)) and total > 0:
        return max(0.0, min(100.0, 100.0 * done / total))
    return None


def describe_progress(record: dict[str, Any]) -> str:
    """Short plain-language progress text."""
    progress = record.get("progress") or {}
    items = progress.get("items") or {}
    byte_counts = progress.get("bytes") or {}
    parts = []
    if items.get("done") is not None:
        unit = {"files": "files", "tables": "tables", "statements": "database statements", "records": "records"}.get(items.get("unit"), items.get("unit") or "items")
        if items.get("total"):
            parts.append(f"{items['done']:,} of {items['total']:,} {unit}")
        else:
            parts.append(f"{items['done']:,} {unit}")
    if byte_counts.get("done") is not None:
        done_mb = byte_counts["done"] / 1_048_576
        if byte_counts.get("total"):
            parts.append(f"{done_mb:,.1f} of {byte_counts['total'] / 1_048_576:,.1f} MB")
        else:
            parts.append(f"{done_mb:,.1f} MB")
    table = progress.get("current_table") or {}
    if table.get("name"):
        parts.append(f"table {table['name']}")
    return ", ".join(parts)


class ReprintRunner:
    """Builds Reprint command lines and runs them one at a time."""

    def __init__(
        self,
        *,
        system: System,
        php: str,
        phar: Path,
        state_dir: Path,
        fs_root: Path,
        api_url: str,
        emit: Callable[[Event], None],
        log: Callable[[str], None],
        insecure: bool = False,
        sleep: Callable[[float], None] = time.sleep,
        bytes_total_check: Callable[[int], None] | None = None,
        pins: dict[str, str] | None = None,
    ) -> None:
        self.system = system
        self.php = php
        self.phar = phar
        self.state_dir = state_dir
        self.fs_root = fs_root
        self.api_url = api_url
        self.emit = emit
        self.log = log
        self.insecure = insecure
        self.sleep = sleep
        self.bytes_total_check = bytes_total_check
        self.connection_token: str | None = None
        # Original site's names to dial at a fixed IP, through a local proxy.
        self.pins = dict(pins or {})

    def base_args(self, command: str, *, remote: bool = True, fs_root: bool = True) -> list[str]:
        args = [command]
        if remote:
            args.append(self.api_url)
        args.append(f"--state-dir={self.state_dir}")
        if fs_root:
            args.append(f"--fs-root={self.fs_root}")
        if self.insecure:
            args.append("--insecure")
        return args

    def credential_args(self) -> list[str]:
        """Secret arguments for commands that contact the source."""
        return [f"--secret={self.connection_token}"] if self.connection_token else []

    def run(
        self,
        args: Sequence[str],
        *,
        stage: str,
        secret_args: Sequence[str] = (),
        progress_label: str | None = None,
    ) -> ReprintResult:
        """Run one Reprint invocation with ``--progress=jsonl``."""
        argv = [self.php, "-d", "display_errors=stderr", "-r", LAUNCHER, "--", str(self.phar), *args]
        if "--progress=jsonl" not in args and args and args[0] not in ("recover", "post-process"):
            argv.append("--progress=jsonl")
        self.log("RUN " + " ".join(argv[5:]) + (" (+ secret arguments on stdin)" if secret_args else ""))
        records: list[dict[str, Any]] = []
        stderr_tail: list[str] = []
        report: dict[str, Any] | None = None
        last_emit = [0.0, -10.0]
        checked_total = [False]

        def handle_record(record: dict[str, Any]) -> None:
            nonlocal report
            if is_final_report(record):
                report = record
                return
            records.append(record)
            record_type = record.get("type")
            if record_type == "warning" or record.get("status") == "warning":
                self.emit(Event(stage, Status.WARNING, str(record.get("message", "Reprint reported a warning."))))
                return
            if record_type == "lifecycle" and record.get("event") == "retry":
                wait = record.get("retry_after_seconds")
                self.emit(Event(stage, Status.INFO, f"Your original site asked us to slow down (HTTP {record.get('http_code')}); waiting {wait} seconds before continuing."))
                return
            progress = record.get("progress")
            if isinstance(progress, dict):
                byte_counts = progress.get("bytes") or {}
                if self.bytes_total_check and not checked_total[0] and record.get("phase") == "fetch" and byte_counts.get("total"):
                    checked_total[0] = True
                    self.bytes_total_check(int(byte_counts["total"]))
                percent = progress_percent(record)
                now = time.monotonic()
                if now - last_emit[0] >= 2.0 or (percent is not None and percent >= 100.0 and last_emit[1] < 100.0):
                    last_emit[0] = now
                    last_emit[1] = percent if percent is not None else last_emit[1]
                    text = describe_progress(record)
                    label = progress_label or str(record.get("message") or "Working")
                    items = progress.get("items") or {}
                    details = {
                        "label": label,
                        "bytes_done": byte_counts.get("done"),
                        "bytes_total": byte_counts.get("total"),
                        "items_done": items.get("done"),
                        "items_total": items.get("total"),
                        "unit": items.get("unit"),
                        "current": (progress.get("current_table") or {}).get("name"),
                    }
                    self.emit(Event(stage, Status.PROGRESS, f"{label}: {text}" if text else label, percent=percent, details=details))

        def on_stdout(line: str) -> None:
            record = parse_jsonl_line(line)
            if record is not None:
                handle_record(record)
            elif line.strip():
                self.log("reprint: " + line[:500])

        def on_stderr(line: str) -> None:
            record = parse_jsonl_line(line)
            if record is not None:
                handle_record(record)
                return
            if line.strip():
                stderr_tail.append(line)
                del stderr_tail[:-20]
                self.log("reprint stderr: " + line[:500])

        stdin_text = json.dumps(list(secret_args)) if secret_args else "[]"
        if self.pins:
            exit_code = self.system.stream(argv, on_stdout_line=on_stdout, on_stderr_line=on_stderr, stdin_text=stdin_text, env=pinned_env(self.pins, self.api_url))
        else:
            exit_code = self.system.stream(argv, on_stdout_line=on_stdout, on_stderr_line=on_stderr, stdin_text=stdin_text)
        if report is None:
            self.log(f"Reprint exited {exit_code} without a final report")
        else:
            self.log(f"Reprint report: status={report.get('status')} exit={report.get('exit_code')} error_code={report.get('error_code')} error={report.get('error')}")
        return ReprintResult(exit_code, report, records, stderr_tail)

    def run_to_completion(
        self,
        args: Sequence[str],
        *,
        stage: str,
        secret_args: Sequence[str] = (),
        progress_label: str | None = None,
    ) -> ReprintResult:
        """Run a resumable command again while it reports unfinished work (exit 2),
        and wait and retry a few times after temporary failures (exit 3)."""
        restarts = 0
        temporary_failures = 0
        while True:
            result = self.run(args, stage=stage, secret_args=secret_args, progress_label=progress_label)
            if result.exit_code == constants.REPRINT_EXIT_UNFINISHED:
                restarts += 1
                if restarts > constants.MAX_UNFINISHED_RESTARTS:
                    return result
                continue
            if result.exit_code == constants.REPRINT_EXIT_TEMPORARY:
                if temporary_failures >= len(constants.TEMPORARY_FAILURE_WAITS):
                    return result
                wait = constants.TEMPORARY_FAILURE_WAITS[temporary_failures]
                temporary_failures += 1
                self.emit(Event(stage, Status.INFO, f"Your original site is busy or the connection dropped. Waiting {wait} seconds, then continuing where it stopped."))
                self.sleep(wait)
                continue
            return result

"""Tests for the check that the copy works: drop-ins, page checks and the check stage."""

import http.server
import json
import os
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import shutil
import subprocess

from wpmigrate.engine import caches, health, rewrite, stages_check
from wpmigrate.engine.context import Context, Options, Secrets
from wpmigrate.engine.events import EventList, Status
from wpmigrate.engine.prompts import ScriptedPrompter
from wpmigrate.engine.state import SitePaths, StateStore
from wpmigrate.engine.system import CommandResult, LocalSystem
from wpmigrate.redact import Redactor

REDIS_DROPIN = """<?php
/**
 * Plugin Name: Redis Object Cache Drop-In
 * Author: Till Krüss
 */
if ( ! defined( 'WP_REDIS_DISABLED' ) || ! WP_REDIS_DISABLED ) :
$redis = new Redis();
"""
W3TC_DROPIN = """<?php
// W3 Total Cache Object Cache
if ( ! @is_dir( W3TC_DIR ) ) { define( 'W3TC_DIR', WP_CONTENT_DIR . '/plugins/w3-total-cache' ); }
require_once WP_CONTENT_DIR . '/plugins/w3-total-cache/w3-total-cache-api.php';
"""
CUSTOM_MEMCACHED = """<?php
// A hand-made object cache.
$memcached = new Memcached();
require_once __DIR__ . '/plugins/my-cache-lib/loader.php';
"""
HOST_DROPIN = """<?php
# WP Engine object cache
"""
LOGIN_PAGE = '<html><body><form name="loginform"><input name="log" id="user_login"><input id="wp-submit"></form></body></html>'
HOME_PAGE = '<html><head><link rel="stylesheet" href="/wp-content/themes/x/style.css"></head><body>Hello</body></html>'
CRITICAL = "<html><body><p>There has been a critical error on this website.</p></body></html>"


class DropInTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.content = Path(self.tmp.name) / "wp-content"
        (self.content / "plugins").mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def _write(self, name, text):
        (self.content / name).write_text(text, encoding="utf-8")

    def test_identify(self):
        self.assertEqual(health.identify_dropin(REDIS_DROPIN)[:2], ("redis-cache", "Redis Object Cache"))
        self.assertEqual(health.identify_dropin(W3TC_DROPIN)[0], "w3-total-cache")
        self.assertEqual(health.identify_dropin(HOST_DROPIN), ("", "WP Engine", True))
        self.assertEqual(health.identify_dropin("<?php\n/* Plugin Name: Fancy Cache */")[1], "Fancy Cache")
        self.assertEqual(health.backend_of(REDIS_DROPIN), "Redis")
        self.assertEqual(health.backend_of(CUSTOM_MEMCACHED), "Memcached")
        self.assertEqual(health.plugins_referenced(W3TC_DROPIN), ["w3-total-cache"])

    def test_no_dropins(self):
        self.assertEqual(health.audit_dropins(self.content, {}), [])

    def test_plugin_missing_is_orphaned(self):
        self._write("object-cache.php", REDIS_DROPIN)
        [item] = health.audit_dropins(self.content, {})
        self.assertTrue(item.orphaned)
        self.assertEqual(item.describe(), "wp-content/object-cache.php (Redis Object Cache)")
        self.assertIn("not on the copy", item.reason)

    def test_plugin_inactive_is_orphaned(self):
        self._write("object-cache.php", REDIS_DROPIN)
        (self.content / "plugins" / "redis-cache").mkdir()
        [item] = health.audit_dropins(self.content, {"redis-cache": "inactive"})
        self.assertTrue(item.orphaned)
        self.assertIn("switched off", item.reason)

    def test_plugin_active_is_kept(self):
        self._write("object-cache.php", REDIS_DROPIN)
        (self.content / "plugins" / "redis-cache").mkdir()
        [item] = health.audit_dropins(self.content, {"redis-cache": "active"})
        self.assertFalse(item.orphaned)
        # Without a plugin list, a plugin folder on disk is enough.
        [item] = health.audit_dropins(self.content, None)
        self.assertFalse(item.orphaned)

    def test_must_use_plugin_counts(self):
        self._write("object-cache.php", "<?php // Object Cache Pro\n")
        (self.content / "mu-plugins").mkdir()
        (self.content / "mu-plugins" / "object-cache-pro.php").write_text("<?php")
        [item] = health.audit_dropins(self.content, {})
        self.assertFalse(item.orphaned)

    def test_missing_plugin_folder_referenced(self):
        self._write("object-cache.php", CUSTOM_MEMCACHED)
        [item] = health.audit_dropins(self.content, {})
        self.assertTrue(item.orphaned)
        self.assertIn("my-cache-lib", item.reason)

    def test_unknown_dropin_left_alone(self):
        self._write("db.php", "<?php\n// HyperDB\n$wpdb = new hyperdb();\n")
        [item] = health.audit_dropins(self.content, {})
        self.assertFalse(item.orphaned)

    def test_host_dropin_is_orphaned(self):
        self._write("advanced-cache.php", HOST_DROPIN)
        [item] = health.audit_dropins(self.content, {})
        self.assertTrue(item.orphaned)
        self.assertIn("old host", item.reason)

    def test_set_aside_keeps_the_file(self):
        self._write("object-cache.php", REDIS_DROPIN)
        store = Path(self.tmp.name) / "private" / "set-aside"
        kept = health.set_aside(self.content / "object-cache.php", store)
        self.assertFalse((self.content / "object-cache.php").exists())
        self.assertEqual(kept.read_text(encoding="utf-8"), REDIS_DROPIN)
        self.assertEqual(store.stat().st_mode & 0o777, 0o700)
        self._write("object-cache.php", "second")
        again = health.set_aside(self.content / "object-cache.php", store)
        self.assertNotEqual(again, kept)

    def test_content_dir_from_config(self):
        folder = Path(self.tmp.name)
        (folder / "app").mkdir()
        self.assertEqual(health.content_dir(folder, "define('WP_CONTENT_DIR', __DIR__ . '/app');"), folder / "app")
        self.assertEqual(health.content_dir(folder, ""), folder / "wp-content")


class PageProblemTests(unittest.TestCase):
    def test_good_pages(self):
        self.assertEqual(health.page_problem(200, HOME_PAGE), (False, "", ""))
        self.assertEqual(health.page_problem(200, LOGIN_PAGE, expect_login=True), (False, "", ""))

    def test_server_error(self):
        broken, reason, _ = health.page_problem(500, "")
        self.assertTrue(broken)
        self.assertIn("500", reason)

    def test_critical_error_page(self):
        broken, reason, _ = health.page_problem(500, CRITICAL)
        self.assertTrue(broken)
        self.assertIn("critical error", reason)

    def test_fatal_error_shown(self):
        body = "<br />\n<b>Fatal error</b>:  Uncaught Error: Class \"Redis\" not found in /x/wp-content/object-cache.php:12"
        broken, reason, detail = health.page_problem(200, body)
        self.assertTrue(broken)
        self.assertIn("fatal", reason)
        self.assertIn('Class "Redis" not found', detail)

    def test_database_and_maintenance(self):
        self.assertIn("database", health.page_problem(500, "<h1>Error establishing a database connection</h1>")[1])
        self.assertIn("maintenance", health.page_problem(503, "Briefly unavailable for scheduled maintenance. Check back in a minute.")[1])

    def test_blank_page(self):
        broken, reason, _ = health.page_problem(200, "  \n")
        self.assertTrue(broken)
        self.assertIn("blank", reason)

    def test_hidden_login_is_only_a_note(self):
        broken, reason, _ = health.page_problem(404, "Not found", expect_login=True)
        self.assertFalse(broken)
        self.assertIn("security plugin", reason)
        self.assertTrue(health.page_problem(404, "Not found")[0])

    def test_a_post_about_errors_is_not_an_error(self):
        self.assertFalse(health.page_problem(200, "<p>How to fix a fatal error in WordPress</p>" + HOME_PAGE)[0])


class _Site(http.server.BaseHTTPRequestHandler):
    """A pretend copy: error 500 while wp-content/object-cache.php is there."""

    folder: Path
    pages: dict = {}
    answers: dict = {}  # path -> (status, body[, headers])

    def do_GET(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path in self.answers:
            if path == "/cookie/" and "seen=1" in (self.headers.get("Cookie") or ""):
                self._send(200, HOME_PAGE)
            else:
                self._send(*self.answers[path])
        elif path.startswith("/.wpmigrate-check-") and (self.folder / path[1:]).is_file():
            self._send(200, (self.folder / path[1:]).read_text())
        elif path == "/old-home/":
            self.send_response(301)
            self.send_header("Location", "http://other.example/")
            self.end_headers()
        elif (self.folder / "wp-content" / "boom").exists():
            token = self.headers.get("X-Wpmigrate-Check")
            config = (self.folder / "wp-config.php").read_text() if (self.folder / "wp-config.php").exists() else ""
            if token and f"=== '{token}'" in config:
                self._send(200, "<br />\nFatal error: Uncaught Error: Call to undefined function boom() in /x/boom.php:3\nStack trace:\n#0 {main}\n  thrown in /x/boom.php on line 3<br />")
            else:
                self._send(500, CRITICAL)
        elif (self.folder / "wp-content" / "object-cache.php").exists():
            self._send(500, CRITICAL)
        elif path == "/wp-login.php":
            self._send(200, LOGIN_PAGE)
        elif path == "/wp-json/":
            self._send(200, '{"namespaces":["wp/v2"],"routes":{"/wp-json/":{}}}')
        elif path in self.pages:
            self._send(200, self.pages[path])
        elif path == "/":
            self._send(200, HOME_PAGE)
        else:
            self._send(404, "Not found")

    def _send(self, status, body, headers=None):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


ARTICLE = "<html><head><title>My Site</title></head><body><header>My Site menu</header><main>" + "<p>A long article about windows and doors, with many words in it.</p>" * 40 + '<img src="https://{host}/wp-content/uploads/a.jpg"><img src="https://{host}/wp-content/uploads/b.jpg"></main></body></html>'
FRAME_ONLY = "<html><head><title>My Site</title></head><body><header>My Site menu</header><main></main></body></html>"


class CompareTests(unittest.TestCase):
    def test_same_page_at_another_address(self):
        original = ARTICLE.format(host="old.example")
        copy = ARTICLE.format(host="new.example:8443")
        result = health.compare_pages("/", original, copy, "https://old.example", "https://new.example:8443")
        self.assertEqual(result.verdict, "same", result.reasons)

    def test_small_differences_are_tolerated(self):
        original = ARTICLE.format(host="a.example")
        copy = original.replace("<p>A long article about windows and doors, with many words in it.</p>", "<p>A long article about windows and doors.</p>", 2)
        self.assertEqual(health.compare_pages("/", original, copy, "https://a.example", "https://a.example").verdict, "same")

    def test_blank_looking_page_is_broken(self):
        result = health.compare_pages("/", ARTICLE.format(host="a.example"), FRAME_ONLY, "https://a.example", "https://a.example")
        self.assertEqual(result.verdict, "broken")
        self.assertIn("characters of text", result.reasons[0])

    def test_smaller_page_with_all_its_text_is_not_broken(self):
        copy = ARTICLE.format(host="a.example")
        original = copy.replace("</head>", "<style>" + "p{color:red}" * 2000 + "</style></head>")
        self.assertEqual(health.compare_pages("/", original, copy, "https://a.example", "https://a.example").verdict, "different")

    def test_less_text_fewer_images_and_title(self):
        original = ARTICLE.format(host="a.example")
        copy = original.replace("<p>A long article about windows and doors, with many words in it.</p>", "", 10).replace("<img", "<span", 2).replace("My Site</title>", "Page not found</title>")
        result = health.compare_pages("/", original, copy, "https://a.example", "https://a.example")
        self.assertEqual(result.verdict, "different")
        joined = " ".join(result.reasons)
        self.assertIn("less text", joined)
        self.assertIn("0 images instead of 2", joined)
        self.assertIn("Page not found", joined)

    def test_php_warnings_on_the_page(self):
        original = ARTICLE.format(host="a.example")
        copy = original.replace("<main>", "<main><b>Warning</b>:  Undefined array key \"x\" in /home/u/wp-content/themes/t/functions.php on line 12<br>")
        result = health.compare_pages("/", original, copy, "https://a.example", "https://a.example")
        self.assertEqual(result.verdict, "different")
        self.assertIn("PHP warnings", result.reasons[0])

    def test_visible_text_skips_scripts_and_head(self):
        self.assertEqual(health.visible_text("<html><head><title>T</title><style>p{}</style></head><body><script>var a=1;</script><p>Hi &amp; bye</p></body></html>"), "Hi & bye")


class CacheScriptTests(unittest.TestCase):
    def test_script_is_valid_php(self):
        php = shutil.which("php")
        if not php:
            self.skipTest("no php")
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "clear.php"
            path.write_text(caches.script())
            result = subprocess.run([php, "-l", str(path)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_builders_and_cache_plugins_covered(self):
        names = [name for name, _ in caches.CLEARERS]
        for name in ("Elementor", "Divi", "WPBakery", "Beaver Builder", "WP Rocket", "W3 Total Cache", "LiteSpeed Cache", "SiteGround Speed Optimizer", "Autoptimize"):
            self.assertIn(name, names)

    def test_parse(self):
        self.assertEqual(caches.parse('Warning: x\n{"cleared":["Elementor"],"failed":[]}\n'), (["Elementor"], []))
        self.assertEqual(caches.parse("Fatal error"), ([], []))


class _Original(_Site):
    """The original site: always fine."""


class SiteCheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.folder = self.home / "www" / "site.test" / "public_html"
        (self.folder / "wp-content" / "plugins").mkdir(parents=True)
        handler = type("Site", (_Site,), {"folder": self.folder})
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://site.test:{self.port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def _context(self):
        system = LocalSystem()
        system.home = lambda: self.home  # type: ignore[method-assign]
        paths = SitePaths(self.home / ".wpmigrate" / "sites" / "site.test")
        paths.create()
        ctx = Context(
            system=system, prompter=ScriptedPrompter({}), sink=EventList(),
            options=Options(source_url="https://old.example", new_site_url=self.url, start_dir=self.folder),
            secrets=Secrets("pw", "dbpw"), redactor=Redactor(),
        )
        ctx.paths = paths
        ctx.state = StateStore(paths)
        ctx.state.update({"dest_folder": str(self.folder), "new_site_url": self.url})
        return ctx

    def _run(self, ctx, plugin_states=None):
        with mock.patch.object(stages_check, "find_copy_ip", return_value="127.0.0.1"), \
                mock.patch.object(stages_check, "_cli", return_value=None), \
                mock.patch.object(stages_check, "_plugin_states", return_value=plugin_states or {}):
            stages_check.stage_check(ctx)

    def _messages(self, ctx, status):
        return [event.message for event in ctx.sink.events if event.status == status]

    def test_fetch_dials_the_given_ip(self):
        status, body, final, away = health.fetch(self.url, "127.0.0.1", "/")
        self.assertEqual((status, away), (200, ""))
        self.assertIn("wp-content", body)
        status, _, _, away = health.fetch(self.url, "127.0.0.1", "/old-home/")
        self.assertEqual((status, away), (301, "http://other.example/"))

    def test_unreachable(self):
        page = health.check_page("http://site.test:1", "127.0.0.1", "/")
        self.assertFalse(page.ok)
        self.assertEqual(page.status, 0)
        self.assertIn("no answer", page.problem)

    def test_working_copy(self):
        ctx = self._context()
        self._run(ctx)
        self.assertEqual(ctx.st.get("site_check")["status"], "ok")
        self.assertTrue(any("opens without errors" in message for message in self._messages(ctx, Status.INFO)))
        self.assertEqual(self._messages(ctx, Status.WARNING), [])

    def test_orphaned_object_cache_is_set_aside_before_checking(self):
        (self.folder / "wp-content" / "object-cache.php").write_text(REDIS_DROPIN)
        ctx = self._context()
        self._run(ctx)
        self.assertFalse((self.folder / "wp-content" / "object-cache.php").exists())
        [entry] = ctx.st.get("set_aside")
        self.assertEqual(Path(entry["kept"]).read_text(), REDIS_DROPIN)
        self.assertTrue(str(entry["kept"]).startswith(str(ctx.p.root)))
        self.assertEqual(ctx.st.get("site_check")["status"], "ok")
        self.assertTrue(any("leftover wp-content/object-cache.php" in message for message in self._messages(ctx, Status.WARNING)))

    def test_dropin_of_an_active_plugin_set_aside_only_when_it_breaks_the_site(self):
        (self.folder / "wp-content" / "plugins" / "redis-cache").mkdir()
        (self.folder / "wp-content" / "object-cache.php").write_text(REDIS_DROPIN)
        ctx = self._context()
        self._run(ctx, {"redis-cache": "active"})
        self.assertFalse((self.folder / "wp-content" / "object-cache.php").exists())
        self.assertEqual(ctx.st.get("site_check")["status"], "ok")
        warning = " ".join(self._messages(ctx, Status.WARNING))
        self.assertIn("showed an error", warning)
        self.assertIn("check its cache settings", warning)

    def test_dropin_that_is_not_the_cause_goes_back(self):
        (self.folder / "wp-content" / "plugins" / "redis-cache").mkdir()
        (self.folder / "wp-content" / "object-cache.php").write_text(REDIS_DROPIN)
        (self.folder / "wp-content" / "advanced-cache.php").write_text("<?php // hand-made page cache\n")
        ctx = self._context()
        self._run(ctx, {"redis-cache": "active"})
        # advanced-cache.php is tried after object-cache.php, which was the cause.
        self.assertTrue((self.folder / "wp-content" / "advanced-cache.php").exists())
        self.assertEqual(len(ctx.st.get("set_aside")), 1)

    def test_broken_copy_is_reported(self):
        (self.folder / "wp-content" / "plugins" / "redis-cache").mkdir()
        (self.folder / "wp-content" / "object-cache.php").write_text(REDIS_DROPIN)
        log = self.folder / "error_log"
        log.write_text("[14-Dec-2026 10:00:00 UTC] PHP Fatal error:  Uncaught Error: Call to undefined function foo() in /x/functions.php:3\n")
        ctx = self._context()
        # Still broken without the drop-in: the drop-in is put back.
        with mock.patch.object(health, "site_broken", return_value=True):
            self._run(ctx, {"redis-cache": "active"})
        self.assertTrue((self.folder / "wp-content" / "object-cache.php").exists())
        self.assertEqual(ctx.st.get("set_aside"), [])
        check = ctx.st.get("site_check")
        self.assertEqual(check["status"], "broken")
        self.assertTrue(any("undefined function foo" in line for line in check["errors"]))
        notes = " ".join(self._messages(ctx, Status.INFO))
        self.assertIn("does not work yet", notes)
        self.assertIn("critical error", notes)

    def test_php_is_asked_why_and_config_restored(self):
        config = "<?php\ndefine( 'DB_NAME', 'x' );\nrequire_once ABSPATH . 'wp-settings.php';\n"
        (self.folder / "wp-config.php").write_text(config)
        os.chmod(self.folder / "wp-config.php", 0o640)
        (self.folder / "wp-content" / "boom").write_text("")
        ctx = self._context()
        with mock.patch.object(stages_check, "DEBUG_PAUSES", (0,)):
            self._run(ctx)
        check = ctx.st.get("site_check")
        self.assertEqual(check["status"], "broken")
        self.assertEqual(check["errors"], ["Fatal error: Uncaught Error: Call to undefined function boom() in /x/boom.php:3"])
        self.assertEqual(check["problems"], ["The home page and the login page: WordPress stopped with a critical error, a PHP fatal error (HTTP 500)"])
        self.assertEqual((self.folder / "wp-config.php").read_text(), config)
        self.assertEqual((self.folder / "wp-config.php").stat().st_mode & 0o777, 0o640)
        self.assertIn("PHP says: Fatal error", " ".join(self._messages(ctx, Status.INFO)))

    def _original(self, pages):
        handler = type("Original", (_Site,), {"folder": Path(self.tmp.name) / "nothing", "pages": pages})
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}"

    def test_looks_the_same_as_the_original(self):
        original = self._original({"/": ARTICLE.format(host="127.0.0.1")})
        self.server.RequestHandlerClass.pages = {"/": ARTICLE.format(host="site.test")}
        ctx = self._context()
        ctx.st.update({"source_url": original})
        self._run(ctx)
        self.assertEqual(ctx.st.get("site_check")["status"], "ok")
        self.assertEqual(ctx.st.get("site_check")["compared"], 1)
        self.assertTrue(any("looks the same as your original" in message for message in self._messages(ctx, Status.INFO)))

    def test_blank_looking_copy_is_broken(self):
        original = self._original({"/": ARTICLE.format(host="127.0.0.1")})
        self.server.RequestHandlerClass.pages = {"/": FRAME_ONLY}
        ctx = self._context()
        ctx.st.update({"source_url": original})
        with mock.patch.object(stages_check, "DEBUG_PAUSES", (0,)):
            self._run(ctx)
        check = ctx.st.get("site_check")
        self.assertEqual(check["status"], "broken")
        self.assertIn("blank or nearly empty", check["problems"][0])

    def test_different_copy_is_a_warning(self):
        article = ARTICLE.format(host="127.0.0.1")
        original = self._original({"/": article})
        self.server.RequestHandlerClass.pages = {"/": article.replace("<p>A long article about windows and doors, with many words in it.</p>", "", 12)}
        ctx = self._context()
        ctx.st.update({"source_url": original})
        self._run(ctx)
        check = ctx.st.get("site_check")
        self.assertEqual(check["status"], "ok")
        self.assertEqual(len(check["different"]), 1)
        self.assertTrue(any("look different" in message for message in self._messages(ctx, Status.WARNING)))

    def test_leftover_maintenance_mode(self):
        (self.folder / ".maintenance").write_text("<?php $upgrading = 1;")
        ctx = self._context()
        self._run(ctx)
        self.assertFalse((self.folder / ".maintenance").exists())
        self.assertTrue(any("maintenance mode off" in message for message in self._messages(ctx, Status.WARNING)))

    def test_copy_not_reachable(self):
        ctx = self._context()
        with mock.patch.object(stages_check, "find_copy_ip", return_value=None), \
                mock.patch.object(stages_check, "_cli", return_value=None), \
                mock.patch.object(stages_check, "_plugin_states", return_value={}):
            stages_check.stage_check(ctx)
        self.assertEqual(ctx.st.get("site_check")["status"], "unreached")

    def test_find_copy_ip_needs_the_marker(self):
        ctx = self._context()
        ctx.options.server_ip = "192.0.2.10"
        served = []

        def serves(folder, url, ip, **kwargs):
            served.append(ip)
            return ip == "127.0.0.1"

        with mock.patch.object(stages_check.pinning, "folder_serves_address", side_effect=serves), \
                mock.patch.object(stages_check.dest, "server_ip_candidates", return_value=["203.0.113.5"]), \
                mock.patch.object(stages_check.pinning, "local_addresses", return_value=[]), \
                mock.patch.object(stages_check.pinning, "resolve_all", return_value=["198.51.100.7"]):
            self.assertEqual(stages_check.find_copy_ip(ctx, self.folder, self.url), "127.0.0.1")
        self.assertEqual(served, ["192.0.2.10", "203.0.113.5", "127.0.0.1"])

    # -- pages that are not broken after all, and failures that used to pass ----------

    def _look(self, answers, extra=(), original=None):
        """Run the check on a site that gives these answers: path -> (status, body[, headers])."""
        self.server.RequestHandlerClass.answers = answers
        ctx = self._context()
        if original is not None:
            handler = type("Original", (_Site,), {"folder": Path(self.tmp.name) / "nothing", "answers": original})
            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            ctx.st.update({"source_url": f"http://127.0.0.1:{server.server_address[1]}"})
        with mock.patch.object(stages_check, "sample_paths", return_value=list(extra)), mock.patch.object(stages_check, "DEBUG_PAUSES", (0,)):
            self._run(ctx)
        return ctx, ctx.st.get("site_check")

    def test_inner_page_missing_is_about_links_not_php(self):
        (self.folder / "wp-content" / "plugins" / "redis-cache").mkdir()
        (self.folder / "wp-config.php").write_text("<?php\n")
        with mock.patch.object(stages_check, "ask_php_why") as asked, mock.patch.object(stages_check, "try_without_dropins") as tried:
            ctx, check = self._look({"/about/": (404, "Not Found")}, ["/about/"])
        asked.assert_not_called()
        tried.assert_not_called()
        self.assertEqual(check["status"], "broken")
        self.assertTrue(check["home_works"])
        self.assertIn("without asking WordPress", check["advice"])
        self.assertNotIn("PHP version", check["advice"])

    def test_no_posts_to_try_links_are_still_checked(self):
        _, check = self._look({"/wp-json/": (404, "Not Found")})
        self.assertEqual(check["status"], "broken")
        self.assertIn("pages other than the home page", check["problems"][0])
        # WordPress's own "not found" page (no REST address) means links do work.
        _, check = self._look({"/wp-json/": (404, HOME_PAGE)})
        self.assertEqual(check["status"], "ok")

    def test_rules_are_added_before_looking(self):
        ctx, _ = self._look({})
        self.assertTrue(rewrite.has_rules((self.folder / ".htaccess").read_text()))
        self.assertTrue(any("created one with WordPress" in message for message in self._messages(ctx, Status.INFO)))

    def test_same_error_on_the_original_is_not_a_fault(self):
        soon = "<html><title>Coming soon</title><body>wp-content Briefly unavailable for scheduled maintenance</body></html>"
        answers = {"/": (503, soon), "/members/": (403, "no"), "/gone/": (404, HOME_PAGE)}
        ctx, check = self._look(answers, ["/members/", "/gone/"], original=answers)
        self.assertEqual(check["status"], "ok")
        self.assertTrue(any("same as on your original" in message for message in self._messages(ctx, Status.INFO)))
        self.assertFalse(any("home page ✓" in message for message in self._messages(ctx, Status.INFO)))

    def test_article_quoting_an_error(self):
        article = "<html><body><p>\nFatal error: Uncaught Error is a common message.</p>" + HOME_PAGE + "</body></html>"
        _, check = self._look({"/help/": (200, article)}, ["/help/"], original={"/help/": (200, article)})
        self.assertEqual(check["status"], "ok")

    def test_real_error_stays_one_even_if_the_original_has_it(self):
        answers = {"/": (500, CRITICAL)}
        self.assertEqual(self._look(answers, original=answers)[1]["status"], "broken")

    def test_members_page_without_an_original(self):
        self.assertEqual(self._look({"/members/": (403, "no")}, ["/members/"])[1]["status"], "ok")
        self.assertEqual(self._look({"/": (403, "Forbidden")})[1]["status"], "broken")

    def test_firewall_page_is_not_the_original(self):
        challenge = "<html><title>Just a moment...</title><body>" + "Checking your browser. " * 400 + "</body></html>"
        ctx, check = self._look({}, original={"/": (200, challenge)})
        self.assertEqual((check["status"], check["compared"]), ("ok", 0))

    def test_redirects_in_a_circle(self):
        _, check = self._look({"/": (301, "", {"Location": "/"})})
        self.assertEqual(check["status"], "broken")
        self.assertIn("circle", check["problems"][0])

    def test_redirect_that_sets_a_cookie_is_followed(self):
        status, body, _, _ = health.fetch(self._cookie_site(), "127.0.0.1", "/cookie/")
        self.assertEqual((status, "wp-content" in body), (200, True))

    def _cookie_site(self):
        self.server.RequestHandlerClass.answers = {"/cookie/": (302, "", {"Location": "/cookie/", "Set-Cookie": "seen=1; path=/"})}
        return self.url

    def test_home_page_that_leads_back_to_the_original(self):
        self.server.RequestHandlerClass.answers = {"/": (301, "", {"Location": "https://www.old.example/"})}
        ctx = self._context()
        ctx.st.update({"source_url": "https://old.example"})
        with mock.patch.object(stages_check, "fetch_originals", return_value={}):
            self._run(ctx)
        check = ctx.st.get("site_check")
        self.assertEqual(check["status"], "broken")
        self.assertIn("original site", check["problems"][0])

    def test_silent_page_is_not_ticked(self):
        real = health.check_page

        def check_page(url, ip, path, **options):
            return health.PageCheck(path, url + path, problem="no answer (timed out)") if path == "/" else real(url, ip, path, **options)

        with mock.patch.object(health, "check_page", side_effect=check_page):
            _, check = self._look({})
        self.assertEqual(check["status"], "broken")
        self.assertIn("does not answer", check["problems"][0])

    def test_compressed_answer(self):
        import gzip
        self.server.RequestHandlerClass.answers = {"/": (200, gzip.compress(HOME_PAGE.encode()), {"Content-Encoding": "gzip"})}
        self.assertEqual(health.fetch(self.url, "127.0.0.1", "/")[1], HOME_PAGE)

    def test_stale_addresses_are_rebuilt(self):
        def refresh(ctx, folder):
            self.server.RequestHandlerClass.answers = {"/about/": (200, HOME_PAGE)}
            return True

        with mock.patch.object(stages_check, "refresh_links", side_effect=refresh):
            _, check = self._look({"/about/": (404, HOME_PAGE)}, ["/about/"])
        self.assertEqual(check["status"], "ok")

    def test_folder_reached_over_http_only(self):
        ctx = self._context()

        def serves(folder, url, ip, **kwargs):
            return ip == "127.0.0.1" and "ports" not in kwargs

        with mock.patch.object(stages_check.pinning, "folder_serves_address", side_effect=serves), \
                mock.patch.object(stages_check.dest, "server_ip_candidates", return_value=[]), \
                mock.patch.object(stages_check.pinning, "local_addresses", return_value=[]), \
                mock.patch.object(stages_check.pinning, "resolve_all", return_value=[]):
            self.assertIsNone(stages_check.find_copy_ip(ctx, self.folder, "https://site.test"))
        self.assertTrue(ctx.st.get("site_check_no_https"))

    def test_sample_paths(self):
        class Cli:
            def run(self, folder, args, **kwargs):
                rows = [{"url": "http://www.site.test/new/a/", "post_type": "post"}, {"url": "https://site.test/new/b/", "post_type": "post"},
                        {"url": "https://site.test/new/?p=1", "post_type": "post"}, {"url": "https://site.test/new/", "post_type": "page"},
                        {"url": "https://site.test/new/about/", "post_type": "page"}, {"url": "https://site.test/newer/", "post_type": "page"}]
                return CommandResult(0, "Notice: something\n" + json.dumps(rows), "")

        with mock.patch.object(stages_check, "_cli", return_value=Cli()):
            self.assertEqual(stages_check.sample_paths(self._context(), self.folder, "https://site.test/new"), ["/a/", "/about/", "/b/"])


class DebugBlockTests(unittest.TestCase):
    def test_block_goes_after_the_opening_tag_and_comes_out_again(self):
        config = "<?php\ndefine( 'A', 1 );\n"
        changed = health.with_debug_block(config, "t0k3n")
        self.assertTrue(changed.startswith("<?php\n/* wpmigrate site check"))
        self.assertIn("$_SERVER['HTTP_X_WPMIGRATE_CHECK'] === 't0k3n'", changed)
        self.assertTrue(changed.endswith("define( 'A', 1 );\n"))
        self.assertEqual(health.without_debug_block(changed), config)
        self.assertIsNone(health.with_debug_block("not php", "t"))

    def test_displayed_errors(self):
        body = "<b>Warning</b>: x<br />\n<b>Fatal error</b>:  Uncaught Error: Class \"Redis\" not found in /s/wp-content/object-cache.php:9\nStack trace:\n#0 {main}"
        self.assertEqual(health.displayed_errors(body), ['Fatal error: Uncaught Error: Class "Redis" not found in /s/wp-content/object-cache.php:9'])
        self.assertEqual(health.displayed_errors(HOME_PAGE), [])


class ErrorLogTests(unittest.TestCase):
    def test_recent_fatal_errors(self):
        with TemporaryDirectory() as tmp:
            log = Path(tmp) / "error_log"
            log.write_text("[x] PHP Warning: something\n[y] PHP Fatal error:  Uncaught Error: Class \"Redis\" not found\n")
            self.assertEqual(health.recent_fatal_errors([log], time.time()), ['PHP Fatal error:  Uncaught Error: Class "Redis" not found'])
            old = time.time() - 3600
            os.utime(log, (old, old))
            self.assertEqual(health.recent_fatal_errors([log], time.time()), [])


if __name__ == "__main__":
    unittest.main()

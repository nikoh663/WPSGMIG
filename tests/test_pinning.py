"""Reaching the original site at a fixed IP when its domain points to this server."""

import http.server
import os
import shutil
import ssl
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from wpmigrate.engine import pinning, reprint, stages_reach
from wpmigrate.engine.context import Options
from wpmigrate.engine.errors import MigrationError
from wpmigrate.engine.http import HttpClient
from wpmigrate.engine.prompts import ScriptedPrompter

NAME = "old-site.test"


def make_cert(folder: Path) -> tuple[Path, Path]:
    key, cert = folder / "key.pem", folder / "cert.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out", str(cert), "-days", "2",
         "-subj", f"/CN={NAME}", "-addext", f"subjectAltName=DNS:{NAME},DNS:www.{NAME}"],
        check=True, capture_output=True,
    )
    return key, cert


class _Handler(http.server.BaseHTTPRequestHandler):
    seen: list = []

    def do_GET(self):  # noqa: N802
        _Handler.seen.append((self.headers.get("Host"), getattr(self.connection, "server_hostname", None), self.path))
        body = b"<html><link href='/wp-content/x.css'>old server</html>"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@unittest.skipUnless(shutil.which("openssl"), "needs openssl")
class PinnedTransportTests(unittest.TestCase):
    """A real TLS server on 127.0.0.1 with a certificate for old-site.test only."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        key, cls.cert = make_cert(Path(cls.tmp.name))
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cls.cert, key)
        names = []
        context.sni_callback = lambda sock, name, ctx: names.append(name)
        cls.sni = names
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.server.socket = context.wrap_socket(cls.server.socket, server_side=True)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.tmp.cleanup()

    def setUp(self):
        _Handler.seen.clear()
        self.sni.clear()
        self.env = mock.patch.dict(os.environ, {"SSL_CERT_FILE": str(self.cert)})
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def test_python_client_dials_the_pinned_ip_with_the_real_name(self):
        client = HttpClient(cookie_file=None, admin_delay=0, max_attempts=1, pins={NAME: "127.0.0.1"})
        response = client.get(f"https://{NAME}:{self.port}/wp-login.php")
        self.assertEqual(response.status, 200)
        self.assertEqual(_Handler.seen[0][0], f"{NAME}:{self.port}")
        self.assertEqual(self.sni, [NAME])

    def test_probe_verifies_the_certificate_for_the_domain(self):
        result = pinning.probe(f"https://{NAME}:{self.port}", "127.0.0.1")
        self.assertTrue(result.ok and result.wordpress, result)
        wrong = pinning.probe(f"https://other.test:{self.port}", "127.0.0.1")
        self.assertFalse(wrong.ok)
        self.assertTrue(wrong.error.startswith("certificate"), wrong.error)

    @unittest.skipUnless(shutil.which("php"), "needs php")
    def test_transfer_engine_shim_pins_curl_inside_a_phar(self):
        """No listening socket: curl_init in the archive is rewritten to add CURLOPT_RESOLVE."""
        with tempfile.TemporaryDirectory() as folder:
            phar = Path(folder) / "fake.phar"
            build = (
                "$p = new Phar($argv[1]); $p->startBuffering();"
                " $p->addFromString('lib/get.php', '<?php function fetch($u, $ca) { $ch = curl_init($u); $x = \\curl_init(); curl_close($x);'"
                " . ' curl_setopt($ch, CURLOPT_CAINFO, $ca); curl_setopt($ch, CURLOPT_RETURNTRANSFER, true); $o = curl_exec($ch);'"
                " . ' if ($o === false) { fwrite(STDERR, curl_error($ch)); exit(1); } return $o; }');"
                " $p->addFromString('main.php', '<?php require __DIR__ . \"/lib/get.php\"; echo function_exists(\"curl_init\") ? fetch($argv[1], $argv[2]) : \"\";');"
                " $p->setStub('<?php Phar::mapPhar(\"fake.phar\"); require \"phar://fake.phar/main.php\"; __HALT_COMPILER();');"
                " $p->stopBuffering();"
            )
            made = subprocess.run(["php", "-d", "phar.readonly=0", "-r", build, str(phar)], capture_output=True, text=True)
            self.assertEqual(made.returncode, 0, made.stderr)
            url = f"https://{NAME}:{self.port}/?reprint-api"
            env = {**os.environ, **reprint.pinned_env({NAME: "127.0.0.1"}, url)}
            argv = ["php", "-r", reprint.LAUNCHER, "--", str(phar), url, str(self.cert)]
            result = subprocess.run(argv, input="[]", env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("old server", result.stdout)
            self.assertEqual(_Handler.seen[-1][0], f"{NAME}:{self.port}")
            self.assertEqual(self.sni[-1], NAME)
            unpinned = subprocess.run(argv, input="[]", env={**os.environ, "NO_PROXY": "*", "no_proxy": "*"}, capture_output=True, text=True, timeout=30)
            self.assertNotEqual(unpinned.returncode, 0, "without the shim the name does not resolve")

    def test_resolve_entries(self):
        self.assertEqual(
            reprint.resolve_entries({"example.com": "203.0.113.5"}, "https://example.com:8443/?reprint-api"),
            ["example.com:80:203.0.113.5", "example.com:443:203.0.113.5", "example.com:8443:203.0.113.5"],
        )


class FolderProbeTests(unittest.TestCase):
    def test_finds_its_own_marker_through_the_web(self):
        with tempfile.TemporaryDirectory() as folder:
            handler = lambda *a, **k: http.server.SimpleHTTPRequestHandler(*a, directory=folder, **k)  # noqa: E731
            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
            server.RequestHandlerClass.log_message = lambda *a: None
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                port = server.server_address[1]
                self.assertTrue(pinning.folder_serves_address(Path(folder), "https://site.test", "127.0.0.1", ports=(("http", port),)))
                self.assertEqual(os.listdir(folder), [], "the marker file is removed again")
                with tempfile.TemporaryDirectory() as elsewhere:
                    self.assertFalse(pinning.folder_serves_address(Path(elsewhere), "https://site.test", "127.0.0.1", ports=(("http", port),)))
            finally:
                server.shutdown()


class FakeState(dict):
    def get(self, key, default=None):
        return super().get(key, default)

    def set(self, key, value):
        self[key] = value

    def stage_done(self, name):
        return name in self.get("done", ())

    def reset_stage(self, name):
        self.setdefault("reset", []).append(name)


def make_ctx(answers=None, **options):
    messages = []
    ctx = SimpleNamespace(
        st=FakeState(source_url="https://www.example.co.uk"), options=Options(**options), prompter=ScriptedPrompter(answers or {}),
        system=SimpleNamespace(which=lambda name: None, home=lambda home=tempfile.mkdtemp(prefix="wpm-home-"): Path(home)), info=messages.append, warn=messages.append, note=messages.append, log=lambda m: None,
    )
    return ctx, messages


OK = pinning.Probe(True, wordpress=True, status=200)


class CheckSourceAddressTests(unittest.TestCase):
    def setUp(self):
        patches = [
            mock.patch.object(stages_reach, "_this_server", return_value=["198.51.100.7"]),
            mock.patch.object(pinning, "old_host_candidates", return_value=[("198.51.100.7", "example.co.uk"), ("203.0.113.5", "mail.example.co.uk")]),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def test_names_cover_www_and_bare(self):
        self.assertEqual(pinning.pins_for("https://www.example.co.uk/blog", "203.0.113.5"), {"www.example.co.uk": "203.0.113.5", "example.co.uk": "203.0.113.5"})

    def test_address_elsewhere_changes_nothing(self):
        ctx, _ = make_ctx()
        with mock.patch.object(stages_reach, "where_address_leads", return_value="elsewhere"):
            stages_reach.check_source_address(ctx)
        self.assertNotIn("source_ip", ctx.st)

    def test_loop_suggests_the_public_dns_address_and_pins_it(self):
        ctx, messages = make_ctx()
        with mock.patch.object(stages_reach, "where_address_leads", return_value="this-folder"), \
                mock.patch.object(pinning, "probe", return_value=OK) as probe:
            stages_reach.check_source_address(ctx)
        self.assertEqual(ctx.st["source_ip"], "203.0.113.5")
        self.assertEqual(probe.call_args_list[0].args[1], "203.0.113.5", "this server's own address is never suggested")
        self.assertTrue(any("leads back to this server" in str(m) for m in messages))

    def test_typed_address_is_checked_and_retried(self):
        ctx, messages = make_ctx({"source_ip": ["not an ip", "198.51.100.7", "203.0.113.9"]})
        with mock.patch.object(stages_reach, "where_address_leads", return_value="this-folder"), \
                mock.patch.object(pinning, "old_host_candidates", return_value=[]), \
                mock.patch.object(pinning, "probe", return_value=OK):
            stages_reach.check_source_address(ctx)
        self.assertEqual(ctx.st["source_ip"], "203.0.113.9")
        self.assertTrue(any("this server's own address" in str(m) for m in messages))

    def test_an_address_that_serves_this_folder_is_refused_as_this_server(self):
        with tempfile.TemporaryDirectory() as base:
            folder = Path(base, "www", "example.co.uk", "public_html")
            folder.mkdir(parents=True)
            ctx, messages = make_ctx({"source_ip": ["203.0.113.20", "203.0.113.5"]}, start_dir=folder)
            served = lambda f, url, ip=None, **k: ip == "203.0.113.20"  # noqa: E731
            with mock.patch.object(stages_reach, "where_address_leads", return_value="this-folder"), \
                    mock.patch.object(pinning, "old_host_candidates", return_value=[]), \
                    mock.patch.object(pinning, "folder_serves_address", side_effect=served), \
                    mock.patch.object(pinning, "probe", return_value=OK):
                stages_reach.check_source_address(ctx)
        self.assertEqual(ctx.st["source_ip"], "203.0.113.5")
        self.assertTrue(any("203.0.113.20 is this server's own address" in str(m) for m in messages))

    def test_unattended_without_an_address_stops_with_the_option_to_use(self):
        ctx, _ = make_ctx()
        with mock.patch.object(stages_reach, "where_address_leads", return_value="this-folder"), \
                mock.patch.object(pinning, "old_host_candidates", return_value=[]):
            with self.assertRaises(MigrationError) as caught:
                stages_reach.check_source_address(ctx)
        self.assertEqual(caught.exception.code, "SOURCE_POINTS_HERE")
        self.assertIn("--source-ip", caught.exception.next_step)

    def test_option_is_verified_and_used_without_detection(self):
        ctx, _ = make_ctx(source_ip="203.0.113.5")
        with mock.patch.object(stages_reach, "where_address_leads") as leads, mock.patch.object(pinning, "probe", return_value=OK):
            stages_reach.check_source_address(ctx)
        leads.assert_not_called()
        self.assertEqual(ctx.st["source_ip"], "203.0.113.5")

    def test_wordpress_in_this_folder_defaults_to_the_old_server_and_redoes_source_steps(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "wp-config.php").write_text("<?php")
            ctx, _ = make_ctx(start_dir=Path(folder))
            ctx.st["done"] = ("login", "plugin")
            with mock.patch.object(stages_reach, "where_address_leads", return_value="this-folder"), \
                    mock.patch.object(pinning, "probe", return_value=OK):
                stages_reach.check_source_address(ctx)
        self.assertIn("source_on_this_server", ctx.prompter.asked)
        self.assertEqual(ctx.st["source_ip"], "203.0.113.5")
        self.assertEqual(ctx.st["reset"], ["login", "plugin", "authorize"])
        self.assertFalse(ctx.st["authorized"])

    def test_wordpress_on_this_server_asks_and_defaults_to_carry_on(self):
        ctx, _ = make_ctx()
        with mock.patch.object(stages_reach, "where_address_leads", return_value="here"), \
                mock.patch.object(pinning, "probe", return_value=OK):
            stages_reach.check_source_address(ctx)
        self.assertNotIn("source_ip", ctx.st)
        self.assertIn("source_on_this_server", ctx.prompter.asked)

    def test_no_wordpress_at_the_address_asks_for_the_old_server(self):
        ctx, _ = make_ctx({"source_ip": "203.0.113.5"})
        empty = pinning.Probe(True, wordpress=False, status=200)
        with mock.patch.object(stages_reach, "where_address_leads", return_value="here"), \
                mock.patch.object(pinning, "old_host_candidates", return_value=[]), \
                mock.patch.object(pinning, "probe", side_effect=[empty, OK]):
            stages_reach.check_source_address(ctx)
        self.assertEqual(ctx.st["source_ip"], "203.0.113.5")

    def test_an_address_from_an_earlier_copy_is_suggested_after_checking(self):
        ctx, _ = make_ctx()
        stages_reach.remember_ip(ctx, "203.0.113.77", "other-site.co.uk")
        with mock.patch.object(stages_reach, "where_address_leads", return_value="this-folder"), \
                mock.patch.object(pinning, "old_host_candidates", return_value=[]), \
                mock.patch.object(pinning, "probe", return_value=OK):
            stages_reach.check_source_address(ctx)
        self.assertEqual(ctx.st["source_ip"], "203.0.113.77")

    def test_mail_names_in_public_dns_are_candidates(self):
        answers = {
            ("example.co.uk", "MX"): ["mail.example.co.uk"],
            ("example.co.uk", "A"): ["198.51.100.7"],
            ("mail.example.co.uk", "A"): ["203.0.113.5"],
        }
        with mock.patch.object(pinning, "_doh", side_effect=lambda name, rtype, **k: answers.get((name, rtype), [])):
            found = pinning.old_host_candidates("www.example.co.uk")
        self.assertEqual(found, [("198.51.100.7", "example.co.uk"), ("203.0.113.5", "mail.example.co.uk")])

    def test_same_server_copy_with_the_original_files_here_is_left_alone(self):
        with tempfile.TemporaryDirectory() as base:
            original = Path(base, "www", "example.co.uk", "public_html")
            target = original / "new"
            target.mkdir(parents=True)
            (original / "wp-config.php").write_text("<?php")
            self.assertEqual(stages_reach.original_files_here(target, "https://www.example.co.uk"), original)
            self.assertIsNone(stages_reach.original_files_here(original, "https://www.example.co.uk"))


if __name__ == "__main__":
    unittest.main()


class HostsLineTests(unittest.TestCase):
    def test_uses_this_servers_own_address_never_the_domain_or_the_old_server(self):
        from wpmigrate.engine import stages_finish
        ctx, _ = make_ctx()
        ctx.st["source_ip"] = "185.199.220.38"
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.object(stages_finish.dest, "server_ip_candidates", return_value=["185.199.220.38", "35.214.1.2"]), \
                mock.patch.object(pinning, "resolve_all", return_value=["35.214.9.9"]), \
                mock.patch.object(pinning, "folder_serves_address", return_value=False), \
                mock.patch.object(stages_finish.dest, "serves_site", return_value=False):
            ctx.st.update = ctx.st.update
            entry = stages_finish._hosts_entry(ctx, Path(folder), "https://www.example.co.uk")
        self.assertTrue(entry["hosts_line"].startswith("35.214.1.2 "))

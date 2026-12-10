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

from wpmigrate.engine import pinning, stages_reach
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

    @unittest.skipUnless(shutil.which("curl"), "needs curl")
    def test_proxy_tunnels_curl_to_the_pinned_ip(self):
        with pinning.PinProxy({NAME: "127.0.0.1"}) as proxy:
            env = {**os.environ, **proxy.child_env()}
            ok = subprocess.run(["curl", "-sS", "--cacert", str(self.cert), f"https://{NAME}:{self.port}/hello"], env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(ok.returncode, 0, ok.stderr)
            self.assertIn("old server", ok.stdout)
            self.assertEqual(self.sni[-1], NAME)
            other = subprocess.run(["curl", "-sS", "-o", "/dev/null", "-w", "%{http_code}", f"https://example.invalid:{self.port}/"], env=env, capture_output=True, text=True, timeout=20)
            self.assertNotEqual(other.returncode, 0)
            stolen = dict(env, **{key: f"http://127.0.0.1:{proxy.port}" for key, value in proxy.child_env().items() if value})
            refused = subprocess.run(["curl", "-sS", "--cacert", str(self.cert), f"https://{NAME}:{self.port}/"], env=stolen, capture_output=True, text=True, timeout=20)
            self.assertNotEqual(refused.returncode, 0, "the proxy must want its password")

    @unittest.skipUnless(shutil.which("php"), "needs php")
    def test_php_curl_with_all_proxy_like_the_transfer_engine(self):
        script = (
            "$ch = curl_init($argv[1]);"
            " $p = getenv('ALL_PROXY'); if ($p) { curl_setopt($ch, CURLOPT_PROXY, $p); }"
            " curl_setopt($ch, CURLOPT_CAINFO, $argv[2]); curl_setopt($ch, CURLOPT_RETURNTRANSFER, true);"
            " $out = curl_exec($ch); if ($out === false) { fwrite(STDERR, curl_error($ch)); exit(1); } echo $out;"
        )
        with pinning.PinProxy({NAME: "127.0.0.1"}) as proxy:
            env = {**os.environ, **proxy.child_env(), "no_proxy": NAME}
            env.update(proxy.child_env())
            result = subprocess.run(["php", "-r", script, f"https://{NAME}:{self.port}/?reprint-api", str(self.cert)], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("old server", result.stdout)
        self.assertEqual(_Handler.seen[-1][0], f"{NAME}:{self.port}")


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
        return False


def make_ctx(answers=None, **options):
    messages = []
    ctx = SimpleNamespace(
        st=FakeState(source_url="https://www.example.co.uk"), options=Options(**options), prompter=ScriptedPrompter(answers or {}),
        system=SimpleNamespace(which=lambda name: None), info=messages.append, warn=messages.append, note=messages.append, log=lambda m: None,
    )
    return ctx, messages


OK = pinning.Probe(True, wordpress=True, status=200)


class CheckSourceAddressTests(unittest.TestCase):
    def setUp(self):
        patches = [
            mock.patch.object(stages_reach, "_this_server", return_value=["198.51.100.7"]),
            mock.patch.object(pinning, "public_dns", return_value=["198.51.100.7", "203.0.113.5"]),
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
                mock.patch.object(pinning, "public_dns", return_value=[]), \
                mock.patch.object(pinning, "probe", return_value=OK):
            stages_reach.check_source_address(ctx)
        self.assertEqual(ctx.st["source_ip"], "203.0.113.9")
        self.assertTrue(any("this server's own address" in str(m) for m in messages))

    def test_unattended_without_an_address_stops_with_the_option_to_use(self):
        ctx, _ = make_ctx()
        with mock.patch.object(stages_reach, "where_address_leads", return_value="this-folder"), \
                mock.patch.object(pinning, "public_dns", return_value=[]):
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
                mock.patch.object(pinning, "public_dns", return_value=[]), \
                mock.patch.object(pinning, "probe", side_effect=[empty, OK]):
            stages_reach.check_source_address(ctx)
        self.assertEqual(ctx.st["source_ip"], "203.0.113.5")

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

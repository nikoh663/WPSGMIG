import os
import pty
import select
import time
import unittest

from wpmigrate.engine.browser_session import PasteNotUnderstood, looks_unfinished, parse_paste
from wpmigrate.engine.errors import SourceStepFailed
from wpmigrate.engine.http import Response
from wpmigrate.engine.source import BrowserSessionRejected, SourceSite

H = "0123456789abcdef0123456789abcdef"
LOGGED_IN = f"wordpress_logged_in_{H}=admin%7C1700000000%7Ctok%7Chmac"
SEC = f"wordpress_sec_{H}=admin%7C1700000000%7Ctok%7Chmac2"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"

CHROME_BASH = f"""curl 'https://example.com/wp-admin/' \\
  -H 'accept: text/html,application/xhtml+xml' \\
  -H 'accept-language: en-GB,en;q=0.9' \\
  -b '_ga=GA1.1.1; wp-settings-time-1=1700000000; {SEC}; {LOGGED_IN}' \\
  -H 'priority: u=0, i' \\
  -H 'user-agent: {UA}'"""

FIREFOX_BASH = f"""curl 'https://example.com/wp-admin/' --compressed -H 'User-Agent: Mozilla/5.0 (X11; Linux x86_64; rv:133.0) Gecko/20100101 Firefox/133.0' -H 'Accept: text/html' -H 'Connection: keep-alive' -H 'Cookie: {LOGGED_IN}; {SEC}; _gid=1' -H 'Upgrade-Insecure-Requests: 1'"""

CHROME_CMD = f"""curl ^"https://example.com/wp-admin/^" ^
  -H ^"accept: text/html^" ^
  -b ^"{SEC.replace('%', '^%')}; {LOGGED_IN.replace('%', '^%')}^" ^
  -H ^"user-agent: {UA}^\""""

POWERSHELL = f"""$session = New-Object Microsoft.PowerShell.Commands.WebRequestSession
$session.UserAgent = "{UA}"
$session.Cookies.Add((New-Object System.Net.Cookie("wordpress_sec_{H}", "admin%7C1700000000%7Ctok%7Chmac2", "/wp-admin", "example.com")))
$session.Cookies.Add((New-Object System.Net.Cookie("wordpress_logged_in_{H}", "admin%7C1700000000%7Ctok%7Chmac", "/", "example.com")))
Invoke-WebRequest -UseBasicParsing -Uri "https://example.com/wp-admin/" `
-WebSession $session `
-Headers @{{
"authority"="example.com"
  "accept"="text/html"
}}"""


class ParsePasteTests(unittest.TestCase):
    def check(self, session, *, url="https://example.com/wp-admin/", ua=UA):
        names = [name for name, _ in session.cookies]
        self.assertIn(f"wordpress_logged_in_{H}", names)
        self.assertIn(f"wordpress_sec_{H}", names)
        self.assertEqual(dict(session.cookies)[f"wordpress_logged_in_{H}"], "admin%7C1700000000%7Ctok%7Chmac")
        self.assertFalse(any(name.startswith(("_ga", "_gid")) for name in names))
        self.assertEqual(session.url, url)
        self.assertEqual(session.user_agent, ua)
        self.assertEqual(session.host, "example.com")

    def test_chrome_bash(self):
        session = parse_paste(CHROME_BASH)
        self.check(session)
        self.assertIn("wp-settings-time-1", dict(session.cookies))

    def test_firefox_bash(self):
        self.check(parse_paste(FIREFOX_BASH), ua="Mozilla/5.0 (X11; Linux x86_64; rv:133.0) Gecko/20100101 Firefox/133.0")

    def test_chrome_cmd(self):
        self.check(parse_paste(CHROME_CMD))

    def test_powershell(self):
        self.check(parse_paste(POWERSHELL))

    def test_ansi_c_quoting(self):
        text = f"curl 'https://example.com/wp-admin/' -b $'{SEC}; {LOGGED_IN}; x=it\\'s' -H 'user-agent: {UA}'"
        session = parse_paste(text)
        self.check(session)
        self.assertEqual(dict(session.cookies)["x"], "it's")

    def test_plain_cookie_header(self):
        session = parse_paste(f"Cookie: {SEC}; {LOGGED_IN}")
        self.assertEqual(len(session.cookies), 2)
        self.assertIsNone(session.url)
        self.assertIsNone(session.user_agent)
        self.assertEqual(len(parse_paste(f"{LOGGED_IN}; {SEC}").cookies), 2)

    def test_http_site_cookie(self):
        session = parse_paste(f"wordpress_{H}=a%7Cb; {LOGGED_IN}")
        self.assertEqual(len(session.login_cookie_names()), 2)

    def test_not_understood(self):
        for text in ("", "   ", "hello", "curl 'https://example.com/' -H 'accept: */*'", f"Cookie: {SEC}", "curl 'https://example.com/ -b 'a=b"):
            with self.assertRaises(PasteNotUnderstood, msg=text):
                parse_paste(text)

    def test_unfinished(self):
        self.assertTrue(looks_unfinished("curl 'x' \\\n"))
        self.assertTrue(looks_unfinished("curl ^\"x^\" ^\n"))
        self.assertTrue(looks_unfinished("Invoke-WebRequest -Uri \"x\" `\n"))
        self.assertFalse(looks_unfinished("curl 'x' -H 'a: b'\n"))


class FakeClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.cookies = {}
        self.user_agent = "wpmigrate"
        self.saved = False
        self.requests = []

    def clear_cookies(self):
        self.cookies.clear()

    def set_cookie(self, domain, name, value, path="/"):
        self.cookies[name] = (domain, value)

    def has_cookie(self, prefix):
        return any(name.startswith(prefix) for name in self.cookies)

    def save_cookies(self):
        self.saved = True

    def get(self, url, **kwargs):
        self.requests.append((url, self.user_agent))
        status, headers, body, final = self.responses.pop(0)
        if callable(body):
            body = body(self)
        return Response(status, final or url, headers, body.encode())


def response(status=200, headers=None, body="", url=None):
    return (status, headers or {"content-type": "text/html"}, body, url)


ADMIN = '<html><body id="wpadminbar"><a href="https://example.com/wp-login.php?action=logout&amp;_wpnonce=abc123">Log Out</a></body></html>'


class UseBrowserSessionTests(unittest.TestCase):
    def site(self, responses):
        return SourceSite(FakeClient(responses), "https://example.com", lambda message: None)

    def test_accepted(self):
        site = self.site([response(body=ADMIN)])
        site.use_browser_session(parse_paste(CHROME_BASH))
        self.assertTrue(site.client.saved)
        self.assertEqual(site.client.user_agent, UA)
        self.assertEqual(site.client.cookies[f"wordpress_logged_in_{H}"][0], "example.com")
        self.assertEqual(site.client.requests[0], ("https://example.com/wp-admin/", UA))

    def test_www_counts_as_same_site(self):
        site = SourceSite(FakeClient([response(body=ADMIN)]), "https://www.example.com", lambda message: None)
        site.use_browser_session(parse_paste(CHROME_BASH))

    def test_other_site(self):
        site = self.site([])
        with self.assertRaises(BrowserSessionRejected) as caught:
            site.use_browser_session(parse_paste(CHROME_BASH.replace("https://example.com/", "https://other.org/")))
        self.assertEqual(caught.exception.code, "BROWSER_SESSION_OTHER_SITE")

    def test_rejected(self):
        site = self.site([response(302, {"location": "https://example.com/wp-login.php?redirect_to=x"})])
        with self.assertRaises(BrowserSessionRejected) as caught:
            site.use_browser_session(parse_paste(CHROME_BASH))
        self.assertEqual(caught.exception.code, "BROWSER_SESSION_REJECTED")
        self.assertEqual(site.client.cookies, {})

    def test_challenge_goes_to_manual(self):
        site = self.site([response(403, {"content-type": "text/html", "cf-mitigated": "challenge"}, "Just a moment...")])
        with self.assertRaises(SourceStepFailed):
            site.use_browser_session(parse_paste(CHROME_BASH))

    def test_logout(self):
        def logged_out(client):
            client.cookies.clear()  # WordPress expires the cookies
            return ""
        site = self.site([response(body=ADMIN), response(302, {"location": "https://example.com/wp-login.php?loggedout=true"}, logged_out)])
        site.client.set_cookie("example.com", f"wordpress_logged_in_{H}", "x")
        self.assertTrue(site.logout())
        self.assertEqual(site.client.requests[1][0], "https://example.com/wp-login.php?action=logout&_wpnonce=abc123")

    def test_logout_without_session(self):
        self.assertFalse(self.site([]).logout())


class HiddenPasteTests(unittest.TestCase):
    """read_hidden_paste in a real pseudo-terminal, as when pasting over SSH."""

    def run_in_pty(self, chunks, *, pause=0.05):
        read_end, write_end = os.pipe()
        pid, fd = pty.fork()
        if pid == 0:  # child
            os.close(read_end)
            try:
                from wpmigrate.cli import read_hidden_paste
                text = read_hidden_paste("> ", settle_seconds=0.3)
                os.write(write_end, ("OK:" + text).encode())
            except EOFError:
                os.write(write_end, b"EOF")
            finally:
                os._exit(0)
        os.close(write_end)
        screen = b""
        time.sleep(0.3)
        for chunk in chunks:
            os.write(fd, chunk.encode())
            time.sleep(pause)
        deadline = time.time() + 10
        result = b""
        while time.time() < deadline:
            ready, _, _ = select.select([read_end, fd], [], [], 0.2)
            if fd in ready:
                try:
                    screen += os.read(fd, 65536)
                except OSError:
                    pass
            if read_end in ready:
                part = os.read(read_end, 1 << 20)
                if not part:
                    break
                result += part
        os.waitpid(pid, 0)
        os.close(read_end)
        return result.decode(), screen.decode(errors="replace")

    def test_multiline_paste_hidden(self):
        result, screen = self.run_in_pty([CHROME_BASH + "\r"])
        self.assertTrue(result.startswith("OK:"), result)
        self.assertEqual(parse_paste(result[3:]).user_agent, UA)
        self.assertNotIn("hmac", screen)  # nothing echoed

    def test_long_single_line(self):
        long_cookie = "x=" + "a" * 6000
        result, _ = self.run_in_pty([f"Cookie: {long_cookie}; {LOGGED_IN}; {SEC}\r"])
        self.assertEqual(len(parse_paste(result[3:]).cookies), 3)

    def test_paste_in_pieces(self):
        half = len(CHROME_BASH) // 2
        result, _ = self.run_in_pty([CHROME_BASH[:half], CHROME_BASH[half:] + "\r"], pause=0.15)
        self.check_ok(result)

    def test_powershell_with_unmarked_lines(self):
        result, _ = self.run_in_pty([POWERSHELL.replace("\n", "\r") + "\r"])
        self.check_ok(result)

    def test_enter_alone(self):
        result, _ = self.run_in_pty(["\r"])
        self.assertEqual(result, "OK:")

    def check_ok(self, result):
        self.assertTrue(result.startswith("OK:"), result)
        self.assertEqual(len(parse_paste(result[3:]).login_cookie_names()), 2)


if __name__ == "__main__":
    unittest.main()

"""Getting reprint.phar: the fallback address, and paths given by the person."""

import unittest
import urllib.error
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from wpmigrate import constants
from wpmigrate.engine import stages_source
from wpmigrate.engine.errors import RequirementsFailed

FIRST, SECOND = constants.REPRINT_PHAR_URLS
PHP = SimpleNamespace(path="/usr/bin/php", version_text="8.6.1")


class TransferEngineTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.tools = self.home / "tools"
        self.tools.mkdir()
        self.saved = self.tools / "reprint.phar"
        self.requested = []

    def run_engine(self, answers=None, reprint_phar=None):
        """``answers``: what each address gives, file text or an error."""
        def run(argv, timeout=None):
            # Like PHP: a folder gives exit code 0 and no output.
            path = Path(argv[1])
            works = path.is_file() and path.read_text() == "good"
            return SimpleNamespace(returncode=0, stdout="v0.11.13\n" if works else "", stderr="")

        def download(url, target, *, user_agent):
            self.requested.append(url)
            answer = answers[url]
            if isinstance(answer, Exception):
                raise answer
            target.write_text(answer)

        ctx = SimpleNamespace(
            options=SimpleNamespace(reprint_phar=reprint_phar, user_agent="test"),
            p=SimpleNamespace(tools=self.tools), system=SimpleNamespace(run=run, home=lambda: self.home),
            info=lambda message: None, log=lambda message: None,
        )
        with mock.patch.object(stages_source, "download", download):
            return stages_source.transfer_engine(ctx, PHP)

    @staticmethod
    def forbidden():
        return urllib.error.HTTPError(FIRST, 403, "Forbidden", {}, None)

    def test_falls_back_when_wordpress_org_refuses(self):
        self.assertEqual(self.run_engine({FIRST: self.forbidden(), SECOND: "good"}), (self.saved, "v0.11.13"))
        self.assertEqual(self.requested, [FIRST, SECOND])

    def test_falls_back_when_the_file_does_not_run(self):
        self.run_engine({FIRST: "<html>blocked</html>", SECOND: "good"})
        self.assertEqual(self.requested, [FIRST, SECOND])

    def test_working_saved_copy_is_not_downloaded_again(self):
        self.saved.write_text("good")
        self.run_engine()
        self.assertEqual(self.requested, [])

    def test_damaged_saved_copy_is_replaced(self):
        self.saved.write_text("half a file")
        self.run_engine({FIRST: "good"})
        self.assertEqual(self.saved.read_text(), "good")

    def test_both_addresses_failing_names_both(self):
        with self.assertRaises(RequirementsFailed) as caught:
            self.run_engine({FIRST: self.forbidden(), SECOND: OSError("timed out")})
        self.assertIn("403", caught.exception.what)
        self.assertIn("timed out", caught.exception.what)
        self.assertIn(f"--reprint-phar={self.home / 'reprint.phar'}", caught.exception.next_step)

    def test_folder_is_explained_and_never_advised_to_be_deleted(self):
        site = self.home / "public_html"
        site.mkdir()
        with self.assertRaises(RequirementsFailed) as caught:
            self.run_engine(reprint_phar=str(site))
        self.assertIn("folder", caught.exception.what)
        self.assertNotIn("delete", str(caught.exception).lower())

    def test_folder_holding_the_file_is_accepted(self):
        (self.home / "reprint.phar").write_text("good")
        self.assertEqual(self.run_engine(reprint_phar=str(self.home))[0], self.home / "reprint.phar")

    def test_given_file_that_does_not_run_is_kept(self):
        given = self.home / "mine.phar"
        given.write_text("bad")
        with self.assertRaises(RequirementsFailed) as caught:
            self.run_engine(reprint_phar=str(given))
        self.assertNotIn("delete", str(caught.exception).lower())
        self.assertTrue(given.exists())


if __name__ == "__main__":
    unittest.main()

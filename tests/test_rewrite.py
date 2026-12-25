"""Tests for WordPress's rules in .htaccess."""

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from wpmigrate.engine import rewrite
from wpmigrate.engine.system import LocalSystem
from wpmigrate.engine.wpcli import WpCli

STANDARD = rewrite.default_block("/") + "\n"
# What SiteGround Speed Optimizer leaves when it creates the file itself.
PLUGIN_ONLY = "# SGO Unset Vary\n  Header unset Vary\n# SGO Unset Vary END\n"


class RuleTests(unittest.TestCase):
    def test_has_rules(self):
        self.assertTrue(rewrite.has_rules(STANDARD))
        self.assertTrue(rewrite.has_rules("RewriteEngine On\r\nRewriteRule ^(.*)$ /index.php?q=$1 [L,QSA]\r\n"))
        self.assertTrue(rewrite.has_rules("FallbackResource /index.php\n"))
        self.assertTrue(rewrite.has_rules(rewrite.default_block("/", "subfolders")))
        for text in ("", PLUGIN_ONLY, "# BEGIN WordPress\n# END WordPress\n", "# RewriteRule . /index.php [L]\n",
                     "RewriteRule ^index\\.php$ - [L]\n", "RewriteRule ^shop$ /index.php?p=3 [L]\n",
                     "RewriteRule ^(.*)$ https://example.com/$1 [R=301,L]\n"):
            self.assertFalse(rewrite.has_rules(text), text)

    def test_new_file(self):
        self.assertEqual(rewrite.with_rules("", "/"), STANDARD)
        self.assertIn("RewriteBase /blog/\n", rewrite.with_rules("", "/blog"))
        self.assertIn("RewriteRule . /blog/index.php [L]", rewrite.with_rules("", "/blog"))

    def test_other_rules_stay_in_front(self):
        self.assertEqual(rewrite.with_rules(PLUGIN_ONLY, "/"), PLUGIN_ONLY + "\n" + STANDARD)

    def test_empty_block_is_filled_in_place(self):
        text = "Before 1\n# BEGIN WordPress\n# The directives between the markers\n# END WordPress\nAfter 1\n"
        self.assertEqual(rewrite.with_rules(text, "/"), "Before 1\n" + STANDARD + "After 1\n")

    def test_half_a_marker_pair(self):
        text = rewrite.with_rules("# BEGIN WordPress\nHeader set X 1\n", "/")
        self.assertEqual(text, "Header set X 1\n\n" + STANDARD)

    def test_existing_rules_only_get_the_path(self):
        self.assertEqual(rewrite.with_rules(STANDARD, "/"), STANDARD)
        self.assertEqual(rewrite.with_rules(STANDARD, "/new"), rewrite.default_block("/new") + "\n")
        own = "RewriteEngine On\nRewriteRule . /index.php [L]\n"
        self.assertEqual(rewrite.with_rules(own, "/"), own)

    def test_repeating_changes_nothing(self):
        for text in ("", PLUGIN_ONLY, STANDARD):
            once = rewrite.with_rules(text, "/a")
            self.assertEqual(rewrite.with_rules(once, "/a"), once)

    def test_multisite(self):
        self.assertEqual(rewrite.multisite_kind("<?php define('MULTISITE', true); define( 'SUBDOMAIN_INSTALL', false );"), "subfolders")
        self.assertEqual(rewrite.multisite_kind("<?php define('MULTISITE', TRUE); define('SUBDOMAIN_INSTALL', true);"), "subdomains")
        self.assertEqual(rewrite.multisite_kind("<?php // define('MULTISITE', true);\n"), "")
        self.assertIn("RewriteRule ^([_0-9a-zA-Z-]+/)?(.*\\.php)$ $2 [L]", rewrite.default_block("/", "subfolders"))
        self.assertIn("RewriteRule ^(.*\\.php)$ $1 [L]", rewrite.default_block("/", "subdomains"))

    def test_file(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            file = folder / ".htaccess"
            self.assertEqual(rewrite.ensure_rules(folder, "https://example.com"), "created")
            self.assertEqual(file.read_text(), STANDARD)
            self.assertEqual(rewrite.ensure_rules(folder, "https://example.com"), "")
            self.assertEqual(rewrite.ensure_rules(folder, "https://example.com/new"), "adjusted")
            file.write_bytes(b"# caf\xe9 \xc3\xa9\r\nHeader set X 1\r\n")
            os.chmod(file, 0o640)
            self.assertEqual(rewrite.ensure_rules(folder, "https://example.com"), "added")
            self.assertTrue(file.read_bytes().startswith(b"# caf\xe9 \xc3\xa9\r\nHeader set X 1"))
            self.assertEqual(file.stat().st_mode & 0o777, 0o644)

    def test_unreadable_files_are_corrected(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "wp-content").mkdir()
            for name, mode in ((".htaccess", 0o644), ("wp-content/.htaccess", 0o600), ("wp-config.php", 0o600)):
                (folder / name).write_text("")
                os.chmod(folder / name, mode)
            self.assertEqual(rewrite.make_readable(folder), [folder / "wp-content" / ".htaccess"])
            self.assertEqual((folder / "wp-content" / ".htaccess").stat().st_mode & 0o777, 0o644)
            self.assertEqual((folder / "wp-config.php").stat().st_mode & 0o777, 0o600)
            self.assertEqual(rewrite.make_readable(folder), [])

    def test_wp_cli_leaves_readable_files(self):
        with TemporaryDirectory() as tmp:
            WpCli(LocalSystem(), ["sh", "-c", "touch made"]).run(Path(tmp), [])
            self.assertEqual((Path(tmp) / "made").stat().st_mode & 0o777, 0o644)
            LocalSystem().run(["touch", "private"], cwd=tmp)
            self.assertEqual((Path(tmp) / "private").stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()

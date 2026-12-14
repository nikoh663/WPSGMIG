"""Tests for the state file, the lock and the stage runner's resume logic."""

import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from wpmigrate.engine import runner as runner_module
from wpmigrate.engine.context import Context, Options, Secrets
from wpmigrate.engine.errors import AlreadyRunning
from wpmigrate.engine.events import EventList, Status
from wpmigrate.engine.prompts import ScriptedPrompter
from wpmigrate.engine.state import RunLock, SitePaths, StateStore, site_slug
from wpmigrate.engine.system import LocalSystem
from wpmigrate.redact import Redactor


class StateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.paths = SitePaths(Path(self.tmp.name) / "site")
        self.paths.create()

    def tearDown(self):
        self.tmp.cleanup()

    def test_private_permissions(self):
        store = StateStore(self.paths)
        store.set("source_url", "https://example.com")
        self.assertEqual(self.paths.root.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.paths.state_file.stat().st_mode & 0o777, 0o600)

    def test_round_trip_and_stages(self):
        store = StateStore(self.paths)
        store.update({"a": 1})
        store.mark_stage("download", "done")
        again = StateStore(self.paths)
        self.assertEqual(again.get("a"), 1)
        self.assertTrue(again.stage_done("download"))
        again.reset_stage("download")
        self.assertFalse(StateStore(self.paths).stage_done("download"))

    def test_refuses_secrets(self):
        store = StateStore(self.paths)
        with self.assertRaises(ValueError):
            store.set("dest_db", {"name": "x", "password": "hunter2"})
        self.assertNotIn("hunter2", self.paths.state_file.read_text() if self.paths.state_file.exists() else "")

    def test_destructive_steps_recorded_once(self):
        store = StateStore(self.paths)
        self.assertFalse(store.destructive_done("existing_site_removed"))
        store.record_destructive_started("existing_site_removed")
        self.assertTrue(StateStore(self.paths).destructive_started("existing_site_removed"))
        store.record_destructive("existing_site_removed", entries=["wp-admin"])
        again = StateStore(self.paths)
        self.assertTrue(again.destructive_done("existing_site_removed"))
        self.assertFalse(again.destructive_started("existing_site_removed"))

    def test_damaged_state_file(self):
        self.paths.state_file.write_text("{not json")
        with self.assertRaises(Exception) as caught:
            StateStore(self.paths)
        self.assertIn("damaged", str(caught.exception))

    def test_lock_excludes_second_run(self):
        first = RunLock(self.paths)
        first.acquire()
        try:
            with self.assertRaises(AlreadyRunning):
                RunLock(self.paths).acquire()
        finally:
            first.release()
        RunLock(self.paths).acquire()

    def test_site_slug(self):
        self.assertEqual(site_slug("https://Example.com/blog/"), "example.com_blog")
        self.assertEqual(site_slug("https://a.b:8443"), "a.b_8443")


class ResumeTests(unittest.TestCase):
    """The runner skips finished stages and continues after the last one."""

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.calls = []
        self.failures_left = {"download": 1}

    def tearDown(self):
        self.tmp.cleanup()

    def _context(self, answers):
        system = LocalSystem()
        system.home = lambda: self.home  # type: ignore[method-assign]
        return Context(
            system=system,
            prompter=ScriptedPrompter(answers),
            sink=EventList(),
            options=Options(source_url="https://example.com", admin_user="admin", new_site_url="https://example.com", start_dir=self.home),
            secrets=Secrets("pw", "dbpw"),
            redactor=Redactor(),
        )

    def _fake(self, name, fail_once=False):
        def stage(ctx):
            self.calls.append(name)
            if fail_once and self.failures_left.get(name):
                self.failures_left[name] -= 1
                from wpmigrate.engine.errors import TransferFailed
                raise TransferFailed("boom", "again")
        return stage

    def test_resume_after_failure(self):
        stages = [(name, name, self._fake(name, fail_once=(name == "download"))) for name in runner_module.STAGE_NAMES]
        stages[0] = ("collect", "collect", runner_module.stage_collect)
        with mock.patch.object(runner_module, "STAGES", stages), mock.patch.object(runner_module, "stage_collect", runner_module.stage_collect):
            ctx = self._context({})
            code = runner_module.Engine(ctx).run()
            self.assertEqual(code, 12)
            self.assertEqual(self.calls, ["requirements", "login", "plugin", "authorize", "download"])
            self.calls.clear()
            ctx = self._context({})
            code = runner_module.Engine(ctx).run()
            self.assertEqual(code, 0)
            self.assertEqual(self.calls, ["download", "destination", "deploy", "check", "cleanup_source", "summary"])
            failed = [event for event in ctx.sink.events if event.status == Status.FAILED]
            self.assertEqual(failed, [])

    def test_state_has_no_password(self):
        stages = [(name, name, self._fake(name)) for name in runner_module.STAGE_NAMES]
        stages[0] = ("collect", "collect", runner_module.stage_collect)
        with mock.patch.object(runner_module, "STAGES", stages):
            ctx = self._context({})
            runner_module.Engine(ctx).run()
            text = ctx.p.state_file.read_text()
            self.assertNotIn('"pw"', text)
            self.assertNotIn("dbpw", text)
            self.assertEqual(json.loads(text)["data"]["admin_user"], "admin")


class FreshStartTests(unittest.TestCase):
    """Starting over forgets the earlier attempt but nothing outside the tool's own folder."""

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.calls = []

    def tearDown(self):
        self.tmp.cleanup()

    def _context(self, answers, **options):
        system = LocalSystem()
        system.home = lambda: self.home  # type: ignore[method-assign]
        values = {"source_url": "https://example.com", "admin_user": "admin", "new_site_url": "https://example.com", "start_dir": self.home}
        values.update(options)
        return Context(system=system, prompter=ScriptedPrompter(answers), sink=EventList(), options=Options(**values), secrets=Secrets("pw", "dbpw"), redactor=Redactor())

    def _stages(self, fail_at=None):
        def make(name):
            def stage(ctx):
                self.calls.append(name)
                if name == "plugin":
                    ctx.st.update({"plugin_installed_by_tool": bool(ctx.st.get("plugin_installed_by_tool", False)) or not ctx.st.get("earlier_key_ids")})
                if name == "authorize":
                    ctx.st.update({"authorized": True, "auth_scheme": "key", "key_id": "k1", "enrolled_key_id": "k1"})
                if name == "destination":
                    ctx.st.update({"dest_folder": str(self.home / "site")})
                    ctx.st.record_destructive("other_files", action="backup", backup=str(ctx.p.backups / "b1"), entries=["x"])
                    (ctx.p.backups / "b1").mkdir(parents=True, exist_ok=True)
                    (ctx.p.download / "file").write_text("downloaded")
                    (ctx.p.tools / "reprint.phar").write_text("phar")
                if name == fail_at:
                    from wpmigrate.engine.errors import DestinationFailed
                    raise DestinationFailed("boom", "again")
            return stage
        stages = [(name, name, make(name)) for name in runner_module.STAGE_NAMES]
        stages[0] = ("collect", "collect", runner_module.stage_collect)
        return stages

    def _fail_once(self):
        with mock.patch.object(runner_module, "STAGES", self._stages(fail_at="deploy")):
            ctx = self._context({})
            self.assertEqual(runner_module.Engine(ctx).run(), 13)
        self.calls.clear()
        return ctx.p

    def _run_again(self, answers, **options):
        with mock.patch.object(runner_module, "STAGES", self._stages()):
            ctx = self._context(answers, **options)
            code = runner_module.Engine(ctx).run()
        return ctx, code

    def test_continue_is_the_default(self):
        self._fail_once()
        ctx, code = self._run_again({})
        self.assertEqual(code, 0)
        self.assertEqual(self.calls, ["deploy", "check", "cleanup_source", "summary"])

    def test_fresh_option_starts_from_the_beginning(self):
        paths = self._fail_once()
        ctx, code = self._run_again({}, fresh=True)
        self.assertEqual(code, 0)
        self.assertEqual(self.calls, ["requirements", "login", "plugin", "authorize", "download", "destination", "deploy", "check", "cleanup_source", "summary"])
        self.assertNotIn("continue_or_fresh", ctx.prompter.asked)
        # The earlier attempt's progress is set aside, not reused.
        self.assertEqual(len(list(paths.root.glob("state-abandoned-*.json"))), 1)
        # Backups of moved files and the log are kept.
        self.assertTrue((paths.backups / "b1").is_dir())
        self.assertTrue(paths.log_file.exists())
        notes = " ".join(event.message for event in ctx.sink.events)
        self.assertIn("Starting fresh", notes)
        self.assertIn("moved to " + str(paths.backups / "b1"), notes)

    def test_fresh_removes_download_and_tools(self):
        paths = self._fail_once()
        self.assertTrue((paths.download / "file").exists())
        with mock.patch.object(runner_module, "STAGES", self._stages(fail_at="requirements")):
            ctx = self._context({}, fresh=True)
            runner_module.Engine(ctx).run()
        self.assertFalse((paths.download / "file").exists())
        self.assertFalse((paths.tools / "reprint.phar").exists())

    def test_fresh_chosen_when_asked(self):
        self._fail_once()
        ctx, code = self._run_again({"continue_or_fresh": "fresh"})
        self.assertEqual(code, 0)
        self.assertEqual(self.calls[0], "requirements")
        self.assertEqual(len(self.calls), 10)

    def test_fresh_remembers_what_to_tidy_on_the_source(self):
        self._fail_once()
        ctx, _ = self._run_again({}, fresh=True)
        # The helper plugin came from the first attempt; the old token must be removed too.
        self.assertTrue(ctx.st.get("plugin_installed_by_tool"))
        self.assertEqual(ctx.st.get("earlier_key_ids"), ["k1"])

    def test_previous_run_from_this_folder(self):
        self._fail_once()
        ctx, code = self._run_again({"previous_run": "fresh"}, source_url=None)
        self.assertEqual(code, 0)
        self.assertEqual(self.calls[0], "requirements")
        self.assertEqual(ctx.st.get("source_url"), "https://example.com")

    def test_fresh_without_address_suggests_the_earlier_site(self):
        self._fail_once()
        ctx, code = self._run_again({}, source_url=None, fresh=True)
        self.assertEqual(code, 0)
        self.assertEqual(ctx.st.get("source_url"), "https://example.com")
        self.assertEqual(self.calls[0], "requirements")

    def test_fresh_with_damaged_state_file(self):
        paths = self._fail_once()
        paths.state_file.write_text("{not json")
        ctx, code = self._run_again({}, fresh=True)
        self.assertEqual(code, 0)
        self.assertEqual(len(list(paths.root.glob("state-damaged-*.json"))), 1)

    def _leave_half_copy(self, paths, existing_action, **destructive):
        site = self.home / "site"
        (site / "wp-admin").mkdir(parents=True, exist_ok=True)
        (site / "wp-config.php").write_text("<?php")
        (site / "google1234.html").write_text("verify")
        data = json.loads(paths.state_file.read_text())
        data["data"]["existing_action"] = existing_action
        data["destructive"].update(destructive)
        paths.state_file.write_text(json.dumps(data))
        return site

    def test_fresh_offers_to_remove_the_unfinished_copy(self):
        paths = self._fail_once()
        site = self._leave_half_copy(paths, "none")
        ctx, code = self._run_again({"continue_or_fresh": "fresh", "clear_earlier_copy": "remove"})
        self.assertEqual(code, 0)
        self.assertIn("clear_earlier_copy", ctx.prompter.asked)
        self.assertFalse((site / "wp-admin").exists())
        self.assertFalse((site / "wp-config.php").exists())
        self.assertTrue((site / "google1234.html").exists())

    def test_unfinished_copy_left_when_not_wanted(self):
        paths = self._fail_once()
        site = self._leave_half_copy(paths, "keep", old_site_moved={"done": True, "source": "a", "target": "b"})
        ctx, code = self._run_again({"continue_or_fresh": "fresh"})
        self.assertIn("clear_earlier_copy", ctx.prompter.asked)
        self.assertTrue((site / "wp-admin").exists())

    def test_never_offers_to_remove_a_site_that_was_there_before(self):
        paths = self._fail_once()
        # The old site was to be kept, but it had not been moved yet: what is there is still the old site.
        site = self._leave_half_copy(paths, "keep")
        ctx, code = self._run_again({"continue_or_fresh": "fresh"})
        self.assertNotIn("clear_earlier_copy", ctx.prompter.asked)
        self.assertTrue((site / "wp-admin").exists())

    def test_nothing_to_forget_on_first_run(self):
        ctx, code = self._run_again({}, fresh=True)
        self.assertEqual(code, 0)
        self.assertEqual(list(ctx.p.root.glob("state-*.json")), [])


if __name__ == "__main__":
    unittest.main()

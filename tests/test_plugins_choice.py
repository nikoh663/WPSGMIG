"""Which plugins are installed on the copy: the standard ones unless the person opts out."""

import unittest
from types import SimpleNamespace

from wpmigrate import constants
from wpmigrate.engine.context import Options
from wpmigrate.engine.prompts import ScriptedPrompter
from wpmigrate.engine.stages_destination import choose_plugins


class FakeState(dict):
    def get(self, key, default=None):
        return super().get(key, default)

    def set(self, key, value):
        self[key] = value


def make_ctx(answers=None, **options):
    messages = []
    return SimpleNamespace(
        st=FakeState(), options=Options(**options), prompter=ScriptedPrompter(answers or {}),
        info=messages.append, note=messages.append, warn=messages.append, log=messages.append,
    ), messages


class ChoosePluginsTests(unittest.TestCase):
    def test_standard_list_is_shown_and_kept_by_default(self):
        ctx, messages = make_ctx()
        choose_plugins(ctx)
        self.assertEqual(ctx.st["plugins_wanted"], list(constants.DEFAULT_PLUGINS))
        self.assertEqual(ctx.prompter.asked, ["install_default_plugins"])
        self.assertTrue(all(plugin in str(messages[0]) for plugin in constants.DEFAULT_PLUGINS))

    def test_opt_out(self):
        ctx, _ = make_ctx({"install_default_plugins": False})
        choose_plugins(ctx)
        self.assertEqual(ctx.st["plugins_wanted"], [])

    def test_option_gives_another_list(self):
        ctx, _ = make_ctx(install_plugins=("wordfence",), install_plugins_given=True)
        choose_plugins(ctx)
        self.assertEqual(ctx.st["plugins_wanted"], ["wordfence"])

    def test_option_none(self):
        ctx, _ = make_ctx(install_plugins=(), install_plugins_given=True)
        choose_plugins(ctx)
        self.assertEqual(ctx.st["plugins_wanted"], [])
        self.assertEqual(ctx.prompter.asked, [])

    def test_list_saved_by_an_older_version_is_decided_again(self):
        ctx, _ = make_ctx()
        ctx.st["plugins_wanted"] = []
        choose_plugins(ctx)
        self.assertEqual(ctx.st["plugins_wanted"], list(constants.DEFAULT_PLUGINS))
        self.assertEqual(ctx.prompter.asked, ["install_default_plugins"])

    def test_current_decision_is_kept(self):
        ctx, _ = make_ctx({"install_default_plugins": False})
        choose_plugins(ctx)
        ctx.prompter.asked.clear()
        choose_plugins(ctx)
        self.assertEqual(ctx.st["plugins_wanted"], [])
        self.assertEqual(ctx.prompter.asked, [])

    def test_continued_attempt_from_older_version_installs_the_standard_list(self):
        from pathlib import Path
        from unittest import mock
        from wpmigrate.engine import stages_destination
        ctx, messages = make_ctx()
        ctx.st["plugins_wanted"] = []  # saved by 1.4.1 or earlier
        ctx.timed = lambda label: mock.MagicMock()
        tried = []
        def no_cli(ctx):
            tried.append(True)
            raise stages_destination.DestinationFailed("no WP-CLI here", "none")
        with mock.patch.object(stages_destination, "wp_cli", no_cli):
            stages_destination._install_plugins(ctx, Path("/nowhere"))
        self.assertTrue(tried)
        self.assertEqual([r["plugin"] for r in ctx.st["plugin_results"]], list(constants.DEFAULT_PLUGINS))


if __name__ == "__main__":
    unittest.main()

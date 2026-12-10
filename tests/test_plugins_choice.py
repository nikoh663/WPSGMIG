"""Which plugins are installed on the copy: never asked."""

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


def make_ctx(**options):
    messages = []
    return SimpleNamespace(
        st=FakeState(), options=Options(**options), prompter=ScriptedPrompter({}),
        info=messages.append, warn=messages.append, log=messages.append,
    ), messages


class ChoosePluginsTests(unittest.TestCase):
    def test_default_list_without_a_question(self):
        ctx, messages = make_ctx()
        choose_plugins(ctx)
        self.assertEqual(ctx.st["plugins_wanted"], list(constants.DEFAULT_PLUGINS))
        self.assertEqual(ctx.prompter.asked, [])
        self.assertTrue(any(constants.DEFAULT_PLUGINS[0] in str(message) for message in messages))

    def test_option_gives_another_list(self):
        ctx, _ = make_ctx(install_plugins=("wordfence",), install_plugins_given=True)
        choose_plugins(ctx)
        self.assertEqual(ctx.st["plugins_wanted"], ["wordfence"])

    def test_option_none(self):
        ctx, _ = make_ctx(install_plugins=(), install_plugins_given=True)
        choose_plugins(ctx)
        self.assertEqual(ctx.st["plugins_wanted"], [])
        self.assertEqual(ctx.prompter.asked, [])


if __name__ == "__main__":
    unittest.main()

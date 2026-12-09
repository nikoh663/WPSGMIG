"""Which plugins are installed on the copy: asked once per server, then automatic."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from wpmigrate.engine.context import Options
from wpmigrate.engine.prompts import ScriptedPrompter
from wpmigrate.engine.stages_destination import choose_plugins


class FakeState(dict):
    def get(self, key, default=None):
        return super().get(key, default)

    def set(self, key, value):
        self[key] = value


def make_ctx(home: Path, answers=None, **options):
    messages = []
    return SimpleNamespace(
        st=FakeState(), options=Options(**options), prompter=ScriptedPrompter(answers or {}),
        system=SimpleNamespace(home=lambda: home), info=messages.append, warn=messages.append, log=messages.append,
    ), messages


class ChoosePluginsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.settings = self.home / ".wpmigrate" / "settings.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_first_run_asks_once_then_installs_without_asking(self):
        ctx, _ = make_ctx(self.home, {"install_plugins": "akismet,hello-dolly"})
        choose_plugins(ctx)
        self.assertEqual(ctx.st["plugins_wanted"], ["akismet", "hello-dolly"])
        # Next run: no answer available, so asking would raise NoAnswerAvailable.
        ctx, messages = make_ctx(self.home)
        choose_plugins(ctx)
        self.assertEqual(ctx.st["plugins_wanted"], ["akismet", "hello-dolly"])
        self.assertTrue(any("akismet" in str(message) for message in messages))

    def test_saved_none_is_not_asked_again(self):
        self.settings.parent.mkdir(parents=True)
        self.settings.write_text(json.dumps({"install_plugins": []}))
        ctx, _ = make_ctx(self.home)
        choose_plugins(ctx)
        self.assertEqual(ctx.st["plugins_wanted"], [])

    def test_option_overrides_and_is_saved(self):
        self.settings.parent.mkdir(parents=True)
        self.settings.write_text(json.dumps({"install_plugins": ["akismet"]}))
        ctx, _ = make_ctx(self.home, install_plugins=("wordfence",), install_plugins_given=True)
        choose_plugins(ctx)
        self.assertEqual(ctx.st["plugins_wanted"], ["wordfence"])
        self.assertEqual(json.loads(self.settings.read_text())["install_plugins"], ["wordfence"])
        ctx, _ = make_ctx(self.home, install_plugins=(), install_plugins_given=True)  # --install-plugins none
        choose_plugins(ctx)
        self.assertEqual(ctx.st["plugins_wanted"], [])

    def test_asked_only_when_nothing_is_saved(self):
        ctx, _ = make_ctx(self.home)
        choose_plugins(ctx)
        self.assertEqual(ctx.prompter.asked, ["install_plugins"])
        ctx, _ = make_ctx(self.home)
        choose_plugins(ctx)
        self.assertEqual(ctx.prompter.asked, [])


if __name__ == "__main__":
    unittest.main()

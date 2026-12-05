"""Plugin page: kus layout (plugins/ vs plugins/disabled/), cfg-derived modes, live load state, actions."""

import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from helpers import FakeRcon, app, fixture
from test_cfg_catalog import write_tree


class ParsePlugins(unittest.TestCase):
    def test_css_1_0_list_format(self):
        rows = app.parse_plugins(fixture("css_plugins_list.txt"))
        self.assertEqual([r["name"] for r in rows],
                         ["CS2Rcon", "SimpleAdmin", "Deathmatch Core", "Roll The Dice", "MatchZy", "Mystery Plugin"])
        self.assertEqual(rows[3]["author"], "")  # no " by ..." when the plugin has no author
        self.assertEqual((rows[4]["state"], rows[4]["reason"]), ("UNLOADED", "plugin threw during load"))
        self.assertEqual(rows[1]["version"], "1.6.1a")

    def test_garbage(self):
        self.assertEqual(app.parse_plugins(""), [])
        self.assertEqual(app.parse_plugins(None), [])


class PluginCatalog(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="cs2c-plugins-")
        write_tree(self.root)
        plugins = os.path.join(self.root, "addons", "counterstrikesharp", "plugins")
        for rel in ("CS2Rcon", "SimpleAdmin", "disabled/Deathmatch", "disabled/RollTheDice", "disabled/MatchZy",
                    "disabled/WhiteList"):
            d = os.path.join(plugins, rel)
            os.makedirs(d)
            with open(os.path.join(d, os.path.basename(rel) + ".dll"), "wb") as f:
                f.write(b"MZ")
        self.patches = [mock.patch.object(app, "CFG_DIR", os.path.join(self.root, "cfg")),
                        mock.patch.object(app, "PLUGINS_DIR", plugins),
                        mock.patch.object(app, "DISABLED_DIR", os.path.join(plugins, "disabled")),
                        mock.patch.object(app, "WRITE_ROOTS", (plugins,)),
                        mock.patch.object(app, "STATE_FILE", os.path.join(self.root, "mode.txt")),
                        mock.patch.object(app, "AUDIT_FILE", os.path.join(self.root, "audit.log"))]
        for p in self.patches:
            p.start()
        app._cache.clear()
        app.set_mode("deathmatch")
        self.fake = FakeRcon({"css_plugins list": fixture("css_plugins_list.txt")})
        self.rp = mock.patch.object(app, "rcon", self.fake)
        self.rp.start()

    def tearDown(self):
        self.rp.stop()
        for p in reversed(self.patches):
            p.stop()
        app._cache.clear()
        shutil.rmtree(self.root, ignore_errors=True)

    def entries(self):
        r = app.plugin_entries(fresh=True)
        return r, {p["name"]: p for p in r["plugins"]}

    def test_layout_modes_and_load_state(self):
        r, p = self.entries()
        self.assertEqual(p["CS2Rcon"]["load_policy"], "always")
        self.assertEqual((p["CS2Rcon"]["loaded"]["name"], p["CS2Rcon"]["match"]), ("CS2Rcon", "exact"))
        self.assertEqual(p["Deathmatch"]["location"], "plugins/disabled/")
        self.assertEqual(p["Deathmatch"]["modes"], ["deathmatch"])
        self.assertTrue(p["Deathmatch"]["expected"])  # current mode loads it
        self.assertEqual((p["Deathmatch"]["loaded"]["name"], p["Deathmatch"]["match"]), ("Deathmatch Core", "fuzzy"))
        self.assertEqual((p["RollTheDice"]["loaded"]["name"], p["RollTheDice"]["match"]), ("Roll The Dice", "exact"))
        self.assertEqual(p["RollTheDice"]["cfg_names"], ["Roll The Dice"])
        self.assertEqual(p["RollTheDice"]["toggles"], ["settings/enable_dice.cfg"])
        self.assertEqual(p["MatchZy"]["loaded"]["state"], "UNLOADED")
        self.assertFalse(p["MatchZy"]["expected"])
        self.assertEqual(p["WhiteList"]["load_policy"], "not loaded by any cfg")
        self.assertIsNone(p["WhiteList"]["loaded"])
        self.assertEqual([u["name"] for u in r["unmatched"]], ["Mystery Plugin"])
        self.assertIsNone(r["rcon_error"])
        self.assertIn("settings/enable_dice.cfg", [t["file"] for t in r["toggles"]])

    def test_alias_from_cfg_and_ambiguous_fuzzy_is_not_guessed(self):
        items = [{"name": n, "loaded": None, "match": None, "_key": app.normalise(n), "_aliases": a}
                 for n, a in (("K4-DamageInfo", {"damageinformations"}), ("Retakes", set()))]
        loaded = [{"name": "Damage Informations"}, {"name": "Retakes Plugin"}, {"name": "Retakes Allocator Plugin"}]
        left = app.match_loaded(items, loaded)
        self.assertEqual((items[0]["loaded"]["name"], items[0]["match"]), ("Damage Informations", "cfg alias"))
        self.assertIsNone(items[1]["loaded"])  # two fuzzy candidates: leave it unmatched
        self.assertEqual(len(left), 2)

    def test_each_loaded_entry_attaches_once(self):
        r, _ = self.entries()
        names = [x["loaded"]["name"] for x in r["plugins"] if x["loaded"]]
        self.assertEqual(len(names), len(set(names)))

    def test_rcon_down_still_lists_disk(self):
        with mock.patch.object(app, "rcon", FakeRcon({"css_plugins": app.RconError("rcon: Connection refused")})):
            r = app.plugin_entries(fresh=True)
        self.assertEqual(r["rcon_error"], "rcon: Connection refused")
        self.assertEqual(len(r["plugins"]), 6)

    def action(self, **body):
        return app.api_plugins_action(SimpleNamespace(email="owner", role="admin", body=body))

    def test_runtime_load_unload_and_toggle(self):
        self.action(action="load", name="Deathmatch")
        self.assertEqual(self.fake.calls[-1], 'css_plugins load "plugins/disabled/Deathmatch/Deathmatch.dll"')
        self.action(action="unload", loaded_name="Deathmatch Core")
        self.assertEqual(self.fake.calls[-1], 'css_plugins unload "Deathmatch Core"')
        self.action(action="toggle", file="settings/enable_dice.cfg")
        self.assertEqual(self.fake.calls[-1], "exec settings/enable_dice.cfg")
        self.assertTrue(os.path.isdir(os.path.join(app.DISABLED_DIR, "Deathmatch")))  # nothing moved

    def test_action_validation(self):
        for body in ({"action": "load", "name": "../CS2Rcon"}, {"action": "load", "name": "Nope"},
                     {"action": "unload", "loaded_name": "Not Loaded"}, {"action": "toggle", "file": "server.cfg"},
                     {"action": "toggle", "file": "../../x.cfg"}):
            with self.assertRaises(app.ApiError, msg=str(body)):
                self.action(**body)


if __name__ == "__main__":
    unittest.main()

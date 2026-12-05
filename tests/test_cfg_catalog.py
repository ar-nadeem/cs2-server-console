"""cfg discovery for the kus/cs2-modded-server layout and the expanded ConVar groups."""

import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from helpers import FakeRcon, app

# Trimmed copies of kus/cs2-modded-server cfgs (same structure, fewer lines).
KUS_FILES = {
    "server.cfg": 'hostname "x"\nsv_hibernate_when_empty 0\ntv_enable 0\ntv_password ""\nrcon_password "hunter2"\nexec custom_all.cfg\n',
    "custom_all.cfg": "// owner overrides\n",
    "unload_plugins.cfg": 'css_plugins unload "Deathmatch Core"\ncss_plugins unload "MatchZy"\n',
    "deathmatch.cfg": (
        'game_type 1\ngame_mode 2\ncss_gamemode "Deathmatch"\nexec unload_plugins.cfg\n'
        'css_plugins load "plugins/disabled/Deathmatch/Deathmatch.dll"\n'
        'exec deathmatch_settings.cfg\nexec_after_map_start "exec deathmatch_settings.cfg"\necho "done"\n'),
    "deathmatch_settings.cfg": (
        "sv_cheats 1\nexec settings/no_warmup.cfg\nmp_freezetime 0 // no freeze\nmp_roundtime 10\n"
        'exec_after_delay 5 "mp_warmup_end"\nexec custom_deathmatch.cfg\nsv_cheats 0\n'),
    "custom_deathmatch.cfg": "mp_roundtime 12\n",
    "comp.cfg": 'exec unload_plugins.cfg\ncss_plugins load "plugins/disabled/MatchZy/MatchZy.dll"\nexec comp_settings.cfg\n',
    "comp_settings.cfg": "mp_freezetime 15; mp_maxrounds 24\nsv_downloadurl \"http://example.invalid/fastdl\" // url\n",
    "settings/no_warmup.cfg": "mp_warmuptime_all_players_connected 0\nexec_after_delay 10 \"mp_warmup_end\"\nmp_warmuptime 10\n",
    "settings/enable_dice.cfg": 'sv_cheats 1\ncss_plugins load "plugins/disabled/RollTheDice/RollTheDice.dll"\nsv_cheats 0\n',
    "settings/disable_dice.cfg": 'sv_cheats 1\nexec_after_delay 1 css_plugins unload "Roll The Dice"\nsv_cheats 0\n',
    "settings/enable_surf.cfg": "meta load addons/cs2fixes-rampbugfix/bin/linuxsteamrt64/cs2fixes-rampbugfix\nsv_airaccelerate 800\n",
}


def write_tree(root):
    for rel, text in KUS_FILES.items():
        path = os.path.join(root, "cfg", rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)


class Tokenizer(unittest.TestCase):
    def test_comments_quotes_and_semicolons(self):
        cmds = app.cfg_commands('a 1 // c\nb "x // y"; c 2\n// only comment\nd ""\n')
        self.assertEqual(cmds, [["a", "1"], ["b", "x // y"], ["c", "2"], ["d", ""]])

    def test_parse_file_steps(self):
        steps = app.parse_cfg_file(KUS_FILES["deathmatch.cfg"] + KUS_FILES["settings/disable_dice.cfg"])
        self.assertIn(("exec", "deathmatch_settings.cfg"), steps)
        self.assertIn(("load", "Deathmatch", "plugins/disabled/Deathmatch/Deathmatch.dll"), steps)
        self.assertIn(("unload", "Roll The Dice", "Roll The Dice"), steps)
        self.assertIn(("set", "css_gamemode", "Deathmatch"), steps)
        self.assertFalse([s for s in steps if s[0] == "set" and s[1] in ("echo", "exec_after_map_start")])

    def test_secrets_are_never_collected(self):
        steps = app.parse_cfg_file(KUS_FILES["server.cfg"] + "sv_setsteamaccount ABC\nsome_api_key xyz\n")
        names = [s[1] for s in steps if s[0] == "set"]
        self.assertNotIn("rcon_password", names)
        self.assertNotIn("tv_password", names)
        self.assertNotIn("sv_setsteamaccount", names)
        self.assertNotIn("some_api_key", names)
        self.assertIn("tv_enable", names)

    def test_exec_targets_cannot_escape(self):
        self.assertIsNone(app._cfg_rel("../../etc/passwd"))
        self.assertEqual(app._cfg_rel("settings/x"), "settings/x.cfg")

    def test_categories(self):
        self.assertEqual(app.cvar_category("mp_warmuptime"), "Warmup")
        self.assertEqual(app.cvar_category("sv_rcon_maxfailures"), "RCON")
        self.assertEqual(app.cvar_category("tv_delay"), "Network")
        self.assertEqual(app.cvar_category("sv_maxrate"), "Network")
        self.assertEqual(app.cvar_category("CS2AB_flag_1"), "Plugin")
        self.assertEqual(app.cvar_category("mp_roundtime"), "Gameplay")


class Catalog(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="cs2c-kus-")
        write_tree(self.root)
        self.patches = [mock.patch.object(app, "CFG_DIR", os.path.join(self.root, "cfg")),
                        mock.patch.object(app, "DATA_DIR", self.root),
                        mock.patch.object(app, "SETTINGS_FILE", os.path.join(self.root, "settings.json")),
                        mock.patch.object(app, "STATE_FILE", os.path.join(self.root, "mode.txt")),
                        mock.patch.object(app, "AUDIT_FILE", os.path.join(self.root, "audit.log"))]
        for p in self.patches:
            p.start()
        app._cache.clear()
        app._settings[0] = None

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        app._cache.clear()
        app._settings[0] = None
        shutil.rmtree(self.root, ignore_errors=True)

    def test_modes_and_effective_values_follow_exec_order(self):
        c = app.build_cfg_catalog()
        self.assertEqual(c["modes"], ["comp", "deathmatch"])
        rt = c["cvars"]["mp_roundtime"]
        self.assertEqual(rt["modes"], {"deathmatch": "12"})  # custom_deathmatch.cfg runs last
        self.assertEqual(c["cvars"]["mp_freezetime"]["modes"], {"deathmatch": "0", "comp": "15"})
        self.assertEqual(c["cvars"]["mp_warmuptime"]["modes"], {"deathmatch": "10"})
        self.assertEqual(c["cvars"]["mp_warmuptime"]["toggles"], {"settings/no_warmup.cfg": "10"})
        self.assertEqual(c["cvars"]["sv_downloadurl"]["modes"]["comp"], "http://example.invalid/fastdl")
        self.assertEqual(c["cvars"]["tv_enable"]["server"], {"server.cfg": "0"})
        self.assertNotIn("rcon_password", c["cvars"])

    def test_plugins_mapped_to_modes_and_toggles(self):
        p = app.build_cfg_catalog()["plugins"]
        self.assertEqual(p["Deathmatch"]["modes"], ["deathmatch"])
        self.assertEqual(p["MatchZy"]["modes"], ["comp"])
        self.assertEqual(p["RollTheDice"]["toggles"], ["settings/enable_dice.cfg"])
        self.assertEqual(p["RollTheDice"]["unload_names"], ["Roll The Dice"])

    def test_toggles_list_metamod_loads(self):
        t = {x["file"]: x for x in app.build_cfg_catalog()["toggles"]}
        self.assertEqual(t["settings/enable_surf.cfg"]["meta"],
                         ["addons/cs2fixes-rampbugfix/bin/linuxsteamrt64/cs2fixes-rampbugfix"])
        self.assertEqual(t["settings/enable_dice.cfg"]["loads"], ["RollTheDice"])

    def test_missing_cfg_dir_is_empty_not_an_error(self):
        with mock.patch.object(app, "CFG_DIR", os.path.join(self.root, "nope")):
            c = app.build_cfg_catalog()
        self.assertEqual((c["modes"], c["cvars"], c["plugins"]), ([], {}, {}))

    def test_cvars_view_annotates_modes_and_lists_discovered(self):
        with mock.patch.object(app, "rcon", FakeRcon(default="")):
            v = app.cvars_view(fresh=True)
        items = {i["cvar"]: i for g in v["groups"] for i in g["items"]}
        self.assertEqual(items["mp_freezetime"]["modes"], {"deathmatch": "0", "comp": "15"})
        self.assertEqual(items["mp_freezetime"]["category"], "Gameplay")
        self.assertEqual(items["mp_warmuptime"]["category"], "Warmup")
        self.assertEqual(items["sv_rcon_maxfailures"]["category"], "RCON")
        self.assertEqual(items["tv_delay"]["category"], "Network")
        disc = {d["cvar"]: d for d in v["discovered"]}
        self.assertIn("css_gamemode", disc)
        self.assertEqual(disc["css_gamemode"]["category"], "Plugin")
        self.assertNotIn("mp_freezetime", disc)  # curated ones are not repeated
        self.assertEqual(set(v["categories"]), {"Gameplay", "Warmup", "Network", "RCON", "Plugin"})

    def test_read_discovered_only_known_names(self):
        fake = FakeRcon({"css_gamemode": "css_gamemode = Deathmatch"})
        with mock.patch.object(app, "rcon", fake):
            self.assertEqual(app.read_discovered("css_gamemode")["value"], "Deathmatch")
            with self.assertRaises(app.ApiError):
                app.read_discovered("rcon_password")
            with self.assertRaises(app.ApiError):
                app.read_discovered("quit")
        self.assertEqual(fake.calls, ["css_gamemode"])


class SensitiveGroups(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="cs2c-role-")
        self.p = mock.patch.object(app, "AUDIT_FILE", os.path.join(self.dir, "audit.log"))
        self.p.start()

    def tearDown(self):
        self.p.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_operator_cannot_change_network_or_rcon_cvars(self):
        req = SimpleNamespace(email="op", role="operator", body={})
        fake = FakeRcon()
        with mock.patch.object(app, "rcon", fake):
            for name, val in (("sv_rcon_maxfailures", "5"), ("tv_enable", "1"), ("sv_hibernate_when_empty", "0")):
                with self.assertRaises(app.ApiError) as cm:
                    app.apply_cvars(req, {name: val})
                self.assertEqual(cm.exception.code, 403)
        self.assertEqual(fake.calls, [])

    def test_admin_can(self):
        req = SimpleNamespace(email="owner", role="admin", body={})
        fake = FakeRcon()
        with mock.patch.object(app, "rcon", fake):
            app.apply_cvars(req, {"sv_rcon_maxfailures": "5"})
        self.assertIn("sv_rcon_maxfailures 5", fake.calls)

    def test_every_curated_cvar_has_category_and_role(self):
        for spec in app.CVARS.values():
            self.assertIn(spec["category"], app.CATEGORIES)
            self.assertIn(spec["role"], ("operator", "admin"))
            self.assertNotRegex(spec["cvar"], app.SECRET_NAME_RE)


if __name__ == "__main__":
    unittest.main()

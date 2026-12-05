"""Map groups (gamemodes_server.txt), GameModeManager modes, hidden map files, map commands and mode switching."""

import json
import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from helpers import FakeRcon, app, fixture
from mock_rcon import start_in_thread

# Console modes (cfg/<mode>.cfg + <mode>_settings.cfg) on the live server when the fixtures were copied.
LIVE_CONSOLE_MODES = (
    "1v1", "Casual-1.6", "aim", "awp", "battle", "bhop", "br", "comp", "course", "ctf", "deathmatch", "deathrun",
    "executes", "flying_scoutsman", "gg", "hns", "jrandomskills", "kz", "minigames", "oitc", "practice", "prefire",
    "retake", "rush", "scoutzknivez", "soccer", "surf", "valve-armsrace", "valve-competitive",
    "valve-deathmatch-freeforall", "valve-deathmatch", "valve-retake", "valve-rush", "valve-wingman", "wingman")
# First lines of the live cfgs that matter here (css_gamemode / mapgroup comment).
CFG_HEADS = {
    "awp": '// mapgroup mg_awp\ncss_gamemode "Awp Only"\nexec unload_plugins.cfg\n',
    "practice": '// mapgroup mg_comp\ncss_gamemode "Practice Mode"\n',
    "valve-deathmatch": '// mapgroup mg_dm\ncss_gamemode "Team Deathmatch (Valve)"\n',
    "flying_scoutsman": '// mapgroup mg_flying_scoutsman\ncss_gamemode "Flying Scoutsman"\n',
}


def req(role="operator"):
    return SimpleNamespace(email="tester", role=role, body={})


class KeyValuesParser(unittest.TestCase):
    def setUp(self):
        self.root = app.parse_keyvalues(fixture("keyvalues_tricky.txt"))

    def test_quotes_comments_escapes_and_nesting(self):
        self.assertEqual([k for k, _ in self.root], ["Root"])
        body = app.kv_get(self.root, "root")  # case-insensitive lookup
        self.assertEqual(app.kv_get(body, "plain"), "value")
        self.assertEqual(app.kv_get(body, "unquoted_key"), "unquoted_value")
        self.assertEqual(app.kv_get(body, "escaped"), 'say "hi" \\ back')
        self.assertEqual(app.kv_get(body, "empty"), "")
        self.assertEqual(app.kv_get(body, "url"), "http://example.com/x")
        self.assertEqual(app.kv_get(body, "cond"), "pc")  # [$WIN32] conditional ignored
        nested = app.kv_get(body, "nested")
        self.assertEqual(app.kv_get(nested, "deeper"), [("a", "1"), ("a", "2")])  # duplicates kept in order
        self.assertEqual(app.kv_get(nested, "tab\tin"), "key")

    def test_lenient_on_broken_input(self):
        self.assertEqual(app.parse_keyvalues(""), [])
        self.assertEqual(app.parse_keyvalues("}}} \"a\" \"b\""), [("a", "b")])  # stray closers ignored
        self.assertEqual(app.parse_keyvalues('"k"'), [("k", "")])  # key without value
        self.assertEqual(app.parse_keyvalues('"a" { "b" "c" '), [("a", [("b", "c")])])  # unclosed block
        self.assertEqual(app.parse_keyvalues('"a" "unterminated'), [("a", "unterminated")])
        self.assertEqual(app.parse_keyvalues('"x" { "y" }'), [("x", [("y", "")])])

    def test_mapgroups_from_tricky_file(self):
        groups = app.parse_mapgroups(fixture("keyvalues_tricky.txt"))
        self.assertEqual(list(groups), ["mg_test", "mg_unclosed"])
        g = groups["mg_test"]
        self.assertEqual(g["displayname"], "Test group")
        self.assertEqual([m["entry"] for m in g["maps"]],
                         ["de_dust2", "workshop/3070253400/aim_redline_fp", "DE_Dust2_vanity",
                          "workshop/1/workshop_preview_dust2", "lobby_mapveto", "workshop/42/unquoted_ws"])
        ws = g["maps"][1]
        self.assertEqual((ws["kind"], ws["name"], ws["workshop_id"], ws["display"]),
                         ("workshop", "aim_redline_fp", "3070253400", "Redline FP"))
        self.assertEqual((g["maps"][0]["kind"], g["maps"][0]["workshop_id"]), ("stock", None))
        self.assertEqual([m["entry"] for m in groups["mg_unclosed"]["maps"]], ["de_nuke"])
        self.assertEqual(groups["mg_unclosed"]["displayname"], "mg_unclosed")

    def test_live_file(self):
        groups = app.parse_mapgroups(fixture("gamemodes_server_live.txt"))
        self.assertGreaterEqual(len(groups), 30)
        awp = groups["mg_awp"]
        self.assertEqual(awp["displayname"], "Awp")
        self.assertEqual([m["workshop_id"] for m in awp["maps"]],
                         ["3142070597", "3679420050", "3084291314", "3118710028", "3146122036"])
        self.assertEqual(awp["maps"][0]["name"], "awp_bhop_rocket")
        self.assertEqual(groups["mg_1v1"]["maps"][0]["entry"], "workshop/3070253400/aim_redline_fp")
        self.assertIn("de_dust2", [m["entry"] for m in groups["mg_active"]["maps"]])
        # gameTypes/mapgroupsMP blocks are not map groups
        self.assertNotIn("gameTypes", groups)
        self.assertNotIn("casual", groups)
        # every group GameModeManager references exists
        gmm = json.loads(fixture("GameModeManager_live.json"))
        for e in gmm["GameModes"]["List"]:
            for g in e["MapGroups"]:
                self.assertIn(g, groups, e["Name"])


class Hidden(unittest.TestCase):
    def test_default_patterns(self):
        for name in ("de_dust2_vanity", "de_dust2_vanity.vpk", "workshop_preview_dust2.vpk", "lobby_mapveto",
                     "graphics_settings.vpk", "warehouse_vanity", "workshop/1/workshop_preview_x", "DE_DUST2_VANITY"):
            self.assertTrue(app.map_hidden(name), name)
        for name in ("de_dust2", "de_dust2.vpk", "workshop/3070253400/aim_redline_fp", "ar_pool_day", "vanity_fair"):
            self.assertFalse(app.map_hidden(name), name)

    def test_patterns_are_configurable(self):
        with mock.patch.object(app, "MAP_HIDE", ("de_*",)):
            self.assertTrue(app.map_hidden("de_dust2"))
            self.assertFalse(app.map_hidden("de_dust2_vanity".replace("de_", "cs_")))


class CatalogCase(unittest.TestCase):
    """A throwaway csgo tree built from the live fixtures."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="cs2c-mapgroups-")
        csgo = os.path.join(self.root, "csgo")
        self.cfg = os.path.join(csgo, "cfg")
        self.maps = os.path.join(csgo, "maps")
        gmm_dir = os.path.join(csgo, "addons", "counterstrikesharp", "configs", "plugins", "GameModeManager")
        for d in (self.cfg, self.maps, gmm_dir):
            os.makedirs(d)
        shutil.copy(os.path.join(os.path.dirname(__file__), "fixtures", "gamemodes_server_live.txt"),
                    os.path.join(csgo, "gamemodes_server.txt"))
        shutil.copy(os.path.join(os.path.dirname(__file__), "fixtures", "GameModeManager_live.json"),
                    os.path.join(gmm_dir, "GameModeManager.json"))
        for m in LIVE_CONSOLE_MODES:
            with open(os.path.join(self.cfg, m + ".cfg"), "w") as f:
                f.write(CFG_HEADS.get(m, ""))
            open(os.path.join(self.cfg, m + "_settings.cfg"), "w").close()
        for fn in ("de_dust2.vpk", "de_dust2_vanity.vpk", "workshop_preview_dust2.vpk", "lobby_mapveto.vpk",
                   "graphics_settings.vpk", "rush_001.vpk", "de_mirage.vpk", "cs_italy_vanity.vpk"):
            open(os.path.join(self.maps, fn), "wb").close()
        self.patches = [mock.patch.object(app, "CSGO_DIR", csgo),
                        mock.patch.object(app, "CFG_DIR", self.cfg),
                        mock.patch.object(app, "MAPS_DIR", self.maps),
                        mock.patch.object(app, "CSS_CFG_DIR", os.path.join(csgo, "addons", "counterstrikesharp",
                                                                           "configs")),
                        mock.patch.object(app, "MAPGROUPS_FILE", ""),
                        mock.patch.object(app, "GMM_CONFIG", ""),
                        mock.patch.object(app, "MODE_SWITCH_GMM", True),
                        mock.patch.object(app, "FAV_FILE", os.path.join(self.root, "extra_maps.json")),
                        mock.patch.object(app, "DATA_DIR", self.root),
                        mock.patch.object(app, "SETTINGS_FILE", os.path.join(self.root, "settings.json")),
                        mock.patch.object(app, "STATE_FILE", os.path.join(self.root, "mode.txt")),
                        mock.patch.object(app, "AUDIT_FILE", os.path.join(self.root, "audit.log")),
                        mock.patch.object(app, "BLACKLIST_FILE", os.path.join(self.root, "blacklist.txt"))]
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

    def mode(self, mode_id=None, name=None):
        for m in app.build_map_catalog()["modes"]:
            if (mode_id is not None and m["id"] == mode_id) or (name is not None and m["name"] == name):
                return m
        self.fail("mode %s not in catalog" % (mode_id or name))

    def audit(self):
        with open(os.path.join(self.root, "audit.log")) as f:
            return [json.loads(x) for x in f if x.strip()]


class Catalog(CatalogCase):
    def test_every_live_mode_has_maps(self):
        cat = app.build_map_catalog()
        self.assertIsNone(cat["error"])
        self.assertIsNone(cat["gmm_error"])
        by_name = {m["name"]: m for m in cat["modes"]}
        gmm = json.loads(fixture("GameModeManager_live.json"))["GameModes"]["List"]
        self.assertEqual(len(gmm), 34)
        for e in gmm:  # the 34 GameModeManager modes
            m = by_name[e["Name"]]
            self.assertGreaterEqual(len(m["maps"]), 5, e["Name"])
            self.assertIsNotNone(m["default_map"], e["Name"])
        for m in cat["modes"]:  # console-only modes too
            self.assertGreaterEqual(len(m["maps"]), 5, m["name"])
        self.assertEqual({m["id"] for m in cat["modes"] if m["switchable"]}, set(LIVE_CONSOLE_MODES))

    def test_gmm_mapping_by_cfg_and_css_gamemode(self):
        awp = self.mode("awp")
        self.assertEqual((awp["name"], awp["gmm"], awp["groups"], awp["source"]),
                         ("Awp Only", "Awp Only", ["mg_awp"], "GameModeManager"))
        self.assertEqual((awp["default_map"]["name"], awp["default_map"]["workshop_id"]),
                         ("awp_bhop_rocket", "3142070597"))
        # Casual-1.6.cfg matches GMM's casual-1.6.cfg case-insensitively
        self.assertEqual(self.mode("Casual-1.6")["gmm"], "Casual (1.6)")
        # practice.cfg is GMM's "Practice Mode" (prac.cfg) through its css_gamemode line
        prac = self.mode("practice")
        self.assertEqual((prac["gmm"], prac["groups"], prac["default_map"]["name"]),
                         ("Practice Mode", ["mg_comp"], "de_dust2"))
        comp = self.mode("comp")
        self.assertEqual((comp["default_map"]["name"], comp["default_map"]["kind"]), ("de_inferno", "stock"))
        # GMM-only modes are listed but not switchable from the console
        casual = self.mode(name="Casual")
        self.assertEqual((casual["id"], casual["switchable"], casual["groups"]), (None, False, ["mg_active", "mg_comp"]))

    def test_fallback_to_group_name_then_cfg_comment(self):
        fs = self.mode("flying_scoutsman")
        self.assertEqual((fs["gmm"], fs["groups"], fs["source"]), (None, ["mg_flying_scoutsman"], "group name"))
        self.assertEqual(fs["default_map"]["entry"], "workshop/3706467974/awp_lego_fps")  # first map of the group
        vdm = self.mode("valve-deathmatch")  # mg_valve-deathmatch -> mg_valve_deathmatch (- and _ equivalent)
        self.assertEqual((vdm["gmm"], vdm["groups"]), (None, ["mg_valve_deathmatch"]))
        with open(os.path.join(self.cfg, "custom.cfg"), "w") as f:
            f.write("game_type 0\n// mapgroup mg_awp\n")
        open(os.path.join(self.cfg, "custom_settings.cfg"), "w").close()
        app._cache.clear()
        c = self.mode("custom")
        self.assertEqual((c["groups"], c["source"], len(c["maps"])), (["mg_awp"], "cfg mapgroup line", 5))
        with open(os.path.join(self.cfg, "nogroup.cfg"), "w") as f:
            f.write("game_type 0\n")
        open(os.path.join(self.cfg, "nogroup_settings.cfg"), "w").close()
        app._cache.clear()
        n = self.mode("nogroup")
        self.assertEqual((n["maps"], n["default_map"], n["missing_groups"]), ([], None, ["mg_nogroup"]))

    def test_without_gmm_config_or_map_file(self):
        with mock.patch.object(app, "GMM_CONFIG", os.path.join(self.root, "missing.json")):
            cat = app.build_map_catalog()
        self.assertEqual(cat["gmm_error"], "not found")
        awp = next(m for m in cat["modes"] if m["id"] == "awp")
        self.assertEqual((awp["gmm"], awp["groups"], awp["default_map"]["workshop_id"]), (None, ["mg_awp"], "3142070597"))
        with mock.patch.object(app, "MAPGROUPS_FILE", os.path.join(self.root, "missing.txt")):
            cat = app.build_map_catalog()
        self.assertIn("not found", cat["error"])
        self.assertTrue(all(m["maps"] == [] for m in cat["modes"]))

    def test_gmm_config_with_comments(self):
        path = os.path.join(self.root, "gmm.json")
        with open(path, "w") as f:
            f.write('{ // comment\n "GameModes": { "List": [ {"Name": "Awp // Only", "Config": "awp.cfg",'
                    ' "DefaultMap": null, "MapGroups": ["mg_awp"]} ] } /* block */ }')
        with mock.patch.object(app, "GMM_CONFIG", path):
            gmm = app.load_gmm()
        self.assertIsNone(gmm["error"])
        self.assertEqual(gmm["modes"], [{"name": "Awp // Only", "config": "awp.cfg", "default_map": None,
                                         "groups": ["mg_awp"]}])

    def test_hidden_files_and_group_entries_filtered(self):
        names = [m["name"] for m in app.disk_maps()]
        self.assertEqual(names, ["de_dust2", "de_mirage", "rush_001"])
        self.assertEqual(len(app.disk_maps(include_hidden=True)), 8)
        fake = FakeRcon({"maps *": "de_dust2\nde_dust2_vanity\nlobby_mapveto\ngraphics_settings\nde_nuke\n"})
        with mock.patch.object(app, "rcon", fake):
            self.assertEqual(app.list_maps(), ["de_dust2", "de_mirage", "de_nuke", "rush_001"])
            view = app.maps_view()
        self.assertEqual(sorted(view["hidden"]), ["cs_italy_vanity.vpk", "de_dust2_vanity.vpk",
                                                  "graphics_settings.vpk", "lobby_mapveto.vpk",
                                                  "workshop_preview_dust2.vpk"])
        self.assertEqual(len(view["modes"]), 37)
        for m in view["modes"]:
            self.assertFalse(any(app.map_hidden(x["entry"]) for x in m["maps"]), m["name"])
        # stock group entries know whether the file is on disk
        dm = next(m for m in view["modes"] if m["id"] == "valve-competitive")
        flags = {x["name"]: x["installed"] for x in dm["maps"]}
        self.assertTrue(flags["de_dust2"])
        self.assertFalse(flags["de_nuke"])


class MapCommands(CatalogCase):
    def test_stock_and_workshop_commands(self):
        known = {"de_dust2"}
        self.assertEqual(app.map_command("de_dust2", known)[0], "changelevel de_dust2")
        cmd, m = app.map_command("workshop/3070253400/aim_redline_fp", known)
        self.assertEqual((cmd, m["name"], m["workshop_id"]), ("host_workshop_map 3070253400", "aim_redline_fp", "3070253400"))
        self.assertEqual(app.map_command("3070253400", known)[0], "host_workshop_map 3070253400")
        for bad in ("workshop/12ab/x", "workshop/", "de_nuke", "de_dust2; quit", 'de_dust2"', "", "../de_dust2",
                    "de_dust2_vanity", "1" * 21):
            with self.assertRaises(app.ApiError, msg=bad):
                app.map_command(bad, known | {"de_dust2_vanity"})

    def test_change_map_workshop_is_audited_and_reapplies(self):
        fake = FakeRcon({"maps *": "de_dust2\n"})
        with mock.patch.object(app, "rcon", fake), \
                mock.patch.object(app, "schedule_reapply", return_value=True) as sched:
            r = app.change_map(req(), "workshop/3142070597/awp_bhop_rocket")
            self.assertEqual(fake.calls[-1], "host_workshop_map 3142070597")
            self.assertEqual((r["command"], r["map"], r["workshop_id"]),
                             ("host_workshop_map 3142070597", "awp_bhop_rocket", "3142070597"))
            r = app.change_map(req(), "rush_001")  # on disk
            self.assertEqual(fake.calls[-1], "changelevel rush_001")
            r = app.change_map(req(), "de_vertigo")  # stock entry of a map group, not on disk
            self.assertEqual(fake.calls[-1], "changelevel de_vertigo")
            with self.assertRaises(app.ApiError):
                app.change_map(req(), "lobby_mapveto")
        self.assertEqual(sched.call_args_list[0], mock.call("host_workshop_map 3142070597"))
        self.assertEqual([a["cmd"] for a in self.audit()],
                         ["host_workshop_map 3142070597", "changelevel rush_001", "changelevel de_vertigo"])

    def test_map_preset_reports_real_command(self):
        fake = FakeRcon({"maps *": "de_dust2\n"})
        with mock.patch.object(app, "rcon", fake), mock.patch.object(app, "schedule_reapply", return_value=True):
            r = app.run_preset(req(), "map_change", {"map": "workshop/3070253400/aim_redline_fp"})
        self.assertEqual(r["command"], "host_workshop_map 3070253400")


class ModeSwitch(CatalogCase):
    """Mode switching against the mock RCON server (status says the current map is de_mirage)."""

    def setUp(self):
        super().setUp()
        self.srv = start_in_thread(password="test-only")
        self.rp = [mock.patch.object(app, "RCON", app.Rcon("127.0.0.1", self.srv.port, "test-only", timeout=2)),
                   mock.patch.object(app, "RCON_PASSWORD", "test-only"),
                   mock.patch.object(app, "schedule_reapply", return_value=True)]
        for p in self.rp:
            p.start()
        app._reapply.update(map=None, timer=None, last=None)

    def tearDown(self):
        for p in reversed(self.rp):
            p.stop()
        app.RCON.close()
        self.srv.shutdown()
        self.srv.server_close()
        app._reapply.update(map=None, timer=None, last=None)
        super().tearDown()

    def sent(self):
        return [c for c in self.srv.received if c not in ("status", "maps *")]  # reads by server_state()

    def test_gmm_mode_uses_css_mode_only(self):
        r = app.switch_mode(req(), "awp", True)
        self.assertEqual(self.sent(), ['css_mode "Awp Only"'])  # GMM runs awp.cfg and loads its default map
        self.assertEqual((r["via"], r["map"], r["workshop_id"], r["map_changed"], r["restarted"]),
                         ("gmm", "awp_bhop_rocket", "3142070597", True, False))
        self.assertEqual(app.current_mode(), "awp")
        self.assertEqual(self.audit()[-1]["cmd"], "mode awp")
        app.schedule_reapply.assert_called_with("mode awp")

    def test_without_gmm_exec_then_workshop_map(self):
        with mock.patch.object(app, "MODE_SWITCH_GMM", False):
            r = app.switch_mode(req(), "awp", True)
        self.assertEqual(self.sent(), ["exec awp.cfg", "host_workshop_map 3142070597"])
        self.assertEqual(r["commands"], ["exec awp.cfg", "host_workshop_map 3142070597"])
        self.assertEqual([a["cmd"] for a in self.audit()], ["mode awp", "host_workshop_map 3142070597"])

    def test_non_gmm_mode_exec_then_first_group_map(self):
        r = app.switch_mode(req(), "flying_scoutsman", False)
        self.assertEqual(self.sent(), ["exec flying_scoutsman.cfg", "host_workshop_map 3706467974"])
        self.assertEqual((r["via"], r["map"]), ("cfg", "awp_lego_fps"))

    def test_non_gmm_stock_map_uses_changelevel(self):
        self.srv.game.map = "ar_baggage"  # not in mg_valve_deathmatch
        r = app.switch_mode(req(), "valve-deathmatch", False)
        self.assertEqual(self.sent(), ["exec valve-deathmatch.cfg", "changelevel de_dust2"])
        self.assertEqual(self.srv.game.map, "de_dust2")
        self.assertEqual(r["map"], "de_dust2")

    def test_current_map_in_group_keeps_map(self):
        # de_mirage is in mg_valve_competitive: only the cfg, plus the optional round restart
        r = app.switch_mode(req(), "valve-competitive", True)
        self.assertEqual(self.sent(), ["exec valve-competitive.cfg", "mp_restartgame 1"])
        self.assertEqual((r["via"], r["map_changed"], r["restarted"]), ("cfg", False, True))
        self.srv.received.clear()
        app.switch_mode(req(), "valve-competitive", False)
        self.assertEqual(self.sent(), ["exec valve-competitive.cfg"])

    def test_gmm_failure_falls_back(self):
        fake = FakeRcon({"status": fixture("status_cs2_humans_bots.txt"), "css_mode": "Unknown command 'css_mode'!"})
        with mock.patch.object(app, "rcon", fake):
            r = app.switch_mode(req(), "awp", False)
        self.assertEqual([c for c in fake.calls if c not in ("status", "maps *")],
                         ['css_mode "Awp Only"', "exec awp.cfg", "host_workshop_map 3142070597"])
        self.assertEqual(r["via"], "cfg")
        self.assertEqual([a["ok"] for a in self.audit()], [False, True, True])

    def test_mode_without_group_behaves_like_before(self):
        with open(os.path.join(self.cfg, "nogroup.cfg"), "w") as f:
            f.write("game_type 0\n")
        open(os.path.join(self.cfg, "nogroup_settings.cfg"), "w").close()
        app._cache.clear()
        r = app.switch_mode(req(), "nogroup", True)
        self.assertEqual(self.sent(), ["exec nogroup.cfg", "mp_restartgame 1"])
        self.assertEqual((r["map"], r["restarted"]), (None, True))

    def test_unknown_mode_and_broken_catalog(self):
        with self.assertRaises(app.ApiError):
            app.switch_mode(req(), "nope", False)
        with mock.patch.object(app, "build_map_catalog", side_effect=RuntimeError("boom")):
            r = app.switch_mode(req(), "awp", False)
        self.assertEqual(self.sent(), ["exec awp.cfg"])  # still applies the cfg
        self.assertIsNone(r["map"])

    def test_preset_and_modes_view(self):
        r = app.run_preset(req(), "mode_switch", {"mode": "awp", "restart": True})
        self.assertEqual(r["command"], 'css_mode "Awp Only"')
        v = app.modes_view()
        self.assertEqual(v["current"], "awp")
        self.assertEqual(v["maps"]["awp"]["default_map"], "awp_bhop_rocket")
        self.assertEqual(v["maps"]["awp"]["count"], 5)

    def test_workshop_map_status_name_matches_group(self):
        m = app.map_entry("workshop/3070253400/aim_redline_fp")
        self.assertTrue(app.map_matches("aim_redline_fp", m))
        self.assertTrue(app.map_matches("workshop/3070253400/aim_redline_fp", m))
        self.assertTrue(app.map_matches("3070253400", m))
        self.assertFalse(app.map_matches("de_dust2", m))
        self.assertFalse(app.map_matches(None, m))


if __name__ == "__main__":
    unittest.main()

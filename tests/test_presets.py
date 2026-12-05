"""Console command presets: every preset maps to a real, policy-allowed command with validated args."""

import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from helpers import FakeRcon, app


def req(role="operator"):
    return SimpleNamespace(email="tester", role=role, body={})


class Presets(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="cs2c-presets-")
        cfg = os.path.join(self.root, "cfg")
        os.makedirs(cfg)
        for fn in ("deathmatch.cfg", "deathmatch_settings.cfg"):
            open(os.path.join(cfg, fn), "w").close()
        self.patches = [mock.patch.object(app, "CFG_DIR", cfg),
                        mock.patch.object(app, "MAPS_DIR", os.path.join(self.root, "maps")),
                        mock.patch.object(app, "FAV_FILE", os.path.join(self.root, "extra_maps.json")),
                        mock.patch.object(app, "DATA_DIR", self.root),
                        mock.patch.object(app, "BLACKLIST_FILE", os.path.join(self.root, "blacklist.txt")),
                        mock.patch.object(app, "SETTINGS_FILE", os.path.join(self.root, "settings.json")),
                        mock.patch.object(app, "STATE_FILE", os.path.join(self.root, "mode.txt")),
                        mock.patch.object(app, "AUDIT_FILE", os.path.join(self.root, "audit.log"))]
        for p in self.patches:
            p.start()
        app._cache.clear()
        app._settings[0] = None
        self.fake = FakeRcon({"maps": "de_dust2\nde_mirage\n"})
        self.rp = mock.patch.object(app, "rcon", self.fake)
        self.rp.start()

    def tearDown(self):
        self.rp.stop()
        for p in reversed(self.patches):
            p.stop()
        app._cache.clear()
        app._settings[0] = None
        shutil.rmtree(self.root, ignore_errors=True)

    def run_p(self, pid, args=None, role="operator"):
        return app.run_preset(req(role), pid, args or {})

    def test_simple_presets_pass_the_operator_policy(self):
        special = {"map_change", "mode_switch", "ban", "unban", "map_workshop"}
        for group, pid, label, role, params, cmd, _ in app.PRESETS:
            if pid in special:
                continue
            args = {p["name"]: {"int": p.get("default", 1), "text": "hello", "userid": "#5"}[p["type"]] for p in params}
            r = self.run_p(pid, args, role="admin" if role == "admin" else "operator")
            ok, why = app.policy_check(r["command"], role)
            self.assertTrue(ok, "%s -> %s: %s" % (pid, r["command"], why))
            self.assertEqual(self.fake.calls[-1], r["command"])

    def test_commands_built_from_args(self):
        self.assertEqual(self.run_p("restart_round", {"seconds": 5})["command"], "mp_restartgame 5")
        self.assertEqual(self.run_p("restart_round")["command"], "mp_restartgame 3")  # default
        self.assertEqual(self.run_p("warmup_hold")["command"], "mp_warmup_pausetimer 1")
        self.assertEqual(self.run_p("kick", {"target": "#7", "reason": "afk"})["command"], "kickid 7 afk")
        self.assertEqual(self.run_p("kick", {"target": "STEAM_1:0:42"})["command"], "kickid STEAM_1:0:42")
        self.assertEqual(self.run_p("bot_quota", {"n": "4"})["command"], "bot_quota 4")

    def test_text_cannot_chain_commands(self):
        r = self.run_p("say", {"text": 'hi"; rcon_password x; quit'})
        self.assertNotIn(";", r["command"])
        self.assertNotIn('"', r["command"])

    def test_validation(self):
        for pid, args in (("restart_round", {"seconds": 0}), ("restart_round", {"seconds": "x"}),
                          ("kick", {"target": "bob"}), ("say", {"text": "  "}), ("bot_quota", {"n": 65}),
                          ("map_workshop", {"id": "12ab"}), ("ban", {"target": "nope", "minutes": 5})):
            with self.assertRaises(app.ApiError, msg=pid):
                self.run_p(pid, args)

    def test_roles(self):
        with self.assertRaises(app.ApiError) as cm:
            self.run_p("unban", {"target": "STEAM_1:0:1"})
        self.assertEqual(cm.exception.code, 403)
        with self.assertRaises(app.ApiError):
            self.run_p("meta_list")
        self.assertEqual(self.run_p("meta_list", role="admin")["command"], "meta list")
        view = {p["id"]: p for p in app.presets_view("operator")["presets"]}
        self.assertFalse(view["unban"]["allowed"])
        self.assertTrue(view["kick"]["allowed"])
        self.assertFalse(any(p["allowed"] for p in app.presets_view("viewer")["presets"]))

    def test_unknown_preset(self):
        with self.assertRaises(app.ApiError) as cm:
            self.run_p("rm_rf")
        self.assertEqual(cm.exception.code, 404)

    def test_map_change_uses_known_maps(self):
        with self.assertRaises(app.ApiError):
            self.run_p("map_change", {"map": "de_nope"})
        r = self.run_p("map_change", {"map": "de_mirage"})
        self.assertEqual(r["command"], "changelevel de_mirage")
        self.assertIn("changelevel de_mirage", self.fake.calls)

    def test_mode_switch(self):
        with self.assertRaises(app.ApiError):
            self.run_p("mode_switch", {"mode": "nope"})
        self.run_p("mode_switch", {"mode": "deathmatch", "restart": True})
        self.assertEqual(self.fake.calls[-2:], ["exec deathmatch.cfg", "mp_restartgame 1"])
        self.assertEqual(app.current_mode(), "deathmatch")

    def test_ban_and_workshop(self):
        self.run_p("ban", {"target": "STEAM_1:0:42", "minutes": 30})
        self.assertEqual(self.fake.calls[-2:], ["banid 30 STEAM_1:0:42", "writeid"])
        with self.assertRaises(app.ApiError):  # addip is owner-only in the existing policy
            self.run_p("ban", {"target": "198.51.100.7", "minutes": 0})
        self.run_p("ban", {"target": "198.51.100.7", "minutes": 0}, role="admin")
        self.assertEqual(self.fake.calls[-2:], ["addip 0 198.51.100.7", "writeip"])
        self.assertEqual(self.run_p("map_workshop", {"id": "3070284539"})["command"], "host_workshop_map 3070284539")


if __name__ == "__main__":
    unittest.main()

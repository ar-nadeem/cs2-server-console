"""Saved settings: DATA_DIR/settings.json load/save, backward compatibility, persist + reapply."""

import json
import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from helpers import FakeRcon, app


class SettingsFileCase(unittest.TestCase):
    """Each test gets its own DATA_DIR."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="cs2c-settings-")
        self.patches = [
            mock.patch.object(app, "DATA_DIR", self.dir),
            mock.patch.object(app, "SETTINGS_FILE", os.path.join(self.dir, "settings.json")),
            mock.patch.object(app, "STATE_FILE", os.path.join(self.dir, "current_mode.txt")),
            mock.patch.object(app, "AUDIT_FILE", os.path.join(self.dir, "audit.log")),
        ]
        for p in self.patches:
            p.start()
        app._settings[0] = None
        app._cache.clear()

    def tearDown(self):
        with app._reapply_lock:
            if app._reapply["timer"] is not None:
                app._reapply["timer"].cancel()
            app._reapply.update(map=None, timer=None, last=None)
        for p in reversed(self.patches):
            p.stop()
        app._settings[0] = None
        app._cache.clear()
        shutil.rmtree(self.dir, ignore_errors=True)

    def write(self, obj, raw=False):
        with open(app.SETTINGS_FILE, "w", encoding="utf-8") as f:
            f.write(obj if raw else json.dumps(obj))

    def read(self):
        with open(app.SETTINGS_FILE, encoding="utf-8") as f:
            return json.load(f)


class LoadSave(SettingsFileCase):
    def test_missing_file_gives_defaults_and_writes_nothing(self):
        self.assertEqual(app.load_settings(), {"version": 1, "auto_apply": True, "cvars": {}})
        self.assertFalse(os.path.exists(app.SETTINGS_FILE))

    def test_round_trip(self):
        data = app.default_settings()
        data["cvars"] = {"*": {"mp_freezetime": "5"}, "deathmatch": {"mp_roundtime": "10"}}
        app.save_settings(data)
        self.assertEqual(app.load_settings(), data)
        self.assertEqual(os.listdir(self.dir), ["settings.json"])  # no temp files left behind

    def test_flat_unversioned_cvars_are_read_as_all_modes(self):
        self.write({"cvars": {"mp_freezetime": 7, "mp_halftime": True}})
        s = app.load_settings()
        self.assertEqual(s["cvars"], {"*": {"mp_freezetime": "7", "mp_halftime": "1"}})
        self.assertTrue(s["auto_apply"])
        self.assertEqual(s["version"], 1)

    def test_unknown_keys_survive_a_save(self):
        self.write({"version": 1, "future_option": {"x": 1}, "cvars": {"*": {"bot_quota": "4"}}})
        app.reload_settings()
        app.update_settings(lambda d: d["cvars"]["*"].update(bot_quota="6"))
        on_disk = self.read()
        self.assertEqual(on_disk["future_option"], {"x": 1})
        self.assertEqual(on_disk["cvars"]["*"]["bot_quota"], "6")

    def test_bad_entries_are_dropped(self):
        self.write({"auto_apply": False, "cvars": {"*": {"ok_name": "1", "bad name": "1", "x": [1]},
                                                    "../evil": {"mp_freezetime": "1"}, "comp": "nope"}})
        s = app.load_settings()
        self.assertEqual(s["cvars"], {"*": {"ok_name": "1"}})
        self.assertFalse(s["auto_apply"])

    def test_corrupt_file_is_moved_aside_not_lost(self):
        self.write("{not json", raw=True)
        self.assertEqual(app.load_settings()["cvars"], {})
        aside = [f for f in os.listdir(self.dir) if f.startswith("settings.json.corrupt-")]
        self.assertEqual(len(aside), 1)
        with open(os.path.join(self.dir, aside[0]), encoding="utf-8") as f:
            self.assertEqual(f.read(), "{not json")

    def test_failed_write_keeps_previous_file(self):
        app.save_settings({"cvars": {"*": {"mp_freezetime": "3"}}, "auto_apply": True})
        with mock.patch.object(app.json, "dump", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                app.save_settings({"cvars": {"*": {"mp_freezetime": "9"}}, "auto_apply": True})
        self.assertEqual(self.read()["cvars"]["*"]["mp_freezetime"], "3")
        self.assertEqual(os.listdir(self.dir), ["settings.json"])

    def test_bootstrap_loads_settings_on_start(self):
        self.write({"cvars": {"*": {"mp_freezetime": "4"}}})
        with mock.patch.object(app, "BACKUP_DIR", os.path.join(self.dir, "b")), \
                mock.patch.object(app, "TRASH_DIR", os.path.join(self.dir, "t")), \
                mock.patch.object(app, "USERS_FILE", os.path.join(self.dir, "users.json")):
            app.bootstrap()
        self.assertEqual(app._settings[0]["cvars"], {"*": {"mp_freezetime": "4"}})


class PersistAndReapply(SettingsFileCase):
    def req(self, role="operator"):
        return SimpleNamespace(email="tester", role=role, body={})

    def test_apply_with_persist_saves_scoped_values(self):
        fake = FakeRcon(default="")
        app.set_mode("deathmatch")
        with mock.patch.object(app, "rcon", fake):
            r = app.apply_cvars(self.req(), {"mp_freezetime": "5", "mp_warmup_start": "1"}, persist=True, scope="mode")
        self.assertEqual(r["persisted"], {"scope": "deathmatch", "cvars": ["mp_freezetime"]})
        self.assertEqual(self.read()["cvars"], {"deathmatch": {"mp_freezetime": "5"}})
        self.assertIn("mp_freezetime 5", fake.calls)

    def test_apply_without_persist_writes_nothing(self):
        with mock.patch.object(app, "rcon", FakeRcon()):
            r = app.apply_cvars(self.req(), {"mp_freezetime": "5"})
        self.assertIsNone(r["persisted"])
        self.assertFalse(os.path.exists(app.SETTINGS_FILE))

    def test_invalid_value_saves_nothing(self):
        with mock.patch.object(app, "rcon", FakeRcon()):
            with self.assertRaises(app.ApiError):
                app.apply_cvars(self.req(), {"mp_freezetime": "999"}, persist=True)
        self.assertFalse(os.path.exists(app.SETTINGS_FILE))

    def test_saved_plan_merges_scopes_and_skips_unknown_or_invalid(self):
        self.write({"cvars": {"*": {"mp_freezetime": "5", "mp_roundtime": "2", "not_allowlisted": "1",
                                    "mp_maxrounds": "9999", "mp_warmup_start": "1"},
                              "deathmatch": {"mp_roundtime": "10"}}})
        app.reload_settings()
        self.assertEqual(app.saved_plan(None), [("mp_freezetime", "5"), ("mp_roundtime", "2")])
        self.assertEqual(app.saved_plan("deathmatch"), [("mp_freezetime", "5"), ("mp_roundtime", "10")])

    def test_reapply_sends_saved_values_and_audits(self):
        self.write({"cvars": {"*": {"mp_freezetime": "5"}, "comp": {"mp_maxrounds": "24"}}})
        app.reload_settings()
        app.set_mode("comp")
        fake = FakeRcon()
        with mock.patch.object(app, "rcon", fake):
            r = app.reapply_saved("test")
        self.assertEqual(fake.calls, ["mp_freezetime 5", "mp_maxrounds 24"])
        self.assertEqual(r["applied"], ["mp_freezetime", "mp_maxrounds"])
        with open(app.AUDIT_FILE, encoding="utf-8") as f:
            last = json.loads(f.read().splitlines()[-1])
        self.assertEqual((last["user"], last["cmd"], last["ok"]), ("system", "reapply saved settings", True))

    def test_reapply_stops_on_rcon_error(self):
        self.write({"cvars": {"*": {"mp_freezetime": "5", "mp_roundtime": "2"}}})
        app.reload_settings()
        with mock.patch.object(app, "rcon", FakeRcon({"mp_freezetime": app.RconError("down")})):
            r = app.reapply_saved("test")
        self.assertEqual((r["applied"], r["error"]), ([], "down"))

    def test_map_change_and_restart_schedule_reapply(self):
        self.write({"cvars": {"*": {"mp_freezetime": "5"}}})
        app.reload_settings()
        with mock.patch.object(app, "schedule_reapply", return_value=True) as sched:
            self.assertTrue(app.note_map("de_dust2"))      # first sight / server back up
            self.assertFalse(app.note_map("de_dust2"))     # same map: nothing
            self.assertTrue(app.note_map("de_mirage"))     # map change
            self.assertFalse(app.note_map(None))           # unreachable
            self.assertTrue(app.note_map("de_mirage"))     # back after restart
        self.assertEqual(sched.call_count, 3)

    def test_schedule_respects_auto_apply_and_empty_settings(self):
        self.assertFalse(app.schedule_reapply("x", delay=60))
        self.write({"auto_apply": False, "cvars": {"*": {"mp_freezetime": "5"}}})
        app.reload_settings()
        self.assertFalse(app.schedule_reapply("x", delay=60))
        self.write({"auto_apply": True, "cvars": {"*": {"mp_freezetime": "5"}}})
        app.reload_settings()
        self.assertTrue(app.schedule_reapply("x", delay=60))
        self.assertIsNotNone(app._reapply["timer"])

    def test_cvars_view_shows_saved_values(self):
        self.write({"cvars": {"*": {"mp_freezetime": "5"}, "comp": {"mp_freezetime": "15"}}})
        app.reload_settings()
        with mock.patch.object(app, "rcon", FakeRcon(default="mp_freezetime = 15")):
            view = app.cvars_view(fresh=True)
        item = next(i for g in view["groups"] for i in g["items"] if i["cvar"] == "mp_freezetime")
        self.assertEqual(item["saved"], {"*": "5", "comp": "15"})


if __name__ == "__main__":
    unittest.main()

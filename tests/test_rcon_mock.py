"""The real Rcon client and HTTP handler against the mock RCON server (no game server needed)."""

import json
import os
import shutil
import tempfile
import threading
import unittest
import urllib.request
from unittest import mock

from helpers import app
from mock_rcon import start_in_thread


class RconOverTcp(unittest.TestCase):
    def setUp(self):
        self.srv = start_in_thread(password="test-only")

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def test_auth_status_and_chained_cvars(self):
        client = app.Rcon("127.0.0.1", self.srv.port, "test-only", timeout=2)
        info = app.parse_status(client.execute("status"))
        self.assertEqual(len(info["players"]), 4)
        self.assertEqual(info["map"], "de_mirage")
        text = client.execute("mp_freezetime;bot_quota")
        self.assertEqual((app.parse_cvar("mp_freezetime", text), app.parse_cvar("bot_quota", text)), ("15", "10"))
        client.close()

    def test_bad_password(self):
        client = app.Rcon("127.0.0.1", self.srv.port, "wrong", timeout=2)
        with self.assertRaises(app.RconError):
            client.execute("status")


class HttpEndToEnd(unittest.TestCase):
    """Run the real HTTP handler on a free port with RCON pointed at the mock."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cs2c-http-")
        self.srv = start_in_thread(password="test-only")
        users = os.path.join(self.tmp, "users.json")
        self.patches = [
            mock.patch.object(app, "RCON", app.Rcon("127.0.0.1", self.srv.port, "test-only", timeout=2)),
            mock.patch.object(app, "RCON_PASSWORD", "test-only"),
            mock.patch.object(app, "DATA_DIR", self.tmp),
            mock.patch.object(app, "USERS_FILE", users),
            mock.patch.object(app, "AUDIT_FILE", os.path.join(self.tmp, "audit.log")),
            mock.patch.object(app, "SETTINGS_FILE", os.path.join(self.tmp, "settings.json")),
            mock.patch.object(app, "STATE_FILE", os.path.join(self.tmp, "mode.txt")),
            mock.patch.object(app, "BLACKLIST_FILE", os.path.join(self.tmp, "blacklist.txt")),
            mock.patch.object(app, "REAPPLY_DELAY", 0.05),
        ]
        for p in self.patches:
            p.start()
        app._cache.clear()
        app._settings[0] = None
        app._reapply.update(map=None, timer=None, last=None)
        app.save_users({"op": {"pw": app.hash_pw("pw-for-tests"), "role": "operator", "name": "op"}})
        self.http = app.Server(("127.0.0.1", 0), app.Handler)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:%d" % self.http.server_address[1]
        self.cookie = None

    def tearDown(self):
        self.http.shutdown()
        self.http.server_close()
        self.srv.shutdown()
        self.srv.server_close()
        if app._reapply["timer"] is not None:
            app._reapply["timer"].cancel()
        for p in reversed(self.patches):
            p.stop()
        app._cache.clear()
        app._settings[0] = None
        app._reapply.update(map=None, timer=None, last=None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def call(self, path, body=None):
        req = urllib.request.Request(self.base + path, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", **({"Cookie": self.cookie} if self.cookie else {})})
        with urllib.request.urlopen(req, timeout=5) as r:
            if r.headers.get("Set-Cookie"):
                self.cookie = r.headers["Set-Cookie"].split(";")[0]
            return json.loads(r.read())

    def test_flow(self):
        self.call("/login", {"email": "op", "password": "pw-for-tests"})
        state = self.call("/api/state")
        self.assertEqual([p["name"] for p in state["players"]], ["Rezan", "Alice", "O'Neil [clan] ", "Bot Name With Spaces"])
        r = self.call("/api/cvars", {"set": {"mp_freezetime": "5"}, "persist": True, "scope": "*"})
        self.assertEqual(r["values"]["mp_freezetime"], 5)
        self.assertEqual(self.call("/api/settings")["cvars"], {"*": {"mp_freezetime": "5"}})
        # The server "restarts": value lost, then the console notices a new map and re-applies.
        self.srv.game.cvars["mp_freezetime"] = "15"
        self.call("/api/preset", {"id": "map_change", "args": {"map": "de_inferno"}})
        for _ in range(100):
            if self.srv.game.cvars["mp_freezetime"] == "5":
                break
            threading.Event().wait(0.05)
        self.assertEqual(self.srv.game.cvars["mp_freezetime"], "5")
        self.assertIn("changelevel de_inferno", self.srv.game.log)
        presets = self.call("/api/presets")["presets"]
        self.assertTrue(any(p["id"] == "kick" and p["allowed"] for p in presets))


if __name__ == "__main__":
    unittest.main()

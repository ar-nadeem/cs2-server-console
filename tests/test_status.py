"""parse_status against CS2 `status` output (and the legacy CS:GO rows it still accepts)."""

import unittest
from unittest import mock

from helpers import FakeRcon, app, fixture


class ParseStatusCS2(unittest.TestCase):
    def test_empty_server_skips_placeholder_row(self):
        info = app.parse_status(fixture("status_cs2_empty.txt"))
        self.assertEqual(info["hostname"], "CS2 Test Server")
        self.assertEqual(info["map"], "de_dust2")
        self.assertEqual(info["ip"], "203.0.113.10:27015")
        self.assertEqual((info["humans"], info["bots"], info["max_players"]), (0, 0, 32))
        self.assertTrue(info["secure"])
        self.assertTrue(info["hibernating"])
        self.assertEqual(info["players"], [])

    def test_humans_and_bots(self):
        info = app.parse_status(fixture("status_cs2_humans_bots.txt"))
        self.assertEqual(info["hostname"], "My Server: Deathmatch | 24/7")
        self.assertEqual(info["map"], "de_mirage")
        self.assertEqual((info["humans"], info["bots"], info["max_players"]), (2, 2, 16))
        self.assertFalse(info["hibernating"])
        names = [p["name"] for p in info["players"]]
        self.assertEqual(names, ["Rezan", "Alice", "O'Neil [clan] ", "Bot Name With Spaces"])
        alice = info["players"][1]
        self.assertEqual(alice, {"slot": "2", "name": "Alice", "steamid": None, "connected": "03:21",
                                 "ping": "42", "loss": "0", "state": "active", "rate": "786432",
                                 "addr": "198.51.100.23:27005", "bot": False})
        bot = info["players"][0]
        self.assertTrue(bot["bot"])
        self.assertEqual((bot["slot"], bot["connected"], bot["addr"]), ("1", "BOT", ""))
        self.assertEqual(info["players"][2]["connected"], "01:02:09")
        self.assertEqual(sum(1 for p in info["players"] if p["bot"]), info["bots"])

    def test_bots_only_singular_bot_and_workshop_map(self):
        info = app.parse_status(fixture("status_cs2_bots_only.txt"))
        self.assertEqual((info["humans"], info["bots"], info["max_players"]), (0, 1, 10))
        self.assertEqual(info["map"], "workshop/3070284539/aim_botz")
        self.assertFalse(info["secure"])
        self.assertEqual([(p["name"], p["bot"]) for p in info["players"]], [("Albert", True)])

    def test_spawning_player(self):
        info = app.parse_status(fixture("status_cs2_connecting.txt"))
        self.assertEqual(len(info["players"]), 1)
        p = info["players"][0]
        self.assertEqual((p["slot"], p["state"], p["ping"], p["loss"]), ("5", "spawning", "88", "3"))

    def test_header_and_summary_lines_are_not_players(self):
        text = "  id     time ping loss      state   rate adr name\n#end\nplayers  : 3 humans, 0 bots (8 max)\n"
        self.assertEqual(app.parse_status(text)["players"], [])

    def test_counts_derived_when_players_line_missing(self):
        rows = fixture("status_cs2_humans_bots.txt").split("---------players--------", 1)[1]
        info = app.parse_status(rows)
        self.assertEqual((info["humans"], info["bots"]), (2, 2))

    def test_empty_and_none_input(self):
        for text in ("", None):
            info = app.parse_status(text)
            self.assertEqual(info["players"], [])
            self.assertIsNone(info["map"])


class ParseStatusLegacy(unittest.TestCase):
    def test_csgo_rows_still_parse(self):
        info = app.parse_status(fixture("status_csgo_legacy.txt"))
        self.assertEqual(info["map"], "de_nuke")
        self.assertEqual(len(info["players"]), 1)
        p = info["players"][0]
        self.assertEqual((p["name"], p["steamid"], p["bot"]), ("Old Timer", "STEAM_1:0:12345", False))


class ServerStateUsesParser(unittest.TestCase):
    def test_server_state_with_mocked_rcon(self):
        fake = FakeRcon({"status": fixture("status_cs2_humans_bots.txt"), "maps": "de_mirage\nde_dust2\n"})
        app._cache.clear()
        with mock.patch.object(app, "rcon", fake):
            state = app.server_state()
        app._cache.clear()
        self.assertEqual(state["map"], "de_mirage")
        self.assertEqual(len(state["players"]), 4)
        self.assertIn("status", fake.calls)


if __name__ == "__main__":
    unittest.main()

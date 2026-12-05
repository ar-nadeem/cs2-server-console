"""SteamIDs from the CS2 console log (-condebug), joined to `status` rows by name."""

import os
import shutil
import tempfile
import unittest
from unittest import mock

from helpers import FIXTURES, FakeRcon, app, fixture

REV64 = "76561198326113932"  # 76561197960265728 + 365848204
ALICE64 = str(76561197960265728 + 11111111)
ONEIL64 = str(76561197960265728 + 22222222)


def status_rows(rename=None):
    text = fixture("status_cs2_humans_bots.txt")
    if rename:
        text = text.replace("'%s'" % rename[0], "'%s'" % rename[1])
    return app.parse_status(text)["players"]


def by_name(players):
    return {p["name"]: p for p in players}


class Conversion(unittest.TestCase):
    def test_steamid3_to_64(self):
        self.assertEqual(app.steamid3_to_64(365848204), REV64)
        self.assertEqual(app.steamid3_to_64("0"), "76561197960265728")

    def test_converted_id_is_a_valid_ban_target(self):
        self.assertEqual(app.ban_target(REV64), ("steamid", REV64))


class ParseLines(unittest.TestCase):
    def setUp(self):
        self.log = app.SteamLog([], clock=lambda: 1000.0)

    def test_validated_line_from_spec(self):
        self.assertTrue(self.log.feed_line('SV:  "Rev<0><[U:1:365848204]><>" STEAM USERID validated'))
        self.assertEqual(self.log.names, {"Rev": {365848204: 1000.0}})

    def test_names_with_quotes_brackets_and_angle_brackets(self):
        self.log.feed_line('SV:  "a<b> "x" <0><[U:1:5]><>" STEAM USERID validated')
        self.assertEqual(list(self.log.names), ['a<b> "x" '])

    def test_noise_and_bots_are_ignored(self):
        for line in ('SV:  Spawn Server: de_mirage', 'CSSharp: <[U:1:999]> loaded',
                     'L 12/05/2026 - 14:01:02: "Rezan<3><BOT><TERRORIST>" entered the game', ""):
            self.assertFalse(self.log.feed_line(line), line)
        self.assertEqual(self.log.names, {})

    def test_fixture(self):
        self.log.feed_text(fixture("consolelog_validated.txt"))
        self.assertEqual(sorted(self.log.names), ["Alice", "O'Neil [clan] ", "Rev"])


class JoinToStatus(unittest.TestCase):
    def make(self, *fixtures, now=1000.0):
        log = app.SteamLog([], clock=lambda: now)
        for name in fixtures:
            log.feed_text(fixture(name))
        return log

    def test_validated_players_get_steamid64(self):
        players = status_rows()
        self.assertEqual(self.make("consolelog_validated.txt").annotate(players), 2)
        p = by_name(players)
        self.assertEqual((p["Alice"]["steamid"], p["Alice"]["steamid3"], p["Alice"]["steamid_source"]),
                         (ALICE64, "[U:1:11111111]", "log"))
        self.assertEqual(p["O'Neil [clan] "]["steamid"], ONEIL64)
        # bots never get one
        self.assertIsNone(p["Rezan"]["steamid"])
        self.assertIsNone(p["Bot Name With Spaces"]["steamid"])

    def test_unknown_player_stays_unknown(self):
        players = status_rows(rename=("Alice", "Stranger"))
        self.make("consolelog_validated.txt").annotate(players)
        p = by_name(players)
        self.assertIsNone(p["Stranger"]["steamid"])
        self.assertNotIn("steamid_source", p["Stranger"])
        self.assertEqual(p["O'Neil [clan] "]["steamid"], ONEIL64)

    def test_rename_line_moves_the_mapping(self):
        log = self.make("consolelog_rename.txt")
        self.assertEqual(list(log.names), ["Alicia"])
        players = status_rows(rename=("Alice", "Alicia"))
        log.annotate(players)
        self.assertEqual(by_name(players)["Alicia"]["steamid"], ALICE64)

    def test_rename_without_log_line_degrades_to_unknown(self):
        players = status_rows(rename=("Alice", "Alicia"))
        self.make("consolelog_validated.txt").annotate(players)
        self.assertIsNone(by_name(players)["Alicia"]["steamid"])

    def test_reconnect_keeps_the_same_steamid(self):
        log = self.make("consolelog_reconnect.txt")
        self.assertEqual(log.names, {"Alice": {11111111: 1000.0}})
        players = status_rows()
        log.annotate(players)
        self.assertEqual(by_name(players)["Alice"]["steamid"], ALICE64)

    def test_two_accounts_under_one_name_is_ambiguous(self):
        players = status_rows()
        self.assertEqual(self.make("consolelog_same_name.txt").annotate(players), 0)
        self.assertIsNone(by_name(players)["Alice"]["steamid"])

    def test_duplicate_names_in_status_are_ambiguous(self):
        players = status_rows(rename=("O'Neil [clan] ", "Alice"))
        self.make("consolelog_validated.txt").annotate(players)
        self.assertEqual([p["steamid"] for p in players if p["name"] == "Alice"], [None, None])

    def test_absent_names_expire_after_grace(self):
        clock = [1000.0]
        log = app.SteamLog([], grace=60, clock=lambda: clock[0])
        log.feed_text(fixture("consolelog_same_name.txt"))  # Alice x2 -> ambiguous
        clock[0] = 1030.0
        log.annotate(status_rows(rename=("Alice", "Nobody")))  # Alice absent, within grace
        self.assertIn("Alice", log.names)
        clock[0] = 1100.0
        log.annotate(status_rows(rename=("Alice", "Nobody")))  # absent past grace -> forgotten
        self.assertNotIn("Alice", log.names)
        log.feed_line('SV:  "Alice<6><[U:1:11111111]><>" STEAM USERID validated')
        players = status_rows()
        log.annotate(players)
        self.assertEqual(by_name(players)["Alice"]["steamid"], ALICE64)

    def test_present_names_do_not_expire(self):
        clock = [1000.0]
        log = app.SteamLog([], grace=60, clock=lambda: clock[0])
        log.feed_text(fixture("consolelog_validated.txt"))
        for t in (1050.0, 1100.0, 1150.0, 1200.0):
            clock[0] = t
            players = status_rows()
            log.annotate(players)
        self.assertEqual(by_name(players)["Alice"]["steamid"], ALICE64)

    def test_existing_steamid_is_not_overwritten(self):
        players = app.parse_status(fixture("status_csgo_legacy.txt"))["players"]
        log = app.SteamLog([])
        log.feed_line('SV:  "Old Timer<0><[U:1:1]><>" STEAM USERID validated')
        log.annotate(players)
        self.assertEqual(players[0]["steamid"], "STEAM_1:0:12345")


class Tailing(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cs2c-log-")
        self.path = os.path.join(self.tmp, "qconsole.log")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def append(self, data, mode="ab"):
        with open(self.path, mode) as f:
            f.write(data.encode("utf-8") if isinstance(data, str) else data)

    def test_missing_file_degrades(self):
        log = app.SteamLog([self.path, os.path.join(self.tmp, "console.log")])
        log.poll()
        st = log.status()
        self.assertFalse(st["available"])
        self.assertIsNone(st["log"])
        self.assertEqual(st["known"], 0)
        players = status_rows()
        self.assertEqual(log.annotate(players), 0)

    def test_first_existing_candidate_is_used(self):
        other = os.path.join(self.tmp, "console.log")
        with open(other, "w") as f:
            f.write(fixture("consolelog_validated.txt"))
        log = app.SteamLog([self.path, other])
        log.poll()
        self.assertEqual(log.status()["log"], other)
        self.assertEqual(log.status()["known"], 3)

    def test_incremental_reads_and_partial_lines(self):
        log = app.SteamLog([self.path])
        self.append("SV:  noise\n", "wb")
        log.poll()
        self.assertEqual(log.names, {})
        self.append('SV:  "Alice<1><[U:1:111')  # half a line
        log.poll()
        self.assertEqual(log.names, {})
        self.append('11111]><>" STEAM USERID validated\nSV:  "Bob<2><[U:1:7]><>" STEAM USER')
        log.poll()
        self.assertEqual(list(log.names), ["Alice"])
        before = log.offset
        log.poll()  # nothing new
        self.assertEqual(log.offset, before)
        self.append("ID validated\n")
        log.poll()
        self.assertEqual(sorted(log.names), ["Alice", "Bob"])

    def test_truncation_resets_state(self):
        log = app.SteamLog([self.path])
        self.append(fixture("consolelog_validated.txt"), "wb")
        log.poll()
        self.assertIn("Rev", log.names)
        self.append('SV:  "Zed<0><[U:1:9]><>" STEAM USERID validated\n', "wb")  # server restart rewrites the log
        log.poll()
        self.assertEqual(list(log.names), ["Zed"])

    def test_replaced_file_resets_state(self):
        log = app.SteamLog([self.path])
        self.append(fixture("consolelog_validated.txt"), "wb")
        log.poll()
        new = self.path + ".new"
        with open(new, "w") as f:
            f.write(fixture("consolelog_validated.txt") * 2)  # bigger, different inode
            f.write('SV:  "Zed<0><[U:1:9]><>" STEAM USERID validated\n')
        os.replace(new, self.path)
        log.poll()
        self.assertEqual(log.names["Zed"], {9: log.names["Zed"][9]})
        self.assertEqual(log.status()["known"], 4)

    def test_backlog_limit_skips_partial_first_line(self):
        self.append("x" * 50 + "\n" + 'SV:  "Alice<1><[U:1:11111111]><>" STEAM USERID validated\n', "wb")
        log = app.SteamLog([self.path], backlog=70)
        log.poll()
        self.assertEqual(list(log.names), ["Alice"])

    def test_unreadable_file_reports_error(self):
        os.mkdir(self.path)  # a directory where the log should be: isfile() is False -> treated as absent
        log = app.SteamLog([self.path])
        log.poll()
        self.assertFalse(log.status()["available"])
        with mock.patch("builtins.open", side_effect=PermissionError(13, "Permission denied")), \
                mock.patch.object(app.os.path, "isfile", return_value=True):
            log.poll()
        st = log.status()
        self.assertFalse(st["available"])
        self.assertIn("Permission denied", st["error"])


class ServerStateIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cs2c-state-")
        self.path = os.path.join(self.tmp, "qconsole.log")
        app._cache.clear()

    def tearDown(self):
        app._cache.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def state(self, log):
        fake = FakeRcon({"status": fixture("status_cs2_humans_bots.txt"), "maps": "de_mirage\n"})
        with mock.patch.object(app, "rcon", fake), mock.patch.object(app, "STEAMLOG", log):
            return app.server_state()

    def test_state_carries_log_steamids(self):
        shutil.copy(os.path.join(FIXTURES, "consolelog_validated.txt"), self.path)
        s = self.state(app.SteamLog([self.path]))
        self.assertEqual(by_name(s["players"])["Alice"]["steamid"], ALICE64)
        self.assertTrue(s["steamlog"]["available"])
        self.assertEqual(s["steamlog"]["log"], self.path)

    def test_state_without_log_still_works(self):
        s = self.state(app.SteamLog([self.path]))
        self.assertEqual(len(s["players"]), 4)
        self.assertTrue(all(p["steamid"] is None for p in s["players"]))
        self.assertFalse(s["steamlog"]["available"])

    def test_log_failure_never_breaks_state(self):
        log = app.SteamLog([self.path])
        with mock.patch.object(log, "annotate", side_effect=RuntimeError("boom")):
            s = self.state(log)
        self.assertEqual(len(s["players"]), 4)
        self.assertIn("RuntimeError", s["steamlog"]["error"])


if __name__ == "__main__":
    unittest.main()

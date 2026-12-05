"""Chunked ConVar reads: CS2 closes RCON on commands over ~1010 bytes, so reads go out in <=900-byte chains."""

import unittest
from unittest import mock

from helpers import FakeRcon, app
from mock_rcon import start_in_thread

CS2_MAX_COMMAND = 1010
READABLE = [n for n, spec in app.CVARS.items() if spec["type"] != "action"]


class ChunkNames(unittest.TestCase):
    def test_real_cvar_list_fits(self):
        self.assertEqual(len(app.CVARS), 63)
        self.assertGreater(len(";".join(READABLE).encode()), CS2_MAX_COMMAND)  # the bug: one chain is too long
        chunks = app.chunk_cvar_names(READABLE)
        self.assertGreater(len(chunks), 1)
        self.assertEqual([n for c in chunks for n in c], READABLE)  # order kept, nothing lost or duplicated
        for c in chunks:
            self.assertLessEqual(len(";".join(c).encode("utf-8")), app.RCON_CHAIN_MAX)
        self.assertLessEqual(app.RCON_CHAIN_MAX, 900)

    def test_counts_separators_and_exact_limit(self):
        names = ["a" * 9, "b" * 9, "c" * 9]  # 9 + 1 + 9 = 19 bytes for two
        self.assertEqual(app.chunk_cvar_names(names, limit=19), [names[:2], names[2:]])
        self.assertEqual(app.chunk_cvar_names(names, limit=18), [[n] for n in names])
        self.assertEqual(app.chunk_cvar_names(names, limit=29), [names])

    def test_byte_length_not_char_count(self):
        names = ["é" * 5, "x" * 5]  # 10 bytes + 1 + 5 = 16 bytes, 11 characters
        self.assertEqual(app.chunk_cvar_names(names, limit=15), [[names[0]], [names[1]]])

    def test_over_long_name_goes_alone(self):
        self.assertEqual(app.chunk_cvar_names(["x" * 50, "y"], limit=10), [["x" * 50], ["y"]])
        self.assertEqual(app.chunk_cvar_names([]), [])


class ChunkedReadsOverTcp(unittest.TestCase):
    """The real Rcon client against a mock that, like CS2, hangs up on over-long commands."""

    def start(self, **kw):
        self.srv = start_in_thread(password="test-only", max_command=CS2_MAX_COMMAND, **kw)
        self.patches = [mock.patch.object(app, "RCON", app.Rcon("127.0.0.1", self.srv.port, "test-only", timeout=2)),
                        mock.patch.object(app, "RCON_PASSWORD", "test-only")]
        for p in self.patches:
            p.start()
        app._cache.clear()

    def tearDown(self):
        app.RCON.close()
        for p in reversed(self.patches):
            p.stop()
        self.srv.shutdown()
        self.srv.server_close()
        app._cache.clear()

    def test_single_chain_reproduces_the_bug(self):
        self.start()
        with self.assertRaises(app.RconError) as ctx:
            app.RCON.execute(";".join(READABLE))
        self.assertEqual(str(ctx.exception), "connection closed")

    def test_all_cvars_read(self):
        self.start()
        self.srv.game.cvars.update({n: "1" for n in READABLE if n not in self.srv.game.cvars})
        values, err = app.read_cvars_report(list(app.CVARS))
        self.assertIsNone(err)
        self.assertEqual(sorted(values), sorted(READABLE))
        self.assertEqual([n for n, v in values.items() if v is None], [])
        self.assertEqual(values["mp_freezetime"], 15)
        chains = [b for b in self.srv.received if ";" in b]
        self.assertGreaterEqual(len(chains), 2)
        self.assertTrue(all(len(b.encode("utf-8")) <= 900 for b in self.srv.received))
        self.assertEqual(len(self.srv.received), len(app.chunk_cvar_names(READABLE)))  # no per-name retries needed

        view = app.cvars_view(fresh=True)
        self.assertIsNone(view["error"])
        items = [it for g in view["groups"] for it in g["items"] if it["type"] != "action"]
        self.assertEqual(len(items), len(READABLE))
        self.assertTrue(all(it["value"] is not None for it in items))
        self.assertIn("cvars", app._cache)

    def test_failed_chunk_gives_partial_results(self):
        chunks = app.chunk_cvar_names(READABLE)
        bad = chunks[1]
        self.start(drop_if=lambda body: body == ";".join(bad))
        values, err = app.read_cvars_report(list(app.CVARS))
        self.assertEqual(sorted(n for n, v in values.items() if v is None), sorted(bad))
        self.assertTrue(all(values[n] is not None for c in chunks if c is not bad for n in c))
        self.assertTrue(err.startswith("connection closed (%d of %d settings unread: %s" % (len(bad), len(READABLE), bad[0])))

        view = app.cvars_view(fresh=True)
        self.assertEqual(view["error"], err)
        by_name = {it["cvar"]: it["value"] for g in view["groups"] for it in g["items"]}
        self.assertTrue(all(by_name[n] is None for n in bad))
        self.assertEqual(by_name["mp_freezetime"] is None, "mp_freezetime" in bad)
        self.assertEqual(sum(v is not None for v in by_name.values()), len(READABLE) - len(bad))
        self.assertNotIn("cvars", app._cache)  # partial reads are not cached
        self.assertEqual(app.read_cvars(list(app.CVARS)), values)

    def test_every_chunk_failing_raises_and_view_reports_it(self):
        self.start(drop_if=lambda body: True)
        with self.assertRaises(app.RconError):
            app.read_cvars(list(app.CVARS))
        view = app.cvars_view(fresh=True)
        self.assertEqual(view["error"], "connection closed")
        self.assertTrue(all(it["value"] is None for g in view["groups"] for it in g["items"]))


class RetryForMisses(unittest.TestCase):
    def setUp(self):
        app._cache.clear()

    def tearDown(self):
        app._cache.clear()

    def test_missing_name_gets_single_retry(self):
        def answer(cmd):
            return "\n".join("%s = 1" % n for n in cmd.split(";") if n != "mp_freezetime" or ";" not in cmd)
        fake = FakeRcon(default=answer)
        with mock.patch.object(app, "rcon", fake):
            values, err = app.read_cvars_report(list(app.CVARS))
        self.assertIsNone(err)
        self.assertEqual(values["mp_freezetime"], 1)
        self.assertEqual(fake.calls[-1], "mp_freezetime")
        self.assertEqual(len(fake.calls), len(app.chunk_cvar_names(READABLE)) + 1)

    def test_retry_failure_stops_retrying_and_is_reported(self):
        fake = FakeRcon(default="", answers={"mp_freezetime": app.RconError("connection closed")})
        with mock.patch.object(app, "rcon", fake):
            values, err = app.read_cvars_report(["mp_freezetime", "mp_roundtime"])
        self.assertEqual(fake.calls, ["mp_freezetime;mp_roundtime", "mp_freezetime"])  # no retry after the failure
        self.assertEqual(values, {"mp_freezetime": None, "mp_roundtime": None})
        self.assertEqual(err, "connection closed (2 of 2 settings unread: mp_freezetime, mp_roundtime)")


if __name__ == "__main__":
    unittest.main()

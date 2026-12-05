"""Shared test setup: import app.py with DATA_DIR/CSGO_DIR pointed at a throwaway tree.

app.py reads its paths from the environment at import time, so this module must be
imported before `app`. Nothing here talks to a real server: tests replace app.rcon.
"""

import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURES = os.path.join(ROOT, "tests", "fixtures")
TMP = tempfile.mkdtemp(prefix="cs2console-test-")

os.environ.setdefault("DATA_DIR", os.path.join(TMP, "data"))
os.environ.setdefault("CSGO_DIR", os.path.join(TMP, "csgo"))
os.environ.setdefault("RCON_PASSWORD", "")
os.makedirs(os.environ["DATA_DIR"], exist_ok=True)
os.makedirs(os.environ["CSGO_DIR"], exist_ok=True)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import app  # noqa: E402


def fixture(name):
    """Text of tests/fixtures/<name>."""
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as f:
        return f.read()


class FakeRcon:
    """Stand-in for app.rcon: answers from a dict (exact command or first word) and records calls."""

    def __init__(self, answers=None, default=""):
        self.answers = dict(answers or {})
        self.default = default
        self.calls = []

    def __call__(self, cmd):
        self.calls.append(cmd)
        if cmd in self.answers:
            out = self.answers[cmd]
        else:
            out = self.answers.get(cmd.split()[0] if cmd.split() else "", self.default)
        if isinstance(out, Exception):
            raise out
        return out(cmd) if callable(out) else out

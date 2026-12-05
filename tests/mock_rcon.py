"""A tiny fake CS2 RCON server for tests and local runs (Source RCON protocol, stdlib only).

    python3 tests/mock_rcon.py --port 27999 --password test-only [--log /tmp/rcon.log]

Answers `status` and `css_plugins list` from tests/fixtures, keeps ConVar values in memory
(`name value` sets, bare `name` reads back as `name = value`), splits `;`-chained commands
and records every command it receives. Like CS2, auth gets a single AUTH_RESPONSE packet.
"""

import argparse
import os
import re
import socketserver
import struct
import threading

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
AUTH, EXEC, AUTH_RESPONSE, RESPONSE_VALUE = 3, 2, 2, 0


def _fixture(name):
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as f:
        return f.read()


class FakeServer:
    """Game-side state: map, cvars, command log."""

    def __init__(self, status_fixture="status_cs2_humans_bots.txt"):
        self.status = _fixture(status_fixture)
        self.plugins = _fixture("css_plugins_list.txt")
        self.map = re.search(r"\[1:\s*(\S+)", self.status).group(1)
        self.cvars = {"mp_freezetime": "15", "mp_roundtime": "1.92", "bot_quota": "10", "bot_quota_mode": "fill",
                      "bot_difficulty": "2", "mp_warmuptime": "60", "sv_hibernate_when_empty": "0"}
        self.log = []
        self.lock = threading.Lock()

    def run(self, line):
        with self.lock:
            return "\n".join(filter(None, (self._one(c.strip()) for c in line.split(";") if c.strip())))

    def _one(self, cmd):
        self.log.append(cmd)
        words = cmd.split()
        head = words[0].lower()
        if head == "status":
            return re.sub(r"\[1:\s*\S+", "[1: " + self.map, self.status)
        if head == "css_plugins" and words[1:2] == ["list"]:
            return self.plugins
        if head == "maps":
            return "de_dust2\nde_mirage\nde_inferno\n"
        if head == "changelevel" and len(words) == 2:
            self.map = words[1]
            return ""
        if head in ("exec", "css_plugins", "say", "kickid", "banid", "writeid", "mp_restartgame", "mp_warmup_end",
                    "mp_warmup_start", "bot_add_t", "bot_add_ct", "bot_kick", "meta", "host_workshop_map",
                    "css_mode", "css_map"):
            return "" if head != "exec" else "Executing %s" % (words[1] if len(words) > 1 else "")
        if re.fullmatch(r"[A-Za-z0-9_]+", head):
            if len(words) == 1:
                return "%s = %s" % (head, self.cvars.get(head, "0"))
            self.cvars[head] = words[1]
            return ""
        return "Unknown command '%s'" % head


class Handler(socketserver.BaseRequestHandler):
    def _read(self):
        raw = b""
        while len(raw) < 4:
            chunk = self.request.recv(4 - len(raw))
            if not chunk:
                return None
            raw += chunk
        (size,) = struct.unpack("<i", raw)
        data = b""
        while len(data) < size:
            chunk = self.request.recv(size - len(data))
            if not chunk:
                return None
            data += chunk
        pid, ptype = struct.unpack("<ii", data[:8])
        return pid, ptype, data[8:-2].decode("utf-8", "replace")

    def _send(self, pid, ptype, body):
        data = struct.pack("<ii", pid, ptype) + body.encode("utf-8") + b"\x00\x00"
        self.request.sendall(struct.pack("<i", len(data)) + data)

    def handle(self):
        authed = False
        while True:
            pkt = self._read()
            if pkt is None:
                return
            pid, ptype, body = pkt
            if ptype == AUTH:
                authed = body == self.server.password
                self._send(pid if authed else -1, AUTH_RESPONSE, "")
            elif ptype == EXEC and authed:
                self.server.received.append(body)
                limit, drop = self.server.max_command, self.server.drop_if
                if (limit is not None and len(body.encode("utf-8")) > limit) or (drop and drop(body)):
                    return  # like CS2 with an over-long command: close without answering
                self._send(pid, RESPONSE_VALUE, self.server.game.run(body))
                if self.server.log_path:
                    with open(self.server.log_path, "a", encoding="utf-8") as f:
                        f.write(body + "\n")
            else:
                return


class MockRcon(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, port=0, password="test-only", log_path=None, status_fixture="status_cs2_humans_bots.txt",
                 max_command=None, drop_if=None):
        """max_command: close the connection on EXEC bodies longer than this many bytes (CS2: ~1010).
        drop_if: optional callable(body) -> bool that also closes the connection (fault injection)."""
        super().__init__(("127.0.0.1", port), Handler)
        self.password, self.log_path = password, log_path
        self.max_command, self.drop_if, self.received = max_command, drop_if, []
        self.game = FakeServer(status_fixture)

    @property
    def port(self):
        return self.server_address[1]


def start_in_thread(**kw):
    """Start a MockRcon on a free port in a daemon thread; caller calls .shutdown()."""
    srv = MockRcon(**kw)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--port", type=int, default=27999)
    ap.add_argument("--password", default="test-only")
    ap.add_argument("--log")
    ap.add_argument("--status", default="status_cs2_humans_bots.txt")
    a = ap.parse_args()
    srv = MockRcon(a.port, a.password, a.log, a.status)
    print("mock rcon on 127.0.0.1:%d" % srv.port, flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()

#!/usr/bin/env python3
"""CS2 server console: RCON, maps, modes, plugins, configs, admins, bans, metrics.

Single-file stdlib app with a persistent RCON connection, short-lived caches,
per-user accounts (admin/operator/viewer) and an audit log. /csgo is mounted
read-write, but every write goes through assert_writable(), which only allows
WRITE_ROOTS (cfg, CSS plugins, CSS configs, and maps/ for uploads).
"""

import base64
import binascii
import fnmatch
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import shutil
import socket
import struct
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

DATA_DIR = os.environ.get("DATA_DIR", "/data")
CSGO_DIR = os.environ.get("CSGO_DIR", "/csgo")
USERS_FILE = os.path.join(DATA_DIR, "users.json")
AUDIT_FILE = os.path.join(DATA_DIR, "audit.log")
STATE_FILE = os.path.join(DATA_DIR, "current_mode.txt")
FAV_FILE = os.path.join(DATA_DIR, "extra_maps.json")
METRICS_FILE = os.path.join(DATA_DIR, "metrics.jsonl")
BACKUP_DIR = os.path.join(DATA_DIR, "config-backups")
TRASH_DIR = os.path.join(DATA_DIR, "plugin-trash")
BLACKLIST_FILE = os.path.join(DATA_DIR, "blacklist.txt")
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")
INDEX_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")

CFG_DIR = os.path.join(CSGO_DIR, "cfg")
MAPS_DIR = os.path.join(CSGO_DIR, "maps")
CSS_DIR = os.path.join(CSGO_DIR, "addons", "counterstrikesharp")
PLUGINS_DIR = os.path.join(CSS_DIR, "plugins")
DISABLED_DIR = os.path.join(PLUGINS_DIR, "disabled")
CSS_CFG_DIR = os.path.join(CSS_DIR, "configs")
SM_ADMINS_FILE = os.path.join(CSGO_DIR, "addons", "sourcemod", "configs", "admins_simple.ini")
# Map groups (gamemodes_server.txt) and GameModeManager's mode list; empty = auto (see mapgroups_path()).
MAPGROUPS_FILE = os.environ.get("MAPGROUPS_FILE", "").strip()
GMM_CONFIG = os.environ.get("GMM_CONFIG", "").strip()
# Map files and map-group entries that are not playable levels; comma-separated, shell-style globs on the
# map name (no extension, no workshop/<id>/ prefix), case-insensitive.
MAP_HIDE_DEFAULT = "*_vanity,workshop_preview_*,lobby_mapveto,graphics_settings"
MAP_HIDE = tuple(p.strip().lower() for p in os.environ.get("MAP_HIDE", MAP_HIDE_DEFAULT).split(",") if p.strip())
# 1 = switch modes GameModeManager knows with `css_mode "<name>"` (GMM runs the cfg, then loads the mode's
# default map after its countdown); 0 = always `exec <mode>.cfg` + changelevel/host_workshop_map from here.
MODE_SWITCH_GMM = os.environ.get("MODE_SWITCH_GMM", "1") != "0"
WRITE_ROOTS = (CFG_DIR, PLUGINS_DIR, CSS_CFG_DIR, MAPS_DIR)
FILE_ROOTS = {"cfg": CFG_DIR, "css": CSS_CFG_DIR}
TEXT_EXT = (".cfg", ".txt", ".json", ".jsonc", ".ini", ".toml", ".yml", ".yaml", ".vdf", ".kv3", ".conf")

MAX_JSON = 1024 * 1024
MAX_UPLOAD_BODY = 92 * 1024 * 1024
MAX_UPLOAD = 64 * 1024 * 1024
MAX_UNZIPPED = 256 * 1024 * 1024
MAX_TEXT = 256 * 1024
METRICS_KEEP = 7 * 86400
METRICS_EVERY = 60

OPERATOR_ALLOWED = {
    "status", "stats", "users", "timeleft", "say", "say_team", "getpos", "help",
    "maps", "mapgroup", "changelevel", "kickid", "banid", "listplayers", "css_plugins",
    "css_gamemode", "css_maps", "mp_restartgame", "mp_warmup_end", "mp_pause_match",
    "mp_unpause_match", "mp_scrambleteams", "mp_swapteams", "mp_forcecamera",
    "mp_freezetime", "mp_maxrounds", "mp_timelimit", "mp_roundtime", "mp_limitteams",
    "mp_autoteambalance", "bot_kick", "bot_add", "sv_cheats",
}
OPERATOR_PREFIXES = ("mp_", "sm_", "css_", "bot_")
ADMIN_ONLY = {
    "hostname", "sv_password", "rcon_password", "sv_setsteamaccount", "sv_lan",
    "exec", "quit", "exit", "sv_cheats", "meta", "plugin_unload", "plugin_load",
    "logaddress_add", "logaddress_del", "sv_visiblemaxplayers", "sv_tags",
}
# Shipped empty on purpose: no word list is bundled with this project.
# The file is created on first run with this comment; add one term per line.
# Short terms (<7 chars) match whole words; longer terms and terms containing
# punctuation match anywhere, ignoring separators. See blacklist.example.txt.
DEFAULT_BLACKLIST = [
    "# one term per line. Short terms match whole words, longer terms match anywhere.",
]
ROLE_RANK = {"viewer": 0, "operator": 1, "admin": 2}

STEAMID_RE = re.compile(r"^(STEAM_[0-5]:[01]:\d{1,10}|\[U:1:\d{1,10}\]|7656119\d{10})$")
STEAMID64_RE = re.compile(r"^7656119\d{10}$")
IP_RE = re.compile(r"^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$")
USERID_RE = re.compile(r"^#?\d{1,5}$")
SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\- ]{0,79}$")
ADMINS_NAME_RE = re.compile(r"^admins?\.json$", re.I)
SECRET_RE = re.compile(
    r'(?im)((?:^\s*|[{,]\s*)"?((?:rcon_password|sv_setsteamaccount|[\w.]*(?:password|passwd|apikey|api_key|token|secret)\w*))"?'
    r'\s*[:=]?\s*)("[^"\n]*"|[^\s",}]+)')
REDACTED = "__REDACTED__"

RCON_HOST = os.environ.get("RCON_HOST", "127.0.0.1")
RCON_PORT = int(os.environ.get("RCON_PORT", "27015"))
RCON_PASSWORD = os.environ.get("RCON_PASSWORD", "")
PORT = int(os.environ.get("PORT", "8088"))
BIND = os.environ.get("BIND", "0.0.0.0")
SECRET = os.environ.get("SESSION_SECRET", "") or secrets.token_hex(32)
CF_EMAIL_HEADER = "Cf-Access-Authenticated-User-Email"
TRUST_CF = os.environ.get("TRUST_CF_ACCESS", "0") == "1"
SESSION_TTL = 12 * 3600
APP_VERSION = os.environ.get("APP_VERSION", "") or "dev"
APP_BUILD = os.environ.get("APP_BUILD", "")
STARTED = time.time()

# Curated, owner-editable ConVars. This is the ONLY set /api/cvars will read or write.
# type: int | float | bool | enum | action (action = a bare command, never read back).
CVAR_TTL = 10
RCON_CHAIN_MAX = 900  # bytes per chained cvar read; CS2 drops the connection above ~1010
CVAR_GROUPS = (
    ("Warmup", (
        ("mp_warmuptime", "int", 0, 3600, "Warmup length", "Seconds of warmup before the match starts."),
        ("mp_warmup_pausetimer", "bool", None, None, "Pause warmup timer", "Keep warmup running until someone ends it."),
        ("mp_warmup_start", "action", None, None, "Start warmup", "Runs mp_warmup_start now (puts the server back into warmup)."),
        ("mp_warmup_end", "action", None, None, "End warmup", "Runs mp_warmup_end now (starts the match)."),
        ("mp_warmuptime_all_players_connected", "int", 0, 3600, "Warmup when everyone is in (s)",
         "Warmup length once all expected players have connected; 0 = no change."),
        ("mp_do_warmup_period", "bool", None, None, "Warmup period", "Whether the match starts with a warmup at all."),
    )),
    ("Round", (
        ("mp_roundtime", "float", 0.1, 60, "Round time (min)", "Round length in minutes for modes without objectives."),
        ("mp_roundtime_defuse", "float", 0, 60, "Round time, defuse (min)", "Round length on bomb maps; 0 falls back to mp_roundtime."),
        ("mp_roundtime_hostage", "float", 0, 60, "Round time, hostage (min)", "Round length on hostage maps; 0 falls back to mp_roundtime."),
        ("mp_freezetime", "int", 0, 60, "Freeze time (s)", "Seconds players are frozen at round start."),
        ("mp_buytime", "int", 0, 3600, "Buy time (s)", "Seconds after round start that buying is allowed."),
        ("mp_buy_anywhere", "bool", None, None, "Buy anywhere", "Allow buying outside buy zones."),
        ("mp_buy_during_immunity", "bool", None, None, "Buy during immunity", "Allow buying while spawn-protected (deathmatch-style modes)."),
        ("mp_round_restart_delay", "float", 0, 30, "Round restart delay (s)", "Pause between round end and the next round."),
    )),
    ("Match", (
        ("mp_maxrounds", "int", 0, 100, "Max rounds", "Match ends after this many rounds; 0 = no limit."),
        ("mp_timelimit", "float", 0, 600, "Time limit (min)", "Map time limit in minutes; 0 = no limit."),
        ("mp_halftime", "bool", None, None, "Halftime", "Swap sides at halftime."),
        ("mp_match_can_clinch", "bool", None, None, "Match can clinch", "End the match early once a team cannot be caught."),
        ("mp_overtime_enable", "bool", None, None, "Overtime", "Play overtime when the match is tied."),
        ("mp_overtime_maxrounds", "int", 1, 30, "Overtime rounds", "Rounds per overtime period."),
        ("mp_overtime_startmoney", "int", 0, 65535, "Overtime start money", "Money each player gets at overtime start."),
    )),
    ("Teams", (
        ("mp_autoteambalance", "bool", None, None, "Auto team balance", "Move players to keep teams even between rounds."),
        ("mp_limitteams", "int", 0, 30, "Team size difference", "Max player difference between teams; 0 = unlimited."),
        ("mp_teammates_are_enemies", "bool", None, None, "Teammates are enemies", "Free-for-all: everyone can damage everyone."),
        ("mp_friendlyfire", "bool", None, None, "Friendly fire", "Teammates take damage from each other."),
    )),
    ("Bots", (
        ("bot_quota", "int", 0, 64, "Bot quota", "Number of bots the server keeps (see quota mode)."),
        ("bot_difficulty", "enum", None, None, "Bot difficulty", "0 easy, 1 normal, 2 hard, 3 expert.",
         ("0", "1", "2", "3")),
        ("bot_quota_mode", "enum", None, None, "Bot quota mode",
         "normal = exactly N bots, fill = fill to N players, competitive/match = scale with humans.",
         ("normal", "fill", "competitive", "match")),
    )),
    ("Economy", (
        ("mp_startmoney", "int", 0, 65535, "Start money", "Money each player starts a half with."),
        ("mp_maxmoney", "int", 0, 65535, "Max money", "Cap on a player's money."),
        ("mp_afterroundmoney", "int", 0, 65535, "Money after round", "Extra money everyone gets at round end."),
        ("mp_playercashawards", "bool", None, None, "Player cash awards", "Players earn money for kills and objectives."),
        ("mp_teamcashawards", "bool", None, None, "Team cash awards", "Teams earn money for round wins/losses."),
        ("mp_free_armor", "enum", None, None, "Free armor", "0 none, 1 kevlar, 2 kevlar + helmet.", ("0", "1", "2")),
    )),
    ("Respawn & damage", (
        ("mp_respawn_on_death_t", "bool", None, None, "Respawn Ts", "Terrorists respawn after dying (deathmatch-style)."),
        ("mp_respawn_on_death_ct", "bool", None, None, "Respawn CTs", "Counter-Terrorists respawn after dying."),
        ("mp_respawn_immunitytime", "float", 0, 60, "Spawn protection (s)", "Seconds a respawned player is immune."),
        ("sv_falldamage_scale", "float", 0, 10, "Fall damage scale", "Multiplier for fall damage; 0 = none."),
        ("mp_solid_teammates", "enum", None, None, "Solid teammates", "0 pass through, 1 solid, 2 solid but no blocking.",
         ("0", "1", "2")),
    )),
    ("Movement", (
        ("sv_gravity", "float", 0, 4000, "Gravity", "World gravity; 800 is the default."),
        ("sv_airaccelerate", "float", 0, 10000, "Air acceleration", "Air strafe acceleration (surf/bhop modes raise it)."),
        ("sv_accelerate", "float", 0, 100, "Ground acceleration", "Ground acceleration; 5.5 is the default."),
        ("sv_enablebunnyhopping", "bool", None, None, "Bunny hopping", "Remove the speed cap when chaining jumps."),
        ("sv_autobunnyhopping", "bool", None, None, "Auto bunny hop", "Holding jump re-jumps automatically."),
    )),
    ("Voice & chat", (
        ("sv_alltalk", "bool", None, None, "All talk", "Players hear the other team's voice chat."),
        ("sv_deadtalk", "bool", None, None, "Dead talk", "Dead players can talk to living teammates."),
        ("sv_full_alltalk", "bool", None, None, "Full all talk", "Everyone, including spectators, hears everyone."),
        ("sv_talk_enemy_dead", "bool", None, None, "Hear dead enemies", "Living players hear dead enemies."),
        ("sv_talk_enemy_living", "bool", None, None, "Hear living enemies", "Players hear living enemies."),
    )),
    ("Server & network", (
        ("sv_hibernate_when_empty", "bool", None, None, "Hibernate when empty",
         "Sleep when nobody is connected. Hibernating servers apply some commands late."),
        ("sv_hibernate_postgame_delay", "int", 0, 3600, "Hibernate after match (s)", "Delay before hibernating after a match ends."),
        ("sv_minrate", "int", 0, 10000000, "Min client rate", "Minimum bandwidth rate a client may use (bytes/s)."),
        ("sv_maxrate", "int", 0, 10000000, "Max client rate", "Maximum bandwidth rate per client (bytes/s); 0 = unlimited."),
    )),
    ("GOTV", (
        ("tv_enable", "bool", None, None, "GOTV", "Run the GOTV relay (takes a player slot; applies on map change)."),
        ("tv_delay", "int", 0, 300, "GOTV delay (s)", "Broadcast delay."),
        ("tv_autorecord", "bool", None, None, "Auto record demos", "Record every match to a demo file."),
        ("tv_maxclients", "int", 0, 255, "GOTV viewers", "Maximum spectators on the GOTV relay."),
        ("tv_delaymapchange", "bool", None, None, "Delay map change", "Wait for the broadcast to finish before changing map."),
        ("tv_transmitall", "bool", None, None, "Transmit all", "Send the whole game so viewers can switch to any player."),
    )),
    ("RCON protection", (
        ("sv_rcon_banpenalty", "int", 0, 1440, "Ban penalty (min)", "Minutes to ban an address after too many failed RCON logins; 0 = permanent."),
        ("sv_rcon_maxfailures", "int", 1, 20, "Max failures", "Failed RCON logins before the ban."),
        ("sv_rcon_minfailures", "int", 1, 20, "Min failures", "Failures within the window that trigger a ban."),
        ("sv_rcon_minfailuretime", "int", 1, 3600, "Failure window (s)", "Window for counting failed logins."),
    )),
)
# Category shown in the UI for each group (gameplay / warmup / network / RCON).
CVAR_CATEGORY = {"Warmup": "Warmup", "Server & network": "Network", "GOTV": "Network", "RCON protection": "RCON"}
# Settings that can lock people out or change the server's footprint: owner only.
CVAR_ADMIN_GROUPS = {"Server & network", "GOTV", "RCON protection"}
CVARS = {}
for _g, _items in CVAR_GROUPS:
    for _it in _items:
        CVARS[_it[0]] = {"cvar": _it[0], "type": _it[1], "min": _it[2], "max": _it[3], "label": _it[4],
                         "help": _it[5], "choices": list(_it[6]) if len(_it) > 6 else None, "group": _g,
                         "category": CVAR_CATEGORY.get(_g, "Gameplay"),
                         "role": "admin" if _g in CVAR_ADMIN_GROUPS else "operator"}

_audit_lock = threading.Lock()
_mode_lock = threading.Lock()
_metrics_lock = threading.Lock()
_files_lock = threading.Lock()


class ApiError(Exception):
    """An error returned to the client as {"error": msg, **extra} with an HTTP status."""

    def __init__(self, code, msg, **extra):
        super().__init__(msg)
        self.code, self.body = code, dict(extra, error=msg)


# ------------------------------------------------------------------ moderation
def load_blacklist():
    """Return blacklist terms, creating the default file on first use."""
    if not os.path.exists(BLACKLIST_FILE):
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(BLACKLIST_FILE, "w", encoding="utf-8") as f:
            f.write("\n".join(DEFAULT_BLACKLIST) + "\n")
    with open(BLACKLIST_FILE, encoding="utf-8") as f:
        return [s for s in (line.strip().lower() for line in f) if s and not s.startswith("#")]


def save_blacklist(terms):
    """Atomically replace the blacklist file."""
    tmp = BLACKLIST_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(terms) + "\n")
    os.replace(tmp, BLACKLIST_FILE)


def normalise(text):
    """Lowercase and strip everything except a-z0-9."""
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


_re_cache = {}
_LEET = str.maketrans({"4": "a", "0": "o", "3": "e", "1": "i", "5": "s", "7": "t",
                       "@": "a", "$": "s", "!": "i", "|": "l"})


def _word_regex(alpha):
    """Whole-word regex for alpha that tolerates separators between letters."""
    rx = _re_cache.get(alpha)
    if rx is None:
        body = r"[^a-z0-9]*".join(re.escape(c) for c in alpha)
        rx = re.compile(r"(?<![a-z0-9])" + body + r"(?![a-z0-9])", re.I)
        _re_cache[alpha] = rx
    return rx


def blocked_terms(text, terms):
    """Short terms match whole words (so 'grape'/'skyscraper' pass); long terms and
    terms containing punctuation match as substrings, with separators ignored."""
    raw = text or ""
    norm = normalise(raw)
    hits = []
    for t in terms:
        tl = (t or "").strip().lower()
        alpha = normalise(tl)
        if not alpha:
            continue
        if any((not c.isalnum()) and c not in " -" for c in tl):
            if tl in raw.lower():
                hits.append(t)
        elif len(alpha) >= 7:
            if alpha in norm:
                hits.append(t)
        elif _word_regex(alpha).search(raw) or _word_regex(alpha).search(raw.translate(_LEET)):
            hits.append(t)
    return hits


def policy_check(cmd, role):
    """Return (allowed, reason). Admin skips the command allowlist but not the blacklist."""
    words = cmd.strip().split()
    if not words:
        return False, "empty command"
    first = words[0].lower()
    hits = blocked_terms(cmd, load_blacklist())
    if hits:
        return False, "blocked term: " + ", ".join(hits[:3])
    if role == "admin":
        return True, ""
    if ";" in cmd or "\n" in cmd or "\r" in cmd:
        return False, "command chaining is restricted to the owner"
    if first in ADMIN_ONLY:
        return False, "that command is restricted to the owner"
    if first in OPERATOR_ALLOWED or first.startswith(OPERATOR_PREFIXES):
        if first == "changelevel" and len(words) != 2:
            return False, "usage: changelevel <map>"
        return True, ""
    return False, "command not allowed for your role: " + first


# ------------------------------------------------------------------ auth
def hash_pw(pw, salt=None):
    """PBKDF2-SHA256 hash formatted as salt$hex."""
    salt = salt or secrets.token_hex(16)
    return "%s$%s" % (salt, hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 120000).hex())


def check_pw(pw, stored):
    """Constant-time password check."""
    try:
        salt, _ = stored.split("$", 1)
    except ValueError:
        return False
    return hmac.compare_digest(hash_pw(pw, salt), stored)


def load_users():
    """Return the users dict (email -> record)."""
    if not os.path.exists(USERS_FILE):
        return {}
    with open(USERS_FILE, encoding="utf-8") as f:
        return json.load(f)


def save_users(users):
    """Atomically write users.json with 0600 permissions."""
    tmp = USERS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(users, f, indent=2, sort_keys=True)
    os.replace(tmp, USERS_FILE)
    os.chmod(USERS_FILE, 0o600)


def bootstrap():
    """Create data dirs, load saved settings and the first admin from ADMIN_EMAIL/ADMIN_PASSWORD."""
    for d in (DATA_DIR, BACKUP_DIR, TRASH_DIR):
        os.makedirs(d, exist_ok=True)
    reload_settings()
    users = load_users()
    if not users:
        email = os.environ.get("ADMIN_EMAIL", "")
        pw = os.environ.get("ADMIN_PASSWORD", "")
        if email and pw:
            users[email.lower()] = {"pw": hash_pw(pw), "role": "admin", "name": "owner"}
            save_users(users)


def make_session(email):
    """Signed, expiring session token."""
    payload = "%s|%d" % (email, int(time.time()) + SESSION_TTL)
    sig = hmac.new(SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()[:32]
    return base64.urlsafe_b64encode(("%s|%s" % (payload, sig)).encode()).decode()


def read_session(token):
    """Return the email in a valid token, else None."""
    try:
        email, exp, sig = base64.urlsafe_b64decode(token.encode()).decode().rsplit("|", 2)
        want = hmac.new(SECRET.encode(), ("%s|%s" % (email, exp)).encode(), hashlib.sha256).hexdigest()[:32]
        if not hmac.compare_digest(sig, want) or int(exp) < int(time.time()):
            return None
        return email
    except Exception:  # noqa: BLE001
        return None


# ------------------------------------------------------------------ rcon
class RconError(Exception):
    pass


class Rcon:
    """One persistent connection, reconnecting on failure."""

    def __init__(self, host, port, password, timeout=4.0):
        self.host, self.port, self.password = host, port, password
        self.timeout = timeout
        self.sock = None
        self.lock = threading.Lock()
        self.last_ok = 0.0

    def _connect(self):
        self.close()
        s = socket.create_connection((self.host, self.port), timeout=self.timeout)
        s.settimeout(self.timeout)
        self._send(s, 1, 3, self.password)
        pkt_id, _, _ = self._recv(s)
        if pkt_id == -1:
            s.close()
            raise RconError("RCON auth failed")
        self.sock = s

    def close(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None

    @staticmethod
    def _send(sock, pkt_id, pkt_type, body):
        """Frame: size(=8+len(body)+2) | id | type | body | \\0\\0."""
        data = struct.pack("<ii", pkt_id, pkt_type) + body.encode("utf-8") + b"\x00\x00"
        sock.sendall(struct.pack("<i", len(data)) + data)

    @staticmethod
    def _recv(sock):
        raw = b""
        while len(raw) < 4:
            chunk = sock.recv(4 - len(raw))
            if not chunk:
                raise RconError("connection closed")
            raw += chunk
        (size,) = struct.unpack("<i", raw)
        if size < 10 or size > 8 * 1024 * 1024:
            raise RconError("bad packet size")
        data = b""
        while len(data) < size:
            chunk = sock.recv(size - len(data))
            if not chunk:
                raise RconError("connection closed")
            data += chunk
        pkt_id, _ = struct.unpack("<ii", data[:8])
        return pkt_id, 0, data[8:-2].decode("utf-8", "replace")

    def execute(self, command):
        with self.lock:
            for attempt in (1, 2):
                try:
                    if self.sock is None:
                        self._connect()
                    self._send(self.sock, 2, 2, command)
                    out = []
                    _, _, body = self._recv(self.sock)
                    if body:
                        out.append(body)
                    self.sock.settimeout(0.12)
                    try:
                        while len(out) < 400:
                            try:
                                _, _, body = self._recv(self.sock)
                            except (socket.timeout, RconError):
                                break
                            if body:
                                out.append(body)
                    finally:
                        self.sock.settimeout(self.timeout)
                    self.last_ok = time.time()
                    return "\n".join(out)
                except (OSError, RconError):
                    self.close()
                    if attempt == 2:
                        raise
        raise RconError("unreachable")

    def info(self):
        return {"connected": self.sock is not None, "last_ok": self.last_ok}


RCON = Rcon(RCON_HOST, RCON_PORT, RCON_PASSWORD)
_cache = {}


def rcon(cmd):
    """Run an RCON command; network errors become RconError and the password is masked."""
    try:
        out = RCON.execute(cmd)
    except OSError as exc:
        raise RconError("rcon: %s" % (exc.strerror or exc.__class__.__name__)) from None
    return out.replace(RCON_PASSWORD, "********") if len(RCON_PASSWORD) >= 4 else out


def try_rcon(cmd):
    """Best-effort RCON for optional follow-ups; returns output or the error text."""
    try:
        return rcon(cmd)
    except RconError as exc:
        return "(rcon unavailable: %s)" % exc


def cached(key, ttl, fn):
    """Memoise fn() for ttl seconds."""
    now = time.time()
    hit = _cache.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    val = fn()
    _cache[key] = (now, val)
    return val


def audit(email, command, ok, detail=""):
    """Append one JSON line to the audit log."""
    rec = {"ts": int(time.time()), "user": email, "cmd": command, "ok": ok, "detail": str(detail)[:300]}
    with _audit_lock:
        with open(AUDIT_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")


def run_cmd(req, cmd):
    """Policy-check, execute and audit a console command for the requesting user."""
    allowed, reason = policy_check(cmd, req.role)
    if not allowed:
        audit(req.email, cmd, False, reason)
        raise ApiError(403, reason, blocked=True)
    try:
        out = rcon(cmd)
    except RconError as exc:
        audit(req.email, cmd, False, str(exc))
        raise
    audit(req.email, cmd, True)
    _cache.pop("state", None)
    return out


# ------------------------------------------------------------------ filesystem guards
def safe_path(root, rel=""):
    """Resolve rel under root, refusing absolute paths, '..' and symlink escapes."""
    rel = (rel or "").replace("\\", "/")
    if rel.startswith("/") or "\x00" in rel:
        raise ApiError(400, "invalid path")
    base = os.path.realpath(root)
    full = os.path.realpath(os.path.join(base, rel))
    if full != base and not full.startswith(base + os.sep):
        raise ApiError(400, "path outside allowed directory")
    return full


def assert_writable(path):
    """Return the real path if it is inside WRITE_ROOTS, else refuse."""
    real = os.path.realpath(path)
    for root in WRITE_ROOTS:
        r = os.path.realpath(root)
        if real == r or real.startswith(r + os.sep):
            return real
    raise ApiError(403, "refusing to write outside the allowed game directories")


def write_bytes(path, data):
    """Atomically write data inside WRITE_ROOTS, creating parent dirs."""
    path = assert_writable(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".cs2console-tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def backup_file(path):
    """Copy an existing file to DATA_DIR/config-backups; return the backup path."""
    if not os.path.isfile(path):
        return None
    os.makedirs(BACKUP_DIR, exist_ok=True)
    rel = re.sub(r"[^A-Za-z0-9_.-]", "_", os.path.relpath(path, CSGO_DIR))
    dst = os.path.join(BACKUP_DIR, "%s.%s" % (rel, time.strftime("%Y%m%d-%H%M%S")))
    shutil.copy2(path, dst)
    return dst


def decode_b64(value, limit):
    """Decode base64 (data: URLs allowed) with a size cap."""
    value = str(value or "")
    if value.startswith("data:"):
        value = value.split(",", 1)[-1]
    if len(value) > limit * 4 // 3 + 8:
        raise ApiError(413, "file too large (max %d MB)" % (limit // 1048576))
    try:
        data = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        raise ApiError(400, "invalid base64 data") from None
    if not data or len(data) > limit:
        raise ApiError(413 if data else 400, "file empty or too large")
    return data


def dir_size(path):
    """Total bytes of a file or directory tree."""
    if os.path.isfile(path):
        return os.path.getsize(path)
    return sum(os.path.getsize(os.path.join(d, f)) for d, _, fs in os.walk(path) for f in fs)


# ------------------------------------------------------------------ maps & modes
def map_hidden(name):
    """True for map names that are not playable levels (MAP_HIDE: *_vanity, workshop_preview_*, ...)."""
    n = str(name or "").replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].lower()
    if n.endswith((".vpk", ".bsp")):
        n = n[:-4]
    return any(fnmatch.fnmatchcase(n, p) for p in MAP_HIDE)


def disk_maps(include_hidden=False):
    """Map files in /csgo/maps with sizes (non-playable files from MAP_HIDE left out unless asked)."""
    if not os.path.isdir(MAPS_DIR):
        return []
    out = []
    for fn in sorted(os.listdir(MAPS_DIR)):
        if not include_hidden and map_hidden(fn):
            continue
        if fn.endswith((".vpk", ".bsp")) and os.path.isfile(os.path.join(MAPS_DIR, fn)):
            st = os.stat(os.path.join(MAPS_DIR, fn))
            out.append({"file": fn, "name": os.path.splitext(fn)[0], "size": st.st_size, "mtime": int(st.st_mtime)})
    return out


def load_favs():
    """Extra map names added by the owner."""
    try:
        with open(FAV_FILE, encoding="utf-8") as f:
            return list(json.load(f))
    except (OSError, ValueError):
        return []


def list_maps():
    """Union of maps reported by the server, map files on disk and the owner's extras."""
    found = set()
    try:
        for line in rcon("maps *").splitlines():
            name = line.strip()
            if name and not name.startswith(("L ", "-----", "Map", "maps")):
                found.add(name)
    except RconError:
        pass
    found.update(m["name"] for m in disk_maps())
    found.update(load_favs())
    return sorted(m for m in found if not map_hidden(m))


def list_modes():
    """cfg/<name>.cfg files that have a matching <name>_settings.cfg."""
    if not os.path.isdir(CFG_DIR):
        return []
    names = set(os.listdir(CFG_DIR))
    return [fn[:-4] for fn in sorted(names)
            if fn.endswith(".cfg") and not fn.endswith("_settings.cfg") and fn[:-4] + "_settings.cfg" in names]


def current_mode():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return f.read().strip() or None
    except OSError:
        return None


def set_mode(name):
    with _mode_lock:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(name)
        os.replace(tmp, STATE_FILE)


# ------------------------------------------------------------------ map groups (gamemodes_server.txt + GameModeManager)
def _kv_tokens(text):
    """Tokens of a Valve KeyValues text: ("s", str) for strings, ("{",) / ("}",) for braces.
    Handles quoted strings with \\" \\\\ \\n \\t escapes, unquoted words, // comments and [$PLATFORM] conditionals."""
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c in " \t\r\n\ufeff":
            i += 1
        elif text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j + 1
        elif c in "{}":
            yield (c,)
            i += 1
        elif c == "[":  # conditional like [$WIN32]: applies to the previous pair; ignored
            j = text.find("]", i)
            i = n if j < 0 else j + 1
        elif c == '"':
            i += 1
            buf = []
            while i < n and text[i] != '"':
                if text[i] == "\\" and i + 1 < n and text[i + 1] in '"\\nt':
                    buf.append({"n": "\n", "t": "\t"}.get(text[i + 1], text[i + 1]))
                    i += 2
                else:
                    buf.append(text[i])
                    i += 1
            i += 1  # closing quote (or EOF on an unterminated string)
            yield ("s", "".join(buf))
        else:
            j = i
            while j < n and text[j] not in ' \t\r\n{}"' and not text.startswith("//", j):
                j += 1
            yield ("s", text[i:j])
            i = j


def parse_keyvalues(text):
    """Parse Valve KeyValues into nested [(key, value)] lists (value: str or list), keeping order and duplicates.
    Lenient: unbalanced braces, a key without a value and stray tokens never raise."""
    root = []
    stack = [root]
    key = None
    for tok in _kv_tokens(text or ""):
        cur = stack[-1]
        if tok[0] == "{":
            child = []
            cur.append((key if key is not None else "", child))
            stack.append(child)
            key = None
        elif tok[0] == "}":
            if key is not None:
                cur.append((key, ""))
                key = None
            if len(stack) > 1:
                stack.pop()
        elif key is None:
            key = tok[1]
        else:
            cur.append((key, tok[1]))
            key = None
    if key is not None:
        stack[-1].append((key, ""))
    return root


def kv_get(pairs, key):
    """First value for key (case-insensitive) in a parsed KeyValues list, or None."""
    k = key.lower()
    for name, value in pairs if isinstance(pairs, list) else ():
        if name.lower() == k:
            return value
    return None


WORKSHOP_ENTRY_RE = re.compile(r"^workshop/(\d{1,20})(?:/(.*))?$", re.I)
WORKSHOP_ID_RE = re.compile(r"^\d{1,20}$")
STOCK_MAP_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_\-.]{0,79}$")


def map_entry(entry, display=""):
    """One map-group entry: stock "de_dust2" or workshop "workshop/<id>/<name>" (GMM also takes a bare id)."""
    entry = str(entry or "").strip()
    m = WORKSHOP_ENTRY_RE.match(entry) or (WORKSHOP_ID_RE.match(entry) and re.match(r"^(\d+)()$", entry))
    if m:
        wid = m.group(1)
        name = (m.group(2) or "").strip("/").rsplit("/", 1)[-1] or wid
        return {"entry": entry, "name": name, "display": str(display or "").strip() or name, "kind": "workshop",
                "workshop_id": wid}
    return {"entry": entry, "name": entry, "display": str(display or "").strip() or entry, "kind": "stock",
            "workshop_id": None}


def parse_mapgroups(text):
    """{group: {"name", "displayname", "maps": [map_entry...]}} from gamemodes_server.txt, in file order.
    Looks for "mapgroups" blocks at the top level or one level down (inside "GameModes_Server.txt")."""
    root = parse_keyvalues(text)
    blocks = [v for k, v in root if k.lower() == "mapgroups" and isinstance(v, list)]
    for _, v in root:
        if isinstance(v, list):
            blocks += [vv for kk, vv in v if kk.lower() == "mapgroups" and isinstance(vv, list)]
    groups = {}
    for block in blocks:
        for gname, body in block:
            if not isinstance(body, list) or not gname:
                continue
            g = groups.setdefault(gname, {"name": gname, "displayname": gname, "maps": []})
            disp = kv_get(body, "displayname")
            if isinstance(disp, str) and disp.strip():
                g["displayname"] = disp.strip()
            seen = {m["entry"].lower() for m in g["maps"]}
            for maps in (v for k, v in body if k.lower() == "maps" and isinstance(v, list)):
                for entry, disp in maps:
                    if entry and isinstance(disp, str) and entry.lower() not in seen:
                        seen.add(entry.lower())
                        g["maps"].append(map_entry(entry, disp))
    return groups


def _strip_json_comments(text):
    """Drop // and /* */ comments outside strings (GameModeManager configs are JSON, sometimes with comments)."""
    return re.sub(r'("(?:\\.|[^"\\])*")|//[^\n]*|/\*.*?\*/', lambda m: m.group(1) or "", text, flags=re.S)


def gmm_config_path():
    return GMM_CONFIG or os.path.join(CSS_CFG_DIR, "plugins", "GameModeManager", "GameModeManager.json")


def load_gmm():
    """GameModeManager's modes: {"path", "error", "modes": [{name, config, default_map, groups}], "mapgroup_file"}."""
    path = gmm_config_path()
    out = {"path": path, "error": None, "modes": [], "mapgroup_file": None}
    try:
        with open(path, encoding="utf-8-sig") as f:
            raw = f.read(MAX_TEXT * 4)
    except OSError:
        out["error"] = "not found"
        return out
    try:
        try:
            data = json.loads(raw)
        except ValueError:
            data = json.loads(_strip_json_comments(raw))
    except ValueError as exc:
        out["error"] = "invalid JSON: %s" % exc
        return out
    gm = data.get("GameModes") if isinstance(data, dict) else None
    gm = gm if isinstance(gm, dict) else {}
    if isinstance(gm.get("MapGroupFile"), str) and gm["MapGroupFile"].strip():
        out["mapgroup_file"] = gm["MapGroupFile"].strip()
    entries = [e for e in (gm.get("List") or []) if isinstance(e, dict)]
    if isinstance(gm.get("Default"), dict):
        entries.append(gm["Default"])  # only used when its name isn't in List
    seen = set()
    for e in entries:
        name, cfg = str(e.get("Name") or "").strip(), str(e.get("Config") or "").strip()
        if not name or not cfg or name.lower() in seen:
            continue
        seen.add(name.lower())
        dm = e.get("DefaultMap")
        groups = [str(g).strip() for g in (e.get("MapGroups") or []) if str(g).strip()]
        out["modes"].append({"name": name, "config": cfg, "default_map": str(dm).strip() if dm else None,
                             "groups": groups})
    return out


def mapgroups_path(gmm=None):
    """MAPGROUPS_FILE, else GameModeManager's MapGroupFile (relative to CSGO_DIR), else gamemodes_server.txt."""
    if MAPGROUPS_FILE:
        return MAPGROUPS_FILE
    rel = (gmm or {}).get("mapgroup_file")
    if rel:
        try:
            full = safe_path(CSGO_DIR, rel)
            if os.path.isfile(full):
                return full
        except ApiError:
            pass
    return os.path.join(CSGO_DIR, "gamemodes_server.txt")


CFG_GAMEMODE_RE = re.compile(r'^[ \t]*css_gamemode[ \t]+"?([^"\r\n]+?)"?[ \t]*(?://.*)?$', re.M)
CFG_MAPGROUP_RE = re.compile(r"^[ \t]*(?://[ \t]*)?mapgroup[ \t]+\"?([A-Za-z0-9_.\-]+)", re.M)


def cfg_hints(mode):
    """From cfg/<mode>.cfg: the GameModeManager name it sets (css_gamemode) and its map group comment/command."""
    try:
        with open(os.path.join(CFG_DIR, mode + ".cfg"), encoding="utf-8", errors="replace") as f:
            text = f.read(MAX_TEXT)
    except OSError:
        return {"gamemode": None, "mapgroup": None}
    gm, mg = CFG_GAMEMODE_RE.search(text), CFG_MAPGROUP_RE.search(text)
    return {"gamemode": gm.group(1).strip() if gm else None, "mapgroup": mg.group(1) if mg else None}


def _norm_group(name):
    return str(name or "").lower().replace("-", "_")


def build_map_catalog():
    """Modes with their map groups and maps: console modes (cfg + _settings.cfg) merged with GameModeManager's list.
    A console mode takes GMM's entry when the cfg file matches (case-insensitive) or the cfg's css_gamemode names it;
    otherwise its group is mg_<mode> (- and _ equivalent), else the cfg's `// mapgroup mg_x` line."""
    gmm = load_gmm()
    path = mapgroups_path(gmm)
    error = None
    try:
        with open(path, encoding="utf-8-sig", errors="replace") as f:
            groups = parse_mapgroups(f.read(MAX_TEXT * 4))
    except OSError:
        groups, error = {}, "map group file not found: %s" % path
    by_norm = {_norm_group(g): g for g in groups}
    on_disk = {m["name"].lower() for m in disk_maps()}
    gmm_by_cfg = {os.path.splitext(m["config"])[0].lower(): m for m in gmm["modes"]}
    gmm_by_name = {m["name"].lower(): m for m in gmm["modes"]}

    def make(mode_id, cfg, name, gm, wanted, source):
        found = [by_norm[_norm_group(g)] for g in wanted if _norm_group(g) in by_norm]
        maps, seen = [], set()
        for g in found:
            for m in groups[g]["maps"]:
                if m["entry"].lower() in seen or map_hidden(m["entry"]):
                    continue
                seen.add(m["entry"].lower())
                m = dict(m, group=g)
                if m["kind"] == "stock":
                    m["installed"] = m["name"].lower() in on_disk
                maps.append(m)
        return {"id": mode_id, "cfg": cfg, "name": name, "gmm": gm["name"] if gm else None,
                "switchable": mode_id is not None, "source": source if found else None, "groups": found,
                "missing_groups": [g for g in wanted if _norm_group(g) not in by_norm],
                "default_map": resolve_default_map(gm["default_map"] if gm else None, maps), "maps": maps}

    modes, used = [], set()
    for mode in list_modes():
        hints = cfg_hints(mode)
        gm = gmm_by_cfg.get(mode.lower()) or gmm_by_name.get((hints["gamemode"] or "").lower())
        if gm:
            used.add(gm["name"].lower())
            modes.append(make(mode, mode + ".cfg", gm["name"], gm, gm["groups"], "GameModeManager"))
            continue
        if "mg_" + _norm_group(mode) in by_norm:
            wanted, source = ["mg_" + mode], "group name"
        elif hints["mapgroup"]:
            wanted, source = [hints["mapgroup"]], "cfg mapgroup line"
        else:
            wanted, source = ["mg_" + mode], "group name"
        modes.append(make(mode, mode + ".cfg", hints["gamemode"] or mode, None, wanted, source))
    for gm in gmm["modes"]:
        if gm["name"].lower() not in used:
            modes.append(make(None, gm["config"], gm["name"], gm, gm["groups"], "GameModeManager"))
    return {"file": path, "error": error, "gmm_config": gmm["path"], "gmm_error": gmm["error"],
            "hide_patterns": list(MAP_HIDE), "modes": modes,
            "groups": {g: {"displayname": v["displayname"], "count": len(v["maps"])} for g, v in groups.items()}}


def resolve_default_map(default, maps):
    """GameModeManager's DefaultMap (a map name or a workshop id) as a map entry, else the group's first map."""
    if default:
        d = str(default).strip()
        for m in maps:
            if d.lower() in (m["name"].lower(), m["entry"].lower()) or d == m["workshop_id"]:
                return m
        m = map_entry(d)
        if m["kind"] == "workshop" or STOCK_MAP_RE.match(d):
            return m
    return maps[0] if maps else None


def map_catalog(fresh=False):
    """Cached (60 s) build_map_catalog()."""
    if fresh:
        _cache.pop("mapcat", None)
    return cached("mapcat", 60, build_map_catalog)


def catalog_mode(mode_id):
    """The catalog entry for a console mode id, or None (missing files never raise here)."""
    try:
        cat = map_catalog()
    except Exception as exc:  # noqa: BLE001 - a broken map group file must not block mode switching
        print("map catalog failed: %r" % exc, flush=True)
        return None
    return next((m for m in cat["modes"] if m["id"] == mode_id), None)


def map_matches(current, m):
    """Is the live map name (from status) this map entry? Workshop maps show by name, sometimes with the id."""
    c = str(current or "").strip().lower()
    if not c:
        return False
    names = {m["name"].lower(), m["entry"].lower()}
    if m.get("workshop_id"):
        names.add(m["workshop_id"])
    return c in names or c.rsplit("/", 1)[-1] in names


def map_command(target, known=None):
    """(command, map entry) to load `target`: workshop "workshop/<id>/<name>" or bare id -> host_workshop_map <id>
    (digits only); anything else must be a known stock map -> changelevel <name>."""
    target = str(target or "").strip()
    m = map_entry(target)
    if m["kind"] == "workshop":
        if not WORKSHOP_ID_RE.match(m["workshop_id"] or ""):
            raise ApiError(400, "workshop IDs are digits only")
        return "host_workshop_map " + m["workshop_id"], m
    if target.lower().startswith("workshop/"):
        raise ApiError(400, "workshop map entries look like workshop/<digits>/<name>")
    if not STOCK_MAP_RE.match(target) or map_hidden(target):
        raise ApiError(400, "unknown map")
    if known is None:
        known = known_stock_maps()
    if target.lower() not in {k.lower() for k in known}:
        raise ApiError(400, "unknown map")
    return "changelevel " + target, m


def known_stock_maps():
    """Stock maps the console may changelevel to: server/disk/owner list plus stock entries of the map groups."""
    names = set(cached("maps", 45, list_maps))
    try:
        for mode in map_catalog()["modes"]:
            names.update(m["name"] for m in mode["maps"] if m["kind"] == "stock")
    except Exception:  # noqa: BLE001
        pass
    return names


def maps_view():
    """GET /api/maps/installed: map files (filtered), owner extras, maps by mode, upload limits."""
    cat = map_catalog()
    return {"dir": MAPS_DIR, "maps": disk_maps(), "extra": [m for m in load_favs() if not map_hidden(m)],
            "hidden": [m["file"] for m in disk_maps(include_hidden=True) if map_hidden(m["file"])],
            "max_upload": MAX_UPLOAD, "extensions": [".vpk", ".bsp"], "current_mode": current_mode(),
            "modes": cat["modes"], "groups": cat["groups"], "mapgroups_file": cat["file"],
            "mapgroups_error": cat["error"], "gmm_config": cat["gmm_config"], "gmm_error": cat["gmm_error"],
            "hide_patterns": cat["hide_patterns"]}


# CS:GO rows: # <userid> <slot> "name" STEAM_x time ping loss state rate addr (kept as a fallback).
PLAYER_RE = re.compile(r'#\s*(\d+)\s+"([^"]*)"\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)\s*(\S*)')
# CS2 rows (below "---------players--------"):  id  time ping loss state rate adr 'name'
#     2    00:31   41    0     active 786432 203.0.113.7:27005 'Alice'
#     3      BOT    0    0     active      0 'Bot Name'
# 65535 [NoChan]    0    0 challenging      0unknown ''     <- placeholder row, skipped
# There is no SteamID column in CS2 status output.
CS2_PLAYER_RE = re.compile(
    r"^\s*(\d+)\s+(BOT|\[NoChan\]|\d+(?::\d+)+)\s+(\d+)\s+(\d+)\s+([A-Za-z_]+)\s+(\d+)\s*(\S*?)\s*'(.*)'\s*$")
CS2_PLACEHOLDER_ID = "65535"


def parse_status(text):
    """Parse `status` output (CS2 format, CS:GO rows as fallback) into hostname/map/player info.

    Players: slot (userid), name, steamid (None on CS2), connected (time or "BOT"),
    ping, loss, state, rate, addr, bot.
    """
    info = {"hostname": None, "map": None, "players": [], "max_players": None, "secure": None, "ip": None}
    for line in (text or "").splitlines():
        s = line.strip()
        if s.startswith("hostname") and ":" in s:
            info["hostname"] = s.split(":", 1)[1].strip()
        elif s.startswith("udp/ip"):
            m = re.search(r"\(public:?\s*([^)\s]+)\s*\)", s)
            if m:
                info["ip"] = m.group(1)
        elif s.startswith("players") and ":" in s:
            m = re.search(r"(\d+) humans?,\s*(\d+) bots?(?:\s*\((\d+) max\))?", s)
            if m:
                info["humans"], info["bots"] = int(m.group(1)), int(m.group(2))
                info["max_players"] = int(m.group(3)) if m.group(3) else None
            if "hibernating" in s:
                info["hibernating"] = "not hibernating" not in s
        elif s.startswith("version"):
            info["secure"] = " secure " in s + " "
        elif "loaded spawngroup" in s and "SV:" in s:
            m = re.search(r"\[1:\s*(\S+)\s*\|", s)
            if m:
                info["map"] = m.group(1)
        elif s.startswith("map ") and ":" in s and not info["map"]:
            parts = s.split(":", 1)[1].split()
            info["map"] = parts[0] if parts else None
        m = CS2_PLAYER_RE.match(line)
        if m:
            if m.group(1) == CS2_PLACEHOLDER_ID or m.group(2) == "[NoChan]":
                continue
            bot = m.group(2) == "BOT"
            info["players"].append({
                "slot": m.group(1), "name": m.group(8), "steamid": None,
                "connected": m.group(2), "ping": m.group(3), "loss": m.group(4),
                "state": m.group(5), "rate": m.group(6), "addr": "" if bot else m.group(7), "bot": bot,
            })
            continue
        m = PLAYER_RE.search(line)
        if m:
            info["players"].append({
                "slot": m.group(1), "name": m.group(2), "steamid": m.group(3),
                "connected": m.group(4), "ping": m.group(5), "loss": m.group(6),
                "state": m.group(7), "rate": None, "addr": m.group(8), "bot": m.group(3) == "BOT",
            })
    if "humans" not in info and info["players"]:
        info["bots"] = sum(1 for p in info["players"] if p["bot"])
        info["humans"] = len(info["players"]) - info["bots"]
    return info


# ------------------------------------------------------------------ SteamIDs from the console log
# CS2 `status` has no SteamID column and CounterStrikeSharp is not reliable on every CS2 build,
# so SteamIDs come from the server's own console log (server started with -condebug):
#   SV:  "Rev<0><[U:1:365848204]><>" STEAM USERID validated
# The log is tailed incrementally and kept as name -> account id, then joined to status rows
# by exact name. Anything ambiguous stays unknown: a wrong SteamID would ban the wrong player.
STEAMID64_BASE = 76561197960265728
CONSOLE_LOG = os.environ.get("CONSOLE_LOG", "").strip()
CONSOLE_LOG_CANDIDATES = ("/cs2log/qconsole.log", os.path.join(CSGO_DIR, "qconsole.log"),
                          os.path.join(CSGO_DIR, "console.log"))
CONSOLE_LOG_BACKLOG = 4 * 1024 * 1024  # on first open, read at most this much of the tail
STEAMLOG_GRACE = 180  # seconds an entry survives while its name is absent from status
# "name<userid><[U:1:acct]><team>"; the name is greedy so names containing < or " still parse.
_LOG_PLAYER = r'"(?P<name>.*)<(?P<uid>\d+)><\[U:1:(?P<acct>\d{1,10})\]><(?P<team>[^<>"]*)>"'
STEAM_VALIDATED_RE = re.compile(_LOG_PLAYER + r"\s+STEAM USERID validated")
STEAM_RENAME_RE = re.compile(_LOG_PLAYER + r'\s+changed name to\s+"(?P<new>.*)"\s*$')
STEAM_DISCONNECT_RE = re.compile(_LOG_PLAYER + r"\s+disconnected\b")


def steamid3_to_64(acct):
    """[U:1:n] account id (int or str) -> SteamID64 string."""
    return str(STEAMID64_BASE + int(acct))


class SteamLog:
    """Incremental reader of the CS2 console log that keeps name -> SteamID.

    poll() reads only bytes appended since the last call, keeps a partial trailing line for
    the next poll, and starts over (forgetting everything) when the file shrinks or is
    replaced, which is what a server restart with -condebug does.
    """

    def __init__(self, paths, backlog=CONSOLE_LOG_BACKLOG, grace=STEAMLOG_GRACE, clock=time.time):
        self.paths = tuple(p for p in paths if p)
        self.backlog = backlog
        self.grace = grace
        self.clock = clock
        self.lock = threading.Lock()
        self.path = None
        self.ident = None
        self.offset = 0
        self.partial = b""
        self.names = {}  # name -> {acct: last-seen timestamp}
        self.error = None

    def reset(self):
        self.names = {}
        self.partial = b""
        self.offset = 0

    # ---- parsing
    def _remember(self, name, acct, now):
        self.names.setdefault(name, {})[acct] = now

    def _forget(self, name, acct):
        accts = self.names.get(name)
        if accts is not None:
            accts.pop(acct, None)
            if not accts:
                self.names.pop(name, None)

    def feed_line(self, line, now=None):
        """Apply one log line. Returns True if it changed the mapping."""
        if "<[U:1:" not in line:
            return False
        now = self.clock() if now is None else now
        line = line.rstrip("\r\n")
        m = STEAM_VALIDATED_RE.search(line)
        if m:
            self._remember(m.group("name"), int(m.group("acct")), now)
            return True
        m = STEAM_RENAME_RE.search(line)
        if m:
            acct = int(m.group("acct"))
            self._forget(m.group("name"), acct)
            self._remember(m.group("new"), acct, now)
            return True
        m = STEAM_DISCONNECT_RE.search(line)
        if m:
            self._forget(m.group("name"), int(m.group("acct")))
            return True
        return False

    def feed_text(self, text, now=None):
        for line in text.splitlines():
            self.feed_line(line, now)

    # ---- tailing
    def _locate(self):
        for p in self.paths:
            if os.path.isfile(p):
                return p
        return None

    def poll(self):
        """Read whatever was appended to the log since the last poll. Never raises."""
        with self.lock:
            try:
                self._poll_unlocked()
                self.error = None
            except OSError as exc:
                self.error = "%s: %s" % (self.path or "console log", exc.strerror or exc.__class__.__name__)

    def _poll_unlocked(self):
        path = self._locate()
        if path is None:
            if self.path is not None:
                self.reset()
            self.path, self.ident = None, None
            return
        with open(path, "rb") as f:
            st = os.fstat(f.fileno())
            ident = (st.st_dev, st.st_ino)
            if path != self.path or ident != self.ident or st.st_size < self.offset:
                # new file, rotated, or truncated by a restart: old names no longer apply
                self.reset()
                self.path, self.ident = path, ident
                if st.st_size > self.backlog:
                    self.offset = st.st_size - self.backlog
                    f.seek(self.offset)
                    skipped = f.readline()  # drop the partial first line
                    self.offset += len(skipped)
            if st.st_size <= self.offset:
                return
            f.seek(self.offset)
            data = f.read(st.st_size - self.offset)
        self.offset += len(data)
        data = self.partial + data
        cut = data.rfind(b"\n")
        if cut < 0:
            self.partial = data
            return
        self.partial = data[cut + 1:]
        self.feed_text(data[:cut + 1].decode("utf-8", errors="replace"))

    # ---- join
    def annotate(self, players, now=None):
        """Fill steamid on status rows that lack one, by exact name. Returns how many were filled.

        A name maps to a SteamID only if exactly one account was validated under it and exactly
        one human row carries it. Entries whose name has been absent from status for longer
        than the grace period are dropped, so stale names from old sessions don't linger.
        """
        now = self.clock() if now is None else now
        with self.lock:
            humans = [p for p in players if not p.get("bot")]
            counts = {}
            for p in humans:
                counts[p.get("name")] = counts.get(p.get("name"), 0) + 1
            for name in list(self.names):
                if name in counts:
                    for acct in self.names[name]:
                        self.names[name][acct] = now
                else:
                    accts = self.names[name]
                    for acct in [a for a, ts in accts.items() if now - ts > self.grace]:
                        del accts[acct]
                    if not accts:
                        del self.names[name]
            filled = 0
            for p in humans:
                if p.get("steamid"):
                    continue
                accts = self.names.get(p.get("name"))
                if counts.get(p.get("name")) == 1 and accts and len(accts) == 1:
                    acct = next(iter(accts))
                    p["steamid"] = steamid3_to_64(acct)
                    p["steamid3"] = "[U:1:%d]" % acct
                    p["steamid_source"] = "log"
                    filled += 1
            return filled

    def status(self):
        with self.lock:
            return {"log": self.path, "available": self.path is not None and self.error is None,
                    "error": self.error, "known": sum(len(a) for a in self.names.values()),
                    "searched": list(self.paths)}


STEAMLOG = SteamLog((CONSOLE_LOG,) if CONSOLE_LOG else CONSOLE_LOG_CANDIDATES)


def attach_steamids(info):
    """Join log-derived SteamIDs onto parsed status rows; degrade to 'unknown' on any failure."""
    try:
        STEAMLOG.poll()
        STEAMLOG.annotate(info.get("players") or [])
    except Exception as exc:  # noqa: BLE001 - a log problem must never break /api/state
        STEAMLOG.error = "steamid lookup failed: %s" % exc.__class__.__name__
    info["steamlog"] = STEAMLOG.status()
    return info


def parse_plugins(text):
    """Parse `css_plugins list` output (CounterStrikeSharp 1.0.x).

    Rows look like `  [#3:LOADED]: "Name" (1.2.3) by Author`; " by Author" is omitted when the plugin
    has none, and an optional description / "Termination Reason: ..." line follows.
    States: UNREGISTERED, LOADING, LOADED, UNLOADED.
    """
    out = []
    for line in (text or "").splitlines():
        m = re.search(r'\[#(\d+):(\w+)\]:\s*"([^"]+)"\s*\(([^)]*)\)(?:\s*by\s*(.+))?', line)
        if m:
            out.append({"n": int(m.group(1)), "state": m.group(2), "name": m.group(3),
                        "version": m.group(4), "author": (m.group(5) or "").strip()})
        elif out and line.strip().startswith("Termination Reason:"):
            out[-1]["reason"] = line.split(":", 1)[1].strip()
    return out


# ------------------------------------------------------------------ cfg discovery (kus/cs2-modded-server layout)
# kus loads per-mode plugins from plugins/disabled/<Name>/ via `css_plugins load` lines in
# <mode>.cfg, and keeps switchable features in cfg/settings/enable_*.cfg / disable_*.cfg.
# We read those files (never write them) to show which modes/toggles set a ConVar or load a plugin.
CATEGORIES = ("Gameplay", "Warmup", "Network", "RCON", "Plugin")
CFG_SCAN_MAX_FILES = 2000
CFG_SCAN_MAX_DEPTH = 8
# First words that are commands, not ConVar assignments.
CFG_COMMANDS = {
    "exec", "exec_after_map_start", "exec_after_delay", "exec_after_round_start", "echo", "say", "say_team",
    "css_plugins", "meta", "changelevel", "map", "host_workshop_map", "ds_workshop_changelevel", "mp_warmup_end",
    "mp_warmup_start", "mp_restartgame", "mp_bot_ai_bt_clear_cache", "bot_kick", "bot_add", "bot_add_t",
    "bot_add_ct", "writeid", "writeip", "log", "mapgroup", "kickid", "banid", "addip", "alias", "bind", "wait",
    "css_prac", "css_exitprac", "buddha",
}
ENGINE_PREFIXES = ("mp_", "sv_", "bot_", "tv_", "cash_", "ammo_", "weapon_", "ff_", "spec_", "cl_", "r_", "net_",
                   "host_", "game_", "log_", "cs_", "engine_", "rcon", "mm_", "inferno_", "healthshot_")
NETWORK_CVARS = re.compile(r"^(tv_|net_|sv_(min|max)(cmd|update)?rate|sv_hibernate|sv_lan|sv_downloadurl|sv_allow(up|down)load|"
                           r"sv_visiblemaxplayers|sv_steamgroup|sv_region|sv_tags|sv_logecho|sv_logfile|sv_log_)")
SECRET_NAME_RE = re.compile(r"(password|passwd|token|secret|apikey|api_key|setsteamaccount|authkey)", re.I)
_catalog_lock = threading.Lock()


def cfg_commands(text):
    """Split cfg text into commands (token lists): // comments and ; separators outside quotes."""
    out = []
    for line in (text or "").splitlines():
        toks, cur, quoted, have, i = [], [], False, False, 0
        while i < len(line):
            c = line[i]
            if c == '"':
                quoted, have = not quoted, True
            elif not quoted and line.startswith("//", i):
                break
            elif not quoted and c in " \t;":
                if have:
                    toks.append("".join(cur))
                cur, have = [], False
                if c == ";" and toks:
                    out.append(toks)
                    toks = []
            else:
                cur.append(c)
                have = True
            i += 1
        if have:
            toks.append("".join(cur))
        if toks:
            out.append(toks)
    return out


def cvar_category(name):
    n = name.lower()
    if "warmup" in n:
        return "Warmup"
    if n.startswith(("sv_rcon", "rcon")):
        return "RCON"
    if NETWORK_CVARS.match(n):
        return "Network"
    if not n.startswith(ENGINE_PREFIXES):
        return "Plugin"
    return "Gameplay"


def _cfg_rel(target):
    """Normalise an exec target to a path relative to cfg/ ('settings/x.cfg'), or None if unsafe."""
    t = str(target or "").strip().replace("\\", "/").lstrip("/")
    if not t or ".." in t.split("/"):
        return None
    return t if t.lower().endswith(".cfg") else t + ".cfg"


def _plugin_from_path(path):
    """'plugins/disabled/Deathmatch/Deathmatch.dll' -> ('Deathmatch', True); bare names -> (name, None)."""
    parts = [p for p in str(path).replace("\\", "/").split("/") if p]
    if "plugins" in parts:
        rest = parts[parts.index("plugins") + 1:]
        disabled = bool(rest) and rest[0] == "disabled"
        rest = rest[1:] if disabled else rest
        if rest:
            return (rest[0][:-4] if rest[0].lower().endswith(".dll") else rest[0]), disabled
    if parts:
        base = parts[-1]
        return (base[:-4] if base.lower().endswith(".dll") else base), None
    return None, None


def parse_cfg_file(text):
    """One cfg file -> ordered steps: ('set', cvar, value) | ('exec', rel) | ('load'|'unload', name, path) | ('meta', path)."""
    steps = []

    def handle(toks, depth=0):
        if not toks or depth > 2:
            return
        first = toks[0].lower()
        if first == "exec" and len(toks) > 1:
            rel = _cfg_rel(toks[1])
            if rel:
                steps.append(("exec", rel))
        elif first in ("exec_after_map_start", "exec_after_round_start", "exec_after_delay"):
            # exec_after_delay <s> "cmd" | exec_after_delay <s> cmd args... | exec_after_map_start "cmd"
            rest = toks[2:] if first == "exec_after_delay" else toks[1:]
            if len(rest) == 1:
                for cmd in cfg_commands(rest[0]):
                    handle(cmd, depth + 1)
            else:
                handle(rest, depth + 1)
        elif first == "css_plugins" and len(toks) > 2 and toks[1].lower() in ("load", "unload", "reload"):
            if toks[1].lower() == "load":
                name, _ = _plugin_from_path(toks[2])
                steps.append(("load", name, toks[2]))
            elif toks[1].lower() == "unload":
                steps.append(("unload", toks[2], toks[2]))
        elif first == "meta" and len(toks) > 2 and toks[1].lower() == "load":
            steps.append(("meta", toks[2]))
        elif (first not in CFG_COMMANDS and len(toks) > 1 and CVAR_NAME_RE.match(toks[0])
              and not SECRET_NAME_RE.search(first) and first != "rcon_password"):
            steps.append(("set", toks[0], toks[1]))
    for toks in cfg_commands(text):
        handle(toks)
    return steps


def _read_cfgs():
    """{rel_path: steps} for every .cfg under cfg/ (bounded)."""
    files = {}
    if not os.path.isdir(CFG_DIR):
        return files
    for dirpath, dirs, names in os.walk(CFG_DIR):
        rel_dir = os.path.relpath(dirpath, CFG_DIR)
        if rel_dir.count(os.sep) >= 3:
            dirs[:] = []
        dirs.sort()
        for fn in sorted(names):
            if not fn.lower().endswith(".cfg") or len(files) >= CFG_SCAN_MAX_FILES:
                continue
            full = os.path.join(dirpath, fn)
            try:
                if os.path.getsize(full) > MAX_TEXT:
                    continue
                with open(full, encoding="utf-8", errors="replace") as f:
                    text = f.read()
            except OSError:
                continue
            rel = os.path.normpath(os.path.join(rel_dir, fn)).replace(os.sep, "/")
            files[rel] = parse_cfg_file(text)
    return files


def _walk_cfg(files, start, acc, seen, depth=0):
    """Follow exec chains from `start` in order, recording the effective ConVar values and plugin loads."""
    key = start if start in files else next((k for k in files if k.lower() == start.lower()), None)
    if key is None or key in seen or depth > CFG_SCAN_MAX_DEPTH:
        return
    seen.add(key)
    acc["files"].append(key)
    for step in files[key]:
        if step[0] == "exec":
            _walk_cfg(files, step[1], acc, seen, depth + 1)
        elif step[0] == "set":
            acc["set"][step[1]] = step[2]
        elif step[0] == "load":
            acc["load"].setdefault(step[1], step[2])
        elif step[0] == "unload":
            acc["unload"].append(step[1])
        elif step[0] == "meta":
            acc["meta"].append(step[1])


def _effective(files, start):
    acc = {"files": [], "set": {}, "load": {}, "unload": [], "meta": []}
    _walk_cfg(files, start, acc, set())
    return acc


def build_cfg_catalog():
    """Which ConVars/plugins each mode cfg and each cfg/settings toggle sets or loads."""
    files = _read_cfgs()
    modes = list_modes()
    toggles = sorted(k for k in files if k.lower().startswith("settings/"))
    cvars, plugins = {}, {}

    def plug(name):
        return plugins.setdefault(name, {"modes": [], "toggles": [], "server": [], "unload_names": [], "paths": []})

    for kind, starts in (("server", ["server.cfg"]), ("modes", [m + ".cfg" for m in modes]), ("toggles", toggles)):
        for start in starts:
            label = start[:-4] if kind == "modes" else start
            eff = _effective(files, start)
            for name, value in eff["set"].items():
                c = cvars.setdefault(name, {"category": cvar_category(name), "server": {}, "modes": {}, "toggles": {}})
                c[kind][label] = value
            for name, path in eff["load"].items():
                p = plug(name)
                if label not in p[kind]:
                    p[kind].append(label)
                if path not in p["paths"]:
                    p["paths"].append(path)
    # Pair settings/enable_X.cfg with disable_X.cfg: names it unloads are the css_plugins names
    # of the plugins enable_X loads (e.g. RollTheDice <-> "Roll The Dice").
    for t in toggles:
        base = os.path.basename(t)
        if not base.startswith("enable_"):
            continue
        off = os.path.join(os.path.dirname(t), "disable_" + base[len("enable_"):]).replace(os.sep, "/")
        on_eff = _effective(files, t)
        if off not in files or len(on_eff["load"]) != 1:
            continue
        (pname,) = on_eff["load"]
        for n in _effective(files, off)["unload"]:
            if n not in plug(pname)["unload_names"]:
                plug(pname)["unload_names"].append(n)
    toggle_info = []
    for t in toggles:
        eff = _effective(files, t)
        toggle_info.append({"file": t, "loads": sorted(eff["load"]), "unloads": eff["unload"], "meta": eff["meta"],
                            "sets": eff["set"]})
    return {"modes": modes, "cvars": cvars, "plugins": plugins, "toggles": toggle_info, "files": len(files)}


def cfg_catalog(fresh=False):
    """Cached (60 s) build_cfg_catalog()."""
    with _catalog_lock:
        if fresh:
            _cache.pop("cfgcat", None)
        return cached("cfgcat", 60, build_cfg_catalog)


def server_state():
    """Cached (1.2s) live server status. Also feeds map changes to the saved-settings reapplier."""
    def build():
        try:
            info = parse_status(rcon("status"))
        except RconError:
            note_map(None)
            raise
        note_map(info.get("map"))
        attach_steamids(info)
        info["mode"] = current_mode()
        info["maps"] = len(cached("maps", 45, list_maps))
        info["modes"] = len(list_modes())
        info["rcon"] = RCON.info()
        return info
    return cached("state", 1.2, build)


# ------------------------------------------------------------------ metrics
_last_prune = [0.0]


def sample_metrics():
    """Append one sample (players, reachability, map) and prune hourly to METRICS_KEEP."""
    now = int(time.time())
    try:
        s = server_state()
        rec = {"ts": now, "up": True, "players": s.get("humans", len(s["players"])),
               "max_players": s.get("max_players"), "map": s.get("map")}
    except Exception:  # noqa: BLE001
        rec = {"ts": now, "up": False, "players": 0, "max_players": None, "map": None}
    with _metrics_lock:
        with open(METRICS_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
        if now - _last_prune[0] > 3600:
            _last_prune[0] = now
            keep = [r for r in _read_metrics_unlocked() if r["ts"] >= now - METRICS_KEEP]
            tmp = METRICS_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.writelines(json.dumps(r) + "\n" for r in keep)
            os.replace(tmp, METRICS_FILE)


def _read_metrics_unlocked():
    out = []
    try:
        with open(METRICS_FILE, encoding="utf-8") as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        pass
    return out


def metrics_loop():
    """Background sampler thread body."""
    time.sleep(5)
    while True:
        try:
            sample_metrics()
        except OSError as exc:
            print("metrics write failed: %s" % exc, flush=True)
        time.sleep(METRICS_EVERY)


def metrics_report(hours):
    """Series for the last `hours` plus uptime/player-time summary."""
    since = time.time() - hours * 3600
    with _metrics_lock:
        series = [r for r in _read_metrics_unlocked() if r.get("ts", 0) >= since]
    up = [r for r in series if r.get("up")]
    return {"hours": hours, "interval": METRICS_EVERY, "series": series, "summary": {
        "samples": len(series), "up_samples": len(up),
        "uptime_pct": round(100.0 * len(up) / len(series), 1) if series else None,
        "player_hours": round(sum(r.get("players") or 0 for r in up) * METRICS_EVERY / 3600, 2),
        "peak": max((r.get("players") or 0 for r in up), default=0)}}


# ------------------------------------------------------------------ bans
def list_bans():
    """Entries in cfg/banned_user.cfg and cfg/banned_ip.cfg."""
    out = []
    for fn, kind in (("banned_user.cfg", "steamid"), ("banned_ip.cfg", "ip")):
        try:
            with open(os.path.join(CFG_DIR, fn), encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
        except OSError:
            continue
        for line in lines:
            m = re.match(r"\s*(?:banid|addip)\s+(\d+(?:\.\d+)?)\s+(\S+)", line)
            if m:
                out.append({"type": kind, "id": m.group(2), "minutes": float(m.group(1)), "file": fn})
    return out


def ban_target(value):
    """Validate a SteamID or IPv4; return (kind, value)."""
    v = str(value or "").strip()
    if STEAMID_RE.match(v):
        return "steamid", v
    m = IP_RE.match(v)
    if m and all(int(x) < 256 for x in m.groups()):
        return "ip", v
    raise ApiError(400, "expected STEAM_x:y:z, [U:1:n], a 64-bit SteamID or an IPv4 address")


def ban_change(req, action, target, minutes=0):
    """Add or remove a ban via RCON, then persist it with writeid/writeip. Only the owner unbans."""
    if action == "remove" and req.role != "admin":
        audit(req.email, "unban %s" % str(target or "")[:40], False, "owner only")
        raise ApiError(403, "only the owner can remove bans")
    kind, value = ban_target(target)
    verb = {("add", "steamid"): "banid %d %s" % (minutes, value), ("add", "ip"): "addip %d %s" % (minutes, value),
            ("remove", "steamid"): "removeid " + value, ("remove", "ip"): "removeip " + value}[(action, kind)]
    out = run_cmd(req, verb)
    persist = "writeid" if kind == "steamid" else "writeip"
    out += "\n" + try_rcon(persist)
    audit(req.email, persist, True, "after " + verb)
    return {"ok": True, "output": out.strip(), "bans": list_bans()}


# ------------------------------------------------------------------ admins
def find_admins_file():
    """First admins.json under the CSS configs dir or a SimpleAdmin plugin dir."""
    roots = (CSS_CFG_DIR, os.path.join(PLUGINS_DIR, "SimpleAdmin"), os.path.join(PLUGINS_DIR, "CS2-SimpleAdmin"))
    for root in roots:
        for dirpath, dirs, files in os.walk(root):
            if dirpath[len(root):].count(os.sep) >= 3:
                dirs[:] = []
            dirs.sort()
            for fn in sorted(files):
                if ADMINS_NAME_RE.match(fn):
                    return os.path.join(dirpath, fn)
    return None


def load_admins():
    """Return (path, exists, data) for the CSS admins file (default path if none found)."""
    path = find_admins_file()
    if not path:
        return os.path.join(CSS_CFG_DIR, "admins.json"), False, {}
    with open(path, encoding="utf-8") as f:
        try:
            data = json.load(f)
        except ValueError:
            raise ApiError(409, "admins file is not valid JSON: " + path) from None
    if not isinstance(data, dict):
        raise ApiError(409, "unrecognised admins file format (expected an object): " + path)
    return path, True, data


def read_sourcemod_admins():
    """Entries from SourceMod admins_simple.ini, if present (read-only)."""
    out = []
    try:
        with open(SM_ADMINS_FILE, encoding="utf-8", errors="replace") as f:
            for line in f:
                m = re.match(r'\s*"([^"]+)"\s+"([^"]*)"', line)
                if m and not line.lstrip().startswith("//"):
                    out.append({"identity": m.group(1), "flags": m.group(2)})
    except OSError:
        return None
    return out


def admins_view():
    """Admins from the CSS file plus SourceMod ini (if any)."""
    path, exists, data = load_admins()
    entries = [{"name": k, "identity": str(v.get("identity", "")), "groups": v.get("groups", []),
                "flags": v.get("flags", []), "immunity": v.get("immunity")}
               for k, v in data.items() if isinstance(v, dict)]
    sm = read_sourcemod_admins()
    return {"path": path, "exists": exists, "admins": entries,
            "sourcemod": {"path": SM_ADMINS_FILE, "admins": sm} if sm is not None else None}


def norm_group(value):
    """Groups start with '#', flags with '@'; bare names become '#name'."""
    g = str(value or "").strip()
    if not re.fullmatch(r"[#@]?[A-Za-z0-9_/\-.]{1,64}", g):
        raise ApiError(400, "group/flag must look like #css/admin or @css/root")
    return g if g[0] in "#@" else "#" + g


def change_admin(data, action, sid, group, name):
    """Add/remove a group or flag for sid in the CSS admins dict, keeping unknown fields."""
    key = next((k for k, v in data.items() if isinstance(v, dict) and str(v.get("identity")) == sid), None)
    field = "flags" if group and group.startswith("@") else "groups"
    if action == "add":
        if key is None:
            key = name or sid
            if key in data:
                raise ApiError(409, "an admin named %s already exists" % key)
            data[key] = {"identity": sid, "flags": [], "groups": [], "immunity": 0}
        values = data[key].setdefault(field, [])
        if group not in values:
            values.append(group)
        return key
    if key is None:
        raise ApiError(404, "no admin with that SteamID64")
    entry = data[key]
    if group:
        entry[field] = [g for g in entry.get(field, []) if g != group]
    if not group or not (entry.get("groups") or entry.get("flags")):
        del data[key]
    return key


# ------------------------------------------------------------------ plugins
def match_loaded(items, loaded):
    """Attach each `css_plugins list` entry to at most one plugin folder.

    Order: exact normalised name, then a name the kus cfgs use for it (css_plugins unload "..."),
    then a unique containment match (>= 5 chars, flagged fuzzy). Returns unmatched loaded entries.
    """
    free = list(loaded)

    def take(pred):
        for it in items:
            if it["loaded"] is None:
                hits = [x for x in free if pred(it, x)]
                if len(hits) == 1:
                    it["loaded"] = dict(hits[0])
                    free.remove(hits[0])
                    yield it
    for it in take(lambda it, x: it["_key"] and normalise(x["name"]) == it["_key"]):
        it["match"] = "exact"
    for it in take(lambda it, x: normalise(x["name"]) in it["_aliases"]):
        it["match"] = "cfg alias"
    for it in take(lambda it, x: len(it["_key"]) >= 5 and (it["_key"] in normalise(x["name"]) or normalise(x["name"]) in it["_key"])):
        it["match"] = "fuzzy"
    return free


def plugin_entries(fresh=False):
    """Installed CSS plugins in the kus layout, annotated with which modes/toggles load them and live state.

    plugins/<X>          -> loaded by CounterStrikeSharp on every map ("always")
    plugins/disabled/<X> -> ignored by CSS unless a cfg runs css_plugins load (kus: per mode / toggle)
    """
    rcon_error = None
    try:
        loaded = parse_plugins(rcon("css_plugins list"))
    except RconError as exc:
        loaded, rcon_error = [], str(exc)
    cat = cfg_catalog(fresh)
    items = []
    for base, enabled in ((PLUGINS_DIR, True), (DISABLED_DIR, False)):
        if not os.path.isdir(base):
            continue
        for fn in sorted(os.listdir(base), key=str.lower):
            p = os.path.join(base, fn)
            if fn.startswith(".") or (enabled and fn == "disabled") or not (os.path.isdir(p) or fn.endswith(".dll")):
                continue
            stem = fn[:-4] if fn.endswith(".dll") else fn
            info = cat["plugins"].get(stem, {})
            items.append({"name": fn, "kind": "dir" if os.path.isdir(p) else "dll", "enabled": enabled,
                          "location": "plugins/" if enabled else "plugins/disabled/",
                          "load_policy": "always" if enabled else ("per mode/toggle" if info else "not loaded by any cfg"),
                          "size": dir_size(p), "loaded": None, "match": None,
                          "modes": info.get("modes", []), "toggles": info.get("toggles", []),
                          "server_cfg": bool(info.get("server")), "cfg_names": info.get("unload_names", []),
                          "_key": normalise(stem), "_aliases": {normalise(n) for n in info.get("unload_names", [])}})
    unmatched = match_loaded(items, loaded)
    for it in items:
        it.pop("_key")
        it.pop("_aliases")
    current = current_mode()
    for it in items:
        it["expected"] = it["enabled"] or current in it["modes"] or it["server_cfg"]
    toggles = [t for t in cat["toggles"] if t["loads"] or t["unloads"] or t["meta"]]
    return {"plugins": items, "loaded": loaded, "unmatched": unmatched, "dir": PLUGINS_DIR, "mode": current,
            "toggles": toggles, "rcon_error": rcon_error, "scanned_at": int(time.time())}


def plugin_dll(name):
    """Relative css_plugins path for a plugin in plugins/disabled/ (kus layout), validated."""
    path = plugin_path(name, False)
    if not path:
        raise ApiError(404, "plugin not found in plugins/disabled/")
    if os.path.isfile(path) and name.endswith(".dll"):
        return "plugins/disabled/" + name
    dll = name + ".dll"
    if not os.path.isfile(os.path.join(path, dll)):
        dlls = sorted(f for f in os.listdir(path) if f.endswith(".dll"))
        if len(dlls) != 1:
            raise ApiError(409, "cannot tell which .dll to load in %s" % name)
        dll = dlls[0]
    if not re.fullmatch(r"[A-Za-z0-9_.\- ]{1,100}\.dll", dll):
        raise ApiError(400, "unexpected .dll file name")
    return "plugins/disabled/%s/%s" % (name, dll)


def plugin_path(name, enabled):
    """Validated path of an installed plugin."""
    name = str(name or "")
    if not SAFE_NAME_RE.match(name) or ".." in name or name == "disabled":
        raise ApiError(400, "bad plugin name")
    path = safe_path(PLUGINS_DIR if enabled else DISABLED_DIR, name)
    return path if os.path.exists(path) else None


def move_plugin(name, enable):
    """Move a plugin between plugins/ and plugins/disabled/."""
    src = plugin_path(name, not enable)
    if not src:
        raise ApiError(404, "plugin not found in %s" % ("disabled/" if enable else "plugins/"))
    dst = os.path.join(PLUGINS_DIR if enable else DISABLED_DIR, name)
    if os.path.exists(dst):
        raise ApiError(409, "destination already exists: " + dst)
    assert_writable(src)
    assert_writable(dst)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    os.rename(src, dst)


def zip_plan(zf, fallback):
    """Map safe zip entries to destinations; reject traversal, symlinks and zip bombs."""
    plan, skipped, total = [], [], 0
    for info in zf.infolist():
        raw = info.filename.replace("\\", "/")
        parts = [p for p in raw.split("/") if p not in ("", ".")]
        if raw.startswith("/") or ".." in parts or (parts and ":" in parts[0]):
            raise ApiError(400, "unsafe path in zip: " + raw)
        if (info.external_attr >> 16) & 0o170000 == 0o120000:
            raise ApiError(400, "symlinks are not allowed in zip: " + raw)
        if info.is_dir() or not parts:
            continue
        total += info.file_size
        if total > MAX_UNZIPPED or len(plan) > 5000:
            raise ApiError(413, "zip expands too large")
        css = [p.lower() for p in parts[:2]] == ["addons", "counterstrikesharp"]
        sub = parts[2:] if css else parts
        top = sub[0].lower() if sub else ""
        if top in ("plugins", "configs") and len(sub) > 1:
            root, rel = (PLUGINS_DIR if top == "plugins" else CSS_CFG_DIR), sub[1:]
        elif css or parts[0].lower() == "addons":
            skipped.append(raw)
            continue
        else:
            root, rel = PLUGINS_DIR, (parts if len(parts) > 1 else [fallback] + parts)
        plan.append((info, safe_path(root, "/".join(rel))))
    if not plan:
        raise ApiError(400, "zip contains no plugin files")
    return plan, skipped


def install_plugin_zip(blob, name, overwrite):
    """Extract a plugin zip into plugins/ (and configs/) after validating every entry."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(blob))
    except zipfile.BadZipFile:
        raise ApiError(400, "not a valid zip file") from None
    with zf:
        dlls = [os.path.basename(n)[:-4] for n in zf.namelist() if n.lower().endswith(".dll") and "/" not in n.strip("/")]
        fallback = re.sub(r"[^A-Za-z0-9_.-]", "", name or (dlls[0] if dlls else "")) or "UploadedPlugin"
        plan, skipped = zip_plan(zf, fallback)
        conflicts = [dst for _, dst in plan if os.path.exists(dst)]
        if conflicts and not overwrite:
            raise ApiError(409, "%d file(s) already exist; tick overwrite to replace" % len(conflicts),
                           conflicts=conflicts[:20])
        for info, dst in plan:
            write_bytes(dst, zf.read(info))
    return {"written": len(plan), "skipped": skipped[:50], "overwrote": len(conflicts)}


# ------------------------------------------------------------------ config files
def list_text_files(key):
    """Editable text files under cfg/ or the CSS configs dir."""
    root = FILE_ROOTS.get(key)
    if not root:
        raise ApiError(400, "dir must be one of: " + ", ".join(FILE_ROOTS))
    out = []
    for dirpath, dirs, files in os.walk(root):
        rel_dir = os.path.relpath(dirpath, root)
        if rel_dir.count(os.sep) >= 4:
            dirs[:] = []
        dirs.sort()
        for fn in sorted(files):
            if fn.lower().endswith(TEXT_EXT) and len(out) < 1500:
                rel = os.path.normpath(os.path.join(rel_dir, fn)).replace(os.sep, "/")
                out.append({"path": key + "/" + rel, "size": os.path.getsize(os.path.join(dirpath, fn))})
    return {"dir": key, "root": root, "files": out}


def resolve_text_file(path):
    """Map 'cfg/x.cfg' or 'css/...' to a validated real path with a text extension."""
    key, _, rel = str(path or "").partition("/")
    if key not in FILE_ROOTS or not rel:
        raise ApiError(400, "path must start with cfg/ or css/")
    full = safe_path(FILE_ROOTS[key], rel)
    if not full.lower().endswith(TEXT_EXT):
        raise ApiError(400, "only text config files can be edited (%s)" % " ".join(TEXT_EXT))
    return full


def redact(text):
    """Mask secret-looking values (passwords, tokens, GSLT) before sending to the browser."""
    return SECRET_RE.sub(lambda m: m.group(1) + ('"%s"' % REDACTED if m.group(3).startswith('"') else REDACTED), text)


def restore_secrets(new, old):
    """Put the original secret values back wherever the client left the redaction marker."""
    originals = {}
    for m in SECRET_RE.finditer(old):
        originals.setdefault(m.group(2).lower(), []).append(m.group(3))

    def put_back(m):
        if m.group(3).strip('"') != REDACTED:
            return m.group(0)
        vals = originals.get(m.group(2).lower())
        if not vals:
            raise ApiError(400, "no stored value for redacted key %s; type the real value" % m.group(2))
        return m.group(1) + vals.pop(0)
    return SECRET_RE.sub(put_back, new)


def read_text(full):
    """Read a config file (<=256KB, utf-8) with secrets redacted."""
    if not os.path.isfile(full):
        raise ApiError(404, "file not found")
    if os.path.getsize(full) > MAX_TEXT:
        raise ApiError(413, "file larger than 256KB")
    with open(full, "rb") as f:
        try:
            return redact(f.read().decode("utf-8"))
        except UnicodeDecodeError:
            raise ApiError(415, "file is not UTF-8 text") from None


def save_text(full, content):
    """Back up then atomically write a config file; returns backup path."""
    if not isinstance(content, str) or len(content.encode("utf-8")) > MAX_TEXT:
        raise ApiError(413, "content must be text up to 256KB")
    with _files_lock:
        old = ""
        if os.path.isfile(full):
            with open(full, encoding="utf-8", errors="replace") as f:
                old = f.read()
        content = restore_secrets(content, old)
        bak = backup_file(full)
        write_bytes(full, content.encode("utf-8"))
    return bak


# ------------------------------------------------------------------ cvars
def parse_cvar(name, text):
    """Pull the value of `name` out of RCON output.

    CS2 answers a bare cvar name with `name = value` (sometimes followed by flag lines);
    older builds use `"name" = "value" ( def. "x" )`. Returns the raw string or None.
    """
    m = re.search(r'(?mi)^\s*"?%s"?\s*=\s*"?([^"\s]*)"?' % re.escape(name), text or "")
    return m.group(1) if m else None


def cvar_from_raw(spec, raw):
    """Typed value for a raw string reported by the server (None if unparseable)."""
    if raw is None:
        return None
    t, s = spec["type"], raw.strip().lower()
    try:
        if t == "bool":
            return s in ("1", "true", "yes", "on") or (s.replace(".", "", 1).isdigit() and float(s) != 0)
        if t == "int":
            return int(float(s))
        if t == "float":
            return round(float(s), 4)
    except ValueError:
        return None
    if t == "enum":
        if spec["choices"] and s.replace(".", "", 1).isdigit() and spec["choices"][0].isdigit():
            s = str(int(float(s)))
        return s
    return raw


def coerce_cvar(spec, value):
    """Validate a client value against the spec; return the RCON argument string or raise."""
    name, t = spec["cvar"], spec["type"]
    if isinstance(value, bool):
        value = int(value)
    s = str(value if value is not None else "").strip().lower()
    if t == "bool":
        if s in ("1", "true", "on", "yes"):
            return "1"
        if s in ("0", "false", "off", "no"):
            return "0"
        raise ApiError(400, "%s must be true/false or 1/0" % name)
    if t == "enum":
        if s not in (spec["choices"] or ()):
            raise ApiError(400, "%s must be one of: %s" % (name, ", ".join(spec["choices"] or ())))
        return s
    if t == "action":
        if s not in ("1", "true", "run"):
            raise ApiError(400, "%s is an action; send 1 to run it" % name)
        return ""
    if not re.fullmatch(r"-?\d+(\.\d+)?", s):
        raise ApiError(400, "%s must be a number" % name)
    num = float(s)
    if t == "int":
        if num != int(num):
            raise ApiError(400, "%s must be a whole number" % name)
        num = int(num)
    if (spec["min"] is not None and num < spec["min"]) or (spec["max"] is not None and num > spec["max"]):
        raise ApiError(400, "%s must be between %s and %s" % (name, spec["min"], spec["max"]))
    return str(num) if t == "int" else ("%g" % num)


def chunk_cvar_names(names, limit=RCON_CHAIN_MAX):
    """Group names so each ';'-joined command stays <= limit UTF-8 bytes (an over-long name goes alone)."""
    chunks, cur, size = [], [], 0
    for n in names:
        add = len(n.encode("utf-8"))
        if cur and size + 1 + add > limit:
            chunks.append(cur)
            cur, size = [], 0
        size += add + (1 if cur else 0)
        cur.append(n)
    if cur:
        chunks.append(cur)
    return chunks


def read_cvars_report(names):
    """Read cvars over RCON; returns (values, error) where error is None or a partial-failure note.

    Names go out in byte-limited chained queries, one at a time (CS2 closes the connection on long
    commands and answers with the newest request id, so nothing is pipelined), then a single-name
    retry for misses. A failed chunk only leaves its own names as None. Raises RconError if no
    chunk could be read at all.
    """
    names = [n for n in names if CVARS[n]["type"] != "action"]
    out, unread, errors = {}, [], []
    for chunk in chunk_cvar_names(names):
        try:
            text = rcon(";".join(chunk))
        except RconError as exc:
            errors.append(str(exc))
            unread.extend(chunk)
            out.update(dict.fromkeys(chunk))
            continue
        for n in chunk:
            out[n] = parse_cvar(n, text)
    if names and len(unread) == len(names):
        raise RconError(errors[0])
    misses = [n for n in names if out[n] is None and n not in unread]
    for i, n in enumerate(misses):
        try:
            out[n] = parse_cvar(n, rcon(n))
        except RconError as exc:
            errors.append(str(exc))
            unread.extend(misses[i:])
            break
    err = None
    if unread:
        err = "%s (%d of %d settings unread: %s%s)" % (
            errors[0], len(unread), len(names), ", ".join(unread[:5]), ", ..." if len(unread) > 5 else "")
    return {n: cvar_from_raw(CVARS[n], raw) for n, raw in out.items()}, err


def read_cvars(names):
    """Read cvars over RCON (see read_cvars_report); names in a failed chunk come back as None."""
    return read_cvars_report(names)[0]


def cvars_view(fresh=False):
    """Grouped cvar specs with current values (cached CVAR_TTL seconds)."""
    if fresh:
        _cache.pop("cvars", None)
    err, hit = None, _cache.get("cvars")
    if hit and time.time() - hit[0] < CVAR_TTL:
        values = hit[1]
    else:
        try:
            values, err = read_cvars_report(list(CVARS))
        except RconError as exc:
            values, err = {}, str(exc)
        if not err:  # partial reads are reported, not cached
            _cache["cvars"] = (time.time(), values)
    saved = get_settings()["cvars"]
    found = cfg_catalog(fresh)

    def item(name):
        d = found["cvars"].get(name, {})
        return dict({k: v for k, v in CVARS[name].items() if k != "group"}, value=values.get(name),
                    saved={sc: vals[name] for sc, vals in saved.items() if name in vals},
                    modes=d.get("modes", {}), toggles=d.get("toggles", {}), server=d.get("server", {}))
    groups = [{"name": g, "category": CVAR_CATEGORY.get(g, "Gameplay"), "items": [item(it[0]) for it in items]}
              for g, items in CVAR_GROUPS]
    discovered = [dict(v, cvar=k) for k, v in sorted(found["cvars"].items()) if k not in CVARS]
    return {"groups": groups, "ttl": CVAR_TTL, "error": err, "read_at": int(time.time()), "mode": current_mode(),
            "categories": CATEGORIES, "discovered": discovered, "modes": found["modes"], "cfg_dir": CFG_DIR}


def read_discovered(name):
    """Live value of one ConVar found in the cfg files (read-only; secrets and commands refused)."""
    name = str(name or "")
    if name not in CVARS and name not in cfg_catalog()["cvars"]:
        raise ApiError(400, "not a known ConVar from the allowlist or the cfg files")
    return {"cvar": name, "value": parse_cvar(name, rcon(name))}


def apply_cvars(req, wanted, persist=False, scope=None):
    """Validate every requested change first (all-or-nothing), then apply and audit each.

    persist=True also stores the values in DATA_DIR/settings.json under `scope`
    ("*" = all modes, or a mode name) so they are re-applied after restarts/map changes.
    """
    if not isinstance(wanted, dict) or not wanted:
        raise ApiError(400, 'body must be {"set": {"cvar": value, ...}}')
    if persist:
        scope = settings_scope(scope)
    unknown = [str(k)[:64] for k in wanted if k not in CVARS]
    if unknown:
        audit(req.email, "cvars rejected", False, "not allowlisted: " + ", ".join(unknown[:10]))
        raise ApiError(400, "not an editable setting: " + ", ".join(unknown[:10]), rejected=unknown[:50])
    denied = [k for k in wanted if ROLE_RANK.get(req.role, 0) < ROLE_RANK[CVARS[k]["role"]]]
    if denied:
        audit(req.email, "cvars rejected", False, "owner only: " + ", ".join(denied[:10]))
        raise ApiError(403, "only the owner can change: " + ", ".join(denied[:10]), rejected=denied[:50])
    plan = [(CVARS[k], coerce_cvar(CVARS[k], v)) for k, v in wanted.items()]
    before = (_cache.get("cvars") or (0, {}))[1]
    results = []
    for spec, arg in plan:
        name = spec["cvar"]
        cmd = name if spec["type"] == "action" else "%s %s" % (name, arg)
        try:
            out = rcon(cmd)
        except RconError as exc:
            audit(req.email, "cvar " + cmd, False, str(exc))
            raise
        audit(req.email, "cvar " + cmd, True, ("was %s" % before[name]) if name in before else "")
        results.append({"cvar": name, "sent": arg, "output": out.strip()[:300]})
    _cache.pop("cvars", None)
    _cache.pop("state", None)
    applied = read_cvars([s["cvar"] for s, _ in plan])
    for r in results:
        r["value"] = applied.get(r["cvar"])
    saved = None
    if persist:
        keep = {s["cvar"]: arg for s, arg in plan if s["type"] != "action"}
        if keep:
            update_settings(lambda d: d["cvars"].setdefault(scope, {}).update(keep))
            audit(req.email, "settings save", True, "%s: %s" % (scope, ", ".join(sorted(keep))))
        saved = {"scope": scope, "cvars": sorted(keep)}
    return {"ok": True, "applied": results, "values": applied, "persisted": saved}


# ------------------------------------------------------------------ saved settings
# DATA_DIR/settings.json:
#   {"version": 1, "auto_apply": true, "cvars": {"*": {"mp_freezetime": "5"}, "deathmatch": {...}}}
# "*" applies in every mode; a mode key applies on top while that mode is current.
# Older/hand-written files are accepted: missing keys get defaults, a flat {"cvars": {name: value}}
# is read as all-modes, unknown top-level keys are kept on save.
SETTINGS_VERSION = 1
ALL_MODES = "*"
REAPPLY_DELAY = 15  # seconds after a map change, so the mode cfg's exec_after_map_start runs first
SCOPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}$")
CVAR_NAME_RE = re.compile(r"^[A-Za-z0-9_.]{1,64}$")
_settings_lock = threading.Lock()
_settings = [None]
_reapply = {"map": None, "timer": None, "last": None}
_reapply_lock = threading.Lock()


def default_settings():
    return {"version": SETTINGS_VERSION, "auto_apply": True, "cvars": {}}


def _clean_values(raw):
    """{cvar: value-as-string}, dropping anything that is not a plain name -> scalar pair."""
    out = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            if isinstance(k, str) and CVAR_NAME_RE.match(k) and isinstance(v, (str, int, float, bool)):
                out[k] = str(int(v)) if isinstance(v, bool) else str(v)
    return out


def load_settings():
    """Read settings.json, tolerating a missing, older or corrupt file (a corrupt one is moved aside)."""
    data = default_settings()
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            raw = json.load(f)
    except FileNotFoundError:
        return data
    except (OSError, ValueError) as exc:
        raw, err = None, exc.__class__.__name__
    else:
        err = None if isinstance(raw, dict) else "not a JSON object"
    if err:
        aside = "%s.corrupt-%d" % (SETTINGS_FILE, int(time.time()))
        try:
            os.replace(SETTINGS_FILE, aside)
        except OSError:
            aside = "(could not move)"
        print("settings.json unreadable (%s); using defaults, old file at %s" % (err, aside), flush=True)
        return data
    data.update({k: v for k, v in raw.items() if k not in ("cvars", "auto_apply", "version")})
    data["auto_apply"] = bool(raw.get("auto_apply", True))
    cv = raw.get("cvars")
    if isinstance(cv, dict) and cv and not any(isinstance(v, dict) for v in cv.values()):
        cv = {ALL_MODES: cv}  # flat, unscoped form
    if isinstance(cv, dict):
        for scope, vals in cv.items():
            if scope == ALL_MODES or (isinstance(scope, str) and SCOPE_RE.match(scope)):
                vals = _clean_values(vals)
                if vals:
                    data["cvars"][scope] = vals
    return data


def save_settings(data):
    """Atomically write settings.json (temp file in the same dir, fsync, rename)."""
    os.makedirs(DATA_DIR, exist_ok=True)
    out = dict(data, version=SETTINGS_VERSION)
    out["cvars"] = {k: v for k, v in data.get("cvars", {}).items() if v}
    tmp = "%s.tmp-%d-%d" % (SETTINGS_FILE, os.getpid(), threading.get_ident())
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(out, f, indent=2, sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, SETTINGS_FILE)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def reload_settings():
    """Load settings.json into memory (called on start)."""
    with _settings_lock:
        _settings[0] = load_settings()
        return json.loads(json.dumps(_settings[0]))


def get_settings():
    """A copy of the in-memory settings (loaded on first use)."""
    with _settings_lock:
        if _settings[0] is None:
            _settings[0] = load_settings()
        return json.loads(json.dumps(_settings[0]))


def update_settings(change):
    """Apply change(copy) under the lock, save to disk, then swap it in. Returns the new settings."""
    with _settings_lock:
        if _settings[0] is None:
            _settings[0] = load_settings()
        data = json.loads(json.dumps(_settings[0]))
        change(data)
        save_settings(data)
        _settings[0] = data
        return json.loads(json.dumps(data))


def settings_scope(scope):
    """'*' (all modes), 'mode' (the current mode, or '*' if none is known) or an explicit mode name."""
    scope = str(scope or ALL_MODES).strip()
    if scope == "mode":
        return current_mode() or ALL_MODES
    if scope != ALL_MODES and not SCOPE_RE.match(scope):
        raise ApiError(400, "scope must be '*', 'mode' or a mode name")
    return scope


def saved_plan(mode):
    """[(cvar, arg)] to re-apply for `mode`: all-modes values, then that mode's, allowlisted and valid only."""
    cv = get_settings()["cvars"]
    merged = dict(cv.get(ALL_MODES, {}))
    if mode:
        merged.update(cv.get(mode, {}))
    plan = []
    for name in sorted(merged):
        spec = CVARS.get(name)
        if not spec or spec["type"] == "action":
            continue
        try:
            plan.append((name, coerce_cvar(spec, merged[name])))
        except ApiError:
            continue
    return plan


def reapply_saved(reason, user="system"):
    """Send every saved value for the current mode over RCON; audit the outcome."""
    mode = current_mode()
    plan = saved_plan(mode)
    done, err = [], None
    for name, arg in plan:
        try:
            rcon("%s %s" % (name, arg))
            done.append(name)
        except RconError as exc:
            err = str(exc)
            break
    if plan:
        audit(user, "reapply saved settings", err is None,
              "%s; mode %s; %d/%d sent%s" % (reason, mode or "-", len(done), len(plan), ("; " + err) if err else ""))
    _cache.pop("cvars", None)
    result = {"reason": reason, "mode": mode, "planned": [n for n, _ in plan], "applied": done,
              "error": err, "ts": int(time.time())}
    with _reapply_lock:
        _reapply["last"] = result
    return result


def _reapply_timer(reason):
    with _reapply_lock:
        _reapply["timer"] = None
    try:
        reapply_saved(reason)
    except Exception as exc:  # noqa: BLE001
        print("reapply failed: %r" % exc, flush=True)


def schedule_reapply(reason, delay=None):
    """Re-apply saved values after `delay` s (debounced) if auto-apply is on and anything is saved."""
    s = get_settings()
    if not s.get("auto_apply") or not any(s["cvars"].values()):
        return False
    with _reapply_lock:
        if _reapply["timer"] is not None:
            _reapply["timer"].cancel()
        t = threading.Timer(REAPPLY_DELAY if delay is None else delay, _reapply_timer, args=(reason,))
        t.daemon = True
        _reapply["timer"] = t
        t.start()
    return True


def note_map(map_name):
    """Track the live map; a new map or the server coming back (after a restart) triggers a reapply."""
    with _reapply_lock:
        prev, _reapply["map"] = _reapply["map"], map_name
    if map_name and map_name != prev:
        return schedule_reapply(("map change to " if prev else "server reachable on ") + map_name)
    return False


def settings_view():
    s = get_settings()
    with _reapply_lock:
        last, pending = _reapply["last"], _reapply["timer"] is not None
    return {"path": SETTINGS_FILE, "auto_apply": s["auto_apply"], "cvars": s["cvars"], "mode": current_mode(),
            "reapply_delay": REAPPLY_DELAY, "last_reapply": last, "reapply_pending": pending}


# ------------------------------------------------------------------ routes
ROUTES = {}


def route(method, path, role="viewer"):
    """Register a handler taking a request namespace and returning a JSON-able dict."""
    def deco(fn):
        ROUTES[(method, path)] = (role, fn)
        return fn
    return deco


def clean_text(value, limit=200):
    """Strip characters that could break out of an RCON argument."""
    text = re.sub(r'[;"\x00-\x1f\x7f]', " ", str(value or "")).strip()
    if not text:
        raise ApiError(400, "text is required")
    return text[:limit]


def int_arg(value, lo, hi, default):
    """Clamp an integer argument."""
    try:
        return max(lo, min(hi, int(value)))
    except (TypeError, ValueError):
        return default


# Read-only endpoints that are a single call.
SIMPLE_GETS = (
    ("/api/me", "viewer", lambda req: {"email": req.email, "role": req.role}),
    ("/api/state", "viewer", lambda req: server_state()),
    ("/api/maps/installed", "viewer", lambda req: maps_view()),
    ("/api/version", "viewer", lambda req: {"version": APP_VERSION, "build": APP_BUILD, "started": int(STARTED),
                                            "uptime_s": int(time.time() - STARTED)}),
    ("/api/cvars", "viewer", lambda req: cvars_view(req.q("fresh") == "1")),
    ("/api/settings", "viewer", lambda req: settings_view()),
    ("/api/cvar", "viewer", lambda req: read_discovered(req.q("name"))),
    ("/api/presets", "viewer", lambda req: presets_view(req.role)),
    ("/api/modes", "viewer", lambda req: modes_view()),
    ("/api/plugins", "viewer", lambda req: {"plugins": parse_plugins(rcon("css_plugins list"))}),
    ("/api/plugins/manage", "viewer", lambda req: plugin_entries(req.q("fresh") == "1")),
    ("/api/metrics", "viewer", lambda req: metrics_report(int_arg(req.q("hours", "24"), 1, 168, 24))),
    ("/api/bans", "viewer", lambda req: {"bans": list_bans(), "files": [
        os.path.join(CFG_DIR, "banned_user.cfg"), os.path.join(CFG_DIR, "banned_ip.cfg")]}),
    ("/api/admins", "admin", lambda req: admins_view()),
    ("/api/files", "admin", lambda req: list_text_files(req.q("dir", "cfg"))),
)
for _path, _role, _fn in SIMPLE_GETS:
    route("GET", _path, _role)(_fn)


@route("GET", "/api/maps")
def api_maps(req):
    try:
        current = server_state().get("map")
    except RconError:
        current = None
    workshop, seen = [], set()
    try:
        for mode in map_catalog()["modes"]:
            for m in mode["maps"]:
                if m["kind"] == "workshop" and m["workshop_id"] not in seen:
                    seen.add(m["workshop_id"])
                    workshop.append({"entry": m["entry"], "name": m["name"], "workshop_id": m["workshop_id"]})
    except Exception:  # noqa: BLE001
        pass
    return {"maps": cached("maps", 45, list_maps), "workshop": workshop, "current": current}


def modes_view():
    """GET /api/modes: switchable modes, the current one, and each mode's map group summary."""
    modes = cached("modes", 60, list_modes)
    info = {}
    for m in modes:
        c = catalog_mode(m)
        if c:
            d = c["default_map"]
            info[m] = {"name": c["name"], "gmm": c["gmm"], "groups": c["groups"], "count": len(c["maps"]),
                       "default_map": d["name"] if d else None, "default_workshop_id": d["workshop_id"] if d else None}
    return {"modes": modes, "current": current_mode(), "maps": info}


@route("GET", "/api/moderation")
def api_moderation(req):
    return {"blacklist": load_blacklist(), "operator_allowed": sorted(OPERATOR_ALLOWED),
            "operator_prefixes": list(OPERATOR_PREFIXES), "admin_only": sorted(ADMIN_ONLY)}


@route("GET", "/api/audit")
def api_audit(req):
    n = int_arg(req.q("n", "60"), 1, 1000, 60)
    lines = []
    if os.path.exists(AUDIT_FILE):
        with open(AUDIT_FILE, encoding="utf-8") as f:
            lines = f.readlines()[-n:]
    return {"entries": [json.loads(x) for x in lines if x.strip()]}


@route("GET", "/api/file", "admin")
def api_file(req):
    path = req.q("path", "")
    return {"path": path, "content": read_text(resolve_text_file(path)), "redacted_marker": REDACTED}


@route("POST", "/api/cmd", "operator")
def api_cmd(req):
    cmd = str(req.body.get("cmd") or "").strip()
    if not cmd or len(cmd) > 500:
        raise ApiError(400, "bad command")
    return {"output": run_cmd(req, cmd)}


@route("POST", "/api/map", "operator")
def api_map(req):
    return change_map(req, req.body.get("map"))


def change_map(req, target):
    """changelevel to a known stock map, or host_workshop_map <id> for a workshop entry; audited, and saved
    settings are re-applied afterwards."""
    cmd, m = map_command(target)
    out = _send_map_command(req, cmd)
    schedule_reapply(cmd)
    return {"ok": True, "output": out, "map": m["name"], "command": cmd, "workshop_id": m["workshop_id"]}


def _send_map_command(req, cmd, detail=""):
    try:
        out = rcon(cmd)
    except RconError as exc:
        audit(req.email, cmd, False, str(exc))
        raise
    audit(req.email, cmd, True, detail)
    _cache.pop("state", None)
    return out


@route("POST", "/api/mode", "operator")
def api_mode(req):
    return switch_mode(req, req.body.get("mode"), bool(req.body.get("restart")))


GMM_FAILED_RE = re.compile(r"unknown command|can't find mode|cannot find", re.I)
GMM_MODE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ()_.\-]{0,63}$")


def mode_switch_plan(target, mode, current):
    """How to switch to console mode `target` given its catalog entry and the live map.
    Returns {"via", "first", "map_cmd", "map", "reason"}: `first` is sent first; `map_cmd` (if any) after it."""
    maps = (mode or {}).get("maps") or []
    exec_cmd = "exec " + target + ".cfg"
    if current and any(map_matches(current, m) for m in maps):
        return {"via": "cfg", "first": exec_cmd, "map_cmd": None, "map": None,
                "reason": "current map %s is in the mode's map group" % current}
    default = (mode or {}).get("default_map")
    if not default:
        return {"via": "cfg", "first": exec_cmd, "map_cmd": None, "map": None,
                "reason": "no map group found for this mode"}
    if default["kind"] == "workshop":
        map_cmd = "host_workshop_map " + default["workshop_id"]
    else:
        map_cmd = "changelevel " + default["name"]
    gmm = (mode or {}).get("gmm")
    if MODE_SWITCH_GMM and gmm:
        # GameModeManager's css_mode runs the mode cfg and loads its default map itself (after Maps.Delay);
        # sending our own map command too would load the map twice. A config basename avoids odd characters.
        arg = '"%s"' % gmm if GMM_MODE_NAME_RE.match(gmm) else os.path.splitext(mode["cfg"])[0]
        return {"via": "gmm", "first": "css_mode " + arg, "map_cmd": None, "map": default, "fallback": [exec_cmd, map_cmd],
                "reason": "GameModeManager mode %s" % gmm}
    return {"via": "cfg", "first": exec_cmd, "map_cmd": map_cmd, "map": default, "reason": "map from the mode's group"}


def switch_mode(req, target, restart):
    """Switch to a known mode: apply its cfg and load a map from its group (GameModeManager's css_mode when it
    knows the mode, else exec <mode>.cfg + changelevel/host_workshop_map). If the live map is already in the
    mode's group the map is kept and `restart` restarts the round as before. Commands go one per RCON call."""
    target = str(target or "").strip()
    if target not in set(cached("modes", 60, list_modes)):
        raise ApiError(400, "unknown mode")
    try:
        current = server_state().get("map")
    except RconError:
        current = None
    plan = mode_switch_plan(target, catalog_mode(target), current)
    sent = [plan["first"]]
    try:
        out = rcon(plan["first"])
    except RconError as exc:
        audit(req.email, "mode " + target, False, "%s: %s" % (plan["first"], exc))
        raise
    if plan["via"] == "gmm" and GMM_FAILED_RE.search(out or ""):
        # GameModeManager isn't loaded or doesn't know the mode: do it ourselves.
        audit(req.email, "mode " + target, False, "%s: %s" % (plan["first"], (out or "").strip()[:120]))
        plan.update(via="cfg", first=plan["fallback"][0], map_cmd=plan["fallback"][1],
                    reason="GameModeManager did not take css_mode; exec + map command instead")
        sent.append(plan["first"])
        try:
            out += "\n" + rcon(plan["first"])
        except RconError as exc:
            audit(req.email, "mode " + target, False, "%s: %s" % (plan["first"], exc))
            raise
    set_mode(target)
    m = plan["map"]
    audit(req.email, "mode " + target, True, "%s; %s%s" % (plan["first"], plan["reason"],
                                                          ("; map " + m["name"]) if m else ""))
    _cache.pop("cvars", None)
    _cache.pop("state", None)
    if plan["map_cmd"]:
        sent.append(plan["map_cmd"])
        out += "\n" + _send_map_command(req, plan["map_cmd"], "mode " + target)
    schedule_reapply("mode " + target)
    restarted = False
    if restart and m is None:
        rs = try_rcon("mp_restartgame 1")
        sent.append("mp_restartgame 1")
        out += "\n" + rs
        restarted = not rs.startswith("(rcon unavailable")
        audit(req.email, "mp_restartgame 1", restarted, "after mode " + target)
    return {"ok": True, "output": out, "mode": target, "restarted": restarted, "via": plan["via"],
            "commands": sent, "map": m["name"] if m else None, "workshop_id": m["workshop_id"] if m else None,
            "map_changed": m is not None, "reason": plan["reason"]}


@route("POST", "/api/cvars", "operator")
def api_cvars_post(req):
    return apply_cvars(req, req.body.get("set"), bool(req.body.get("persist")), req.body.get("scope"))


@route("POST", "/api/settings", "operator")
def api_settings_post(req):
    """{"forget": {"scope": "*", "names": [..]}} | {"reapply": true} | {"auto_apply": bool} (owner)."""
    b, out = req.body, {}
    if "auto_apply" in b:
        if req.role != "admin":
            raise ApiError(403, "only the owner can change auto-apply")
        on = bool(b.get("auto_apply"))
        update_settings(lambda d: d.update(auto_apply=on))
        audit(req.email, "settings auto_apply %s" % ("on" if on else "off"), True)
    if isinstance(b.get("forget"), dict):
        scope = settings_scope(b["forget"].get("scope"))
        names = [str(n) for n in (b["forget"].get("names") or []) if isinstance(n, str)][:200]

        def drop(d):
            vals = d["cvars"].get(scope, {})
            for n in names or list(vals):
                vals.pop(n, None)
            if not vals:
                d["cvars"].pop(scope, None)
        update_settings(drop)
        audit(req.email, "settings forget", True, "%s: %s" % (scope, ", ".join(names) or "all"))
    if b.get("reapply"):
        out["reapply"] = reapply_saved("manual", req.email)
    view = settings_view()
    view.update(out, ok=True)
    return view


@route("POST", "/api/moderation", "admin")
def api_moderation_post(req):
    terms = load_blacklist()
    add = [str(x).strip().lower() for x in (req.body.get("add") or []) if str(x).strip()]
    remove = [str(x).strip().lower() for x in (req.body.get("remove") or []) if str(x).strip()]
    terms += [t for t in dict.fromkeys(add) if t not in terms]
    terms = [t for t in terms if t not in remove]
    save_blacklist(terms)
    audit(req.email, "moderation update", True, "+%d -%d" % (len(add), len(remove)))
    return {"ok": True, "blacklist": terms}


@route("POST", "/api/addmap", "operator")
def api_addmap(req):
    raw = str(req.body.get("map") or "").strip()
    if not raw or len(raw) > 80:
        raise ApiError(400, "bad map")
    if raw.isdigit():
        out = rcon("host_workshop_map " + raw)
        audit(req.email, "workshop map " + raw, True)
        return {"ok": True, "workshop": True, "output": out,
                "note": "Workshop map requested; the server downloads it (needs a Steam Web API key / authkey)."}
    name = re.sub(r"[^A-Za-z0-9_\-]", "", raw)
    if not name:
        raise ApiError(400, "bad map name")
    extra = load_favs()
    if name not in extra:
        with open(FAV_FILE, "w", encoding="utf-8") as f:
            json.dump(sorted(set(extra + [name])), f, indent=2)
        _cache.pop("maps", None)
        _cache.pop("mapcat", None)
    audit(req.email, "add map " + name, True)
    return {"ok": True, "map": name, "note": "added to list; it must exist on disk to load"}


@route("POST", "/api/maps/upload", "operator")
def api_maps_upload(req):
    fn = os.path.basename(str(req.body.get("filename") or "").replace("\\", "/"))
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_\-.]{0,63}\.(vpk|bsp)", fn, re.I):
        raise ApiError(400, "filename must be letters/digits/_-. and end in .vpk or .bsp")
    data = decode_b64(req.body.get("data_b64"), MAX_UPLOAD)
    magic = {".vpk": b"\x34\x12\xaa\x55", ".bsp": b"VBSP"}[os.path.splitext(fn)[1].lower()]
    if not data.startswith(magic):
        raise ApiError(400, "file content does not look like a %s" % os.path.splitext(fn)[1])
    dst = safe_path(MAPS_DIR, fn)
    if os.path.exists(dst) and not req.body.get("overwrite"):
        raise ApiError(409, "%s already exists; tick overwrite to replace it" % fn)
    write_bytes(dst, data)
    _cache.pop("maps", None)
    _cache.pop("mapcat", None)
    audit(req.email, "upload map " + fn, True, "%d bytes" % len(data))
    return {"ok": True, "path": dst, "size": len(data), "map": os.path.splitext(fn)[0]}


CONTROL_FIXED = {"warmup_end": "mp_warmup_end", "pause": "mp_pause_match", "unpause": "mp_unpause_match",
                 "scramble": "mp_scrambleteams", "swap": "mp_swapteams"}


@route("POST", "/api/control", "operator")
def api_control(req):
    b, action = req.body, str(req.body.get("action") or "")
    if action in CONTROL_FIXED:
        return {"ok": True, "output": run_cmd(req, CONTROL_FIXED[action])}
    if action == "restart":
        return {"ok": True, "output": run_cmd(req, "mp_restartgame %d" % int_arg(b.get("seconds"), 1, 60, 3))}
    if action == "say":
        return {"ok": True, "output": run_cmd(req, "say " + clean_text(b.get("text")))}
    if action == "kick":
        target = str(b.get("target") or "").strip()
        if not (STEAMID_RE.match(target) or USERID_RE.match(target)):
            raise ApiError(400, "kick target must be a userid or SteamID")
        reason = clean_text(b.get("reason"), 80) if b.get("reason") else ""
        return {"ok": True, "output": run_cmd(req, ("kickid %s %s" % (target.lstrip("#"), reason)).strip())}
    if action in ("ban", "unban"):
        return ban_change(req, "add" if action == "ban" else "remove", b.get("target"),
                          int_arg(b.get("minutes"), 0, 525600, 0))
    raise ApiError(400, "unknown action")


# ------------------------------------------------------------------ command presets
# Each preset is a typed form for one real command. Params are validated here, never pasted
# raw, so the free-form console's operator allowlist is not needed for them (except where noted).
# param: (name, type, label, extra) with type int|text|userid|target|map|mode|bool|workshop.
def _p(name, ptype, label, **extra):
    return dict(extra, name=name, type=ptype, label=label)


PRESETS = (
    # group, id, label, role, params, command preview, help
    ("Map", "map_change", "Change map", "operator", (_p("map", "map", "Map"),), "changelevel {map}",
     "Moves everyone to the map (workshop entries use host_workshop_map <id>). Saved settings are re-applied "
     "afterwards."),
    ("Map", "map_workshop", "Load workshop map", "operator", (_p("id", "workshop", "Workshop ID"),),
     "host_workshop_map {id}", "Server downloads the map and switches (needs a Steam Web API key)."),
    ("Mode", "mode_switch", "Switch game mode", "operator",
     (_p("mode", "mode", "Mode"), _p("restart", "bool", "Restart the round if the map stays", default=True)),
     "exec {mode}.cfg + a map from its group",
     "Same as a tile on the Modes tab: GameModeManager modes use css_mode (cfg + default map); others exec the cfg "
     "and load the group's first map. The map is kept if it is already in the mode's group."),
    ("Restart", "restart_round", "Restart round / match", "operator",
     (_p("seconds", "int", "Delay (s)", min=1, max=60, default=3),), "mp_restartgame {seconds}",
     "Resets scores and money after the delay."),
    ("Restart", "restart_warmup", "Back to warmup", "operator", (), "mp_warmup_start", "Restarts the warmup period."),
    ("Warmup", "warmup_end", "End warmup", "operator", (), "mp_warmup_end", "Starts the match now."),
    ("Warmup", "warmup_start", "Start warmup", "operator", (), "mp_warmup_start", ""),
    ("Warmup", "warmup_hold", "Hold warmup", "operator", (), "mp_warmup_pausetimer 1",
     "Keeps warmup running until someone ends it."),
    ("Warmup", "warmup_release", "Resume warmup timer", "operator", (), "mp_warmup_pausetimer 0", ""),
    ("Warmup", "warmup_time", "Set warmup length", "operator",
     (_p("seconds", "int", "Seconds", min=0, max=3600, default=60),), "mp_warmuptime {seconds}", ""),
    ("Match", "pause", "Pause match", "operator", (), "mp_pause_match", "Pauses at the next freeze time."),
    ("Match", "unpause", "Unpause match", "operator", (), "mp_unpause_match", ""),
    ("Match", "scramble", "Scramble teams", "operator", (), "mp_scrambleteams", ""),
    ("Match", "swap", "Swap teams", "operator", (), "mp_swapteams", ""),
    ("Match", "say", "Broadcast message", "operator", (_p("text", "text", "Message"),), "say {text}", ""),
    ("Players", "kick", "Kick player", "operator",
     (_p("target", "userid", "Userid (#) or SteamID"), _p("reason", "text", "Reason", optional=True)),
     "kickid {target} {reason}", "Userids are in the Players tab."),
    ("Players", "ban", "Ban SteamID / IP", "operator",
     (_p("target", "target", "SteamID or IPv4"), _p("minutes", "int", "Minutes (0 = permanent)", min=0, max=525600,
                                                      default=60)),
     "banid {minutes} {target} ; writeid", "IPs use addip/writeip (owner only)."),
    ("Players", "unban", "Unban SteamID / IP", "admin", (_p("target", "target", "SteamID or IPv4"),),
     "removeid {target} ; writeid", ""),
    ("Bots", "bot_add_t", "Add T bot", "operator", (), "bot_add_t", ""),
    ("Bots", "bot_add_ct", "Add CT bot", "operator", (), "bot_add_ct", ""),
    ("Bots", "bot_kick", "Kick all bots", "operator", (), "bot_kick", ""),
    ("Bots", "bot_quota", "Set bot count", "operator", (_p("n", "int", "Bots", min=0, max=64, default=10),),
     "bot_quota {n}", ""),
    ("Info", "status", "Status", "operator", (), "status", ""),
    ("Info", "plugins", "CSS plugins", "operator", (), "css_plugins list", ""),
    ("Info", "maps", "Installed maps", "operator", (), "maps *", ""),
    ("Info", "meta_list", "Metamod plugins", "admin", (), "meta list", ""),
)
PRESET_BY_ID = {p[1]: p for p in PRESETS}


def presets_view(role):
    rank = ROLE_RANK.get(role, 0)
    return {"presets": [{"group": g, "id": i, "label": lab, "role": r, "params": list(ps), "command": cmd, "help": hlp,
                         "allowed": rank >= ROLE_RANK[r]}
                        for g, i, lab, r, ps, cmd, hlp in PRESETS]}


def preset_args(params, raw):
    """Validate preset arguments by type; returns {name: clean value}."""
    raw = raw if isinstance(raw, dict) else {}
    out = {}
    for p in params:
        name, ptype, val = p["name"], p["type"], raw.get(p["name"], p.get("default"))
        blank = val is None or str(val).strip() == ""
        if blank and p.get("optional"):
            out[name] = ""
            continue
        if blank and ptype != "bool":
            raise ApiError(400, "%s is required" % p["label"])
        if ptype == "int":
            try:
                num = int(str(val).strip())
            except ValueError:
                raise ApiError(400, "%s must be a whole number" % p["label"]) from None
            if not p["min"] <= num <= p["max"]:
                raise ApiError(400, "%s must be between %d and %d" % (p["label"], p["min"], p["max"]))
            out[name] = num
        elif ptype == "bool":
            out[name] = val in (True, 1, "1", "true", "on", "yes")
        elif ptype == "text":
            out[name] = clean_text(val, 200)
        elif ptype == "userid":
            v = str(val).strip()
            if not (STEAMID_RE.match(v) or USERID_RE.match(v)):
                raise ApiError(400, "%s must be a userid (#12) or SteamID" % p["label"])
            out[name] = v.lstrip("#")
        elif ptype == "target":
            out[name] = ban_target(val)[1]
        elif ptype == "workshop":
            v = str(val).strip()
            if not re.fullmatch(r"\d{1,20}", v):
                raise ApiError(400, "workshop IDs are digits only")
            out[name] = v
        elif ptype in ("map", "mode"):
            out[name] = str(val).strip()  # checked against the live lists by change_map / switch_mode
        else:
            raise ApiError(500, "bad preset definition")
    return out


def run_preset(req, preset_id, raw_args):
    """Run one preset for the user; returns {ok, preset, command, output}."""
    p = PRESET_BY_ID.get(str(preset_id or ""))
    if not p:
        raise ApiError(404, "unknown preset")
    _, pid, label, role, params, _, _ = p
    if ROLE_RANK.get(req.role, 0) < ROLE_RANK[role]:
        raise ApiError(403, "%s is restricted to the %s" % (label, "owner" if role == "admin" else role + "s"))
    a = preset_args(params, raw_args)
    if pid == "map_change":
        r = change_map(req, a["map"])
        return {"ok": True, "preset": pid, "command": r["command"], "output": r["output"]}
    if pid == "mode_switch":
        r = switch_mode(req, a["mode"], a["restart"])
        return {"ok": True, "preset": pid, "command": " ; ".join(r["commands"]), "output": r["output"]}
    if pid in ("ban", "unban"):
        r = ban_change(req, "add" if pid == "ban" else "remove", a["target"], a.get("minutes", 0))
        return {"ok": True, "preset": pid, "command": pid + " " + a["target"], "output": r["output"]}
    if pid == "map_workshop":
        cmd = "host_workshop_map " + a["id"]  # not in the operator allowlist; validated digits only
        ok, reason = policy_check(cmd, "admin")  # still apply the blocked-word list
        if not ok:
            raise ApiError(403, reason, blocked=True)
        try:
            out = rcon(cmd)
        except RconError as exc:
            audit(req.email, cmd, False, str(exc))
            raise
        audit(req.email, cmd, True, "preset")
        schedule_reapply("workshop map " + a["id"])
        return {"ok": True, "preset": pid, "command": cmd, "output": out}
    cmd = {
        "restart_round": lambda: "mp_restartgame %d" % a["seconds"],
        "warmup_time": lambda: "mp_warmuptime %d" % a["seconds"],
        "say": lambda: "say " + a["text"],
        "kick": lambda: ("kickid %s %s" % (a["target"], a["reason"])).strip(),
        "bot_quota": lambda: "bot_quota %d" % a["n"],
    }.get(pid, lambda: p[5])()
    return {"ok": True, "preset": pid, "command": cmd, "output": run_cmd(req, cmd)}


@route("POST", "/api/preset", "operator")
def api_preset(req):
    return run_preset(req, req.body.get("id"), req.body.get("args"))


@route("POST", "/api/bans", "operator")
def api_bans_post(req):
    action = str(req.body.get("action") or "")
    if action not in ("add", "remove"):
        raise ApiError(400, "action must be add or remove")
    return ban_change(req, action, req.body.get("id"), int_arg(req.body.get("minutes"), 0, 525600, 0))


@route("POST", "/api/admins", "admin")
def api_admins_post(req):
    action = str(req.body.get("action") or "")
    sid = str(req.body.get("steamid") or "").strip()
    if action not in ("add", "remove") or not STEAMID64_RE.match(sid):
        raise ApiError(400, "need action add|remove and a 64-bit SteamID (7656119...)")
    group = norm_group(req.body.get("group")) if (action == "add" or req.body.get("group")) else None
    name = str(req.body.get("name") or "").strip()
    if name and not SAFE_NAME_RE.match(name):
        raise ApiError(400, "bad display name")
    with _files_lock:
        path, existed, data = load_admins()
        key = change_admin(data, action, sid, group, name)
        bak = backup_file(path)
        write_bytes(path, (json.dumps(data, indent=2) + "\n").encode())
    audit(req.email, "admins %s %s %s" % (action, sid, group or "*"), True, path)
    view = admins_view()
    view.update(ok=True, key=key, created=not existed, backup=bak,
                note="CounterStrikeSharp reads admins on map change; change map or restart to apply.")
    return view


@route("POST", "/api/plugins/action", "admin")
def api_plugins_action(req):
    b, action = req.body, str(req.body.get("action") or "")
    name, out = str(b.get("name") or ""), ""
    if action == "upload":
        result = install_plugin_zip(decode_b64(b.get("zip_b64"), MAX_UPLOAD), name, bool(b.get("overwrite")))
        out = try_rcon("css_plugins list")
    elif action == "enable":
        move_plugin(name, True)
        result, out = {"enabled": name}, try_rcon("css_plugins load " + name)
    elif action == "disable":
        out = try_rcon("css_plugins unload " + name) if plugin_path(name, True) else ""
        move_plugin(name, False)
        result = {"disabled": name}
    elif action == "load":
        # kus per-mode plugins: load from plugins/disabled/ for this map only (nothing is moved).
        rel = plugin_dll(name)
        result, out = {"loaded": rel}, rcon('css_plugins load "%s"' % rel)
    elif action == "unload":
        live = str(b.get("loaded_name") or "")
        if live not in {x["name"] for x in parse_plugins(rcon("css_plugins list"))}:
            raise ApiError(404, "that plugin is not loaded")
        result, out = {"unloaded": live}, rcon('css_plugins unload "%s"' % clean_text(live, 100))
    elif action == "toggle":
        f = str(b.get("file") or "")
        if f not in {t["file"] for t in cfg_catalog()["toggles"]}:
            raise ApiError(400, "not a cfg/settings toggle")
        result, out = {"executed": f}, rcon("exec " + f)
    elif action == "delete":
        active = plugin_path(name, True)
        src = active or plugin_path(name, False)
        if not src:
            raise ApiError(404, "plugin not found")
        out = try_rcon("css_plugins unload " + name) if active else ""
        assert_writable(src)
        os.makedirs(TRASH_DIR, exist_ok=True)
        dst = os.path.join(TRASH_DIR, "%s.%d" % (name, int(time.time())))
        shutil.move(src, dst)
        result = {"trashed": dst}
    else:
        raise ApiError(400, "action must be enable, disable, load, unload, toggle, delete or upload")
    what = name or str(b.get("file") or b.get("loaded_name") or "")[:100] or "(zip)"
    audit(req.email, "plugin %s %s" % (action, what), True, json.dumps(result)[:200])
    return dict(result, ok=True, output=out)


@route("POST", "/api/file", "admin")
def api_file_post(req):
    path = str(req.body.get("path") or "")
    bak = save_text(resolve_text_file(path), req.body.get("content"))
    audit(req.email, "edit file " + path, True, "backup " + (bak or "none (new file)"))
    return {"ok": True, "path": path, "backup": bak}


# ------------------------------------------------------------------ http
class Handler(BaseHTTPRequestHandler):
    server_version = "cs2-console/3.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body=b"", ctype="application/json", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _json(self, code, obj, extra=None):
        self._send(code, json.dumps(obj).encode(), "application/json", extra)

    def _cookies(self):
        out = {}
        for part in (self.headers.get("Cookie") or "").split(";"):
            if "=" in part:
                k, v = part.strip().split("=", 1)
                out[k] = v
        return out

    def _body(self, path):
        """Read and parse the JSON body with a size cap (larger for upload endpoints)."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ApiError(400, "bad Content-Length") from None
        limit = MAX_UPLOAD_BODY if path in ("/api/maps/upload", "/api/plugins/action") else MAX_JSON
        if length > limit:
            self.close_connection = True
            raise ApiError(413, "request body too large")
        try:
            payload = json.loads((self.rfile.read(length) if length else b"{}").decode() or "{}")
        except ValueError:
            raise ApiError(400, "bad json") from None
        if not isinstance(payload, dict):
            raise ApiError(400, "json body must be an object")
        return payload

    def current_user(self):
        users = load_users()
        if TRUST_CF:
            email = (self.headers.get(CF_EMAIL_HEADER) or "").strip().lower()
            if email and email in users:
                return email
        tok = self._cookies().get("sid")
        email = read_session(tok) if tok else None
        return email if email and email in users else None

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def _dispatch(self, method):
        url = urlsplit(self.path)
        try:
            self._handle(method, url.path, url.query)
        except ApiError as exc:
            if method == "POST":
                self.close_connection = True  # body may be unread; don't reuse the socket
            self._json(exc.code, exc.body)
        except RconError as exc:
            self._json(502, {"error": str(exc)})
        except OSError as exc:
            self._json(500, {"error": "filesystem error: %s" % (exc.strerror or exc.__class__.__name__)})
        except Exception as exc:  # noqa: BLE001
            print("internal error on %s %s: %r" % (method, url.path, exc), flush=True)
            self._json(500, {"error": "internal error"})

    def _handle(self, method, path, query):
        if method == "GET" and path in ("/", "/index.html"):
            with open(INDEX_FILE, "rb") as f:
                return self._send(200, f.read(), "text/html; charset=utf-8")
        if method == "GET" and path == "/healthz":
            return self._json(200, {"ok": True, "rcon": RCON.info()})
        if method == "POST" and path in ("/login", "/logout"):
            return self._login(path)
        email = self.current_user()
        if not email:
            raise ApiError(401, "unauthorized")
        entry = ROUTES.get((method, path))
        if not entry:
            raise ApiError(404, "not found")
        role = load_users().get(email, {}).get("role", "viewer")
        if method == "POST" and role not in ("admin", "operator"):
            raise ApiError(403, "read-only account")
        if ROLE_RANK.get(role, 0) < ROLE_RANK[entry[0]]:
            raise ApiError(403, "%s only" % ("owner" if entry[0] == "admin" else entry[0]))
        qs = parse_qs(query)
        req = SimpleNamespace(email=email, role=role, body=self._body(path) if method == "POST" else {},
                              q=lambda k, d=None: (qs.get(k) or [d])[0])
        return self._json(200, entry[1](req))

    def _login(self, path):
        if path == "/logout":
            return self._json(200, {"ok": True}, {"Set-Cookie": "sid=; HttpOnly; SameSite=Lax; Max-Age=0; Path=/"})
        payload = self._body(path)
        email = str(payload.get("email") or "").strip().lower()
        u = load_users().get(email)
        if not u or not check_pw(str(payload.get("password") or ""), u.get("pw", "")):
            time.sleep(0.35)
            raise ApiError(401, "invalid credentials")
        return self._json(200, {"ok": True, "email": email},
                          {"Set-Cookie": "sid=%s; HttpOnly; SameSite=Lax; Max-Age=%d; Path=/" % (make_session(email), SESSION_TTL)})


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


if __name__ == "__main__":
    bootstrap()
    threading.Thread(target=metrics_loop, name="metrics", daemon=True).start()
    print("cs2-console on %s:%d -> rcon %s:%d, csgo %s" % (BIND, PORT, RCON_HOST, RCON_PORT, CSGO_DIR), flush=True)
    Server((BIND, PORT), Handler).serve_forever()

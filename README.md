# CS2 Server Console

A single-binary web console for a **Counter-Strike 2 dedicated server**. One small Python
process gives you live console access, RCON, map and mode switching, plugin management,
config editing, admin/ban management and player metrics - in a dark, tabbed UI.

No frameworks, no database, no external CDNs: one `app.py` (standard library only) plus one
`index.html`, packaged as a ~50 MB container.

## Features

**Dashboard** - server name, current map, mode, players, uptime, plus SVG charts of players
over time and cumulative player-hours.

**Console** - persistent RCON connection, command history (up arrow), `/` to focus the input,
output with secrets masked, and an audit trail of who ran what. Grouped command presets
(map change, workshop map, mode switch, restart, warmup, pause/scramble/swap, kick/ban/unban,
bots, info) each map to the real command shown on hover, take validated arguments and respect
roles; free-form RCON stays available.

**Players** - live list with ping, SteamID, copy-STEAMID, kick and ban (60 min to
permanent) straight from the row. CS2's `status` has no SteamID column, so SteamIDs come
from the server's console log (see *SteamIDs in the Players tab*); without it rows show
*unknown* and only kick is offered.

**Settings** - grouped live ConVar editor (warmup, round, buy and freeze timers, match
length, overtime, team balance, bots, economy, respawn, movement, voice, plus owner-only
network/GOTV/RCON-protection groups) read from the running server and applied with an
allowlist so nothing dangerous can be written. Filter by Gameplay / Warmup / Network / RCON.
Each setting shows which mode cfgs set it (so you know what a map start will overwrite), and
every other ConVar set in `cfg/` (server.cfg, kus mode cfgs, `cfg/settings/*.cfg` toggles)
is listed read-only with its per-mode values and a live read button. Tick **save** when applying and the values are
stored in `DATA_DIR/settings.json` (for all modes or just the current one) and sent again after
a map change, mode switch or server restart.

**Modes** - one tile per mode cfg. Switching applies the mode's cfg **and** loads a map from
the mode's map group (see *Modes and map groups*); if the current map is already in that group
the map stays and the round can be restarted instead.

**Maps** - maps grouped by mode from the server's map groups (`gamemodes_server.txt`), each with
its name and, for workshop maps, the workshop ID; *Change to* runs `changelevel <map>` for stock
maps and `host_workshop_map <id>` for workshop maps. Map files on disk and names you added are
listed under *Installed files*. Non-playable files (`*_vanity`, `workshop_preview_*`,
`lobby_mapveto`, `graphics_settings`) are hidden everywhere maps are listed. Three documented
ways to add more (installed, Steam Workshop ID, direct `.vpk`/`.bsp` upload).

**Mods / plugins** - list CounterStrikeSharp plugins with their live load state from
`css_plugins list`, understand the kus/cs2-modded-server layout (`plugins/` loads on every map,
`plugins/disabled/` is loaded per mode or by `cfg/settings/enable_*.cfg` toggles, shown per
plugin with the current mode highlighted), load/unload on the running server without moving
files, run toggles, enable or disable (move) them, delete to a trash folder, upload a plugin
`.zip` (traversal-safe extraction). Refresh re-reads disk, cfgs and the live state; actions
re-check the state a few times because CSS applies them on a later server frame.

**Config editor** - browse and edit files under `cfg/` and the CounterStrikeSharp configs,
with a timestamped backup written before every save.

**Admins & bans** - manage SimpleAdmin/SourceMod admins by SteamID64, list and add bans,
remove them by SteamID.

**Roles & moderation** - `admin`, `operator` and `viewer` roles, an operator command
allowlist, and a configurable blocked-term list checked against every command (short terms
match whole words, longer terms match anywhere, leet digits are folded).

## Requirements

- A running CS2 dedicated server with RCON enabled (`+rcon_password ...`).
- Docker, or any host with Python 3.10+.
- The server's `csgo` directory mounted into the container if you want the map, plugin and
  config features. Read-only is enough for a console-only deployment.

## Quick start

```bash
docker run -d --name cs2-console --restart unless-stopped \
  -p 8088:8088 \
  -e RCON_HOST=127.0.0.1 -e RCON_PORT=27015 -e RCON_PASSWORD=your_rcon_password \
  -e ADMIN_EMAIL=you -e ADMIN_PASSWORD='a-strong-password' \
  -e SESSION_SECRET="$(openssl rand -hex 32)" \
  -v /srv/cs2-console:/data \
  -v /srv/cs2/game/csgo:/csgo \
  ghcr.io/ar-nadeem/cs2-server-console:latest
```

Open `http://localhost:8088` and sign in with the admin credentials you passed. If
`ADMIN_EMAIL`/`ADMIN_PASSWORD` are unset, no account is created and you must add one to
`data/users.json` yourself (see *Accounts and roles*).

### docker compose

```bash
cp .env.example .env      # then edit it
docker compose up -d
```

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `RCON_HOST` | `127.0.0.1` | Host of the CS2 server's RCON listener |
| `RCON_PORT` | `27015` | CS2 RCON port |
| `RCON_PASSWORD` | - | `rcon_password` of your server (required) |
| `ADMIN_EMAIL` | - | Username of the first admin, created on first start |
| `ADMIN_PASSWORD` | - | Password for that admin |
| `SESSION_SECRET` | random | Cookie signing key; set it so sessions survive restarts |
| `PORT` / `BIND` | `8088` / `0.0.0.0` | Where the web UI listens |
| `DATA_DIR` | `/data` | Users, audit log, metrics, saved settings, backups, trash, blacklist |
| `CSGO_DIR` | `/csgo` | The server's `csgo` directory (maps, cfg, addons) |
| `TRUST_CF_ACCESS` | `0` | Set to `1` behind Cloudflare Access to trust its identity header |
| `MAPGROUPS_FILE` | auto | Map group file; unset = GameModeManager's `MapGroupFile` (relative to `CSGO_DIR`), else `$CSGO_DIR/gamemodes_server.txt` |
| `GMM_CONFIG` | auto | GameModeManager config; unset = `$CSGO_DIR/addons/counterstrikesharp/configs/plugins/GameModeManager/GameModeManager.json` |
| `MAP_HIDE` | `*_vanity,workshop_preview_*,lobby_mapveto,graphics_settings` | Comma-separated, case-insensitive globs on map names that are never listed or loaded |
| `MODE_SWITCH_GMM` | `1` | `1`: switch modes GameModeManager knows with `css_mode "<name>"`; `0`: always `exec <mode>.cfg` + a map command from the console |
| `CONSOLE_LOG` | auto | CS2 console log to read SteamIDs from; unset = first of `/cs2log/qconsole.log`, `$CSGO_DIR/qconsole.log`, `$CSGO_DIR/console.log` |

### Volumes

| Mount | Needed for |
| --- | --- |
| `/data` | accounts, audit log, metrics, config backups, plugin trash |
| `/csgo` | map list, modes, plugins, config editor, admin and ban files (read-write) |
| `/cs2log/qconsole.log` | optional, read-only: SteamIDs in the Players tab |

Mounting `/csgo` read-only still works - the write features (config editor, plugin
management, uploads) return an error instead of touching anything.

## SteamIDs in the Players tab

CS2's `status` output lists players without SteamIDs, and CounterStrikeSharp is not
usable on every CS2 build, so the console reads them from the game server's own console log.
When a player joins, the server prints:

```
SV:  "Rev<0><[U:1:365848204]><>" STEAM USERID validated
```

The console tails that file (only new bytes on each refresh), keeps a name -> SteamID map and
joins it to the `status` rows by exact player name. `[U:1:n]` is converted to SteamID64
(`76561197960265728 + n`, here `76561198326113932`); that ID is shown, copyable, and enables
the per-row **Ban** button. Kick still uses the userid.

It never guesses. A row stays *unknown* (kick only, ban from **Admins & Bans**) when:
the log is missing or unreadable, the player renamed and no rename line was logged, two
connected players share a name, or two different accounts were validated under that name.
If the server also writes Source log lines (`log on`), `"..." changed name to "..."` and
`"..." disconnected` lines are used to follow renames and drop players who left. Names that
have been gone from `status` for 3 minutes are forgotten. If the log is truncated or replaced
(server restart), the map starts over. On first open only the last 4 MB is read.

### 1. Start the server with `-condebug`

Add `-condebug` to the CS2 server's launch arguments, next to the existing ones, e.g.

```
./game/bin/linuxsteamrt64/cs2 -dedicated -condebug +map de_dust2 ...
```

With kus/cs2-modded-server, add it wherever you already pass extra launch arguments to `cs2`
(your start command, service unit or container command). The console needs no changes to the
kus scripts. Restart the server, join once, and check that the log exists and has the line:

```bash
find /srv/cs2/game -maxdepth 3 \( -name qconsole.log -o -name console.log \)
grep 'STEAM USERID validated' /srv/cs2/game/csgo/qconsole.log | tail -n 3
```

### 2. Mount the log read-only into the console

`docker run`: add

```bash
  -v /srv/cs2/game/csgo/qconsole.log:/cs2log/qconsole.log:ro \
```

`docker-compose.yml`: add under `volumes:`

```yaml
      - /srv/cs2/game/csgo/qconsole.log:/cs2log/qconsole.log:ro
```

Use the path `find` printed on the host side. The file must exist before the container
starts (otherwise Docker creates a directory in its place). A single-file bind mount follows
the file's inode: if the server deletes and recreates the log instead of truncating it,
restart the console container, or mount the directory instead
(`-v /srv/cs2/game/csgo:/cs2log:ro` and `CONSOLE_LOG=/cs2log/qconsole.log`). If the log
already lies inside the directory mounted at `/csgo`, it is picked up from there with no extra
mount. `GET /api/state` returns a `steamlog` object (`log`, `available`, `error`, `known`), and
the Players tab says when no log was found.

## Accounts and roles

| Role | Can do |
| --- | --- |
| `admin` | everything, including account management, admins and unbans |
| `operator` | allowlisted console commands, kick, ban, map change |
| `viewer` | read-only dashboard |

Accounts live in `DATA_DIR/users.json` (PBKDF2-SHA256, mode 0600). Create one with:

```bash
docker exec cs2-console python3 -c "import sys;sys.path.insert(0,'/app');import app;u=app.load_users();u['friend']={'pw':app.hash_pw('their-password'),'role':'operator','name':'friend'};app.save_users(u)"
```

The word filter ships empty: `DATA_DIR/blacklist.txt` starts with a comment line only, one
term per line afterwards. Admins can edit it from the UI.

## Modes and map groups

Map groups come from `gamemodes_server.txt` (Valve KeyValues: `"mapgroups" { "mg_x" { "maps" {
"de_dust2" "" "workshop/3070253400/aim_redline_fp" "" } } }`). A mode's group is found, in order:

1. **GameModeManager** - its config lists each mode's `Name`, `Config`, `DefaultMap` and
   `MapGroups`. A console mode matches an entry whose `Config` is `<mode>.cfg`
   (case-insensitive) or whose `Name` is set by the mode cfg's `css_gamemode "<Name>"` line
   (so `practice.cfg` is *Practice Mode*, whose config is the `prac.cfg` alias).
2. **`mg_<mode>`** - a group named after the cfg (`-` and `_` are treated alike).
3. **The cfg's `// mapgroup mg_x` line** (the kus/cs2-modded-server convention).

Switching mode (tile, `mode_switch` preset or `POST /api/mode`), one RCON command at a time:

| Situation | Commands |
| --- | --- |
| Current map is in the mode's group | `exec <mode>.cfg` (+ `mp_restartgame 1` if *restart* is ticked) |
| GameModeManager knows the mode | `css_mode "<Name>"` - GMM runs the cfg and loads the mode's `DefaultMap` (or a random group map) after its countdown (`Maps.Delay`). The console sends no second map command, which would load the map twice. If the reply says the command or mode is unknown it falls back to the next row. |
| Otherwise | `exec <mode>.cfg`, then `changelevel <map>` or `host_workshop_map <id>` with the GMM default map, else the group's first map |
| No map group found | `exec <mode>.cfg` (+ optional restart), as before |

The mode is recorded for saved settings either way, and saved settings are re-applied after
the map change. GameModeManager modes without a `<mode>_settings.cfg` (e.g. *Casual*) are
shown on the Maps tab but are not tiles.

## Adding maps

1. **Already installed** - pick it from the map dropdown.
2. **Steam Workshop ID** - paste the numeric ID; the console runs `host_workshop_map`. This
   needs the game server to have a Steam Web API key (`-authkey`).
3. **Upload** - send a `.vpk` or `.bsp` (max 64 MB); it is written to `csgo/maps` and appears
   in the list immediately.

## Plugins and configs

Plugins are listed from `csgo/addons/counterstrikesharp/plugins` and `plugins/disabled`.
**Load now / Unload now** only talk to the running server. Disabling moves a plugin
under `disabled/`; deleting moves it to `DATA_DIR/plugin-trash` - nothing is ever deleted
outright. Uploading a `.zip` extracts it with traversal checks and refuses absolute paths.

Saving from the config editor copies the previous version into `DATA_DIR/config-backups/`
first. Values that look like passwords or tokens are shown as `__REDACTED__`; leaving the
placeholder untouched preserves the real value.

## Put it behind HTTPS

The console speaks plain HTTP. Terminate TLS in front of it with Caddy, Traefik or Nginx
Proxy Manager:

```
console.example.com  ->  http://<docker-host>:8088
```

If you front it with Cloudflare Access, also set `TRUST_CF_ACCESS=1` so the signed-in email
from `Cf-Access-Authenticated-User-Email` is accepted as an identity. Otherwise only the
app's own session cookie counts.

**Never expose RCON to the internet.** Bind it to localhost on the game host, and keep the
console on the same host or a trusted network.

## Security notes

- RCON is unauthenticated at the transport layer; treat the console as privileged.
- The blocked-term list is a moderation tool, not a security boundary.
- Upload endpoints accept base64 bodies up to ~90 MB; add a request-size limit at your
  reverse proxy too.
- Every state-changing call is role-gated and appended to `DATA_DIR/audit.log` as JSON lines.

## Development

```bash
python3 -m py_compile app.py
python3 -m unittest discover -s tests      # or: python3 -m pytest tests (stdlib-only tests, pytest optional)
python3 tests/mock_rcon.py --port 27999 --password test-only   # fake CS2 RCON for local runs
docker build -t cs2-console .
docker run --rm -p 8088:8088 -e RCON_PASSWORD=x -v "$PWD/data:/data" cs2-console
```

Backend: a `ThreadingHTTPServer` with a tiny router. Frontend: vanilla JS pulling JSON. Keep
it that way - no build step, no node_modules.

## License

MIT - see [LICENSE](LICENSE).

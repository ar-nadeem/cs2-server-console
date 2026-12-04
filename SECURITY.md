# Security policy

## Reporting a vulnerability

Open an issue marked **[security]** or contact the maintainer privately. Please do not
publish exploit details before a fix is available.

## Threat model

This project is a **privileged admin console** for a game server. It assumes:

- the container runs on a trusted network, reachable only by you and your admins;
- the CS2 server's RCON port is bound to localhost or a private network, never the internet;
- if it is exposed publicly, TLS and authentication are terminated in front of it
  (reverse proxy, Cloudflare Access, VPN).

## Built-in controls

- Passwords stored as PBKDF2-SHA256 with per-user salt; users file is chmod 0600.
- Sessions are HMAC-signed cookies with a 12 hour TTL.
- Three roles; every mutating endpoint checks the caller's role.
- Operators get an allowlist of RCON commands and cannot chain commands with `;`.
- Blocked-term filter on every command (word-boundary for short terms, leet folding).
- Upload endpoints are size-capped and reject path traversal; deletes move files to a
  trash directory instead of removing them.
- RCON passwords are masked in command output; the audit log records commands, not secrets.

## Known limitations

- RCON itself is unauthenticated at the transport layer. Anyone who can reach the RCON port
  and knows the password has full server control.
- The blocked-term filter is moderation, not security.
- The console has no rate limiting; put it behind a proxy that does.

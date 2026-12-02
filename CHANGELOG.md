# Changelog

## v5.2.0 (2026-12-02)
- Added optional **in-game chat commands** (`agent/tmasiaserv_chat.py`, off by default). Set `"chat_commands": true` and list `"chat_admins"` (logins or account IDs) in `agent.json`. Admins: `/skip` `/res` `/pause` `/resume` `/endround` `/startmatch` `/endwu` `/start HH:MM|off` `/spec` `/unspec` `/kick` `/points` `/say` `/players` `/key`. Everyone: `/help`, `/report` (to the admins on the server and the site's chat feed) and `/rec`. Every action is announced in chat with who did it; lines starting with `/` are never sent to the site except a `/report`; at most 5 commands per player per 10 s.
- New `chatCommands` capability, so the site can show whether they are on. **Update the site first**: it rejects status updates with abilities it does not know.
- The updaters (`scripts/update.sh`, `scripts/update.ps1`) install `tmasiaserv_chat.py` too.
- Do not turn the commands on while another controller answers the same commands on the same server.

## v5.1.0 (2026-12-02)
- Added one-shot `apply_mode` command (`applyMode` capability for panel servers: reads & merges files over local loopback in <100 ms while preserving untouched maps/roster/match_key and fresh `rev`; `liveSetup` capability for standalone servers: switches mode scripts via `SetScriptName` + `NextMap` and applies coerced settings live over XML-RPC).
- Tightened command polling floor to `1.0 s` to match TMAsia Server Controller's faster `1 s` live / `5 s` idle command pickup.

## v5.0.0 (2026-12-02)
- Initial public release of **tmasiaserv-kit** (`tmasiaserv_agent.py`, `tmasiaserv_listener.py`, `X-TMAsiaServ-Agent-*` headers, `tmasiaserv_...` keys).
- Added standalone XML-RPC live controls (`"live_controls": true`): match controls (`say`, `pause`, `resume`, `endround`, `restartmap`, `nextmap`, `lobbystart`, `setnext`), player actions (`kick`, `ban`, `unban`, `spec`, `unspec`, `guest`, `points`, `setting`), live Community Presets (`apply_preset`), and 1-click Race Control `startmatch` (automatic `out_dir/match_key.txt`, guest-list preservation for staff, and rollback on failure).
- Normalized `TMID.*`, `LVY.*`, and `TMASIASERV.*` mode script callbacks identically.
- Hardened GBXRemote transport (16 MB frame cap, socket cleanup, batch RPC deadlines, reconnect propagation), strict setting type coercion, explicit `matchKey` clearing, no-redirect HTTP clients, and POSIX/Windows file locking.
- Added fail-closed SHA-256 checksum-verifying 1-command updaters (`scripts/update.sh`, `scripts/update.ps1`), hardened Linux systemd service (`templates/tmasiaserv@.service`), and Windows runner (`templates/run-windows.bat`).

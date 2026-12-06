# Changelog

## v5.6.0 (2026-12-06)
- **Auto-read XML-RPC port & `SuperAdmin` password from `dedicated_cfg.txt`.** When `server.password` is omitted, empty, or `"CHANGE-ME"` (or `server.port` is omitted in raw JSON) and `files.dedicated_cfg` or `server.dedicated_cfg` is configured, the agent reads `<authorization_levels>` and `<system_config><xmlrpc_port>` on every (re)connect (reusing `_safe_xml` for bare `&`). Explicit `server.port` / `server.password` still take precedence; passwords are never logged or sent.
- **Doctor warnings in TMAsia Server Controller.** The agent now includes its sanitized `doctor` warnings/fixes array (`[]` when clean, stripping Unicode `Cc`/`Cf` before truncating to 220 chars, max 12 items) in both online and offline status posts (retrying once without `doctor` on HTTP 400 for older sites).
- **Cleaner kit folder layout (backward-compatible).** New installs can place configs in `configs/<name>.json` and data in `data/<name>/`; `scripts/setup.sh` and `templates/run-windows.bat` check `configs/` first and fall back to `agent/<name>.json`. `agent/test_*.py` are excluded from the release zip (still in git + CI).

## v5.5.0 (2026-12-06)
- **`--check` is now a doctor.** After the usual lines it prints `[ok]` / `[warn]` / `[FIX]` lines and a summary: the `files` block (files exist, are writable and so are their folders, `modes_spec.json` present), the `service` block (`sudo -n -l` probe that the agent may restart the unit without a password, `/usr/bin/systemctl` present), `chat_commands` with an empty `chat_admins`, an `upload` block next to `site` (rounds sent twice), and `live_controls` off. Warnings do not change the exit code. At start the agent logs each `[FIX]` line once as `WARNING:` so it shows in `journalctl` inside systemd's sandbox.
- **New `scripts/setup.sh` (Linux): `sudo bash scripts/setup.sh [name] [--dry-run] [--yes] [--no-perms]`.** Creates the agent user, installs the unit, writes a drop-in (`ReadWritePaths=`, `NoNewPrivileges=false` for `service`), grants group write on exactly the files and folders in `files`, writes a visudo-checked sudoers rule for `service.unit`, locks `agent.json`, enables and restarts the service and runs `--check`. Prints the plan first, asks before applying, idempotent.
- The updaters install `scripts/setup.sh` and `templates/tmasiaserv@.service` (they never replace themselves).
- README: Linux quick start is `setup.sh`, manual steps are a collapsed section; the `files` example now matches the keys (`maps_root` + `maps_folder`) and every key is explained; recommend `chat_admins`.
- The release workflow runs `bash -n scripts/setup.sh`.
- **Review fixes (v5.5.0).** Files mode: an atomic write keeps the target's group and permission bits (the new file used to come out in the agent's own group, so the game user could lose read access); dedicated_cfg and the guest list never get world bits. `update.ps1` builds the unit template path with `Join-Path` (a literal TAB in the old path meant the template was never found or installed). `setup.sh` gives the files it opens group read + write (not only write: after a save the agent owns the file, so the game user reads it through the group) and sets `g+rwxs` on those directories (new files inherit the group) and removes its own sudoers file when `service` / `sudo` is no longer wanted. Doctor: probes `sudo -n -l` for start, stop and restart and lists the missing actions in one line; warns when `files.maps_root` is missing or unreadable or `maps_folder` is not a folder inside it.

## v5.4.1 (2026-12-06)
- Sync with the reference agent: `S_TAStartTime` is now really cleared per match; chat `/points` accepts a negative winner place and `/start` picks the running mode's start-time setting (both were listed under v5.4.0 but missing from the code); the agent sends `LVY.Lobby.Start` / `LVY.Points.Set` (the `TMID.*` names are being retired from the modes).

## v5.4.0 (2026-12-04)
- Added optional **direct files mode** (`"files"` block in `agent.json`, new `agent/tmasiaserv_files.py` + `agent/modes_spec.json`): `read_setup`, `preview_setup`, `apply_setup` and `apply_mode` run on the server's own files with no local panel. Atomic writes, backups, safe join-password edits that never touch admin / master passwords. Reports the `filesMode`, `applyMode` and `joinSettings` capabilities.
- Audit fixes in the files mode: the guest-list filename is read and patched in `<system_config>` (not `<server_options>`), self-closing tags (`<password/>`, `<guestlist_filename/>`) are handled, `"` is escaped in MatchSettings attributes, an empty `S_PointsRepartition` is omitted, a non-empty `rev` is required, `.tmp` files and `setup-backups/` get private permissions, files are read as `utf-8-sig`, map paths are validated (`realpath` + `.map.gbx`), the map list is capped at 500, and the match key falls back to `upload.match_key_file`.
- `S_TAStartTime` is cleared per match; `/points` accepts a negative winner place and `/start` picks the start-time setting the running mode has (chat commands).
- The updaters (`scripts/update.sh`, `scripts/update.ps1`) install `tmasiaserv_files.py` and `modes_spec.json` too.

## v5.3.0 (2026-12-03)
- Added optional **direct systemd control** (`"service": {"unit": "...", "sudo": true}`): Start / Stop / Restart from the site through `sudo -n /usr/bin/systemctl`, no local panel needed. The unit name is validated and only ever comes from your local `agent.json`. See the README for the sudoers rule.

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

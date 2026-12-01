# Changelog

## v5.0 (2026-12-01)
- Renamed package to **tmasiaserv-kit** (`tmasiaserv_agent.py`, `tmasiaserv_listener.py`, `X-TMAsiaServ-Agent-*` headers, `tmasiaserv_...` keys).
- Added standalone XML-RPC live controls (`"live_controls": true`): match controls (`say`, `pause`, `resume`, `endround`, `restartmap`, `nextmap`, `lobbystart`, `setnext`), player actions (`kick`, `ban`, `unban`, `spec`, `unspec`, `guest`, `points`, `setting`), live Community Presets (`apply_preset`), and 1-click Race Control `startmatch` (automatic `out_dir/match_key.txt`).
- Normalized `TMID.*`, `LVY.*`, and `TMASIASERV.*` mode script callbacks identically.
- Added safe checksum-verifying 1-command updaters (`scripts/update.sh`, `scripts/update.ps1`) and Linux/Windows service templates.

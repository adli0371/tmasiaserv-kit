# tmasiaserv-kit

Standalone Python agent, round listener, and updater kit for connecting any **Trackmania 2020 Dedicated Server** (Windows or Linux) to **TMAsia Server Controller** and **Race Control**.

- **Zero dependencies:** Python 3.8+ standard library only (`pip` not required).
- **No other server controller required:** Talks directly to Trackmania's built-in local XML-RPC (`SuperAdmin` on `127.0.0.1`), and also runs cleanly alongside PyPlanet, EvoSC, or a local panel.
- **One key on your server:** Only your `tmasiaserv_...` server key goes into `agent.json`. Race Control links, Up Next matches, and round/status relays are managed centrally in TMAsia Server Controller.
- **Full live control:** Live status, player list, chat feed, match controls (`say`, `pause`, `resume`, `endround`, `restartmap`, `nextmap`, `lobbystart`, `setnext`), player actions (`spec`, `unspec`, `kick`, `ban`, `points`), live presets, and 1-click match starts.

---

## What's Included

| Path | Purpose |
| --- | --- |
| `configs/` | Your server config file(s), e.g. `configs/agent.json` (existing `agent/<name>.json` installs still work) |
| `data/` | Recommended location for per-server runtime data (`out_dir`, e.g. `../data/agent`) |
| `agent/tmasiaserv_agent.py` | Main agent: live status, chat, round uploads, and remote match/player controls |
| `agent/tmasiaserv_listener.py` | Core GBXRemote 2 XML-RPC listener and local JSONL/CSV recorder |
| `agent/tmasiaserv_chat.py` | Optional in-game chat commands for your admins (off by default) |
| `agent/tmasiaserv_files.py` + `agent/modes_spec.json` | Optional direct match setup on the server's own files (`files` block) |
| `agent/agent.example.json` | Sample config template (download a pre-filled one from the site) |
| `modes/` | Optional competition `.Script.txt` game modes (see `modes/README.md`) |
| `scripts/setup.sh` | Linux one-command setup: user, systemd unit + drop-in, file permissions, sudoers rule, restart, self-check (`sudo bash scripts/setup.sh <name>`) |
| `scripts/update.sh` / `scripts/update.ps1` | Verified 1-command updaters (never touch `agent.json` or data folders) |
| `templates/tmasiaserv@.service` | Hardened Linux `systemd` unit template |
| `templates/run-windows.bat` | Windows launcher (supports `--no-pause` for Task Scheduler) |

---

## Requirements

- **Python 3.8+** (`python3` on Linux, or Python 3 / `py -3` on Windows)
- A **Trackmania 2020 Dedicated Server** with XML-RPC enabled on `127.0.0.1` (default port `5000`, `SuperAdmin` account configured in `dedicated_cfg.txt`)
- A server key (`tmasiaserv_...`) from **TMAsia Server Controller**

---

## Quick Start

### 1. Download the Kit

Download and extract the latest `tmasiaserv-kit.zip` from the [Releases](https://github.com/adli0371/tmasiaserv-kit/releases/latest) page (or clone this repo):

- **Linux recommended path:** `/opt/tmasiaserv-kit`
- **Windows recommended path:** `C:\tmasiaserv-kit` (or next to your Trackmania Dedicated Server folder)

### 2. Configure `configs/agent.json`

1. In **TMAsia Server Controller**, add your server and click **Download `agent.json`**.
2. Save it to `tmasiaserv-kit/configs/agent.json` (existing `agent/agent.json` installs continue to work unchanged).
3. Open `agent.json` and replace `CHANGE-ME` with your dedicated server's `SuperAdmin` XML-RPC password from `dedicated_cfg.txt` (and change `port` if your XML-RPC port is not `5000`). **Tip (v5.6+):** if you configure `"files": { "dedicated_cfg": ... }` (or `"server": { "dedicated_cfg": ... }`), you can leave `password` omitted/`CHANGE-ME` and omit `port` — the agent reads both straight from `dedicated_cfg.txt` on every connect. Keep `host` set to `127.0.0.1`.
4. *(Optional, for Race Control & round recording)* Copy any `.Script.txt` files from `modes/` into your dedicated server's `UserData/Scripts/Modes/TrackMania/` folder.

### 3. Test the Connection

```bash
python3 agent/tmasiaserv_agent.py configs/agent.json --check
```
*(On Windows: `py -3 agent\tmasiaserv_agent.py configs\agent.json --check`)*

You should see your server name, current map, `match controls (live): on`, and `site: HTTP 200 ok`.

`--check` also runs a **doctor**: a list of `[ok]`, `[warn]` and `[FIX]` lines for your config (XML-RPC credentials, files the agent must write, the sudo rule for `service`, `chat_admins`, a double upload path) and a one-line summary. Warnings never change the exit code. The running agent logs each `[FIX]` line as `WARNING:` at start and reports warnings/fixes to **TMAsia Server Controller** (visible to server admins only) so you can spot setup problems without SSH.

### 4. Run It

#### Windows
- **Interactive window:** Double-click `templates\run-windows.bat`.
- **Background / auto-start on boot:** Create a Windows Task Scheduler task running `templates\run-windows.bat` with argument `--no-pause`.

#### Linux (`systemd`)
Extract the kit to `/opt/tmasiaserv-kit`, put your `agent.json` in `configs/` (or `agent/`), then one command does the rest:

```bash
sudo bash scripts/setup.sh agent --dry-run   # preview: prints every change it would make, changes nothing
sudo bash scripts/setup.sh agent             # shows the same plan, asks "Apply? [y/N]", then does it
```

`agent` is the config name (`configs/agent.json`, falling back to `agent/agent.json`); use `server1` for `configs/server1.json` (service `tmasiaserv@server1`). It is safe to re-run after you edit `agent.json`. It creates the `tmasiaserv` user, installs the systemd unit, writes a drop-in with the folders the agent may write (`ReadWritePaths=`) and, if you use `service`, `NoNewPrivileges=false` plus a sudoers rule for that one unit, gives the agent user write access to the game files you listed in `files` (group write on exactly those files and folders; it never chowns game files), locks down `agent.json` (`chmod 600`), enables and restarts the service and runs `--check`. Options: `--yes` (no question), `--no-perms` (only report missing permissions, change nothing). It never touches firewall settings or your game server's own units.

Check logs anytime with:
```bash
sudo journalctl -u tmasiaserv@agent -f
```

*(Running multiple Trackmania servers on one Linux box? Name configs `configs/server1.json`, `configs/server2.json` with separate `out_dir` paths such as `../data/server1`, `../data/server2` and run `setup.sh server1`, `setup.sh server2`.)*

<details>
<summary>Manual setup (what setup.sh does, step by step)</summary>

```bash
sudo useradd --system --no-create-home --shell /usr/sbin/nologin tmasiaserv
sudo chown -R tmasiaserv:tmasiaserv /opt/tmasiaserv-kit/agent
sudo chmod 600 /opt/tmasiaserv-kit/agent/agent.json
sudo cp /opt/tmasiaserv-kit/templates/tmasiaserv@.service /etc/systemd/system/tmasiaserv@.service
sudo systemctl daemon-reload
sudo systemctl enable --now tmasiaserv@agent
```

If you use `service` or `files` you also need, for the agent's user (find it with `systemctl show tmasiaserv@agent -p User --value`): a drop-in from `sudo systemctl edit tmasiaserv@agent` with `ReadWritePaths=` for the folders it writes and `NoNewPrivileges=false` (only for `service`), write permission on the files, and the sudoers rule shown under `service` below.

</details>

---

## In-game chat commands (optional)

Let your admins run the match from the game chat. Add two lines to `agent/agent.json` (mind the commas) and restart the agent. **Put your own login in `chat_admins`**: with an empty list nobody can use the admin commands (the doctor warns about it).

```json
"chat_commands": true,
"chat_admins": ["trackmania-login-or-account-id", "another-admin"]
```

| Who | Commands |
| --- | --- |
| Admins | `/skip` `/res` `/pause` `/resume` `/endround` `/startmatch` `/endwu` `/start HH:MM` (or `off`) `/spec name` `/unspec name` `/kick name [reason]` `/points name n` `/say text` `/players` `/key` |
| Everyone | `/help`, `/report text` (goes to the admins on the server and to the site's chat feed), `/rec` (best times on this map) |

- Every action is announced in chat with who did it. A name that matches two players does nothing and lists them.
- Admins are identified by the login the game server reports, so a name can't be faked. An empty `chat_admins` means every admin command answers "admins only".
- Chat lines starting with `/` are never sent to the site, except the text of a `/report`.
- At most 5 commands per player every 10 seconds. `chat_tag` (default `TMAsia`) is the name shown in chat.
- Do not turn this on while another controller already answers the same commands on the same server: every command would run twice.
- The site shows an **In-game commands** badge once the agent reports it.

---

## Optional: start / stop / restart and match setup without a panel

Two optional `agent.json` blocks let the site control a standalone server directly. Both are off unless you add them.

### `service` (v5.3): Start / Stop / Restart

```json
"service": { "unit": "trackmania-comp@mine", "sudo": true }
```

The agent runs `sudo -n /usr/bin/systemctl <start|stop|restart> <unit>` for that one unit only (the unit name comes from your local file, never from the site). It needs a sudoers rule for the user the agent runs as, and `NoNewPrivileges=false` in the agent's unit (sudo cannot work under `NoNewPrivileges=true`). **On Linux, `sudo bash scripts/setup.sh <name>` writes both** (it checks that the unit exists first and validates the sudoers file with `visudo`). The rule it writes, for reference:

```
tmasiaserv ALL=(root) NOPASSWD: /usr/bin/systemctl start trackmania-comp@mine, /usr/bin/systemctl stop trackmania-comp@mine, /usr/bin/systemctl restart trackmania-comp@mine
```

Use `"sudo": false` if the agent already runs as a user that may call systemctl itself (then setup.sh writes no sudoers rule).

### `files` (v5.4): match setup on the server's files

```json
"files": {
  "userdata": "/opt/trackmania/UserData",
  "match_settings": "Maps/MatchSettings/mine.txt",
  "dedicated_cfg": "Config/dedicated_cfg.txt",
  "maps_root": "Maps",
  "maps_folder": "Mine"
}
```

| Key | Meaning |
| --- | --- |
| `userdata` | The server's `UserData` folder. Relative paths below are resolved against it. |
| `match_settings` | The MatchSettings file the server loads. Its name decides the default guest-list name. |
| `dedicated_cfg` | The server's `dedicated_cfg.txt` (join passwords and the guest-list name are edited there). |
| `guestlist` | Optional. Default `Config/guestlist_<match_settings name>.txt`. |
| `maps_root` | Folder that map paths are relative to and must stay inside. Default `Maps` (what MatchSettings uses). |
| `maps_folder` | Optional subfolder of `maps_root` listed as the available maps (e.g. `Mine` for `Maps/Mine/*.Map.Gbx`). |
| `match_key_file` | Optional. Default `<out_dir>/match_key.txt` (or `upload.match_key_file`). |

With this block the agent answers `read_setup`, `preview_setup`, `apply_setup` and `apply_mode` by reading and writing the MatchSettings file, guest list, match key and the join passwords / guest-list name in `dedicated_cfg.txt` itself (atomic writes, backups under `<out_dir>/setup-backups/`). Admin and master passwords are never read, sent or changed; map paths are checked to stay inside `maps_root`. It needs `tmasiaserv_files.py` and `modes_spec.json` next to the agent (the updaters install both) and the agent's user must be able to write those files **and their folders** (atomic writes create a temporary file next to the target). **`sudo bash scripts/setup.sh <name>` sets that up** (`ReadWritePaths=` in the unit plus group write on exactly those files and folders); `--check` tells you which file is still not writable. It is used when no local panel (`power` block) is configured, and combines with `service` to start / restart after saving.

---

## Updating

When TMAsia Server Controller shows an **Update available** badge on your server:

- **Linux / macOS:**
  ```bash
  bash scripts/update.sh
  sudo bash scripts/setup.sh agent   # re-checks permissions / unit / sudoers and restarts (or just: sudo systemctl restart tmasiaserv@agent)
  ```
- **Windows (PowerShell):**
  ```powershell
  .\scripts\update.ps1
  ```
  Then restart your running `run-windows.bat` window or Task Scheduler task.

The updaters also install `scripts/setup.sh` and the unit template, but never replace themselves (re-download the kit for a new updater). Both updaters verify `SHA256SUMS.txt` before extracting (failing closed on mismatch or missing checksums), block archive path traversal, and **never modify `agent.json` or your `tmasiaserv-data/` folder**.

---

## Security & Self-Tests

- Never share `agent.json` or commit it to git — it contains your Trackmania `SuperAdmin` password and your `tmasiaserv_...` server key.
- Keep Trackmania's XML-RPC port bound to `127.0.0.1` (XML-RPC is plaintext; never expose port `5000` to the public internet).
- Run the offline self-tests from a git clone (test files are excluded from the release zip; no Trackmania server or internet needed):
  ```bash
  python3 -I agent/test_listener.py
  python3 -I agent/test_chat.py
  python3 -I agent/test_agent.py
  ```

---

## License

[MIT](LICENSE)

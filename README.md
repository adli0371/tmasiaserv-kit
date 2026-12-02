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
| `agent/tmasiaserv_agent.py` | Main agent: live status, chat, round uploads, and remote match/player controls |
| `agent/tmasiaserv_listener.py` | Core GBXRemote 2 XML-RPC listener and local JSONL/CSV recorder |
| `agent/tmasiaserv_chat.py` | Optional in-game chat commands for your admins (off by default) |
| `agent/agent.example.json` | Sample config template (download a pre-filled one from the site) |
| `modes/` | Optional competition `.Script.txt` game modes (see `modes/README.md`) |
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

### 2. Configure `agent/agent.json`

1. In **TMAsia Server Controller**, add your server and click **Download `agent.json`**.
2. Save it to `tmasiaserv-kit/agent/agent.json`.
3. Open `agent.json` and replace `CHANGE-ME` with your dedicated server's `SuperAdmin` XML-RPC password from `dedicated_cfg.txt` (and change `port` if your XML-RPC port is not `5000`). Keep `host` set to `127.0.0.1`.
4. *(Optional, for Race Control & round recording)* Copy any `.Script.txt` files from `modes/` into your dedicated server's `UserData/Scripts/Modes/TrackMania/` folder.

### 3. Test the Connection

```bash
python3 agent/tmasiaserv_agent.py agent/agent.json --check
```
*(On Windows: `py -3 agent\tmasiaserv_agent.py agent\agent.json --check`)*

You should see your server name, current map, `match controls (live): on`, and `site: HTTP 200 ok`.

### 4. Run It

#### Windows
- **Interactive window:** Double-click `templates\run-windows.bat`.
- **Background / auto-start on boot:** Create a Windows Task Scheduler task running `templates\run-windows.bat` with argument `--no-pause`.

#### Linux (`systemd`)
Create a dedicated non-root user, lock down `agent.json`, and enable the service:

```bash
sudo useradd --system --no-create-home --shell /usr/sbin/nologin tmasiaserv
sudo chown -R tmasiaserv:tmasiaserv /opt/tmasiaserv-kit
sudo chmod 600 /opt/tmasiaserv-kit/agent/agent.json
sudo cp /opt/tmasiaserv-kit/templates/tmasiaserv@.service /etc/systemd/system/tmasiaserv@.service
sudo systemctl daemon-reload
sudo systemctl enable --now tmasiaserv@agent
```

Check logs anytime with:
```bash
sudo journalctl -u tmasiaserv@agent -f
```

*(Running multiple Trackmania servers on one Linux box? Name configs `agent/server1.json`, `agent/server2.json` with separate `out_dir` paths, and enable `tmasiaserv@server1`, `tmasiaserv@server2`.)*

---

## In-game chat commands (optional)

Let your admins run the match from the game chat. Add two lines to `agent/agent.json` (mind the commas) and restart the agent:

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

## Updating

When TMAsia Server Controller shows an **Update available** badge on your server:

- **Linux / macOS:**
  ```bash
  bash scripts/update.sh
  sudo systemctl restart tmasiaserv@agent
  ```
- **Windows (PowerShell):**
  ```powershell
  .\scripts\update.ps1
  ```
  Then restart your running `run-windows.bat` window or Task Scheduler task.

Both updaters verify `SHA256SUMS.txt` before extracting (failing closed on mismatch or missing checksums), block archive path traversal, and **never modify `agent.json` or your `tmasiaserv-data/` folder**.

---

## Security & Self-Tests

- Never share `agent.json` or commit it to git — it contains your Trackmania `SuperAdmin` password and your `tmasiaserv_...` server key.
- Keep Trackmania's XML-RPC port bound to `127.0.0.1` (XML-RPC is plaintext; never expose port `5000` to the public internet).
- Run the offline self-tests (no Trackmania server or internet needed):
  ```bash
  python3 -I agent/test_listener.py
  python3 -I agent/test_agent.py
  ```

---

## License

[MIT](LICENSE)

# tmasiaserv-kit

Standalone agent, listener, and mode-script kit for connecting any Trackmania 2020 Dedicated Server (Windows or Linux) to **TMAsia Server Controller** and **Race Control**.

- **Zero dependencies:** Python 3.8+ standard library only.
- **No other server controller required:** Works directly over Trackmania's built-in local XML-RPC (`SuperAdmin` on `127.0.0.1`), or alongside PyPlanet / EvoSC / a local panel.
- **One key on your server:** Only your `tmasiaserv_...` key lives in `agent.json`. Race Control links and round/status relay are managed centrally in TMAsia Server Controller.

## Quick Start

1. Register your server on **TMAsia Server Controller** and click **Download `agent.json`**.
2. Put `agent.json` inside `tmasiaserv-kit/agent/` and replace `CHANGE-ME` with your dedicated server's `SuperAdmin` XML-RPC password from `dedicated_cfg.txt` (keep `host` on `127.0.0.1`).
3. *(For Race Control & round recording)* Copy the `.Script.txt` files from `modes/` into your dedicated server's `UserData/Scripts/Modes/TrackMania/` folder.
4. Test the connection:
   ```bash
   python3 agent/tmasiaserv_agent.py agent/agent.json --check
   ```
5. Run it:
   - **Windows:** double-click `templates/run-windows.bat` (or schedule it in Task Scheduler).
   - **Linux:** copy `templates/tmasiaserv@.service` to `/etc/systemd/system/tmasiaserv@.service` and run:
     ```bash
     sudo systemctl enable --now tmasiaserv@agent
     ```

## Updating

When TMAsia Server Controller shows an **Update available** badge on your server:
- **Linux / macOS:** `bash scripts/update.sh` then restart your systemd service.
- **Windows (PowerShell):** `.\scripts\update.ps1` then restart the agent.

Your `agent.json` and `tmasiaserv-data/` folder are never modified during updates.

## Security

- Never share `agent.json` or commit it to git (it holds your Trackmania SuperAdmin password and server key).
- On Linux, lock down permissions on your config file (`chmod 600 agent/agent.json`) and run the systemd unit under a dedicated non-root `tmasiaserv` user.
- Keep your Trackmania XML-RPC port bound to `127.0.0.1` (never open it to the public internet).
- Run `python3 -I agent/test_agent.py` and `python3 -I agent/test_listener.py` to run the offline self-tests.

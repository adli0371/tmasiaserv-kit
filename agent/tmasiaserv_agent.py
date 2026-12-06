#!/usr/bin/env python3
"""TMAsiaServ agent v5.6 (tmasiaserv-kit): connects a Trackmania 2020 Dedicated Server to TMAsia Server Controller.

    python tmasiaserv_agent.py agent.json            run (reconnects forever)
    python tmasiaserv_agent.py agent.json --check    connect to the game server, POST one status to the site, print the result

Everything tmasiaserv_listener.py does keeps working (local JSONL/CSV files, optional direct Race Control upload);
this file imports it and adds:
  - Live status, chat, and match/round event streaming to TMAsia Server Controller (`site: {url, key}`).
  - Standalone XML-RPC live controls (`"live_controls": true`): match controls, player actions, live presets,
    1-click Race Control `startmatch`, and live `apply_mode` without needing another server controller.
  - Optional local-panel integration (`power: {panel_url (loopback), panel_token, server_id}`) for server
    start/stop/restart, files-mode match setup, and 1-shot file-merged `apply_mode`.
  - Optional direct systemd control (`service: {unit, sudo}`, v5.3): start / stop / restart through
    `sudo -n /usr/bin/systemctl`, no local panel needed.
  - Optional direct files mode (`files: {userdata, match_settings, dedicated_cfg, ...}`, v5.4): read_setup /
    preview_setup / apply_setup / apply_mode on the server's own files via tmasiaserv_files.py, no panel needed.

v5.5: `--check` also runs the doctor (files writable, sudo rule for the service unit, chat_admins, double upload path);
its fix-level lines are logged as WARNING at startup. On Linux, `sudo bash scripts/setup.sh <name>` sets everything up.

Python 3.8+, standard library only. Passwords and keys are never printed or sent to the site.
"""
import json
import math
import os
import re
import struct
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xmlrpc.client as xmlrpclib
from xml.parsers.expat import ExpatError

import tmasiaserv_chat as LC
import tmasiaserv_files as LF
import tmasiaserv_listener as L

_UNSET = object()
_INT32_MIN, _INT32_MAX = -2147483648, 2147483647
_TRUE_STRINGS = frozenset(("1", "true", "on", "yes"))
_FALSE_STRINGS = frozenset(("0", "false", "off", "no"))
_LINK_CODE_RE = re.compile(r"\$[lLhHpP](?:\[[^\]]*\])?")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")

AGENT_VERSION = "1"            # protocol version header the site expects
AGENT_ID = "tmasiaserv/5.6"
DOCTOR_REFRESH = 600             # refresh cached doctor items sent to site every 10 minutes
MAX_DOCTOR_ITEMS = 12
MAX_DOCTOR_TEXT = 220
_DOCTOR_CACHE = {"items": [], "at": 0.0}
EVENTS_INTERVAL = 2.5            # chat / record batches (the site allows 30 events requests a minute)
STATUS_HEARTBEAT = 60
STATUS_SECONDS = 5
PAUSE_401 = 300                  # key rejected: no site requests for this long
MAX_STATUS_BYTES = 64 * 1024
MAX_EVENTS_BYTES = 240 * 1024    # site limit is 256 KB; headroom for the envelope
MAX_CHAT = 200
MAX_RECORDS = 100
SITE_RECORD_FILES = ("rounds.jsonl", "matches.jsonl", "duo.jsonl")
CAPABILITIES = {"applyMode": False, "chatCommands": False, "filesMode": False, "joinSettings": False, "live": False, "liveSetup": False,
                "restart": False, "start": False, "stop": False}
POWER_CMDS = ("start", "stop", "restart")
POLL_DEFAULT_MS, POLL_MIN_MS, POLL_MAX_MS = 15000, 1000, 60000
POLL_FLOOR = 1.0                 # seconds: matches site 1 s live pollHint (site allows 80 command polls a minute)
PER_MATCH_CLEAR = frozenset(("S_RestorePoints", "S_RestoreLimit", "S_LobbyStartTime",
                             "S_TAStartTime", "S_DuoStartTime", "S_SoloStartTime", "S_RoundName"))
PANEL_TIMEOUT = 120
RESULT_TRIES = 4
RESULT_BACKOFF = 2.0
MAX_RESULT_BYTES = 256 * 1024     # site limit for a command result
FILES_CMDS = ("read_setup", "preview_setup", "apply_setup")
PANEL_LIVE_CMDS = ("say", "pause", "resume", "endround", "restartmap", "nextmap", "lobbystart", "setnext",
                   "kick", "ban", "unban", "spec", "unspec", "guest", "points", "setting")
XMLRPC_EXTRA_CMDS = ("startmatch", "apply_preset")
LIVE_CMDS = PANEL_LIVE_CMDS + XMLRPC_EXTRA_CMDS
LOGIN_RE = re.compile(r"^[A-Za-z0-9_-]{22}$")
UNIT_RE = re.compile(r"^[A-Za-z0-9_.@][A-Za-z0-9_.@-]{0,127}$")
_RPC_LOCK = threading.Lock()
LIVE_MAX_AGE_MS = 20000          # a live command that waited longer is not run (R3)
POWER_MAX_AGE_MS = 55000         # start / stop / restart / save: matches site PICKUP_MS (60 s) without idle-poll false skips
LIVE = {"ok": False, "next": 0.0}       # probe state of GET live/<id>
FILES_REPROBE = 300              # seconds between probes while filesMode is false
PROBE_TIMEOUT = 10
SECRET_KEY = re.compile("password|secret|token", re.I)
FILES = {"ok": False, "next": 0.0}      # startup probe state (module level: one panel per agent process)
LOOPBACK = ("127.0.0.1", "localhost", "::1")


def log(msg):
    L.log(msg)


def ms_iso():
    """Chat / status timestamps: UTC with milliseconds, Z."""
    import datetime
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def strip(nick):
    """Nickname without Trackmania $-formatting codes ($$ = a literal $)."""
    nick = str(nick or "").replace("$$", "\0")
    nick = re.sub(r"\$([0-9a-fA-F]{1,3}|[lLhHpP](\[[^\]]*\])?|.)", "", nick)
    return nick.replace("\0", "$")


# ---------------------------------------------------------------- config

def load_agent_config(path):
    cfg = L.load_config(path)
    cfg["config_path"] = os.path.abspath(path)
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    site = dict({"url": "", "key": ""}, **(raw.get("site") or {}))
    site["url"] = str(site["url"] or "").strip().rstrip("/")
    site["key"] = str(site["key"] or "").strip()
    cfg["site"] = site
    pw = dict({"panel_url": "", "panel_token": "", "server_id": ""}, **(raw.get("power") or {}))
    cfg["power"] = {k: str(pw[k] or "").strip() for k in ("panel_url", "panel_token", "server_id")}
    cfg["power"]["panel_url"] = cfg["power"]["panel_url"].rstrip("/")
    svc = raw.get("service") if isinstance(raw.get("service"), dict) else {}
    cfg["service"] = {"unit": str(svc.get("unit") or "").strip(), "sudo": svc.get("sudo") is not False}
    cfg["files"] = LF.load_files_config(raw.get("files"), cfg["out_dir"], cfg["upload"].get("match_key_file", ""))
    cfg["live_controls"] = bool(raw.get("live_controls", False))
    # In-game chat commands (tmasiaserv_chat.py): off unless asked for. Not next to another controller.
    cfg["chat_commands"] = raw.get("chat_commands") is True
    admins = raw.get("chat_admins")
    cfg["chat_admins"] = [str(x).strip() for x in admins if str(x).strip()] if isinstance(admins, list) else []
    cfg["chat_tag"] = str(raw.get("chat_tag") or "TMAsia").strip()[:20]
    return cfg


def site_ready(site):
    return site["url"].startswith(("http://", "https://")) and site["key"] and not site["key"].startswith("<")


def panel_loopback(url):
    try:
        u = urllib.parse.urlparse(url)
        return u.scheme in ("http", "https") and u.hostname in LOOPBACK
    except ValueError:
        return False


def power_ready(power):
    """Configured = all three set and the panel is on this machine."""
    power = power or {}
    return bool(power.get("panel_url") and power.get("panel_token") and power.get("server_id")
                and panel_loopback(power["panel_url"]))


def service_ready(svc):
    """Direct systemd start / stop / restart (no local panel needed)."""
    unit = str((svc or {}).get("unit") or "").strip()
    return bool(unit and UNIT_RE.fullmatch(unit))


def capabilities(cfg):
    caps = dict(CAPABILITIES)
    if power_ready(cfg.get("power")):
        caps.update(start=True, stop=True, restart=True, filesMode=bool(FILES["ok"]), applyMode=bool(FILES["ok"]),
                    live=bool(LIVE["ok"]), joinSettings=bool(FILES["ok"]))
    else:
        if service_ready(cfg.get("service")):
            caps.update(start=True, stop=True, restart=True)
        if LF.files_ready(cfg):
            caps.update(filesMode=True, applyMode=True, joinSettings=True)
        if cfg.get("live_controls"):
            caps["live"] = True
            caps["liveSetup"] = True
    caps["chatCommands"] = bool(cfg.get("chat_commands"))
    return caps


# ---------------------------------------------------------------- site client

class Site:
    """One HTTP client for the site; shared 401 pause."""

    def __init__(self, url, key):
        self.url = url
        self.key = key
        self.paused_until = 0.0
        self._pause_lock = threading.Lock()

    def paused(self):
        return time.time() < self.paused_until

    def get(self, path):
        """-> (status code, response text, Retry-After). Code 0 = network error."""
        req = urllib.request.Request(self.url + path, method="GET", headers={
            "X-TMAsiaServ-Agent-Key": self.key, "X-TMAsiaServ-Agent-Version": AGENT_VERSION, "User-Agent": AGENT_ID})
        return self._send(req)

    def post(self, path, body, limit):
        """-> (status code, response text, Retry-After). Code 0 = network error; 413 here = too big, not sent."""
        data = json.dumps(body).encode("utf-8")
        if len(data) > limit:
            return 413, "too large (%d bytes), not sent" % len(data), None
        req = urllib.request.Request(self.url + path, data, method="POST", headers={
            "Content-Type": "application/json", "X-TMAsiaServ-Agent-Key": self.key,
            "X-TMAsiaServ-Agent-Version": AGENT_VERSION, "User-Agent": AGENT_ID})
        return self._send(req)

    def _send(self, req):
        try:
            with L._NO_REDIRECT_OPENER.open(req, timeout=20) as r:
                return r.status, r.read().decode("utf-8", "replace"), None
        except urllib.error.HTTPError as e:
            try:
                text = e.read().decode("utf-8", "replace")
            except Exception:
                text = ""
            if e.code == 401:
                with self._pause_lock:
                    if not self.paused():
                        log("SITE REJECTED THE KEY (401): the key was replaced or the server was deleted on the site. "
                            "Site uploads paused, trying again every %d s." % PAUSE_401)
                    self.paused_until = time.time() + PAUSE_401
            return e.code, text, e.headers.get("Retry-After")
        except Exception as e:
            return 0, type(e).__name__, None


def retry_after(value, default=30.0):
    try:
        return min(max(float(value), 1.0), 300.0)
    except (TypeError, ValueError):
        return default


def short(text):
    return re.sub(r"\s+", " ", text or "")[:200]


# ---------------------------------------------------------------- store: listener's Store + the site queue

class AgentStore(L.Store):
    def __init__(self, cfg):
        super().__init__(cfg)
        self.site = Site(cfg["site"]["url"], cfg["site"]["key"])
        self.site_path = self.path("site-pending.jsonl")
        self.site_drain_lock = threading.Lock()
        self.site_stop = threading.Event()
        self.cap = MAX_CHAT + MAX_RECORDS
        self.fails = 0
        self.last_fail = None

    # records: every record the listener files locally is also queued for the site (same dict, same receivedAt)
    def append_json(self, name, obj):
        super().append_json(name, obj)
        if name in SITE_RECORD_FILES and isinstance(obj, dict) and obj.get("kind"):
            self.site_enqueue("rec", obj)

    def site_enqueue(self, t, v):
        if not site_ready(self.cfg["site"]):
            return
        with self.lock, open(self.site_path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"t": t, "v": v}, ensure_ascii=False) + "\n")

    def chat(self, login, name, text, kind):
        self.site_enqueue("chat", {"login": login, "name": name, "text": text, "kind": kind, "at": ms_iso()})

    def _read_pending(self):
        with self.lock:
            if not os.path.exists(self.site_path):
                return []
            with open(self.site_path, encoding="utf-8") as f:
                return [ln for ln in f.read().splitlines() if ln.strip()]

    def _drop_first(self, k):
        """Remove the first k lines; lines appended meanwhile stay. Atomic rewrite."""
        with self.lock:
            with open(self.site_path, encoding="utf-8") as f:
                now = [ln for ln in f.read().splitlines() if ln.strip()]
            tmp = self.site_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write("".join(x + "\n" for x in now[k:]))
                f.flush()
                os.fsync(f.fileno())
            L._replace_atomic(tmp, self.site_path)

    def _make_batch(self, lines):
        """-> (body or None, lines consumed, items in body)."""
        chat, recs, used = [], [], 0
        for ln in lines:
            if len(chat) + len(recs) >= self.cap:
                break
            try:
                item = json.loads(ln)
                t, v = item["t"], item["v"]
            except (ValueError, KeyError, TypeError):
                used += 1                                  # unreadable line: dropped
                continue
            if t == "chat":
                if len(chat) >= MAX_CHAT:
                    break
                chat.append(v)
            else:
                if len(recs) >= MAX_RECORDS:
                    break
                recs.append(v)
            used += 1
        body = {}
        if recs:
            body["records"] = recs
        if chat:
            body["chat"] = chat
        return (body or None), used, len(chat) + len(recs)

    def drain_site(self):
        """Send the queue in order, one drain at a time. Returns seconds to wait before the next try."""
        with self.site_drain_lock:
            while not self.stop:
                if self.site.paused():
                    return 0
                lines = self._read_pending()
                if not lines:
                    return 0
                body, used, n = self._make_batch(lines)
                if body is None:
                    self._drop_first(used)
                    continue
                code, text, retry = self.site.post("/api/agent/events", body, MAX_EVENTS_BYTES)
                if 200 <= code < 300 or code == 409:      # 409: the site already has it
                    self._drop_first(used)
                    self.cap, self.fails, self.last_fail = MAX_CHAT + MAX_RECORDS, 0, None
                    continue
                if code == 429:
                    return retry_after(retry)
                if code == 401:
                    return 0
                if code in (400, 413):
                    if n > 1:                              # one bad item must not cost the others: halve and retry
                        self.cap = max(1, n // 2)
                        log("site refused a batch of %d (%d: %s); splitting" % (n, code, short(text)))
                        continue
                    log("site refused one item (%d: %s); dropped" % (code, short(text)))
                    self._drop_first(used)
                    continue
                self.fails += 1                           # network, 5xx, anything else: keep and back off
                problem = "%s %s" % (code, short(text))
                if problem != self.last_fail:
                    log("site upload failed (%s); %d item(s) kept for retry" % (problem, len(lines)))
                self.last_fail = problem
                return min(2 ** self.fails, 60)
            return 0

    def site_uploader(self):
        """Background thread; never touches an XML-RPC socket."""
        wait = 0
        while not self.stop:
            self.site_stop.wait(max(EVENTS_INTERVAL, wait))
            if self.stop:
                break
            try:
                wait = self.drain_site()
            except Exception as e:
                log("site uploader error: %r" % e)
                wait = 5


# ---------------------------------------------------------------- status

def site_status(gbx, caps=None, match_key=_UNSET, doctor_items=_UNSET):
    """Status in the site's shape. Only field names the site allows; passwords only as set / not set."""
    players = []
    for p in gbx.call("GetPlayerList", 200, 0, 1) or []:
        if p.get("Login") and p.get("PlayerId", 1) != 0:
            players.append({"login": p["Login"], "name": strip(p.get("NickName") or p["Login"]),
                            "spectator": int(p.get("SpectatorStatus", 0) or 0) % 10 != 0})
    st = {"online": True, "players": players, "capabilities": dict(caps or CAPABILITIES), "agentVersion": AGENT_ID}
    if match_key is not _UNSET:
        st["matchKey"] = match_key
    if doctor_items is not _UNSET:
        st["doctor"] = list(doctor_items)

    def ask(key, fn):
        try:
            v = fn()
            if v is not None:
                st[key] = v
        except (xmlrpclib.Fault, TypeError, AttributeError, KeyError):
            pass
    cur = {}
    try:
        cur = gbx.call("GetCurrentMapInfo") or {}
    except xmlrpclib.Fault:
        pass
    if cur.get("Name"):
        st["map"] = cur["Name"]
    if cur.get("UId"):
        st["mapUid"] = cur["UId"]
    ask("script", lambda: (gbx.call("GetScriptName") or {}).get("CurrentValue"))
    ask("passwordSet", lambda: bool(gbx.call("GetServerPassword")))
    ask("specPasswordSet", lambda: bool(gbx.call("GetServerPasswordForSpectator")))
    ask("serverName", lambda: strip(gbx.call("GetServerName")) or None)
    ask("mapIndex", lambda: int(gbx.call("GetCurrentMapIndex")))
    # Preserve playlist index alignment with SetNextMapIndex (never skip unnamed entries).
    ask("maps", lambda: [m.get("Name") or m.get("FileName") or "?" for m in (gbx.call("GetMapList", 500, 0) or []) if isinstance(m, dict)])
    return st


def fit_status(payload):
    """If status exceeds 64 KB (e.g. 500 long map names), drop maps first so heartbeats never stall."""
    if len(json.dumps(payload).encode("utf-8")) > MAX_STATUS_BYTES and "maps" in payload:
        trimmed = dict(payload)
        trimmed.pop("maps", None)
        return trimmed
    return payload


def status_loop(cfg, store):
    """Own XML-RPC connection (never the callback socket). Posts on change, at least every heartbeat."""
    gbx = None
    last_sent, last_at, last_problem = None, 0.0, None
    while not store.stop:
        doc_items = doctor_for_site(cfg)
        try:
            if gbx is None:
                host, port, login, password = L.resolve_xmlrpc(cfg)
                gbx = L.GbxRemote(host, port)
                if not gbx.call("Authenticate", login, password):
                    raise RuntimeError("Authenticate refused")
                gbx.call("SetApiVersion", L.API_VERSION)
            gbx.pending.clear()                            # no callbacks wanted on this connection
            files_probe_due(cfg)
            live_probe_due(cfg)
            st = site_status(gbx, capabilities(cfg), match_key=store.match_key() or None, doctor_items=doc_items)
        except Exception:
            if gbx is not None:
                try:
                    gbx.sock.close()
                except OSError:
                    pass
            gbx = None
            files_probe_due(cfg)
            live_probe_due(cfg)
            st = {"online": False, "players": [], "capabilities": capabilities(cfg), "agentVersion": AGENT_ID,
                  "matchKey": store.match_key() or None, "doctor": doc_items}
        if not store.site.paused() and (st != last_sent or time.time() - last_at >= STATUS_HEARTBEAT):
            body = fit_status({**st, "at": ms_iso()})
            code, text, retry = store.site.post("/api/agent/status", body, MAX_STATUS_BYTES)
            if code == 400 and "doctor" in body:
                # Older site or unexpected doctor validation error: retry once without doctor so server stays online.
                fallback = dict(body)
                fallback.pop("doctor", None)
                code, text, retry = store.site.post("/api/agent/status", fallback, MAX_STATUS_BYTES)
            if 200 <= code < 300:
                last_sent, last_at = st, time.time()
                if last_problem:
                    log("status upload works again")
                last_problem = None
            elif code == 429:
                store.site_stop.wait(retry_after(retry))
            elif code != 401:
                problem = "%s %s" % (code, short(text))
                if problem != last_problem:
                    log("status upload failed (%s); trying again" % problem)
                last_problem = problem
        store.site_stop.wait(STATUS_SECONDS)


# ---------------------------------------------------------------- commands (start / stop / restart via the panel)

def state_path(cfg):
    return os.path.join(cfg["out_dir"], "agent-state.json")


def load_state(cfg):
    try:
        with open(state_path(cfg), encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict):
            return {"lastCommandId": 0, "serverId": ""}
        return {"lastCommandId": max(0, int(d.get("lastCommandId", 0))), "serverId": str(d.get("serverId") or "")}
    except (OSError, ValueError, TypeError, AttributeError):
        return {"lastCommandId": 0, "serverId": ""}


def load_last_id(cfg):
    return load_state(cfg)["lastCommandId"]


def save_last_id(cfg, cid, server_id=None):
    os.makedirs(cfg["out_dir"], exist_ok=True)
    body = {"lastCommandId": cid}
    if server_id:
        body["serverId"] = server_id
    else:
        existing_sid = load_state(cfg).get("serverId")
        if existing_sid:
            body["serverId"] = existing_sid
    tmp = state_path(cfg) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(body, f)
        f.flush()
        os.fsync(f.fileno())
    L._replace_atomic(tmp, state_path(cfg))


def short_msg(text):
    return re.sub(r"\s+", " ", str(text or "")).strip()[:300]


def panel_power(power, action):
    """POST to the local panel -> (ok, message). The token is only ever in the header."""
    url = "%s/api/power/%s" % (power["panel_url"], urllib.parse.quote(power["server_id"], safe=""))
    req = urllib.request.Request(url, json.dumps({"action": action}).encode("utf-8"), method="POST", headers={
        "Content-Type": "application/json", "X-Panel-Token": power["panel_token"], "User-Agent": AGENT_ID})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))      # loopback: never via a proxy
    try:
        with opener.open(req, timeout=PANEL_TIMEOUT) as r:
            r.read()
        return True, "%s sent" % action
    except urllib.error.HTTPError as e:
        if e.code == 401:
            FILES.update(ok=False, next=0.0)
            LIVE.update(ok=False, next=0.0)
        if e.code >= 500:
            return False, "panel error (HTTP %d)" % e.code
        try:
            text = e.read().decode("utf-8", "replace")
            try:
                text = json.loads(text).get("error") or text
            except (ValueError, AttributeError):
                pass
        except Exception:
            text = ""
        return False, short_msg(text) or "panel answered HTTP %d" % e.code
    except Exception as e:
        FILES.update(ok=False, next=0.0)
        LIVE.update(ok=False, next=0.0)
        return False, "panel unreachable (%s)" % type(e).__name__


def service_power(svc, action):
    """Run systemctl start / stop / restart directly for the locally configured unit (never from site input)."""
    if action not in POWER_CMDS:
        return False, "unsupported action"
    unit = str((svc or {}).get("unit") or "").strip()
    if not UNIT_RE.fullmatch(unit):
        return False, "invalid service unit"
    argv = (["sudo", "-n"] if (svc or {}).get("sudo", True) else []) + ["/usr/bin/systemctl", action, unit]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=PANEL_TIMEOUT)
    except subprocess.TimeoutExpired:
        return False, "%s timed out" % action
    except OSError as e:
        return False, "systemctl failed (%s)" % type(e).__name__
    if proc.returncode == 0:
        return True, "%s sent" % action
    return False, short_msg(proc.stderr or proc.stdout) or "systemctl exited %d" % proc.returncode


def panel_json(power, method, path, body=None, timeout=PANEL_TIMEOUT):
    """Panel API call -> (True, parsed JSON) or (False, message <= 300 chars). Token only in the header."""
    url = "%s/api/%s" % (power["panel_url"], path)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"X-Panel-Token": power["panel_token"], "User-Agent": AGENT_ID}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data, method=method, headers=headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        if e.code == 401:
            FILES.update(ok=False, next=0.0)
            LIVE.update(ok=False, next=0.0)
        if e.code >= 500:
            return False, "panel error (HTTP %d)" % e.code
        try:
            text = e.read().decode("utf-8", "replace")
            try:
                text = json.loads(text).get("error") or text
            except (ValueError, AttributeError):
                pass
        except Exception:
            text = ""
        return False, short_msg(text) or "panel answered HTTP %d" % e.code
    except Exception as e:
        FILES.update(ok=False, next=0.0)
        LIVE.update(ok=False, next=0.0)
        return False, "panel unreachable (%s)" % type(e).__name__
    try:
        out = json.loads(raw)
    except ValueError:
        return False, "panel answered something that is not JSON"
    if not isinstance(out, dict):
        return False, "panel answered an unexpected shape"
    return True, out


def scrub(obj):
    """Copy without any dict key that looks like a password / secret / token (any depth)."""
    if isinstance(obj, dict):
        return {k: scrub(v) for k, v in obj.items() if not SECRET_KEY.search(str(k))}
    if isinstance(obj, list):
        return [scrub(v) for v in obj]
    return obj


def files_probe(cfg):
    """True when the panel answers GET server/<id> and GET modes."""
    pw = cfg["power"]
    sid = urllib.parse.quote(pw["server_id"], safe="")
    for path in ("server/" + sid, "modes"):
        if not panel_json(pw, "GET", path, timeout=PROBE_TIMEOUT)[0]:
            return False
    return True


def files_probe_due(cfg):
    """Probe at startup and every FILES_REPROBE seconds so stopped panels / rotated tokens update."""
    if not power_ready(cfg.get("power")) or time.time() < FILES["next"]:
        return
    prev = FILES["ok"]
    ok = files_probe(cfg)
    FILES["ok"] = ok
    FILES["next"] = time.time() + FILES_REPROBE
    if ok != prev or not ok:
        log("setup commands (filesMode): %s" % ("available" if ok else
                                                 "off, the panel probe failed; trying again in %d s" % FILES_REPROBE))


def live_probe(cfg):
    """True when the panel answers GET live/<id>. A server that is off still answers (state != active): OK."""
    pw = cfg["power"]
    return bool(panel_json(pw, "GET", "live/" + urllib.parse.quote(pw["server_id"], safe=""), timeout=PROBE_TIMEOUT)[0])


def live_probe_due(cfg):
    """Probe at startup and every FILES_REPROBE seconds so stopped panels / rotated tokens update."""
    if not power_ready(cfg.get("power")) or time.time() < LIVE["next"]:
        return
    prev = LIVE["ok"]
    ok = live_probe(cfg)
    LIVE["ok"] = ok
    LIVE["next"] = time.time() + FILES_REPROBE
    if ok != prev or not ok:
        log("match controls (live): %s" % ("available" if ok else
                                           "off, the panel probe failed; trying again in %d s" % FILES_REPROBE))


def entries(items, keys):
    return [{k: i.get(k) for k in keys} for i in (items or []) if isinstance(i, dict)]


def finish_data(message, data):
    """Scrub secrets, refuse a result over the site's limit (never sent partially)."""
    data = scrub(data)
    size = len(json.dumps({"ok": True, "message": "x" * 300, "data": data}))
    if size > MAX_RESULT_BYTES:
        return False, "result too large", None
    return True, message, data


def join_passwords_ok(change):
    """The two join passwords only, by the panel's rule. "" removes one. Never log the values."""
    return (isinstance(change, dict) and bool(change) and set(change) <= {"password", "password_spectator"}
            and all(isinstance(v, str) and len(v) <= 40 and not any(ord(c) < 33 or c in "<>&\"'" for c in v)
                    for v in change.values()))


def _direct_files_command(cfg, cmd, args):
    args = args if isinstance(args, dict) else {}
    try:
        if cmd == "read_setup":
            return finish_data("setup read", LF.read_setup(cfg))
        plan = args.get("plan")
        if not isinstance(plan, dict):
            return False, "plan missing", None
        if "cfg" in plan:
            return False, "plan must not contain cfg", None
        if "remember" in plan:
            return False, "plan must not contain remember", None
        if cmd == "preview_setup":
            return finish_data("preview ready", LF.preview_setup(cfg, plan))
        action = args.get("action")
        action = "" if action in (None, "", "save") else action
        if action not in ("", "start", "restart"):
            return False, "action must be save, start or restart", None
        passwords = args.get("passwords")
        if passwords is not None and not join_passwords_ok(passwords):
            return False, "invalid join password change", None
        power_fn = (lambda act: service_power(cfg["service"], act)) if service_ready(cfg.get("service")) else None
        d = LF.apply_setup(cfg, plan, args.get("rev"), action, passwords=passwords, power_fn=power_fn)
        written = ", ".join(d["written"]) if d["written"] else "none"
        msg = "%s: wrote %s; backup %s; state %s" % (action or "save", written, d.get("backup") or "none", d.get("state") or "?")
        if passwords is not None:
            msg += "; join passwords updated"
        if d.get("warnings"):
            msg += "; %d warning(s): %s" % (len(d["warnings"]), "; ".join(str(w) for w in d["warnings"]))
        return True, short_msg(msg), None
    except LF.Refused as e:
        return False, short_msg(e), None
    except Exception as e:
        return False, short_msg("setup error (%s)" % type(e).__name__), None


def run_files_command(cfg, cmd, args):
    """read_setup / preview_setup / apply_setup -> (ok, message, data or None)."""
    if cmd not in FILES_CMDS:
        return False, "not supported by this agent", None
    if not power_ready(cfg.get("power")):
        if LF.files_ready(cfg):
            return _direct_files_command(cfg, cmd, args)
        return False, "not supported by this agent", None
    pw = cfg["power"]
    sid = urllib.parse.quote(pw["server_id"], safe="")
    args = args if isinstance(args, dict) else {}
    if cmd == "read_setup":
        ok, d = panel_json(pw, "GET", "server/" + sid)
        if not ok:
            return False, d, None
        ok, modes = panel_json(pw, "GET", "modes")
        if not ok:
            return False, modes, None
        available = []
        if d.get("folder"):
            ok, fol = panel_json(pw, "GET", "folder/" + urllib.parse.quote(str(d["folder"]), safe=""))
            if ok:
                available = entries(fol.get("maps"), ("file", "name"))
            elif "no map folder" not in str(fol).lower():
                return False, fol, None
        def txt(v):             # the site reads every setting value as text (panel: booleans "1" / "0")
            return ("1" if v else "0") if isinstance(v, bool) else "" if v is None else str(v)
        mode_list = [dict(m, overrides={k: txt(v) for k, v in (m.get("overrides") or {}).items()})
                     for m in (modes.get("modes") or []) if isinstance(m, dict)]
        spec = {n: dict(x, default=txt(x.get("default")), help=str(x.get("help") or ""), type=str(x.get("type") or ""))
                for n, x in (modes.get("settings") or {}).items() if isinstance(x, dict)}
        data = {"setup": {"rev": d.get("rev"), "script": d.get("script"),
                          "settings": {k: txt(v) for k, v in (d.get("settings") or {}).items()},
                          "maps": entries(d.get("maps"), ("file", "name")), "picks": d.get("picks") or [],
                          "roster": entries(d.get("roster"), ("login", "name")), "whitelist": d.get("whitelist"),
                          "match_key": d.get("match_key")},
                "modes": mode_list, "settings": spec, "available": available}
        return finish_data("setup read", data)
    plan = args.get("plan")
    if not isinstance(plan, dict):
        return False, "plan missing", None
    if "cfg" in plan:
        return False, "plan must not contain cfg", None
    if "remember" in plan:
        return False, "plan must not contain remember", None
    if cmd == "preview_setup":
        ok, d = panel_json(pw, "POST", "preview/" + sid, {"plan": plan})
        if not ok:
            return False, d, None
        return finish_data("preview ready", {"rev": d.get("rev"), "warnings": d.get("warnings") or [],
                                             "diffs": d.get("diffs") or {}})
    action = args.get("action")
    action = "" if action in (None, "", "save") else action
    if action not in ("", "start", "restart"):
        return False, "action must be save, start or restart", None
    passwords = args.get("passwords")
    if passwords is not None:          # only at apply time: a preview never carries them
        if not join_passwords_ok(passwords):
            return False, "invalid join password change", None
        plan = dict(plan, cfg=dict(passwords))
    ok, d = panel_json(pw, "POST", "apply/" + sid, {"plan": plan, "rev": args.get("rev"), "action": action})
    if not ok:
        return False, d, None
    written = d.get("written")
    written = ", ".join(str(w) for w in written) if isinstance(written, list) else str(written or "none")
    warns = d.get("warnings") or []
    msg = "%s: wrote %s; backup %s; state %s" % (action or "save", written, d.get("backup") or "none", d.get("state") or "?")
    if passwords is not None:
        msg += "; join passwords updated"
    if warns:
        msg += "; %d warning(s): %s" % (len(warns), "; ".join(str(w) for w in warns))
    return True, short_msg(msg), None


def _rpc_call_batch(cfg, calls, timeout=30.0):
    """Runs one or more XML-RPC calls on a short-lived dedicated SuperAdmin connection (never the callback socket)."""
    host, port, login, password = L.resolve_xmlrpc(cfg)
    deadline = time.monotonic() + timeout
    with _RPC_LOCK:
        gbx = L.GbxRemote(host, port)
        try:
            gbx.sock.settimeout(max(1.0, deadline - time.monotonic()))
            if not gbx.call("Authenticate", login, password):
                raise RuntimeError("Authenticate refused")
            gbx.sock.settimeout(max(1.0, deadline - time.monotonic()))
            gbx.call("SetApiVersion", L.API_VERSION)
            out = []
            for method, params in calls:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("XML-RPC batch timed out")
                gbx.sock.settimeout(remaining)
                out.append(gbx.call(method, *params))
            return out
        finally:
            try:
                gbx.sock.close()
            except OSError:
                pass


def _rpc_call_best_effort(cfg, calls, timeout=30.0):
    """Runs per-item XML-RPC calls (e.g. AddGuest/RemoveGuest), ignoring individual xmlrpclib.Fault replies."""
    if not calls:
        return
    host, port, login, password = L.resolve_xmlrpc(cfg)
    deadline = time.monotonic() + timeout
    with _RPC_LOCK:
        gbx = L.GbxRemote(host, port)
        try:
            gbx.sock.settimeout(max(1.0, deadline - time.monotonic()))
            if not gbx.call("Authenticate", login, password):
                raise RuntimeError("Authenticate refused")
            gbx.sock.settimeout(max(1.0, deadline - time.monotonic()))
            gbx.call("SetApiVersion", L.API_VERSION)
            for method, params in calls:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("XML-RPC batch timed out")
                gbx.sock.settimeout(remaining)
                try:
                    gbx.call(method, *params)
                except xmlrpclib.Fault:
                    pass
        finally:
            try:
                gbx.sock.close()
            except OSError:
                pass


def _coerce_setting_value(cur, raw):
    if isinstance(cur, bool):
        if isinstance(raw, bool):
            return raw
        if raw is None:
            raise ValueError("expected true/false")
        low = str(raw).strip().lower()
        if low in _TRUE_STRINGS:
            return True
        if low in _FALSE_STRINGS:
            return False
        raise ValueError("expected true/false")
    if isinstance(cur, int):
        if isinstance(raw, bool):
            raise ValueError("expected integer")
        n = int(str(raw).strip())
        if not (_INT32_MIN <= n <= _INT32_MAX):
            raise ValueError("integer out of 32-bit range")
        return n
    if isinstance(cur, float):
        if isinstance(raw, bool):
            raise ValueError("expected number")
        f = float(str(raw).strip())
        if not math.isfinite(f):
            raise ValueError("must be finite")
        return f
    if raw is None:
        raise ValueError("expected text")
    val = str(raw)
    if _CTRL_RE.search(val):
        raise ValueError("no control characters")
    return val


def _strip_link_codes(text):
    """Strip ManiaLink $l/$h/$p codes (with optional [url] target) while preserving literal $$."""
    safe = str(text or "").replace("$$", "\0")
    safe = _LINK_CODE_RE.sub("", safe)
    return safe.replace("\0", "$$")


def _match_key_path(cfg):
    up = cfg.get("upload") or {}
    return up.get("match_key_file") or os.path.join(cfg["out_dir"], "match_key.txt")


def _write_atomic(path, text):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    L._replace_atomic(tmp, path)


def _write_match_key(cfg, match_key):
    """Atomically writes match_key to the configured match_key_file (or <out_dir>/match_key.txt).
    Returns what was there before (None = no file), for _restore_match_key."""
    path = _match_key_path(cfg)
    try:
        with open(path, encoding="utf-8") as f:
            before = f.read()
    except FileNotFoundError:
        before = None
    _write_atomic(path, match_key + "\n")
    return before


def _restore_match_key(cfg, before):
    try:
        if before is None:
            os.remove(_match_key_path(cfg))
        else:
            _write_atomic(_match_key_path(cfg), before)
    except OSError as e:
        log("could not put the old match ID back (%s)" % type(e).__name__)


def _panel_match_key_problem(cfg, match_key):
    """With a panel, an ID only counts if the panel reads it from the file just written. "" = it does."""
    pw = cfg["power"]
    ok, d = panel_json(pw, "GET", "server/" + urllib.parse.quote(pw["server_id"], safe=""))
    if not ok:
        return short_msg("match ID not changed: could not check it with the panel (%s)" % d)
    if d.get("match_key") != match_key:
        return ("match ID not changed: the panel reads another file. Set upload.match_key_file in the agent's "
                "config to this server's panel match_key.txt")
    return ""


def _guest_changes(cfg, have, roster):
    """The guest list changes for a new match: last match's players out, this match's in. Anyone else on the
    list (staff, in-game admins) stays."""
    listed = _rpc_call_batch(cfg, [("GetGuestList", (1000, 0))])[0]
    guests = {str(g.get("Login")) for g in (listed if isinstance(listed, list) else []) if isinstance(g, dict)}
    wanted = list(dict.fromkeys(login for login, _ in roster))
    previous = [part.partition(":")[0].strip() for part in str(have.get("S_Roster") or "").split(",")]
    out = [("RemoveGuest", (lg,)) for lg in dict.fromkeys(previous) if lg in guests and lg not in wanted]
    return out + [("AddGuest", (lg,)) for lg in wanted if lg not in guests]


def run_xmlrpc_live_command(cfg, cmd, args):
    """Executes live controls, startmatch, or apply_preset directly over SuperAdmin XML-RPC (no local panel required)."""
    args = args if isinstance(args, dict) else {}
    try:
        if cmd == "say":
            text = _strip_link_codes(" ".join(str(args.get("text") or "").split()))[:200].strip()
            if not text:
                return False, "message missing"
            _rpc_call_batch(cfg, [("ChatSendServerMessage", ("$<$f90ADMIN:$> " + text,))])
            return True, short_msg("said: " + text)
        if cmd == "pause":
            _rpc_call_batch(cfg, [("TriggerModeScriptEventArray", ("Maniaplanet.Pause.SetActive", ["true"]))])
            return True, "pause"
        if cmd == "resume":
            _rpc_call_batch(cfg, [("TriggerModeScriptEventArray", ("Maniaplanet.Pause.SetActive", ["false"]))])
            return True, "resume"
        if cmd == "endround":
            _rpc_call_batch(cfg, [("TriggerModeScriptEventArray", ("Trackmania.ForceEndRound", []))])
            return True, "end round"
        if cmd == "lobbystart":
            _rpc_call_batch(cfg, [("TriggerModeScriptEventArray", ("LVY.Lobby.Start", []))])
            return True, "lobby start"
        if cmd == "nextmap":
            _rpc_call_batch(cfg, [("NextMap", ())])
            return True, "next map"
        if cmd == "restartmap":
            _rpc_call_batch(cfg, [("RestartMap", ())])
            return True, "restart map"
        if cmd == "setnext":
            idx = args.get("index")
            if isinstance(idx, bool) or not isinstance(idx, int) or not 0 <= idx <= 999:
                return False, "map index missing"
            _rpc_call_batch(cfg, [("SetNextMapIndex", (idx,))])
            return True, "next map = #%d" % (idx + 1)
        if cmd in ("kick", "ban", "unban", "spec", "unspec", "guest", "points"):
            login = str(args.get("login") or "").strip()
            if not LOGIN_RE.fullmatch(login):
                return False, "invalid player login"
            reason = str(args.get("text") or "")[:100]
            if cmd == "kick":
                _rpc_call_batch(cfg, [("Kick", (login, reason))])
                return True, "kicked %s" % login
            if cmd == "ban":
                _rpc_call_batch(cfg, [("Ban", (login, reason))])
                return True, "banned %s (until restart)" % login
            if cmd == "unban":
                _rpc_call_batch(cfg, [("UnBan", (login,))])
                return True, "unbanned %s" % login
            if cmd == "spec":
                _rpc_call_batch(cfg, [("ForceSpectator", (login, 1))])
                return True, "moved %s to spectator" % login
            if cmd == "unspec":
                _rpc_call_batch(cfg, [("ForceSpectator", (login, 2)), ("ForceSpectator", (login, 0))])
                return True, "let %s play" % login
            if cmd == "guest":
                _rpc_call_batch(cfg, [("AddGuest", (login,))])
                return True, "added %s to guest list" % login
            pts = args.get("points")
            if isinstance(pts, bool) or not isinstance(pts, int) or not -9999 <= pts <= 9999:
                return False, "invalid points value"
            _rpc_call_batch(cfg, [("TriggerModeScriptEventArray", ("LVY.Points.Set", [login, str(pts)]))])
            return True, "set %s to %d" % (login, pts)
        if cmd == "setting":
            name = str(args.get("name") or "").strip()
            if not name or SECRET_KEY.search(name):
                return False, "setting not allowed"
            have = _rpc_call_batch(cfg, [("GetModeScriptSettings", ())])[0] or {}
            if not isinstance(have, dict) or name not in have:
                return False, "running mode has no %s" % (name or "such setting")
            try:
                val = _coerce_setting_value(have[name], args.get("value", ""))
            except ValueError as e:
                return False, "%s: %s" % (name, e)
            _rpc_call_batch(cfg, [("SetModeScriptSettings", ({name: val},))])
            return True, short_msg("live setting %s = %r (until restart)" % (name, val))
        if cmd == "apply_preset":
            raw_settings = args.get("settings")
            if not isinstance(raw_settings, dict) or not raw_settings:
                return False, "preset settings missing"
            have = _rpc_call_batch(cfg, [("GetModeScriptSettings", ())])[0] or {}
            if not isinstance(have, dict):
                return False, "could not read running mode settings"
            updates = {}
            skipped = []
            for k, v in raw_settings.items():
                if not isinstance(k, str) or k in ("S_Roster", "S_MapPicks") or SECRET_KEY.search(k):
                    skipped.append(str(k))
                    continue
                if k not in have:
                    skipped.append(k)
                    continue
                try:
                    updates[k] = _coerce_setting_value(have[k], v)
                except ValueError:
                    skipped.append(k)
            if not updates:
                return False, "none of the preset settings match the running mode"
            _rpc_call_batch(cfg, [("SetModeScriptSettings", (updates,))])
            label = str(args.get("name") or "preset").strip()[:40]
            msg = "applied %s live (%d setting(s)" % (label, len(updates))
            if skipped:
                msg += ", %d skipped" % len(skipped)
            return True, short_msg(msg + ")")
        if cmd == "startmatch":
            mk = str(args.get("matchKey") or "").strip()
            if not L.MATCH_KEY_RE.fullmatch(mk):
                return False, "invalid matchKey"
            up = cfg.get("upload") or {}
            if up.get("match_key") and not up.get("match_key_file"):
                return False, ("match ID not changed: it is fixed in the agent's config (upload.match_key). "
                               "Remove that to set it from the site")
            # Ask the game first: if it is off, nothing changes, the match ID included.
            have = _rpc_call_batch(cfg, [("GetModeScriptSettings", ())])[0]
            have = have if isinstance(have, dict) else {}
            updates = {}
            ev = _CTRL_RE.sub("", str(args.get("event") or "")).strip()[:80]
            rd = _CTRL_RE.sub("", str(args.get("round") or "")).strip()[:80]
            if ev and "S_EventName" in have:
                updates["S_EventName"] = ev
            if rd and "S_RoundName" in have:
                updates["S_RoundName"] = rd
            roster = args.get("roster") if isinstance(args.get("roster"), list) else []
            clean_roster = []
            for entry in roster[:128]:
                if not isinstance(entry, dict):
                    continue
                login = str(entry.get("login") or "").strip()
                if not LOGIN_RE.fullmatch(login):
                    continue
                name = re.sub(r"[,:;<>&\"]", "", _CTRL_RE.sub("", str(entry.get("name") or login))).strip()[:32] or login
                clean_roster.append((login, name))
            if clean_roster and "S_Roster" in have:
                updates["S_Roster"] = ",".join("%s:%s" % (lg, nm) for lg, nm in clean_roster)
            whitelist_flag = args.get("whitelist")
            guest_calls = []
            if whitelist_flag is True:
                guest_calls = _guest_changes(cfg, have, clean_roster)
            elif whitelist_flag is False:
                guest_calls = _guest_changes(cfg, have, [])
            try:
                before = _write_match_key(cfg, mk)
            except OSError as e:
                return False, "match ID not changed: could not write its file (%s)" % type(e).__name__
            problem = _panel_match_key_problem(cfg, mk) if power_ready(cfg.get("power")) else ""
            if problem:
                _restore_match_key(cfg, before)
                return False, problem
            try:
                if updates:
                    _rpc_call_batch(cfg, [("SetModeScriptSettings", (updates,))])
                if guest_calls:
                    _rpc_call_best_effort(cfg, guest_calls)
            except Exception:
                _restore_match_key(cfg, before)
                raise
            return True, short_msg("match %s active (%d player(s)%s)" % (
                mk, len(clean_roster), ", guest list updated" if guest_calls else ""))
        return False, "not supported by this agent"
    except xmlrpclib.Fault as e:
        return False, short_msg("server said: %s" % e.faultString)
    except (OSError, ConnectionError, RuntimeError, struct.error, xmlrpclib.Error, ExpatError) as e:
        return False, short_msg("server not reachable (%s)" % type(e).__name__)


def run_live_command(cfg, cmd, args, age_ms):
    """Runs live match controls via local panel (when configured) or direct XML-RPC (when live_controls is enabled)."""
    has_panel = power_ready(cfg.get("power"))
    has_xmlrpc = bool(cfg.get("live_controls"))
    if not has_panel and not has_xmlrpc:
        return False, "not supported by this agent"
    if isinstance(age_ms, (int, float)) and not isinstance(age_ms, bool) and age_ms > LIVE_MAX_AGE_MS:
        return False, "too old, not run"
    args = args if isinstance(args, dict) else {}

    if has_panel:
        pw = cfg["power"]
        sid = urllib.parse.quote(pw["server_id"], safe="")
        # For startmatch / apply_preset (not on legacy panel /api/live), check scrims guard then run via XML-RPC.
        if cmd in ("startmatch", "apply_preset"):
            ok, d = panel_json(pw, "GET", "server/" + sid)
            if not ok:
                return False, d
            if d.get("scrims"):
                return False, "this server is run by the scrim bot right now"
            return run_xmlrpc_live_command(cfg, cmd, args)
        if cmd not in PANEL_LIVE_CMDS:
            return False, "not supported by this agent"
        body = {"cmd": cmd}
        if cmd == "say":
            text = args.get("text")
            if not isinstance(text, str) or not text.strip():
                return False, "message missing"
            body["text"] = text
        elif cmd == "setnext":
            idx = args.get("index")
            if isinstance(idx, bool) or not isinstance(idx, int) or not 0 <= idx <= 999:
                return False, "map index missing"
            body["index"] = idx
        elif cmd in ("kick", "ban", "unban", "spec", "unspec", "guest", "points"):
            login = str(args.get("login") or "").strip()
            if not LOGIN_RE.fullmatch(login):
                return False, "invalid player login"
            body["login"] = login
            if cmd in ("kick", "ban") and isinstance(args.get("text"), str) and args["text"].strip():
                body["text"] = args["text"][:100]
            elif cmd == "points":
                pts = args.get("points")
                if isinstance(pts, bool) or not isinstance(pts, int) or not -9999 <= pts <= 9999:
                    return False, "invalid points value"
                body["points"] = pts
        elif cmd == "setting":
            name = str(args.get("name") or "").strip()
            if not name or SECRET_KEY.search(name):
                return False, "setting not allowed"
            body["name"] = name
            body["value"] = args.get("value", "")
        ok, d = panel_json(pw, "GET", "server/" + sid)
        if not ok:
            return False, d
        if d.get("scrims"):
            return False, "this server is run by the scrim bot right now"
        ok, d = panel_json(pw, "POST", "live/" + sid, body)
        if not ok:
            return False, d
        return True, short_msg(d.get("done")) or "%s sent" % cmd

    return run_xmlrpc_live_command(cfg, cmd, args)


def _script_base(script):
    return str(script or "").strip().replace("\\", "/").split("/")[-1].lower()


def _txt_setting(v):
    return ("1" if v else "0") if isinstance(v, bool) else "" if v is None else str(v)


def _apply_mode_files(cfg, args):
    """One-shot mode/preset apply (via local panel OR direct filesMode): merges cleanly,
    preserves untouched roster/maps/picks/match_key, clears per-match leftovers, and applies with fresh rev."""
    use_direct = not power_ready(cfg.get("power"))
    if use_direct:
        if not LF.files_ready(cfg):
            return False, "not supported by this agent"
        try:
            rs = LF.read_setup(cfg)
        except Exception as e:
            return False, short_msg("setup read failed (%s)" % type(e).__name__)
        d = rs["setup"]
        modes_resp = {"modes": rs["modes"], "settings": rs["settings"]}
        direct_avail = rs["available"]
        pw, sid = None, ""
    else:
        pw = cfg["power"]
        sid = urllib.parse.quote(pw["server_id"], safe="")
        ok, d = panel_json(pw, "GET", "server/" + sid)
        if not ok:
            return False, d
        ok, modes_resp = panel_json(pw, "GET", "modes")
        if not ok:
            return False, modes_resp
        direct_avail = []

    want_script = str(args.get("script") or "").strip()
    want_low = want_script.lower()
    want_base = _script_base(want_script)
    panel_modes = [m for m in (modes_resp.get("modes") or []) if isinstance(m, dict)]
    target_mode = next((m for m in panel_modes if str(m.get("script") or "").lower() == want_low), None)
    if target_mode is None:
        target_mode = next((m for m in panel_modes if _script_base(m.get("script")) == want_base), None)
    if target_mode is None:
        return False, short_msg("mode %s is not available on this server" % want_script)

    spec = {k: v for k, v in (modes_resp.get("settings") or {}).items() if isinstance(v, dict)}
    cur_settings = {k: _txt_setting(v) for k, v in (d.get("settings") or {}).items()}
    mode_overrides = {k: _txt_setting(v) for k, v in (target_mode.get("overrides") or {}).items()}
    mode_names = [str(n) for n in (target_mode.get("names") or []) if n not in ("S_Roster", "S_MapPicks")]
    same_mode = str(d.get("script") or "").lower() == str(target_mode.get("script") or "").lower()

    merged_settings = {}
    for n in mode_names:
        default_val = mode_overrides.get(n, _txt_setting(spec.get(n, {}).get("default")))
        if n in PER_MATCH_CLEAR:
            merged_settings[n] = default_val
        elif same_mode:
            merged_settings[n] = cur_settings.get(n, default_val)
        else:
            merged_settings[n] = mode_overrides.get(n, cur_settings.get(n, _txt_setting(spec.get(n, {}).get("default"))))

    raw_settings = args.get("settings") if isinstance(args.get("settings"), dict) else {}
    for k, v in raw_settings.items():
        if not isinstance(k, str) or k not in merged_settings or SECRET_KEY.search(k):
            continue
        merged_settings[k] = _txt_setting(v)
    ev = _CTRL_RE.sub("", str(args.get("event") or "")).strip()[:80]
    rd = _CTRL_RE.sub("", str(args.get("round") or "")).strip()[:80]
    if ev and "S_EventName" in merged_settings:
        merged_settings["S_EventName"] = ev
    if rd and "S_RoundName" in merged_settings:
        merged_settings["S_RoundName"] = rd

    cur_maps = [m.get("file") for m in (d.get("maps") or []) if isinstance(m, dict) and m.get("file")]
    picks = list(d.get("picks") or [])
    maps_note = ""
    wanted_maps = args.get("maps") if isinstance(args.get("maps"), list) else []
    if wanted_maps:
        pool = list(entries(d.get("maps"), ("file", "name")))
        extra_maps = direct_avail if use_direct else []
        if not use_direct and d.get("folder"):
            f_ok, fol = panel_json(pw, "GET", "folder/" + urllib.parse.quote(str(d["folder"]), safe=""))
            if f_ok:
                extra_maps = entries(fol.get("maps"), ("file", "name"))
        seen_files = {m["file"] for m in pool}
        for item in extra_maps:
            if item.get("file") and item["file"] not in seen_files:
                pool.append(item)
                seen_files.add(item["file"])
        by_file = {str(m["file"]).replace("\\", "/").lower(): m["file"] for m in pool if m.get("file")}
        by_base = {}
        for m in pool:
            if m.get("file"):
                b = str(m["file"]).replace("\\", "/").split("/")[-1].lower()
                by_base.setdefault(b, m["file"])
        matched = []
        for req in wanted_maps:
            norm = str(req).replace("\\", "/").lower()
            hit = by_file.get(norm) or by_base.get(norm.split("/")[-1])
            if hit and hit not in matched:
                matched.append(hit)
        if matched:
            cur_maps = matched
            picks = [""] * len(matched)
        else:
            maps_note = "; no preset maps matched (kept server maps)"
    if not cur_maps:
        return False, "server has no maps configured; pick maps in Match setup first"

    roster = entries(d.get("roster"), ("login", "name"))
    if isinstance(args.get("roster"), list):
        clean_r = []
        for entry in args["roster"][:128]:
            if not isinstance(entry, dict):
                continue
            login = str(entry.get("login") or "").strip()
            if not LOGIN_RE.fullmatch(login):
                continue
            nm = re.sub(r"[,:;<>&\"]", "", _CTRL_RE.sub("", str(entry.get("name") or login))).strip()[:32] or login
            clean_r.append({"login": login, "name": nm})
        roster = clean_r
    whitelist = args["whitelist"] if isinstance(args.get("whitelist"), bool) else bool(d.get("whitelist"))
    mk = str(args.get("matchKey") or "").strip() if "matchKey" in args else str(d.get("match_key") or "")
    if mk and not L.MATCH_KEY_RE.fullmatch(mk):
        return False, "invalid matchKey"

    action = args.get("action")
    action = "" if action in (None, "", "save") else str(action)
    if action not in ("", "start", "restart"):
        return False, "action must be save, start or restart"

    plan = {
        "script": target_mode["script"],
        "settings": merged_settings,
        "maps": cur_maps,
        "picks": picks[:len(cur_maps)] + [""] * max(0, len(cur_maps) - len(picks)),
        "roster": roster,
        "whitelist": whitelist,
        "match_key": mk,
    }
    if use_direct:
        try:
            power_fn = (lambda act: service_power(cfg["service"], act)) if service_ready(cfg.get("service")) else None
            res = LF.apply_setup(cfg, plan, d.get("rev"), action, power_fn=power_fn)
        except LF.Refused as e:
            return False, short_msg(e)
        except Exception as e:
            return False, short_msg("apply failed (%s)" % type(e).__name__)
    else:
        ok, res = panel_json(pw, "POST", "apply/" + sid, {"plan": plan, "rev": d.get("rev"), "action": action})
        if not ok:
            return False, res
    written = res.get("written")
    written = ", ".join(str(w) for w in written) if isinstance(written, list) else str(written or "none")
    label = str(args.get("name") or target_mode.get("label") or want_script).strip()[:40]
    msg = "%s (%s): wrote %s; backup %s; state %s%s" % (
        label, action or "save", written, res.get("backup") or "none", res.get("state") or "?", maps_note)
    return True, short_msg(msg)


def _apply_mode_live(cfg, args):
    """One-shot standalone XML-RPC mode switch + settings apply (volatile until server restart)."""
    if not cfg.get("live_controls") or power_ready(cfg.get("power")):
        return False, "not supported by this agent"
    want_script = str(args.get("script") or "").strip()
    if not want_script:
        return False, "mode script missing"
    want_base = _script_base(want_script)
    try:
        cur_info = _rpc_call_batch(cfg, [("GetScriptName", ())])[0]
        cur_script = (cur_info.get("CurrentValue") if isinstance(cur_info, dict) else str(cur_info or "")) or ""
        switched = False
        if _script_base(cur_script) != want_base:
            candidates = [want_script]
            if not want_script.lower().startswith("trackmania/"):
                for cand in ("Modes/TrackMania/" + want_script.split("/")[-1], "Modes/" + want_script.split("/")[-1]):
                    if cand not in candidates:
                        candidates.append(cand)
            set_ok = False
            last_err = None
            for cand in candidates:
                try:
                    _rpc_call_batch(cfg, [("SetScriptName", (cand,))])
                    set_ok = True
                    break
                except xmlrpclib.Fault as e:
                    last_err = e
            if not set_ok:
                return False, short_msg("could not set mode %s: %s" % (want_script, last_err.faultString if last_err else "failed"))
            _rpc_call_batch(cfg, [("NextMap", ())])
            deadline = time.monotonic() + 25.0
            while time.monotonic() < deadline:
                now_info = _rpc_call_batch(cfg, [("GetScriptName", ())])[0]
                now_script = (now_info.get("CurrentValue") if isinstance(now_info, dict) else str(now_info or "")) or ""
                if _script_base(now_script) == want_base:
                    switched = True
                    break
                time.sleep(0.5)
            if not switched:
                return False, short_msg("timed out waiting for %s to load after NextMap" % want_script)

        have = _rpc_call_batch(cfg, [("GetModeScriptSettings", ())])[0] or {}
        if not isinstance(have, dict):
            return False, "could not read running mode settings"
        updates = {}
        skipped = []
        raw_settings = args.get("settings") if isinstance(args.get("settings"), dict) else {}
        for k, v in raw_settings.items():
            if not isinstance(k, str) or k in ("S_Roster", "S_MapPicks") or SECRET_KEY.search(k):
                skipped.append(str(k))
                continue
            if k not in have:
                skipped.append(k)
                continue
            try:
                updates[k] = _coerce_setting_value(have[k], v)
            except ValueError:
                skipped.append(k)
        ev = _CTRL_RE.sub("", str(args.get("event") or "")).strip()[:80]
        rd = _CTRL_RE.sub("", str(args.get("round") or "")).strip()[:80]
        if ev and "S_EventName" in have:
            updates["S_EventName"] = ev
        if rd and "S_RoundName" in have:
            updates["S_RoundName"] = rd

        clean_roster = []
        if isinstance(args.get("roster"), list):
            for entry in args["roster"][:128]:
                if not isinstance(entry, dict):
                    continue
                login = str(entry.get("login") or "").strip()
                if not LOGIN_RE.fullmatch(login):
                    continue
                nm = re.sub(r"[,:;<>&\"]", "", _CTRL_RE.sub("", str(entry.get("name") or login))).strip()[:32] or login
                clean_roster.append((login, nm))
            if clean_roster and "S_Roster" in have:
                updates["S_Roster"] = ",".join("%s:%s" % (lg, nm) for lg, nm in clean_roster)

        mk = str(args.get("matchKey") or "").strip()
        before_mk = None
        wrote_mk = False
        if mk:
            if not L.MATCH_KEY_RE.fullmatch(mk):
                return False, "invalid matchKey"
            before_mk = _write_match_key(cfg, mk)
            wrote_mk = True

        guest_calls = []
        if args.get("whitelist") is True:
            guest_calls = _guest_changes(cfg, have, clean_roster)
        elif args.get("whitelist") is False:
            guest_calls = _guest_changes(cfg, have, [])

        try:
            if updates:
                _rpc_call_batch(cfg, [("SetModeScriptSettings", (updates,))])
            if guest_calls:
                _rpc_call_best_effort(cfg, guest_calls)
        except Exception:
            if wrote_mk:
                _restore_match_key(cfg, before_mk)
            raise

        label = str(args.get("name") or want_script).strip()[:40]
        parts = []
        if switched:
            parts.append("mode switched")
        if updates:
            parts.append("%d setting(s)" % len(updates))
        if skipped:
            parts.append("%d skipped" % len(skipped))
        if wrote_mk:
            parts.append("match %s" % mk)
        return True, short_msg("applied %s live (%s)" % (label, ", ".join(parts) or "no changes"))
    except xmlrpclib.Fault as e:
        return False, short_msg("server said: %s" % e.faultString)
    except (OSError, ConnectionError, RuntimeError, struct.error, xmlrpclib.Error, ExpatError) as e:
        return False, short_msg("server not reachable (%s)" % type(e).__name__)


def run_apply_mode(cfg, args):
    args = args if isinstance(args, dict) else {}
    target = args.get("target")
    if target == "files":
        return _apply_mode_files(cfg, args)
    if target == "live":
        return _apply_mode_live(cfg, args)
    return False, "apply_mode requires target files or live"


def run_command(cfg, cmd):
    if cmd in POWER_CMDS:
        if power_ready(cfg.get("power")):
            return panel_power(cfg["power"], cmd)
        if service_ready(cfg.get("service")):
            return service_power(cfg["service"], cmd)
    return False, "not supported by this agent"


def post_result(store, cid, ok, message, data=None):
    """Retry the RESULT a few times; the command itself is never run again."""
    body = {"ok": bool(ok), "message": message}
    if data is not None:
        body["data"] = data
    for attempt in range(RESULT_TRIES):
        code, text, retry = store.site.post("/api/agent/commands/%d/result" % cid, body, MAX_RESULT_BYTES)
        if 200 <= code < 300 or code == 409:
            return True
        if code == 400:
            log("site refused the result of command %d (%s); dropped" % (cid, short(text)))
            return False
        if code == 401:
            return False
        if code == 429:
            time.sleep(retry_after(retry))
        else:
            time.sleep(RESULT_BACKOFF * (2 ** attempt))
    log("could not deliver the result of command %d; dropped (command not re-run)" % cid)
    return False


def poll_wait(hint):
    try:
        ms = int(hint)
    except (TypeError, ValueError):
        ms = POLL_DEFAULT_MS
    return max(min(max(ms, POLL_MIN_MS), POLL_MAX_MS) / 1000.0, POLL_FLOOR)


def poll_once(cfg, store, last):
    """One poll + execution -> (new last id, seconds to wait)."""
    code, text, retry = store.site.get("/api/agent/commands?after=%d" % last)
    if code == 429:
        return last, retry_after(retry)
    if code == 401:
        return last, POLL_FLOOR
    if not 200 <= code < 300:
        return last, 5.0 if code == 0 else 15.0
    try:
        data = json.loads(text)
        cmds = data.get("commands") or []
        hint = data.get("pollHint")
        site_server_id = str(data.get("serverId") or "")
    except (ValueError, AttributeError):
        return last, poll_wait(None)
    if site_server_id:
        saved = load_state(cfg)
        if saved["serverId"] and saved["serverId"] != site_server_id:
            log("server id changed on site; resetting command cursor from %d to 0" % last)
            last = 0
            save_last_id(cfg, 0, site_server_id)
            return 0, POLL_FLOOR
        if not saved["serverId"]:
            save_last_id(cfg, last, site_server_id)
    batch_start = time.monotonic()
    ran_any = False
    valid_cmds = [c for c in cmds if isinstance(c, dict) and isinstance(c.get("id"), int) and not isinstance(c.get("id"), bool)]
    for c in sorted(valid_cmds, key=lambda c: c["id"]):
        if c["id"] <= last or store.stop:
            continue                                   # old / repeated id: never run twice
        last = c["id"]
        save_last_id(cfg, last, site_server_id or None)    # BEFORE running: a crash never re-runs it
        cmd = str(c.get("cmd") or "")
        result_data = None
        try:
            raw_age = c.get("ageMs")
            extra_ms = (time.monotonic() - batch_start) * 1000.0 if ran_any else 0.0
            age = (raw_age + extra_ms) if (
                isinstance(raw_age, (int, float)) and not isinstance(raw_age, bool)
            ) else None
            ran_any = True
            if cmd in ("start", "stop", "restart", "apply_setup", "apply_mode") and age is not None and age > POWER_MAX_AGE_MS:
                ok, msg = False, "too old, not run"         # a stale start / stop / save must not fire
            elif cmd == "apply_mode":
                ok, msg = run_apply_mode(cfg, c.get("args"))
            elif cmd in FILES_CMDS:
                ok, msg, result_data = run_files_command(cfg, cmd, c.get("args"))
            elif cmd in LIVE_CMDS:
                ok, msg = run_live_command(cfg, cmd, c.get("args"), age)
            else:
                ok, msg = run_command(cfg, cmd)
        except Exception as e:
            ok, msg, result_data = False, "agent error (%s)" % type(e).__name__, None
        log("command %d %s by %s: %s" % (last, cmd[:30], str(c.get("by") or "?")[:40], "ok" if ok else msg))
        post_result(store, last, ok, msg, result_data)
    return last, poll_wait(hint)


def command_loop(cfg, store):
    """Own thread; needs only the site, never the game connection."""
    last = load_last_id(cfg)
    wait = 0.0
    while not store.stop:
        store.site_stop.wait(wait)
        if store.stop:
            break
        if store.site.paused():
            wait = 1.0
            continue
        try:
            last, wait = poll_once(cfg, store, last)
        except Exception as e:
            log("command loop error: %r" % e)
            wait = 5.0


# ---------------------------------------------------------------- chat (callback connection)

def make_chat_commands(cfg, store):
    """The in-game chat commands, if agent.json turns them on. They use the same live actions as the site's buttons."""
    if not cfg.get("chat_commands"):
        return None
    pw = cfg.get("power") or {}

    def live(cmd, args):
        if power_ready(pw):
            return run_live_command(cfg, cmd, args, 0)          # the panel path, scrim-bot guard included
        return run_xmlrpc_live_command(cfg, cmd, args)

    def guard():
        if power_ready(pw):
            ok, d = panel_json(pw, "GET", "server/" + urllib.parse.quote(pw["server_id"], safe=""))
            if ok and d.get("scrims"):
                return "this server is run by the scrim bot right now"
        return ""

    rpc = lambda calls: _rpc_call_batch(cfg, calls)             # noqa: E731
    report = lambda login, name, text: store.chat(login, name, text, "report")   # noqa: E731
    rounds = os.path.join(cfg["out_dir"], "rounds.jsonl")
    log("in-game chat commands: on, %d admin(s)" % len({LC.to_login(a) for a in cfg.get("chat_admins") or []}))
    return LC.ChatCommands(cfg.get("chat_admins") or [], cfg.get("chat_tag"), live, rpc, strip, store.match_key,
                           rounds, report, guard, log)


class ChatTap:
    def __init__(self, store, gbx, commands=None):
        self.store = store
        self.gbx = gbx
        self.commands = commands
        self.names = {}
        try:
            for p in gbx.call("GetPlayerList", 200, 0, 1) or []:
                if p.get("Login"):
                    self.names[p["Login"]] = strip(p.get("NickName") or p["Login"])
        except Exception:
            pass

    def name(self, login):
        if login not in self.names:
            try:
                self.gbx.sock.settimeout(5.0)
                self.names[login] = strip((self.gbx.call("GetPlayerInfo", login, 1) or {}).get("NickName") or login)
            except (xmlrpclib.Fault, xmlrpclib.ProtocolError, ValueError, TypeError, KeyError):
                self.names[login] = login
            finally:
                try:
                    self.gbx.sock.settimeout(None)
                except OSError:
                    pass
        return self.names[login]

    def handle(self, data):
        """Logs bad chat callbacks, but lets socket/transport errors propagate so run() cleanly reconnects."""
        try:
            params, method = xmlrpclib.loads(data)
            if method == "ManiaPlanet.PlayerChat" and len(params) >= 3:
                uid, login, text = params[0], params[1], str(params[2])
                if uid == 0 or not login or not text.strip():
                    return                                  # ignore the server's own system messages
                if text.lstrip().startswith("/"):
                    if self.commands is not None:
                        self.commands.on_chat(login, text)  # runs it (or ignores it); never sent to the site
                    return                                  # server commands can carry secrets: never sent
                self.store.chat(login, self.name(login), text, "chat")
            elif method == "ManiaPlanet.PlayerConnect" and params:
                login = params[0]
                self.names.pop(login, None)
                self.store.chat(login, self.name(login), "joined", "join")
            elif method == "ManiaPlanet.PlayerDisconnect" and params:
                login = params[0]
                name = self.names.pop(login, None) or login
                self.store.chat(login, name, "left", "leave")
        except (OSError, ConnectionError, TimeoutError):
            raise
        except Exception as e:
            log("skipped a bad chat callback: %r" % e)


def run(cfg, store):
    delay = cfg["reconnect_seconds"]
    commands = make_chat_commands(cfg, store)
    while True:
        gbx = None
        try:
            host, port, login, password = L.resolve_xmlrpc(cfg)
            gbx = L.GbxRemote(host, port)
            L.handshake(gbx, cfg, login=login, password=password)
            tap = ChatTap(store, gbx, commands)
            log("connected to %s:%s" % (host, port))
            delay = cfg["reconnect_seconds"]
            for data in gbx.frames():
                L.handle_frame(store, cfg, data)
                tap.handle(data)
        except KeyboardInterrupt:
            raise
        except Exception as e:
            log("connection lost (%s: %s), retry in %.0fs" % (type(e).__name__, e, delay))
            time.sleep(delay)
            delay = min(delay * 2, 60)
        finally:
            if gbx is not None:
                try:
                    gbx.sock.close()
                except OSError:
                    pass


# ---------------------------------------------------------------- main

def doctor(cfg, access=os.access, isfile=os.path.isfile, run=subprocess.run, platform=sys.platform,
           isdir=os.path.isdir):
    """Setup self-check. Returns [(level, text)], level = "ok" / "warn" / "fix".
    "fix" = something the config asks for cannot work yet; "warn" = worth a look. Never raises, prints nothing,
    never includes a password, key or URL. Pure: the OS probes are injected so tests can fake them."""
    out = []
    linux = str(platform).startswith("linux")
    name = os.path.splitext(os.path.basename(str(cfg.get("config_path") or "agent.json")))[0] or "agent"

    def hint():
        if linux:
            return "run: sudo bash scripts/setup.sh %s" % name
        return "the agent's user needs write access"

    def sudo_hint():
        return "run: sudo bash scripts/setup.sh %s" % name

    s = cfg.get("server")
    if isinstance(s, dict):
        raw_pw = str(s.get("password") or "")
        need_pw = (not raw_pw) or (raw_pw == "CHANGE-ME")
        need_port = not s.get("port_explicit", True)
        cfg_path = L.dedicated_cfg_path(cfg)
        if need_pw or need_port:
            if cfg_path:
                if isfile(cfg_path):
                    try:
                        _, file_pw = LF.read_dedicated_xmlrpc(cfg_path, login=s.get("login") or "SuperAdmin")
                        if need_pw and file_pw is None:
                            out.append(("fix", "server.password is not set and %s has no %s password"
                                        % (cfg_path, s.get("login") or "SuperAdmin")))
                        else:
                            out.append(("ok", "XML-RPC credentials read from %s" % cfg_path))
                    except RuntimeError as e:
                        out.append(("fix", str(e)))
                else:
                    out.append(("fix", "cannot read XML-RPC credentials: %s does not exist" % cfg_path))
            elif need_pw:
                out.append(("fix", "set server.password or files.dedicated_cfg"))
    f = cfg.get("files") or {}
    if f.get("match_settings") or f.get("dedicated_cfg"):
        for key, optional in (("match_settings", False), ("dedicated_cfg", False), ("guestlist", True), ("match_key", True)):
            path = f.get(key)
            if not path:
                continue
            folder = os.path.dirname(path) or "."
            if isfile(path):
                bad = []
                if not access(path, os.W_OK):
                    bad.append("file")
                if not access(folder, os.W_OK):
                    bad.append("folder (atomic writes need it)")
                if bad:
                    out.append(("fix", "files.%s %s: not writable (%s); %s" % (key, path, " and ".join(bad), hint())))
                else:
                    out.append(("ok", "files.%s writable" % key))
            elif not optional:
                out.append(("fix", "files.%s %s does not exist; check the path in the files block" % (key, path)))
            elif access(folder, os.W_OK):
                out.append(("ok", "files.%s will be created in %s (writable)" % (key, folder)))
            else:
                out.append(("fix", "files.%s %s: the folder is not writable; %s" % (key, folder, hint())))
        mroot = str(f.get("maps_root") or "")
        mfolder = str(f.get("maps_folder") or "").strip().strip("/\\")
        mconv = "maps_root = the server's Maps folder, maps_folder = the subfolder inside it"
        if mroot:
            if not isdir(mroot) or not access(mroot, os.R_OK):
                out.append(("warn", "files.maps_root %s does not exist or is not readable (%s): map lists and validation will fail"
                            % (mroot, mconv)))
            elif mfolder and not isdir(os.path.join(mroot, mfolder)):
                out.append(("warn", "files.maps_folder %r is not a folder inside maps_root %s (%s)" % (mfolder, mroot, mconv)))
        spec = f.get("modes_spec") or ""
        if not spec or not isfile(spec):
            out.append(("fix", "modes_spec.json is missing (%s): files mode is off; run the updater or copy it next to the agent"
                        % (spec or "no path")))
    svc = cfg.get("service") or {}
    unit = str(svc.get("unit") or "").strip()
    if unit:
        if not service_ready(svc):
            out.append(("fix", "service.unit %r is not a valid systemd unit name" % unit))
        elif not svc.get("sudo", True):
            out.append(("ok", "service: %s (sudo off, the agent's user must run systemctl itself)" % unit))
        elif not linux:
            out.append(("warn", "service block only works on Linux with systemd"))
        elif not isfile("/usr/bin/systemctl"):
            out.append(("warn", "/usr/bin/systemctl does not exist: the service block cannot work here"))
        else:
            missing = []
            for action in ("start", "stop", "restart"):
                try:
                    r = run(["sudo", "-n", "-l", "/usr/bin/systemctl", action, unit],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5)
                    code = getattr(r, "returncode", 1)
                except Exception:
                    code = 1
                if code != 0:
                    missing.append(action)
            if not missing:
                out.append(("ok", "service: sudo may start, stop and restart %s without a password" % unit))
            else:
                out.append(("fix", "sudo can't run systemctl %s %s without a password (sudoers rule missing or partial, or "
                            "NoNewPrivileges=true in the agent's unit); %s" % ("/".join(missing), unit, sudo_hint())))
    if cfg.get("chat_commands") and not cfg.get("chat_admins"):
        out.append(("warn", "nobody can use admin commands: add your login to chat_admins"))
    up = cfg.get("upload") or {}
    if up.get("url") and site_ready(cfg.get("site") or {"url": "", "key": ""}):
        out.append(("warn", "upload block set: rounds already reach Race Control through TMAsia Server Controller when the "
                    "server has a Race Control link there; keep only one path or rounds are sent twice"))
    if not cfg.get("live_controls") and not power_ready(cfg.get("power")):
        out.append(("warn", "match controls are off (live_controls is false): the site cannot pause, skip or start matches"))
    return out


def sanitize_doctor_text(text):
    """Strip Unicode Cc (control) and Cf (format/zero-width/bidi) chars BEFORE truncating to 220 UTF-16 code units."""
    clean = "".join(ch for ch in str(text or "") if unicodedata.category(ch) not in ("Cc", "Cf")).strip()
    out, units = [], 0
    for ch in clean:
        u = 2 if ord(ch) > 0xFFFF else 1
        if units + u > MAX_DOCTOR_TEXT:
            break
        out.append(ch)
        units += u
    return "".join(out)


def doctor_payload(items):
    """Convert doctor(cfg) tuples into site-safe [{level, text}] (warn/fix only, fix first, max 12 items)."""
    fixes, warns = [], []
    for level, text in (items or ()):
        if level not in ("fix", "warn"):
            continue
        clean = sanitize_doctor_text(text)
        if not clean:
            continue
        (fixes if level == "fix" else warns).append({"level": level, "text": clean})
    return (fixes + warns)[:MAX_DOCTOR_ITEMS]


def doctor_for_site(cfg, force=False):
    now = time.monotonic()
    if force or _DOCTOR_CACHE["at"] == 0.0 or now - _DOCTOR_CACHE["at"] >= DOCTOR_REFRESH:
        try:
            items = doctor(cfg)
        except Exception:
            items = []
        _DOCTOR_CACHE["items"] = doctor_payload(items)
        _DOCTOR_CACHE["at"] = now
    return list(_DOCTOR_CACHE["items"])


def doctor_summary(items):
    n = {"ok": 0, "warn": 0, "fix": 0}
    for level, _ in items:
        n[level] = n.get(level, 0) + 1
    return "doctor: %d ok, %d warning(s), %d to fix" % (n["ok"], n["warn"], n["fix"])


def startup_doctor(cfg):
    """One doctor run at agent start; fix-level lines go to the log (journalctl) as WARNING."""
    try:
        items = doctor(cfg)
    except Exception as e:
        log("WARNING: doctor failed (%s)" % type(e).__name__)
        return
    _DOCTOR_CACHE["items"] = doctor_payload(items)
    _DOCTOR_CACHE["at"] = time.monotonic()
    for level, text in items:
        if level == "fix":
            log("WARNING: " + text)


def check(cfg):
    if not site_ready(cfg["site"]):
        print("check failed: set site.url (https://...) and site.key in the config", file=sys.stderr)
        return 1
    files_probe_due(cfg)
    live_probe_due(cfg)
    caps = capabilities(cfg)
    print("setup commands (filesMode):", "on" if caps["filesMode"] else "off")
    print("match controls (live):", "on" if caps["live"] else "off")
    print("in-game chat commands:", "on" if caps["chatCommands"] else "off")
    items = doctor(cfg)
    for level, text in items:
        print("  [%s] %s" % (level.upper() if level == "fix" else level, text))
    print(doctor_summary(items))
    doc_items = doctor_payload(items)
    gbx = None
    try:
        host, port, login, password = L.resolve_xmlrpc(cfg)
        gbx = L.GbxRemote(host, port)
        L.handshake(gbx, cfg, login=login, password=password)
        print("server:", gbx.call("GetServerName"))
        st = site_status(gbx, capabilities(cfg), doctor_items=doc_items)
        print("mode script:", st.get("script"))
        print("map:", st.get("map"))
        print("players:", len(st["players"]))
    except Exception as e:
        print("check failed (game server): %r" % e, file=sys.stderr)
        return 1
    finally:
        if gbx is not None:
            try:
                gbx.sock.close()
            except OSError:
                pass
    body = fit_status({**st, "at": ms_iso()})
    site = Site(cfg["site"]["url"], cfg["site"]["key"])
    code, text, _ = site.post("/api/agent/status", body, MAX_STATUS_BYTES)
    if code == 400 and "doctor" in body:
        fallback = dict(body)
        fallback.pop("doctor", None)
        code, text, _ = site.post("/api/agent/status", fallback, MAX_STATUS_BYTES)
    print("site: HTTP %s %s" % (code, short(text) if not 200 <= code < 300 else "ok"))
    return 0 if 200 <= code < 300 else 1


def main(argv):
    args = [a for a in argv[1:] if not a.startswith("--")]
    if not args:
        print(__doc__)
        return 2
    cfg = load_agent_config(args[0])
    if cfg["server"]["host"] not in ("127.0.0.1", "localhost", "::1"):
        print("WARNING: XML-RPC is plain text; %s is not loopback, the password crosses the network readable."
              % cfg["server"]["host"], file=sys.stderr)
    site_url = cfg["site"]["url"]
    if site_url.startswith("http://") and urllib.parse.urlparse(site_url).hostname not in LOOPBACK:
        print("WARNING: site.url uses plain HTTP (%s); the agent key crosses the network readable. Use https://."
              % site_url, file=sys.stderr)
    pw = cfg["power"]
    if any(pw.values()) and not power_ready(pw):
        why = ("panel_url must be on this machine (127.0.0.1 / localhost)"
               if pw["panel_url"] and not panel_loopback(pw["panel_url"])
               else "power needs panel_url, panel_token and server_id")
        print("WARNING: start / stop / restart disabled: %s" % why, file=sys.stderr)
    svc = cfg.get("service") or {}
    if svc.get("unit") and not service_ready(svc):
        print("WARNING: direct service start / stop / restart disabled: invalid service.unit %r" % svc["unit"], file=sys.stderr)
    if "--check" in argv:
        return check(cfg)
    startup_doctor(cfg)
    lock = L.take_lock(cfg["out_dir"])
    if not lock:
        return 1
    store = AgentStore(cfg)
    if cfg["upload"]["url"]:
        threading.Thread(target=store.uploader, daemon=True).start()
        store.wake.set()
        if cfg["upload"]["status"]:
            if L.status_url(cfg):
                threading.Thread(target=L.status_loop, args=(cfg, store), daemon=True).start()
            else:
                log("upload.status is on but the url does not end in /rounds: set upload.status_url")
    workers = []
    if site_ready(cfg["site"]):
        for target, t_args in (
            (store.site_uploader, ()),
            (status_loop, (cfg, store)),
            (command_loop, (cfg, store)),
        ):
            th = threading.Thread(target=target, args=t_args, daemon=True)
            th.start()
            workers.append(th)
    else:
        log("site.url / site.key not set: running as the plain listener")
    try:
        run(cfg, store)
    except KeyboardInterrupt:
        pass
    finally:
        store.stop = True
        store.site_stop.set()
        for th in workers:
            th.join(timeout=10)
        L.release_lock(lock)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

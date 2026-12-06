#!/usr/bin/env python3
"""TMAsiaServ listener: records TMID.* / LVY.* / TMASIASERV.* mode callbacks from a Trackmania 2020 Dedicated Server.

    python tmasiaserv_listener.py config.json            run (reconnects forever)
    python tmasiaserv_listener.py config.json --check    connect, print server / mode / map, exit 0 or 1

Python 3.8+, standard library only. Talks GBXRemote 2 (XML-RPC) to the server, normally on 127.0.0.1.
Writes JSONL + CSV files into out_dir, and optionally uploads rounds/status directly to Race Control.
"""
import csv
import datetime
import json
import os
import re
import socket
import struct
import sys
import threading
import time
import urllib.error
import urllib.request
import xmlrpc.client as xmlrpclib

try:
    import tmasiaserv_files as _LF
except ImportError:
    _LF = None

RETRY_SECONDS = 60            # upload retry interval (tests shorten it)
API_VERSION = "2023-04-24"
RESULT_NAMES = ("TMID.Cup.RoundResult", "TMID.TA.MapResult", "TMID.Duo.Result")
MATCH_NAMES = ("TMID.Map.Start", "TMID.Match.Start", "TMID.Match.End")
# Race Control wire format = Recorder/round_recorder.py (kind per callback; the Duo result is never uploaded)
KIND_BY_NAME = {"TMID.Cup.RoundResult": "cup-round", "TMID.TA.MapResult": "ta-map",
                "TMID.Match.Start": "match-start", "TMID.Map.Start": "map-start", "TMID.Match.End": "match-end"}
MATCH_KEY_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
STATUS_HEARTBEAT = 60
RECORDER_ID = "tmasiaserv_listener/1.0"
MAX_ROUND_BYTES = 256 * 1024
MAX_STATUS_BYTES = 64 * 1024
MAX_FRAME_BYTES = 16 * 1024 * 1024
MAX_BANNER_BYTES = 64


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "redirects not allowed", headers, fp)


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirect())


def _replace_atomic(tmp, dst):
    """Atomic replace with brief retry on Windows when another thread/AV briefly holds the target open."""
    for attempt in range(5):
        try:
            os.replace(tmp, dst)
            return
        except PermissionError:
            if os.name != "nt" or attempt == 4:
                raise
            time.sleep(0.02 * (attempt + 1))

ROUND_COLS = ["date", "matchId", "eventName", "roundName", "mapName", "round", "valid", "login", "name",
              "position", "time_ms", "dnf", "roundPoints", "totalPoints", "status", "winnerRank"]
TA_BASE = ["date", "matchId", "eventName", "mapName", "login", "name", "time_ms", "position"]
DUO_COLS = ["date", "matchId", "eventName", "mapName", "team", "position", "cps", "driveMs"]


def canonical_name(name):
    """Normalises LVY.* and TMASIASERV.* callback names to TMID.* so all prefixes record and upload identically."""
    if not isinstance(name, str):
        return name
    if name.startswith("LVY."):
        return "TMID." + name[4:]
    if name.startswith("TMASIASERV."):
        return "TMID." + name[11:]
    return name


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- config

def load_config(path):
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    raw_srv = raw.get("server") if isinstance(raw.get("server"), dict) else {}
    srv = dict({"host": "127.0.0.1", "port": 5000, "login": "SuperAdmin", "password": "", "dedicated_cfg": ""}, **raw_srv)
    if srv.get("port") is None:
        srv["port"] = 5000
    srv["port_explicit"] = "port" in raw_srv and raw_srv.get("port") is not None
    srv["dedicated_cfg"] = str(srv.get("dedicated_cfg") or "").strip()
    up = dict({"url": "", "token": "", "match_key": "", "match_key_file": "", "status": False,
               "status_seconds": 5}, **raw.get("upload", {}))
    raw_prefix = raw.get("prefix")
    if isinstance(raw_prefix, str):
        prefix = (raw_prefix,) if raw_prefix else ("TMID.", "LVY.", "TMASIASERV.")
    elif isinstance(raw_prefix, (list, tuple)) and raw_prefix:
        prefix = tuple(str(p) for p in raw_prefix if p)
    else:
        prefix = ("TMID.", "LVY.", "TMASIASERV.")
    return {"server": srv, "name": raw.get("name") or "server", "out_dir": raw.get("out_dir", "./tmasiaserv-data"),
            "utc_offset_hours": float(raw.get("utc_offset_hours", 0)),
            "reconnect_seconds": float(raw.get("reconnect_seconds", 5)),
            "upload": up, "prefix": prefix, "config_path": os.path.abspath(path)}


def dedicated_cfg_path(cfg):
    s = cfg.get("server") or {}
    f = cfg.get("files") or {}
    p = str(s.get("dedicated_cfg") or "").strip()
    if p:
        if not os.path.isabs(p):
            base = str(f.get("userdata") or "").strip() or os.path.dirname(str(cfg.get("config_path") or ""))
            if base:
                p = os.path.join(base, p)
        return p
    return str(f.get("dedicated_cfg") or "").strip()


def resolve_xmlrpc(cfg):
    """Return (host, port, login, password), reading port/password from dedicated_cfg.txt on each connect when needed.
    Password auto-reads when omitted, empty or 'CHANGE-ME'; port auto-reads only when omitted in raw JSON."""
    s = cfg["server"]
    host = s["host"]
    port = int(s.get("port") or 5000)
    login = str(s.get("login") or "SuperAdmin")
    raw_pw = str(s.get("password") or "")
    need_pw = (not raw_pw) or (raw_pw == "CHANGE-ME")
    need_port = not s.get("port_explicit", True)
    cfg_path = dedicated_cfg_path(cfg)
    if (need_pw or need_port) and cfg_path:
        if _LF is None:
            raise RuntimeError("tmasiaserv_files is required to read dedicated_cfg %s" % cfg_path)
        file_port, file_pw = _LF.read_dedicated_xmlrpc(cfg_path, login=login)
        if need_port and file_port is not None:
            port = file_port
        if need_pw:
            if file_pw is None:
                raise RuntimeError("no %s level in dedicated_cfg %s" % (login, cfg_path))
            raw_pw = file_pw
    return host, port, login, raw_pw


# ---------------------------------------------------------------- GBXRemote 2 transport

class GbxRemote:
    """4-byte size + 4-byte handle framing. Our calls use handles >= 0x80000000, callbacks are below."""

    def __init__(self, host, port):
        self.sock = socket.create_connection((host, port), timeout=15)
        self.handle = 0x80000000
        self.pending = []
        try:
            size = struct.unpack("<I", self._recv(4))[0]
            if not 0 < size <= MAX_BANNER_BYTES:
                raise RuntimeError("unexpected banner size %d" % size)
            banner = self._recv(size).decode("utf-8", "replace")
            if banner != "GBXRemote 2":
                raise RuntimeError("unexpected banner %r" % banner)
        except Exception:
            try:
                self.sock.close()
            except OSError:
                pass
            raise

    def _recv(self, n):
        if n > MAX_FRAME_BYTES:
            raise RuntimeError("frame too large (%d bytes)" % n)
        chunks = []
        got = 0
        while got < n:
            chunk = self.sock.recv(n - got)
            if not chunk:
                raise ConnectionError("server closed the connection")
            chunks.append(chunk)
            got += len(chunk)
        return b"".join(chunks)

    def call(self, method, *params):
        self.handle += 1
        body = xmlrpclib.dumps(params, methodname=method).encode("utf-8")
        self.sock.sendall(struct.pack("<II", len(body), self.handle) + body)
        while True:
            size, handle = struct.unpack("<II", self._recv(8))
            if size > MAX_FRAME_BYTES:
                raise RuntimeError("frame too large (%d bytes)" % size)
            data = self._recv(size)
            if handle == self.handle:
                out, _ = xmlrpclib.loads(data)       # raises xmlrpclib.Fault on a fault reply
                return out[0] if out else None
            if handle < 0x80000000:
                self.pending.append(data)            # a callback arrived while waiting: keep it

    def frames(self):
        """Yield raw callback payloads forever (blocks)."""
        self.sock.settimeout(None)
        while True:
            while self.pending:
                yield self.pending.pop(0)
            size, handle = struct.unpack("<II", self._recv(8))
            if size > MAX_FRAME_BYTES:
                raise RuntimeError("frame too large (%d bytes)" % size)
            data = self._recv(size)
            if handle < 0x80000000:
                yield data


def handshake(gbx, cfg, login=None, password=None):
    if login is None or password is None:
        _, _, login, password = resolve_xmlrpc(cfg)
    if not gbx.call("Authenticate", login, password):
        raise RuntimeError("Authenticate refused")
    gbx.call("SetApiVersion", API_VERSION)
    gbx.call("EnableCallbacks", True)
    try:
        gbx.call("TriggerModeScriptEventArray", "XmlRpc.EnableCallbacks", ["true"])
    except xmlrpclib.Fault:
        pass                                          # older / other modes: not fatal


# ---------------------------------------------------------------- files, CSV, upload

def now_iso():
    """Recorder format: UTC, whole seconds, +00:00."""
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def utc_iso():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class Store:
    """All file output. One lock: the XML-RPC thread appends, the upload thread rewrites the pending file."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.dir = cfg["out_dir"]
        os.makedirs(self.dir, exist_ok=True)
        self.lock = threading.Lock()
        self.drain_lock = threading.Lock()   # one drain at a time: no record posted twice
        self.pending_path = os.path.join(self.dir, "upload-pending.jsonl")
        self.wake = threading.Event()
        self.stop = False

    def path(self, name):
        return os.path.join(self.dir, name)

    def append_json(self, name, obj):
        with self.lock, open(self.path(name), "a", encoding="utf-8") as f:
            f.write(json.dumps(obj, ensure_ascii=False) + "\n")

    def append_csv(self, name, cols, rows):
        if not rows:
            return
        p = self.path(name)
        with self.lock:
            new = not os.path.exists(p) or os.path.getsize(p) == 0
            with open(p, "a", encoding="utf-8-sig" if new else "utf-8", newline="") as f:
                w = csv.writer(f)
                if new:
                    w.writerow(cols)
                w.writerows(rows)

    def local_date(self):
        tz = datetime.timezone(datetime.timedelta(hours=self.cfg["utc_offset_hours"]))
        return datetime.datetime.now(tz).strftime("%Y-%m-%d %H:%M:%S")

    # -- Race Control upload: records (recorder shape) go to the pending file, the uploader thread drains it
    def match_key(self):
        """Race Control match ID, read fresh every time (configured file > config value > out_dir/match_key.txt)."""
        up = self.cfg["upload"]
        key = ""
        path = up.get("match_key_file") or ("" if up.get("match_key") else os.path.join(self.dir, "match_key.txt"))
        if path:
            with self.lock:
                for attempt in range(3):
                    try:
                        with open(path, encoding="utf-8") as f:
                            key = f.read().strip()
                        break
                    except FileNotFoundError:
                        return ""
                    except PermissionError:
                        if os.name != "nt" or attempt == 2:
                            return ""
                        time.sleep(0.02)
                    except OSError:
                        return ""
        elif up.get("match_key"):
            key = str(up.get("match_key") or "").strip()
        return key if MATCH_KEY_RE.fullmatch(key) else ""

    def with_key(self, record):
        record["recorder"] = RECORDER_ID
        record["serverName"] = self.cfg["name"]
        key = self.match_key()
        if key:
            record["matchKey"] = key
        return record

    def queue(self, record):
        if not self.cfg["upload"]["url"]:
            return
        self.append_json("upload-pending.jsonl", record)
        self.wake.set()

    def _send(self, url, body, limit):
        up = self.cfg["upload"]
        data = json.dumps(body).encode("utf-8")
        if len(data) > limit:
            log("WARNING: a %s record is %d KB, over the %d KB limit: kept in pending, not sent"
                % (body.get("kind", "?"), len(data) // 1024, limit // 1024))
            return False
        req = urllib.request.Request(url, data, method="POST", headers={
            "Content-Type": "application/json", "X-LVY-Token": up["token"], "X-TMID-Token": up["token"]})
        with _NO_REDIRECT_OPENER.open(req, timeout=20) as r:
            return 200 <= r.status < 300

    def post(self, body):
        return self._send(self.cfg["upload"]["url"], body, MAX_ROUND_BYTES)

    def drain(self):
        with self.drain_lock:
            self._drain()

    def _drain(self):
        """Send pending records in order; stop at the first failure and keep it and the rest (as the recorder does).
        An oversized record is kept and skipped so it does not block the others."""
        with self.lock:
            if not os.path.exists(self.pending_path):
                return
            with open(self.pending_path, encoding="utf-8") as f:
                lines = [ln for ln in f.read().splitlines() if ln.strip()]
        if not lines:
            return
        left = []
        for i, ln in enumerate(lines):
            try:
                body = json.loads(ln)
            except (ValueError, TypeError):
                log("dropped a corrupt line from upload-pending.jsonl")
                continue
            try:
                if len(json.dumps(body).encode("utf-8")) > MAX_ROUND_BYTES:
                    self.post(body)                   # logs the warning, returns False
                    left.append(ln)
                    continue
                ok = self.post(body)
            except Exception as e:                    # network, HTTP error: keep it for later
                log("upload failed (%s), %d record(s) kept for retry" % (type(e).__name__, len(lines) - i))
                ok = False
            if not ok:
                left.extend(lines[i:])
                break
        with self.lock:
            # lines appended while we were posting are not in `lines`: keep them too
            with open(self.pending_path, encoding="utf-8") as f:
                now = [ln for ln in f.read().splitlines() if ln.strip()]
            extra = now[len(lines):]
            tmp = self.pending_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write("".join(x + "\n" for x in left + extra))
                f.flush()
                os.fsync(f.fileno())
            _replace_atomic(tmp, self.pending_path)

    def uploader(self):
        """Background thread; never touches the XML-RPC socket."""
        while not self.stop:
            self.wake.wait(RETRY_SECONDS)
            self.wake.clear()
            try:
                self.drain()
            except Exception as e:
                log("uploader error: %r" % e)
            # a failure leaves lines in the pending file: the next timed wake is the retry


def g(d, key, default=""):
    v = d.get(key, default) if isinstance(d, dict) else default
    return default if v is None else v


def rows_for(store, env):
    """CSV rows from one envelope. Tolerant of missing fields."""
    name, d = canonical_name(env["name"]), env["data"]
    if not isinstance(d, dict):
        return
    date = store.local_date()
    if name == "TMID.Cup.RoundResult":
        rows = [[date, g(d, "matchId"), g(d, "eventName"), g(d, "roundName"), g(d, "mapName"), g(d, "round"),
                 g(d, "valid"), g(p, "login"), g(p, "name"), g(p, "position"), g(p, "time"), g(p, "dnf"),
                 g(p, "roundPoints"), g(p, "totalPoints"), g(p, "status"), g(p, "winnerRank")]
                for p in g(d, "players", []) if isinstance(p, dict)]
        store.append_csv("rounds.csv", ROUND_COLS, rows)
    elif name == "TMID.TA.MapResult":
        players = [p for p in g(d, "players", []) if isinstance(p, dict)]
        extra = []                                    # any other player fields, in first-seen order
        for p in players:
            for k in p:
                if k not in ("login", "name", "time", "position") and k not in extra:
                    extra.append(k)
        rows = [[date, g(d, "matchId"), g(d, "eventName"), g(d, "mapName"), g(p, "login"), g(p, "name"),
                 g(p, "time"), g(p, "position")] + [g(p, k) for k in extra] for p in players]
        store.append_csv("ta_maps.csv", TA_BASE + extra, rows)
    elif name == "TMID.Duo.Result":
        rows = [[date, g(d, "matchId"), g(d, "eventName"), g(d, "mapName"), g(t, "name"), g(t, "position"),
                 g(t, "cps"), g(t, "driveMs")] for t in g(d, "teams", []) if isinstance(t, dict)]
        store.append_csv("duo_teams.csv", DUO_COLS, rows)


def handle_frame(store, cfg, data):
    """One raw XML-RPC callback. Never raises."""
    try:
        params, method = xmlrpclib.loads(data)
        if method != "ManiaPlanet.ModeScriptCallbackArray" or len(params) < 2:
            return
        name = str(params[0])
        if not name.startswith(tuple(cfg["prefix"]) if isinstance(cfg["prefix"], (list, tuple)) else cfg["prefix"]):
            return
        payload = params[1][0] if params[1] else ""
        try:
            data_obj = json.loads(payload)
        except (ValueError, TypeError):
            data_obj = {"raw": payload}
        env = {"receivedAt": utc_iso(), "server": cfg["name"], "name": name, "data": data_obj}
        store.append_json("events.jsonl", env)               # the old envelope lives only here
        cname = canonical_name(name)
        if cname == "TMID.Duo.Result" and isinstance(data_obj, dict) and "raw" not in data_obj:
            # saved locally, never uploaded (as the recorder)
            store.append_json("duo.jsonl", store.with_key(
                {"receivedAt": now_iso(), "kind": "duo-result", **data_obj}))
            rows_for(store, env)
        elif cname in KIND_BY_NAME and isinstance(data_obj, dict) and "raw" not in data_obj:
            now = now_iso()
            record = {"receivedAt": now, "kind": KIND_BY_NAME[cname]}
            if cname in MATCH_NAMES:
                record["at"] = now
            record.update(data_obj)
            store.with_key(record)
            store.append_json("matches.jsonl" if cname in MATCH_NAMES else "rounds.jsonl", record)
            if cname not in MATCH_NAMES:
                rows_for(store, env)
            store.queue(record)
        log("recorded " + name)
    except Exception as e:
        log("skipped a bad callback: %r" % e)


# ---------------------------------------------------------------- live status (optional, as the recorder's)

def server_status(gbx):
    players = []
    for p in gbx.call("GetPlayerList", 200, 0, 1) or []:
        if p.get("Login") and p.get("PlayerId", 1) != 0:
            players.append({"login": p["Login"], "name": p.get("NickName") or p["Login"],
                            "spectator": int(p.get("SpectatorStatus", 0) or 0) % 10 != 0})
    try:
        current = gbx.call("GetCurrentMapInfo") or {}
    except xmlrpclib.Fault:
        current = {}
    try:
        script = (gbx.call("GetScriptName") or {}).get("CurrentValue")
    except xmlrpclib.Fault:
        script = None
    try:
        locked = bool(gbx.call("GetServerPassword"))          # only set / not set leaves the machine
    except xmlrpclib.Fault:
        locked = None
    return {"online": True, "players": players, "map": current.get("Name"), "mapUid": current.get("UId"),
            "script": script, "locked": locked}


def status_url(cfg):
    up = cfg["upload"]
    if up.get("status_url"):
        return up["status_url"]
    return up["url"][:-len("/rounds")] + "/status" if up["url"].endswith("/rounds") else ""


def status_loop(cfg, store):
    """Own XML-RPC connection (never the callback socket). Posts on change, at least every heartbeat."""
    url = status_url(cfg)
    gbx = None
    last_sent, last_at, last_problem = None, 0.0, None
    while not store.stop:
        try:
            if gbx is None:
                host, port, login, password = resolve_xmlrpc(cfg)
                gbx = GbxRemote(host, port)
                if not gbx.call("Authenticate", login, password):
                    raise RuntimeError("Authenticate refused")
                gbx.call("SetApiVersion", API_VERSION)
            gbx.pending.clear()                         # no callbacks wanted on this connection
            st = server_status(gbx)
        except Exception:
            if gbx is not None:
                try:
                    gbx.sock.close()
                except OSError:
                    pass
            gbx = None
            st = {"online": False, "players": [], "map": None, "mapUid": None, "script": None, "locked": None}
        st = store.with_key({"kind": "server-status", **st})
        if st != last_sent or time.time() - last_at >= STATUS_HEARTBEAT:
            try:
                if store._send(url, {**st, "at": now_iso()}, MAX_STATUS_BYTES):
                    last_sent, last_at = st, time.time()
                    if last_problem:
                        log("status upload works again")
                    last_problem = None
            except Exception as e:
                if repr(e) != last_problem:
                    log("status upload failed (%s); trying again" % type(e).__name__)
                last_problem = repr(e)
        time.sleep(float(cfg["upload"].get("status_seconds") or 5))


# ---------------------------------------------------------------- main loops

def check(cfg):
    gbx = None
    try:
        host, port, login, password = resolve_xmlrpc(cfg)
        gbx = GbxRemote(host, port)
        handshake(gbx, cfg, login=login, password=password)
        info = gbx.call("GetServerName"), gbx.call("GetScriptName"), gbx.call("GetCurrentMapInfo")
        script = info[1].get("CurrentValue", info[1]) if isinstance(info[1], dict) else info[1]
        print("server:", info[0])
        print("mode script:", script)
        print("map:", info[2].get("Name", "?") if isinstance(info[2], dict) else info[2])
        return 0
    except Exception as e:
        print("check failed: %r" % e, file=sys.stderr)
        return 1
    finally:
        if gbx is not None:
            try:
                gbx.sock.close()
            except OSError:
                pass


def run(cfg, store):
    delay = cfg["reconnect_seconds"]
    while True:
        gbx = None
        try:
            host, port, login, password = resolve_xmlrpc(cfg)
            gbx = GbxRemote(host, port)
            handshake(gbx, cfg, login=login, password=password)
            log("connected to %s:%s" % (host, port))
            delay = cfg["reconnect_seconds"]
            for data in gbx.frames():
                handle_frame(store, cfg, data)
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


_LOCK_FDS = {}


def release_lock(lock_path):
    """Releases a lock acquired by take_lock (idempotent)."""
    f = _LOCK_FDS.pop(lock_path, None)
    if f is not None:
        # On POSIX (flock), close the fd without unlinking the path so concurrent starters lock the same inode.
        try:
            f.close()
        except OSError:
            pass
        return
    try:
        os.remove(lock_path)
    except OSError:
        pass


def pid_alive(pid):
    """True if a process with this pid runs (best effort, Linux / Windows)."""
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        k32.GetExitCodeProcess.restype = ctypes.c_int
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.CloseHandle.restype = ctypes.c_int
        h = k32.OpenProcess(0x1000, False, pid)                          # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return ctypes.get_last_error() == 5                          # ERROR_ACCESS_DENIED => process exists
        try:
            code = ctypes.c_ulong()
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return False
            return code.value == 259                                     # STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _install_sigterm():
    try:
        import signal
        signal.signal(signal.SIGTERM, lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
    except (ValueError, AttributeError, OSError):
        pass                        # not the main thread / no SIGTERM on this platform


def take_lock(out_dir):
    """Single instance lock. On POSIX uses kernel-enforced fcntl.flock (immune to SIGKILL/reboot PID reuse
    and empty-file races). Falls back to PID file on Windows."""
    os.makedirs(out_dir, exist_ok=True)
    p = os.path.join(out_dir, "listener.lock")
    try:
        import fcntl
    except ImportError:
        fcntl = None

    if fcntl is not None:
        f = open(p, "a+", encoding="utf-8")
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            try:
                f.seek(0)
                other = int((f.read().strip() or "0"))
            except (OSError, ValueError):
                other = 0
            f.close()
            print("another listener (pid %s) uses %s" % (other or "?", out_dir), file=sys.stderr)
            return None
        f.seek(0)
        f.truncate()
        f.write(str(os.getpid()))
        f.flush()
        _LOCK_FDS[p] = f
        _install_sigterm()
        return p

    for _ in range(2):
        try:
            fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                with open(p) as f:
                    text = f.read().strip()
                other = int(text or "0")
                if not text and time.time() - os.path.getmtime(p) < 1.0:
                    time.sleep(0.05)                        # another process may still be writing its pid
                    with open(p) as f:
                        other = int((f.read().strip() or "0"))
            except (OSError, ValueError):
                other = 0
            if other and pid_alive(other):
                print("another listener (pid %d) uses %s" % (other, out_dir), file=sys.stderr)
                return None
            log("removing a stale lock (pid %s is gone)" % (other or "?"))
            try:
                os.remove(p)
            except OSError:
                pass
            continue
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        _install_sigterm()
        return p
    print("could not take the lock %s" % p, file=sys.stderr)
    return None


def main(argv):
    args = [a for a in argv[1:] if not a.startswith("--")]
    if not args:
        print(__doc__)
        return 2
    cfg = load_config(args[0])
    if cfg["server"]["host"] not in ("127.0.0.1", "localhost", "::1"):
        print("WARNING: XML-RPC is plain text; %s is not loopback, the password crosses the network readable."
              % cfg["server"]["host"], file=sys.stderr)
    if "--check" in argv:
        return check(cfg)
    lock = take_lock(cfg["out_dir"])
    if not lock:
        return 1
    store = Store(cfg)
    if cfg["upload"]["url"]:
        threading.Thread(target=store.uploader, daemon=True).start()
        store.wake.set()                              # send what a previous run left pending
        if cfg["upload"]["status"]:
            if status_url(cfg):
                threading.Thread(target=status_loop, args=(cfg, store), daemon=True).start()
            else:
                log("upload.status is on but the url does not end in /rounds: set upload.status_url")
    try:
        run(cfg, store)
    except KeyboardInterrupt:
        pass
    finally:
        store.stop = True
        release_lock(lock)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

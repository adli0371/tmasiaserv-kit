"""Offline test of tmasiaserv_listener.py: fake GBXRemote server + fake HTTP endpoint.

    python test_listener.py
"""
import csv
import http.server
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import xmlrpc.client as xmlrpclib

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import tmasiaserv_listener as L

L.RETRY_SECONDS = 1
tmp = tempfile.mkdtemp()
ok = 0


def check(cond, what):
    global ok
    if not cond:
        raise AssertionError(what)
    ok += 1
    print("  ok", what)


def cb(name, payload):
    """A ModeScriptCallbackArray frame body (payload: dict -> JSON, str -> sent as is)."""
    p = payload if isinstance(payload, str) else json.dumps(payload)
    return xmlrpclib.dumps((name, [p]), methodname="ManiaPlanet.ModeScriptCallbackArray").encode()


CALLBACKS = [
    cb("TMID.Cup.RoundResult", {"eventName": "Test Cup", "matchId": "srv-20260101-120000", "roundName": "R1",
                                "mapName": "Map A", "round": 2, "valid": True, "players": [
        {"login": "loginA", "name": "Alice", "position": 1, "time": 41234, "dnf": False, "roundPoints": 10,
         "totalPoints": 30, "status": "finalist", "winnerRank": 0},
        {"login": "loginB", "name": "Bob", "position": 2, "time": 0, "dnf": True, "roundPoints": 0,
         "totalPoints": 20, "status": "", "winnerRank": 0}]}),
    cb("TMID.Map.Start", {"eventName": "Test Cup", "matchId": "srv-20260101-120000", "mapName": "Map A"}),
    cb("TMID.Match.Start", {"eventName": "Test Cup", "matchId": "srv-20260101-120000"}),
    cb("TMID.Match.End", {"eventName": "Test Cup", "matchId": "srv-20260101-120000", "reason": "winners"}),
    cb("TMID.TA.MapResult", {"eventName": "TA", "mapName": "Map B", "players": [
        {"login": "loginA", "name": "Alice", "time": 39000, "position": 1, "penalty": False, "total": 39000}]}),
    cb("TMID.Duo.Result", {"eventName": "Duo", "mapName": "Map C", "teams": [
        {"name": "Team One", "position": 1, "cps": 55, "driveMs": 3000000, "players": []}]}),
    cb("Other.Callback", {"x": 1}),
    cb("TMID.Cup.RoundResult", "{this is not json"),          # non-JSON -> {"raw": ...}, still recorded
    b"<not xml at all",                                       # undecodable -> skipped, loop survives
    cb("TMID.Points.Changed", {"after": "survived"}),
]

# ---- fake GBXRemote server
gsock = socket.socket()
gsock.bind(("127.0.0.1", 0))
gsock.listen(5)
GPORT = gsock.getsockname()[1]
state = {"auths": [], "calls": [], "sent": 0}


def serve(c):
    c.sendall(struct.pack("<I", 11) + b"GBXRemote 2")

    def rd(n):
        b = b""
        while len(b) < n:
            ch = c.recv(n - len(b))
            if not ch:
                raise EOFError
            b += ch
        return b
    try:
        pushed = False
        while True:
            size, handle = struct.unpack("<II", rd(8))
            params, method = xmlrpclib.loads(rd(size))
            state["calls"].append(method)
            if method == "Authenticate":
                state["auths"].append(tuple(params))
            ans = {"GetServerName": "Fake Server", "GetScriptName": {"CurrentValue": "Modes/CompBasic-CupF.Script.txt",
                                                                      "NextValue": ""},
                   "GetCurrentMapInfo": {"Name": "Map A", "UId": "uid"},
                   "GetPlayerList": [{"Login": "loginA", "NickName": "Alice", "PlayerId": 5, "SpectatorStatus": 0},
                                     {"Login": "loginB", "NickName": "Bob", "PlayerId": 6, "SpectatorStatus": 1}],
                   "GetServerPassword": "join-secret"}.get(method, True)
            if method == "TriggerModeScriptEventArray":
                resp = xmlrpclib.dumps(xmlrpclib.Fault(-1000, "no such event"), methodresponse=True).encode()
            else:
                resp = xmlrpclib.dumps((ans,), methodresponse=True).encode()
            c.sendall(struct.pack("<II", len(resp), handle) + resp)
            if method == "TriggerModeScriptEventArray" and not pushed:
                pushed = True
                for body in CALLBACKS:                       # callbacks after the handshake
                    c.sendall(struct.pack("<II", len(body), 0x7FFFFFFF) + body)
                    state["sent"] += 1
    except (EOFError, OSError):
        pass


def accept():
    while True:
        c, _ = gsock.accept()
        threading.Thread(target=serve, args=(c,), daemon=True).start()


threading.Thread(target=accept, daemon=True).start()

# ---- fake Race Control: /ingest/rounds (first POST 500, then 200) and /ingest/status
posts = []          # (token, body, status code, Authorization, Content-Type) for /rounds
sposts = []         # (token, body, Authorization) for /status


class H(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        tok = self.headers.get("X-TMID-Token")
        if self.path.endswith("/status"):
            sposts.append((tok, body, self.headers.get("Authorization")))
            code = 200
        else:
            code = 500 if not posts else 200
            posts.append((tok, body, code, self.headers.get("Authorization"), self.headers.get("Content-Type")))
        self.send_response(code)
        self.end_headers()

    def log_message(self, *a):
        pass


httpd = http.server.HTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=httpd.serve_forever, daemon=True).start()
BASE = "http://127.0.0.1:%d/ingest" % httpd.server_address[1]
TOK = "tok-0123456789abcdefghij"

out = os.path.join(tmp, "data")
KEYFILE = os.path.join(tmp, "match_key.txt")
with open(KEYFILE, "w") as kf:
    kf.write("KEY1\n")
cfgpath = os.path.join(tmp, "config.json")
with open(cfgpath, "w") as f:
    json.dump({"server": {"host": "127.0.0.1", "port": GPORT, "login": "SuperAdmin", "password": "pw-test"},
               "name": "testsrv", "out_dir": out, "utc_offset_hours": 8, "reconnect_seconds": 1,
               "upload": {"url": BASE + "/rounds", "token": TOK,
                          "match_key": "", "match_key_file": KEYFILE,
                          "status": True, "status_seconds": 1}}, f)

print("--check")
r = subprocess.run([sys.executable, os.path.join(HERE, "tmasiaserv_listener.py"), cfgpath, "--check"],
                   capture_output=True, text=True, timeout=30)
check(r.returncode == 0, "check exits 0")
check("Fake Server" in r.stdout and "CompBasic-CupF" in r.stdout and "Map A" in r.stdout, "check prints server / mode / map")
check("pw-test" not in r.stdout + r.stderr, "check does not print the password")
bad = json.load(open(cfgpath))
bad["server"]["port"] = 1
bp = os.path.join(tmp, "bad.json")
json.dump(bad, open(bp, "w"))
r = subprocess.run([sys.executable, os.path.join(HERE, "tmasiaserv_listener.py"), bp, "--check"],
                   capture_output=True, text=True, timeout=30)
check(r.returncode == 1, "check exits 1 when unreachable")

print("run")
cfg = L.load_config(cfgpath)
lock = L.take_lock(out)
check(lock is not None and L.take_lock(out) is None, "single-instance lock")
os.remove(lock)
with open(os.path.join(out, "listener.lock"), "w") as _f:
    _f.write("999999")                                  # a pid that isn't running
lock = L.take_lock(out)
check(lock is not None and open(lock).read() == str(os.getpid()), "stale lock (dead pid) taken over")
store = L.Store(cfg)
threading.Thread(target=store.uploader, daemon=True).start()
threading.Thread(target=L.status_loop, args=(cfg, store), daemon=True).start()
threading.Thread(target=L.run, args=(cfg, store), daemon=True).start()

deadline = time.time() + 20
while time.time() < deadline and not (len(posts) >= 6 and len(sposts) >= 1 and state["sent"] >= len(CALLBACKS)):
    time.sleep(0.2)
time.sleep(1.5)
store.stop = True


pend = os.path.join(out, "upload-pending.jsonl")


def lines(name):
    with open(os.path.join(out, name), encoding="utf-8") as f:
        return [json.loads(x) for x in f if x.strip()]


check(state["auths"] and state["auths"][0] == ("SuperAdmin", "pw-test"), "handshake authenticated")
check(all(m in state["calls"] for m in ("SetApiVersion", "EnableCallbacks", "TriggerModeScriptEventArray")), "handshake calls")
ev = lines("events.jsonl")
names = [e["name"] for e in ev]
check("Other.Callback" not in names, "non-LVY callback ignored")
check(len(ev) == 8, "events.jsonl has the 8 LVY callbacks incl. non-JSON (got %d)" % len(ev))
check(any(e["data"].get("raw") == "{this is not json" for e in ev), "non-JSON kept as raw")
check(names[-1] == "TMID.Points.Changed", "loop survived the broken frame")
check(ev[0]["server"] == "testsrv" and ev[0]["receivedAt"].endswith("Z"), "envelope fields")
check(not os.path.exists(os.path.join(out, "results.jsonl")), "no results.jsonl (envelope only in events.jsonl)")
rj = lines("rounds.jsonl")
check([r["kind"] for r in rj] == ["cup-round", "ta-map"], "rounds.jsonl: cup-round, ta-map (recorder shape)")
mj = lines("matches.jsonl")
check([m["kind"] for m in mj] == ["map-start", "match-start", "match-end"] and all(m["at"] == m["receivedAt"] for m in mj),
      "matches.jsonl: match events with at == receivedAt")
check(len(lines("duo.jsonl")) == 1, "Duo saved locally in duo.jsonl")

raw = open(os.path.join(out, "rounds.csv"), "rb").read()
check(raw.startswith(b"\xef\xbb\xbf"), "rounds.csv has BOM")
rows = list(csv.DictReader(open(os.path.join(out, "rounds.csv"), encoding="utf-8-sig")))
check(len(rows) == 2 and raw.count(b"date,matchId") == 1, "rounds.csv: 2 rows, one header")
check(rows[0]["login"] == "loginA" and rows[0]["time_ms"] == "41234" and rows[0]["roundPoints"] == "10"
      and rows[0]["matchId"] == "srv-20260101-120000" and rows[0]["winnerRank"] == "0", "rounds.csv values")
check(rows[1]["dnf"] == "True", "rounds.csv dnf")
ta = list(csv.DictReader(open(os.path.join(out, "ta_maps.csv"), encoding="utf-8-sig")))
check(len(ta) == 1 and ta[0]["time_ms"] == "39000" and ta[0]["total"] == "39000" and ta[0]["penalty"] == "False", "ta_maps.csv with extra columns")
duo = list(csv.DictReader(open(os.path.join(out, "duo_teams.csv"), encoding="utf-8-sig")))
check(len(duo) == 1 and duo[0]["team"] == "Team One" and duo[0]["cps"] == "55", "duo_teams.csv")

check(posts[0][2] == 500 and posts[0][1]["kind"] == "cup-round", "first POST got the 500")
check(all(p[0] == TOK and p[3] is None for p in posts), "X-TMID-Token on every POST, no Authorization header")
check(all(p[4] == "application/json" for p in posts), "Content-Type application/json")
good = [p[1] for p in posts if p[2] == 200]
check([x["kind"] for x in good] == ["cup-round", "map-start", "match-start", "match-end", "ta-map"],
      "retry after the 500 delivered all 5 records in order (%d posts)" % len(posts))
check(os.path.exists(pend) and os.path.getsize(pend) == 0, "pending file empty after retry")
check(all(x["matchKey"] == "KEY1" for x in good), "matchKey from match_key_file on every record")
check(all(x["recorder"] == "tmasiaserv_listener/1.0" and x["serverName"] == "testsrv" for x in good),
      "recorder + serverName on every record")
cup = good[0]
check(cup["receivedAt"].endswith("+00:00") and "." not in cup["receivedAt"], "receivedAt = UTC ISO seconds")
check(cup["eventName"] == "Test Cup" and cup["round"] == 2 and cup["players"][0]["login"] == "loginA"
      and "data" not in cup and "name" not in cup and "server" not in cup, "cup-round payload spread at top level")
check(good[1]["mapName"] == "Map A" and good[1]["at"] == good[1]["receivedAt"], "map-start has at")
check(good[3]["reason"] == "winners", "match-end payload spread")
check(good[4]["kind"] == "ta-map" and "at" not in good[4] and good[4]["players"][0]["total"] == 39000, "ta-map record")
check(not any(x.get("mapName") == "Map C" or x["kind"].startswith("duo") for x in good), "Duo result never uploaded")
check(not any("raw" in x for x in good), "non-JSON callback not uploaded")

# status: second connection, own POST to /status, no passwords
check(L.status_url(cfg) == BASE + "/status", "status url derived from /rounds")
check(sposts[0][0] == TOK and sposts[0][2] is None, "status POSTed to /status with the token")
st = sposts[0][1]
check(st["kind"] == "server-status" and st["online"] is True and st["matchKey"] == "KEY1" and st["at"]
      and st["recorder"] == "tmasiaserv_listener/1.0" and st["serverName"] == "testsrv", "status shape")
check(st["map"] == "Map A" and st["script"].endswith("CompBasic-CupF.Script.txt") and st["locked"] is True, "status fields")
check(st["players"] == [{"login": "loginA", "name": "Alice", "spectator": False},
                        {"login": "loginB", "name": "Bob", "spectator": True}], "status players")
blob = json.dumps(sposts)
check("join-secret" not in blob and "pw-test" not in blob, "no passwords in the status body")
check(state["calls"].count("Authenticate") >= 2, "status used its own XML-RPC connection")

# match key re-read per record: change the file, the next record carries the new key; invalid = none
n0 = len(posts)
for text, reason in (("KEY2", "stopped"), ("bad key!", "final")):
    with open(KEYFILE, "w") as kf:
        kf.write(text)
    L.handle_frame(store, cfg, cb("TMID.Match.End", {"eventName": "Test Cup", "reason": reason}))
store.drain()
new = [p[1] for p in posts[n0:] if p[2] == 200]
check(len(new) == 2 and new[0]["matchKey"] == "KEY2" and "matchKey" not in new[1],
      "match_key_file re-read per record, invalid key = none")
os.remove(KEYFILE)
check(store.match_key() == "", "missing key file = no key")
cfg["upload"]["match_key_file"] = ""
cfg["upload"]["match_key"] = "CFGKEY"
check(store.match_key() == "CFGKEY", "config match_key used without a file")
# automatic out_dir/match_key.txt fallback when neither match_key_file nor match_key is set
cfg["upload"]["match_key"] = ""
auto_key = os.path.join(cfg["out_dir"], "match_key.txt")
with open(auto_key, "w") as kf:
    kf.write("AUTO_KEY_99\n")
check(store.match_key() == "AUTO_KEY_99", "out_dir/match_key.txt picked up automatically")
os.remove(auto_key)
# LVY.* prefix normalized identically to TMID.* for recording & upload
n_lvy = len(posts)
L.handle_frame(store, cfg, cb("LVY.Cup.RoundResult", {"eventName": "LVY Cup", "matchId": "m-lvy", "mapUid": "u1",
                                                      "roundName": "R1", "mapName": "Map L", "round": 1, "valid": True,
                                                      "players": [{"login": "loginA", "name": "Alice", "position": 1, "time": 35000}]}))
store.drain()
lvy_posts = [p[1] for p in posts[n_lvy:] if p[2] == 200]
check(len(lvy_posts) == 1 and lvy_posts[0]["kind"] == "cup-round" and lvy_posts[0]["eventName"] == "LVY Cup",
      "LVY.* callback normalized to cup-round and uploaded")

# TMASIASERV.* prefix normalized identically to TMID.*, and string prefix config wrapped properly (M14/M15)
n_tm = len(posts)
L.handle_frame(store, cfg, cb("TMASIASERV.Cup.RoundResult", {"eventName": "TMAsia Cup", "matchId": "m-tm", "mapUid": "u2",
                                                             "roundName": "R1", "mapName": "Map T", "round": 1, "valid": True,
                                                             "players": [{"login": "loginA", "name": "Alice", "position": 1, "time": 34000}]}))
store.drain()
tm_posts = [p[1] for p in posts[n_tm:] if p[2] == 200]
check(len(tm_posts) == 1 and tm_posts[0]["kind"] == "cup-round" and tm_posts[0]["eventName"] == "TMAsia Cup",
      "TMASIASERV.* callback normalized to cup-round and uploaded")
str_cfg_path = os.path.join(tmp, "str_prefix.json")
with open(str_cfg_path, "w", encoding="utf-8") as sf:
    json.dump({"prefix": "TMID."}, sf)
check(L.load_config(str_cfg_path)["prefix"] == ("TMID.",), "string prefix in config wrapped as 1-tuple")

# corrupt line in upload-pending.jsonl is dropped without stalling valid records (L13)
n_bad = len(posts)
with open(pend, "a", encoding="utf-8") as pf:
    pf.write("{not valid json\n")
store.queue({"receivedAt": "2026-12-01T00:00:00+00:00", "kind": "match-end", "eventName": "Test Cup", "reason": "ok"})
store.drain()
check(len(posts) == n_bad + 1 and os.path.getsize(pend) == 0, "corrupt pending line dropped without stalling queue")

# size limit: an oversize record stays pending, is not sent
store.queue({"receivedAt": "x", "kind": "cup-round", "blob": "x" * (L.MAX_ROUND_BYTES + 10)})
n1 = len(posts)
store.drain()
check(len(posts) == n1 and os.path.getsize(pend) > 0, "oversize record kept in pending, not sent")
store.stop = True
httpd.shutdown()
os.remove(lock)
print("all %d checks passed" % ok)

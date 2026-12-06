"""Offline test of tmasiaserv_agent.py: fake GBXRemote server + fake TMAsia site.

    python test_agent.py
"""
import http.server
import json
import os
import re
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
import tmasiaserv_agent as A
import tmasiaserv_listener as L

A.EVENTS_INTERVAL = 0.3
A.STATUS_SECONDS = 0.5
A.PAUSE_401 = 1
tmp = tempfile.mkdtemp()
ok = 0


def check(cond, what):
    global ok
    if not cond:
        raise AssertionError(what)
    ok += 1
    print("  ok", what)


def cb(name, payload):
    return xmlrpclib.dumps((name, [json.dumps(payload)]), methodname="ManiaPlanet.ModeScriptCallbackArray").encode()


def rpc(method, *params):
    return xmlrpclib.dumps(params, methodname=method).encode()


CALLBACKS = [
    rpc("ManiaPlanet.PlayerConnect", "loginA", False),
    rpc("ManiaPlanet.PlayerChat", 5, "loginA", "hello $f00world", False),
    rpc("ManiaPlanet.PlayerChat", 0, "", "server line", False),
    rpc("ManiaPlanet.PlayerChat", 5, "loginA", "/secretcmd hunter2", False),
    rpc("ManiaPlanet.PlayerChat", 6, "loginB", "same", False),
    rpc("ManiaPlanet.PlayerChat", 6, "loginB", "same", False),
    cb("TMID.Cup.RoundResult", {"eventName": "Test Cup", "matchId": "srv-20260101-120000", "mapUid": "uid",
                                "roundName": "R1", "mapName": "Map A", "round": 2, "valid": True,
                                "players": [{"login": "loginA", "name": "Alice", "position": 1, "time": 41234}]}),
    cb("TMID.Match.End", {"eventName": "Test Cup", "matchId": "srv-20260101-120000", "reason": "winners"}),
    cb("TMID.Duo.Result", {"eventName": "Duo", "mapName": "Map C",
                           "teams": [{"name": "Team One", "position": 1, "cps": 55, "driveMs": 3000000}]}),
    rpc("ManiaPlanet.PlayerDisconnect", "loginB", "quit"),
]

# ---- fake GBXRemote server
gsock = socket.socket()
gsock.bind(("127.0.0.1", 0))
gsock.listen(8)
GPORT = gsock.getsockname()[1]
state = {"auths": [], "calls": [], "pushes": 0}
ANSWERS = {"GetServerName": "$o$f00Fake Server", "GetScriptName": {"CurrentValue": "Modes/CompBasic-CupF.Script.txt"},
           "GetCurrentMapInfo": {"Name": "Map A", "UId": "uid"}, "GetCurrentMapIndex": 1,
           "GetMapList": [{"Name": "Map A"}, {"Name": "Map B"}],
           "GetPlayerList": [{"Login": "loginA", "NickName": "$o$f00Alice", "PlayerId": 5, "SpectatorStatus": 0},
                             {"Login": "loginB", "NickName": "Bob", "PlayerId": 6, "SpectatorStatus": 1}],
           "GetPlayerInfo": {"NickName": "Zed"},
           "GetServerPassword": "join-secret", "GetServerPasswordForSpectator": ""}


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
            if method == "TriggerModeScriptEventArray":
                resp = xmlrpclib.dumps(xmlrpclib.Fault(-1000, "no"), methodresponse=True).encode()
            else:
                ans = ANSWERS.get(method, True)
                if method == "GetPlayerInfo":
                    ans = {"NickName": {"loginA": "$o$f00Alice", "loginB": "Bob"}.get(params[0], "Zed")}
                resp = xmlrpclib.dumps((ans,), methodresponse=True).encode()
            c.sendall(struct.pack("<II", len(resp), handle) + resp)
            if method == "TriggerModeScriptEventArray" and not pushed:
                pushed = True
                for body in CALLBACKS:
                    c.sendall(struct.pack("<II", len(body), 0x7FFFFFFF) + body)
                    state["pushes"] += 1
    except (EOFError, OSError):
        pass


def accept():
    while True:
        c, _ = gsock.accept()
        threading.Thread(target=serve, args=(c,), daemon=True).start()


threading.Thread(target=accept, daemon=True).start()

# ---- fake site (mirrors lib/agentProtocol.ts)
KEY = "lvy_" + "a1b2c3d4" * 4
STATUS_KEYS = {"online", "mode", "script", "map", "mapUid", "mapIndex", "players", "passwordSet", "locked",
               "specPasswordSet", "capabilities", "maps", "serverName", "matchKey", "agentVersion", "doctor", "at"}
PLAYER_KEYS = {"login", "name", "spectator", "points"}
CAP_KEYS = {"applyMode", "chatCommands", "filesMode", "live", "liveSetup", "joinSettings", "restart", "start", "stop"}
CHAT_KEYS = {"at", "login", "name", "text", "kind"}
ISO = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(Z|[+-]\d\d:\d\d)$")
site = {"statuses": [], "attempts": [], "stored": [], "chat": [], "errors": [], "n_events": 0, "mode": "normal",
        "cmds": [], "ignore_after": False, "poll_hint": 100, "polls": [], "results": [], "result_fail": {}}


def secret_key(o):
    if isinstance(o, dict):
        return any((re.search("password|secret|token", k, re.I) and k not in ("passwordSet", "specPasswordSet"))
                   or secret_key(v) for k, v in o.items())
    if isinstance(o, list):
        return any(secret_key(v) for v in o)
    return False


class H(http.server.BaseHTTPRequestHandler):
    def reply(self, code, body=None, headers=None):
        data = json.dumps(body or {}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        if self.headers.get("X-TMAsiaServ-Agent-Version") != "1":
            return self.reply(400, {"error": "version"})
        if self.headers.get("X-TMAsiaServ-Agent-Key") != KEY:
            return self.reply(401, {"error": "Invalid agent key."})
        if self.headers.get("Content-Type") != "application/json":
            site["errors"].append("content-type")
        body = json.loads(raw)
        if secret_key(body):
            site["errors"].append("secret key name")
            return self.reply(400, {"error": "Passwords and secrets must never be sent to the site."})
        if self.path == "/api/agent/status":
            bad = set(body) - STATUS_KEYS
            for p in body.get("players", []):
                bad |= set(p) - PLAYER_KEYS
            bad |= set(body.get("capabilities") or {}) - CAP_KEYS
            if bad or "online" not in body or ("at" in body and not ISO.match(body["at"])):
                site["errors"].append("status refused: %s" % sorted(bad))
                return self.reply(400, {"error": "bad status %s" % sorted(bad)})
            site["statuses"].append(body)
            return self.reply(200, {"ok": True})
        if self.path == "/api/agent/events":
            site["attempts"].append(body)
            bad = set(body) - {"records", "chat", "commandResults"}
            recs, chat = body.get("records", []), body.get("chat", [])
            if bad or not (recs or chat) or len(recs) > 100 or len(chat) > 200:
                site["errors"].append("events refused")
                return self.reply(400, {"error": "bad events"})
            for c in chat:
                if set(c) - CHAT_KEYS or c.get("kind") not in ("chat", "report", "join", "leave") or not ISO.match(c.get("at", "")):
                    site["errors"].append("chat shape %s" % c)
                    return self.reply(400, {"error": "bad chat"})
            for r in recs:
                if r.get("kind") not in ("cup-round", "ta-map", "match-start", "map-start", "match-end", "duo-result"):
                    site["errors"].append("record kind")
                    return self.reply(400, {"error": "bad record"})
            site["n_events"] += 1
            if site["mode"] == "normal":
                if site["n_events"] == 1:
                    return self.reply(429, {"error": "rate"}, {"Retry-After": "1"})
                if site["n_events"] == 2:
                    return self.reply(500, {"error": "boom"})
            site["stored"].extend(recs)
            site["chat"].extend(chat)
            return self.reply(200, {"accepted": len(recs) + len(chat)})
        m = re.match(r"^/api/agent/commands/(\d+)/result$", self.path)
        if m:
            cid = int(m.group(1))
            if set(body) - {"ok", "message", "data"} or not isinstance(body.get("ok"), bool):
                site["errors"].append("result shape %s" % body)
                return self.reply(400, {"error": "bad result"})
            if site["result_fail"].get(cid, 0) > 0:
                site["result_fail"][cid] -= 1
                return self.reply(500, {"error": "boom"})
            if any(r[0] == cid for r in site["results"]):
                return self.reply(409, {"error": "already there"})
            site["results"].append((cid, body))
            return self.reply(200, {"ok": True})
        self.reply(404)

    def do_GET(self):
        if self.headers.get("X-TMAsiaServ-Agent-Version") != "1" or self.headers.get("X-TMAsiaServ-Agent-Key") != KEY:
            return self.reply(401, {"error": "Invalid agent key."})
        m = re.match(r"^/api/agent/commands\?after=(\d+)$", self.path)
        if not m:
            return self.reply(404)
        after = int(m.group(1))
        site["polls"].append((time.time(), after))
        cmds = [c for c in site["cmds"] if site["ignore_after"] or c["id"] > after]
        self.reply(200, {"commands": cmds, "pollHint": site["poll_hint"]})

    def log_message(self, *a):
        pass


httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=httpd.serve_forever, daemon=True).start()
SITE = "http://127.0.0.1:%d/" % httpd.server_address[1]     # trailing slash on purpose

out = os.path.join(tmp, "data")
cfgpath = os.path.join(tmp, "agent.json")
cfg_raw = {"server": {"host": "127.0.0.1", "port": GPORT, "login": "SuperAdmin", "password": "pw-test"},
           "name": "testsrv", "out_dir": out, "reconnect_seconds": 1, "site": {"url": SITE, "key": KEY}}
json.dump(cfg_raw, open(cfgpath, "w"))

print("--check")
r = subprocess.run([sys.executable, os.path.join(HERE, "tmasiaserv_agent.py"), cfgpath, "--check"],
                   capture_output=True, text=True, timeout=30)
check(r.returncode == 0 and "site: HTTP 200" in r.stdout, "check posts a status and prints the HTTP result")
check("Fake Server" in r.stdout and "CompBasic-CupF" in r.stdout, "check prints server / mode")
check(KEY not in r.stdout + r.stderr and "pw-test" not in r.stdout + r.stderr, "check prints neither key nor password")
check(len(site["statuses"]) == 1, "check sent exactly one status")
bad = dict(cfg_raw, site={"url": SITE, "key": "lvy_" + "0" * 32})
json.dump(bad, open(os.path.join(tmp, "bad.json"), "w"))
r = subprocess.run([sys.executable, os.path.join(HERE, "tmasiaserv_agent.py"), os.path.join(tmp, "bad.json"), "--check"],
                   capture_output=True, text=True, timeout=30)
check(r.returncode == 1 and "HTTP 401" in r.stdout, "check exits 1 on a rejected key")
site["statuses"].clear()

print("run")
cfg = A.load_agent_config(cfgpath)
check(cfg["site"]["url"] == SITE.rstrip("/") and cfg["upload"]["url"] == "", "site config loaded, trailing / stripped")
lock = L.take_lock(out)
store = A.AgentStore(cfg)
threading.Thread(target=store.site_uploader, daemon=True).start()
threading.Thread(target=A.status_loop, args=(cfg, store), daemon=True).start()
threading.Thread(target=A.run, args=(cfg, store), daemon=True).start()
deadline = time.time() + 25
while time.time() < deadline and not (len(site["chat"]) >= 5 and len(site["stored"]) >= 3 and site["statuses"]):
    time.sleep(0.2)
time.sleep(1)
store.stop = True
store.site_stop.set()

st = site["statuses"][0]
check(st["online"] is True and set(st) <= STATUS_KEYS, "status uses only allowed fields")
check(st["players"] == [{"login": "loginA", "name": "Alice", "spectator": False},
                        {"login": "loginB", "name": "Bob", "spectator": True}], "status players (names stripped)")
check(st["script"].endswith("CompBasic-CupF.Script.txt") and st["map"] == "Map A" and st["mapUid"] == "uid"
      and st["mapIndex"] == 1 and st["maps"] == ["Map A", "Map B"] and st["serverName"] == "Fake Server", "status fields")
check(st["passwordSet"] is True and st["specPasswordSet"] is False, "password flags are booleans")
check(st["capabilities"] == dict.fromkeys(CAP_KEYS, False), "capabilities all false")
check(ISO.match(st["at"]) and re.search(r"\.\d{3}Z$", st["at"]), "status at has milliseconds")
check("kind" not in st and not site["errors"], "no kind field; site saw no errors: %s" % site["errors"])
check(state["calls"].count("Authenticate") >= 2, "status used its own XML-RPC connection")
blob = json.dumps(site["statuses"] + site["attempts"])
check("join-secret" not in blob and "pw-test" not in blob and KEY not in blob, "no password / key values sent")
check(not re.search(r"password|secret|token", blob.replace("passwordSet", "").replace("specPasswordSet", ""), re.I),
      "no password-ish field names")

texts = [(c["kind"], c["login"], c["name"], c["text"]) for c in site["chat"]]
check(texts[0] == ("join", "loginA", "Alice", "joined"), "join line")
check(("chat", "loginA", "Alice", "hello $f00world") in texts, "chat line, nickname stripped, text as typed")
check(all(t[3] != "server line" for t in texts) and all(not t[3].startswith("/") for t in texts),
      "server lines and /commands skipped")
check([t for t in texts if t[3] == "same"] == [("chat", "loginB", "Bob", "same")] * 2, "two identical lines both sent")
check(texts[-1] == ("leave", "loginB", "Bob", "left"), "leave line")
check(all(re.search(r"\.\d{3}Z$", c["at"]) for c in site["chat"]), "chat at has milliseconds")
check(len(site["chat"]) == 5, "5 chat lines stored once (got %d)" % len(site["chat"]))

kinds = [r["kind"] for r in site["stored"]]
check(sorted(kinds) == ["cup-round", "duo-result", "match-end"], "records arrive once: %s" % kinds)
cup = [r for r in site["stored"] if r["kind"] == "cup-round"][0]
check(cup["receivedAt"].endswith("+00:00") and cup["matchId"] == "srv-20260101-120000" and cup["mapUid"] == "uid"
      and cup["players"][0]["login"] == "loginA" and cup["serverName"] == "testsrv", "record keeps recorder shape")
check(site["stored"][-1]["kind"] != "match-start" and any(r["kind"] == "duo-result" and r["teams"] for r in site["stored"]),
      "Duo result sent as duo-result")
first = site["attempts"][0]
check(site["attempts"][1] == first and site["attempts"][2] == first, "429 and 500 retries re-sent the batch unchanged")
check(site["n_events"] >= 3 and not any(c["at"] is None for c in first["chat"]), "429 once + 500 once, then 200")
check(os.path.getsize(os.path.join(out, "site-pending.jsonl")) == 0, "queue empty after delivery")
check(os.path.exists(os.path.join(out, "rounds.jsonl")) and os.path.exists(os.path.join(out, "duo.jsonl")),
      "local files still written")

print("restart survival")
site["mode"] = "down"
out2 = os.path.join(tmp, "data2")
cfg2 = dict(cfg, out_dir=out2, site={"url": "http://127.0.0.1:1", "key": KEY})
s1 = A.AgentStore(cfg2)
s1.chat("loginZ", "Zed", "queued before restart", "chat")
s1.append_json("matches.jsonl", {"receivedAt": "2026-01-01T00:00:00+00:00", "kind": "match-start"})
s1.stop = False
s1.drain_site()                                    # unreachable: kept
check(len(open(os.path.join(out2, "site-pending.jsonl")).read().splitlines()) == 2, "queue kept while the site is unreachable")
site["mode"] = "ok"
site["stored"].clear()
site["chat"].clear()
cfg3 = dict(cfg2, site={"url": SITE.rstrip("/"), "key": KEY})
s2 = A.AgentStore(cfg3)                            # a new process reads the same file
s2.drain_site()
check([c["text"] for c in site["chat"]] == ["queued before restart"] and [r["kind"] for r in site["stored"]] == ["match-start"],
      "queue survives a restart and is delivered")
check(os.path.getsize(os.path.join(out2, "site-pending.jsonl")) == 0, "queue empty after the restart drain")

print("batching + bad items + 401")
for i in range(250):
    s2.chat("loginZ", "Zed", "line %d" % i, "chat")
site["chat"].clear()
n_before = len(site["attempts"])
s2.drain_site()
check(len(site["chat"]) == 250 and all(len(a.get("chat", [])) <= 200 for a in site["attempts"][n_before:]),
      "250 chat lines split into batches of at most 200")
site["chat"].clear()
s2.chat("loginZ", "Zed", "good 1", "chat")
s2.site_enqueue("chat", {"login": "x", "name": "x", "text": "t", "kind": "bogus", "at": "2026-01-01T00:00:00.000Z"})
s2.chat("loginZ", "Zed", "good 2", "chat")
s2.drain_site()
check([c["text"] for c in site["chat"]] == ["good 1", "good 2"] and os.path.getsize(os.path.join(out2, "site-pending.jsonl")) == 0,
      "a 400 drops only the bad item (batch split), the rest arrives")
s3 = A.AgentStore(dict(cfg3, out_dir=os.path.join(tmp, "data3"), site={"url": SITE.rstrip("/"), "key": "lvy_" + "0" * 32}))
s3.chat("loginZ", "Zed", "kept on 401", "chat")
check(s3.drain_site() == 0 and s3.site.paused(), "401 pauses site uploads")
check(len(open(os.path.join(tmp, "data3", "site-pending.jsonl")).read().splitlines()) == 1, "401 keeps the queue")
time.sleep(A.PAUSE_401 + 0.2)
check(not s3.site.paused(), "pause ends, retry allowed")

print("commands: start / stop / restart through the panel")
PTOKEN = "panel-token-" + "z9y8x7w6" * 2
panel = {"calls": [], "bad_token": 0}


class PH(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        body = json.loads(raw)
        if self.headers.get("X-Panel-Token") != PTOKEN:
            panel["bad_token"] += 1
            code, out = 401, {"error": "bad token"}
        else:
            panel["calls"].append((self.path, body))
            if body.get("action") == "restart":
                code, out = 400, {"error": "the Finalist test server is running: stop it first " + "x" * 400}
            else:
                code, out = 200, {"ok": True, "state": "active"}
        data = json.dumps(out).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


phttpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), PH)
threading.Thread(target=phttpd.serve_forever, daemon=True).start()
PURL = "http://127.0.0.1:%d" % phttpd.server_address[1]

# poll_wait clamps (real constants)
check(A.poll_wait(None) == 15.0 and A.poll_wait("x") == 15.0, "pollHint missing -> 15 s")
check(A.poll_wait(100) == 1.0 and A.poll_wait(2000) == 2.0 and A.poll_wait(999999) == 60.0,
      "pollHint clamped 1000..60000 ms, never faster than 60 polls a minute")

# config
dead = socket.socket()
dead.bind(("127.0.0.1", 0))
DEADPORT = dead.getsockname()[1]
dead.close()                                          # nothing listens here: the game server is "off"
pw_ok = {"panel_url": PURL + "/", "panel_token": PTOKEN, "server_id": "comp1"}
raw_p = dict(cfg_raw, out_dir=os.path.join(tmp, "pdata"), power=pw_ok,
             server={"host": "127.0.0.1", "port": DEADPORT, "login": "SuperAdmin", "password": "pw-test"})
json.dump(raw_p, open(os.path.join(tmp, "p.json"), "w"))
cfgP = A.load_agent_config(os.path.join(tmp, "p.json"))
check(cfgP["power"] == {"panel_url": PURL, "panel_token": PTOKEN, "server_id": "comp1"}, "power block loaded")
check(A.capabilities(cfgP) == {"applyMode": False, "chatCommands": False, "filesMode": False, "live": False,
                               "liveSetup": False, "joinSettings": False, "restart": True, "start": True,
                               "stop": True},
      "capabilities start / stop / restart true when power is configured")
check(A.capabilities(cfg)["start"] is False and cfg["power"]["panel_url"] == "", "capabilities false without a power block")
for bad_pw, why in ((dict(pw_ok, panel_token=""), "no token"), (dict(pw_ok, server_id=""), "no server_id"),
                    (dict(pw_ok, panel_url=""), "no url"),
                    (dict(pw_ok, panel_url="http://192.168.1.5:8090"), "non-loopback ip"),
                    (dict(pw_ok, panel_url="http://panel.example.com"), "non-loopback host"),
                    (dict(pw_ok, panel_url="ftp://127.0.0.1"), "wrong scheme")):
    c = dict(cfgP, power=bad_pw)
    check(not A.power_ready(bad_pw) and A.capabilities(c) == A.CAPABILITIES, "power refused: %s" % why)
r = A.run_command(dict(cfgP, power=dict(pw_ok, panel_url="http://192.168.1.5:8090")), "start")
check(r == (False, "not supported by this agent") and not panel["calls"], "non-loopback panel_url: nothing sent to it")

# fast polling for the tests
A.POLL_MIN_MS, A.POLL_FLOOR, A.RESULT_BACKOFF = 50, 0.05, 0.05
site["errors"].clear()
site["cmds"] = [{"id": 1, "cmd": "start", "args": {}, "by": "alice"}, {"id": 2, "cmd": "stop", "args": {}, "by": "alice"},
                {"id": 3, "cmd": "setSettings", "args": {"S_X": 1}, "by": "bob"},
                {"id": 4, "cmd": "restart", "args": {}, "by": "alice"}]
site["result_fail"] = {1: 2}                          # the result of command 1 fails twice with 500, then arrives
sP = A.AgentStore(cfgP)
threading.Thread(target=sP.site_uploader, daemon=True).start()
threading.Thread(target=A.status_loop, args=(cfgP, sP), daemon=True).start()   # game server is down
threading.Thread(target=A.command_loop, args=(cfgP, sP), daemon=True).start()
deadline = time.time() + 20
while time.time() < deadline and len(site["results"]) < 4:
    time.sleep(0.1)
deadline = time.time() + 15
while time.time() < deadline and not any(s_.get("online") is False for s_ in site["statuses"]):
    time.sleep(0.1)
time.sleep(0.5)
n_polls_a = len(site["polls"])
time.sleep(0.6)
check(len(site["polls"]) > n_polls_a, "polling continues while the game server is down")
sP.stop = True
sP.site_stop.set()
res = dict(site["results"])
check(panel["calls"] == [("/api/power/comp1", {"action": "start"}), ("/api/power/comp1", {"action": "stop"}),
                         ("/api/power/comp1", {"action": "restart"})],
      "panel got start, stop, restart once each, in order: %s" % panel["calls"])
check(panel["bad_token"] == 0, "panel token header sent on every call")
check(res[1] == {"ok": True, "message": "start sent"} and res[2] == {"ok": True, "message": "stop sent"},
      "results for start / stop: ok true, '<cmd> sent'")
check(res[3] == {"ok": False, "message": "not supported by this agent"}, "unknown command -> ok false, not supported")
check(res[4]["ok"] is False and res[4]["message"].startswith("the Finalist test server is running") and len(res[4]["message"]) == 300,
      "panel error text relayed (max 300 chars)")
check(sorted(res) == [1, 2, 3, 4] and not site["errors"], "result delivered after two 500s; site saw no errors: %s" % site["errors"])
check(json.load(open(os.path.join(tmp, "pdata", "agent-state.json")))["lastCommandId"] == 4, "last id persisted")
check(not os.path.exists(os.path.join(tmp, "pdata", "agent-state.json.tmp")), "state file written atomically")
check(any(s_["online"] is False and s_["capabilities"]["start"] is True for s_ in site["statuses"]),
      "status while the game server is off: online false, capabilities still true")
check(site["polls"][0][1] == 0 and max(a for _, a in site["polls"]) == 4, "polls ask after=<last id>")
blob = json.dumps(site["results"] + site["statuses"] + site["attempts"])
check(PTOKEN not in blob, "panel token never sent to the site")

# simulated restart + a repeat of old ids: nothing runs again
site["ignore_after"] = True
site["cmds"].append({"id": 2, "cmd": "stop", "args": {}, "by": "alice"})       # repeat of an old id
before = len(panel["calls"])
s2P = A.AgentStore(cfgP)
threading.Thread(target=A.command_loop, args=(cfgP, s2P), daemon=True).start()
time.sleep(1.0)
check(len(panel["calls"]) == before and len(site["results"]) == 4,
      "after a restart the old ids (incl. a repeat) are not run again")
site["cmds"].append({"id": 5, "cmd": "stop", "args": {}, "by": "alice"})
deadline = time.time() + 10
while time.time() < deadline and len(site["results"]) < 5:
    time.sleep(0.1)
s2P.stop = True
s2P.site_stop.set()
check(panel["calls"][-1] == ("/api/power/comp1", {"action": "stop"}) and len(panel["calls"]) == before + 1,
      "a new id after the restart runs exactly once")

# crash safety: the id is saved before the command runs
cfgC = dict(cfgP, out_dir=os.path.join(tmp, "cdata"))
seen_state = []
orig = A.run_command


def spy(c, cmd):
    seen_state.append(A.load_last_id(c))
    return orig(c, cmd)


A.run_command = spy
site["cmds"] = [{"id": 9, "cmd": "start", "args": {}, "by": "x"}]
site["ignore_after"] = False
sC = A.AgentStore(cfgC)
A.poll_once(cfgC, sC, 0)
A.run_command = orig
check(seen_state == [9], "last id already on disk while the command runs")

# power not configured -> start is refused, panel untouched
cfgN = dict(cfgP, power={"panel_url": "", "panel_token": "", "server_id": ""}, out_dir=os.path.join(tmp, "ndata"))
site["cmds"] = [{"id": 1, "cmd": "start", "args": {}, "by": "x"}]
site["results"].clear()
before = len(panel["calls"])
sN = A.AgentStore(cfgN)
A.poll_once(cfgN, sN, 0)
check(site["results"] == [(1, {"ok": False, "message": "not supported by this agent"})] and len(panel["calls"]) == before,
      "power not configured: start -> ok false, panel untouched")

# 409 on a result is fine; 401 on the poll pauses
sN2 = A.AgentStore(dict(cfgN, out_dir=os.path.join(tmp, "n2data")))
check(A.post_result(sN2, 1, True, "x") is True, "409 on a result counts as delivered")
sBad = A.AgentStore(dict(cfgN, out_dir=os.path.join(tmp, "n3data"), site={"url": SITE.rstrip("/"), "key": "lvy_" + "0" * 32}))
A.poll_once(cfgN, sBad, 0)
check(sBad.site.paused(), "401 on the command poll pauses site requests")
phttpd.shutdown()

print("setup commands: read_setup / preview_setup / apply_setup through the panel")
JOINPW = "JOIN-PW-123-secret-value"
pstate = {"calls": [], "bad_token": 0, "modes_fail": False, "big": False, "live_fail": False, "live_refuse": None}
DETAIL = {
    "id": "comp1", "label": "Comp 1", "state": "inactive", "rev": "rev-abc", "scrims": False,
    "script": "Modes/CompBasic-CupF.Script.txt", "mode": "Cup F", "kind": "cup",
    "settings": {"S_PointsLimit": "100", "S_RoundName": "Round 1"},
    "maps": [{"file": "Visa/Map 1.Map.Gbx", "name": "Map 1", "uid": "UID1", "exists": True},
             {"file": "Visa/Map 2.Map.Gbx", "name": "Map 2", "uid": "UID2", "exists": False}],
    "picks": ["Map 1"], "folder": "Visa",
    "roster": [{"login": "loginA", "name": "Alice"}, {"login": "loginB", "name": "Bob"}],
    "whitelist": True, "match_key": "MATCH-1",
    "cfg": {"name": "Comp 1", "password": JOINPW, "password_spectator": JOINPW + "-spec", "max_players": "8",
            "guestlist_filename": "guest.txt"},
}
MODES = {"modes": [{"label": "Cup F", "script": "Modes/CompBasic-CupF.Script.txt", "names": ["S_PointsLimit"],
                    "overrides": {}, "desc": "cup"}],
         "settings": {"S_PointsLimit": {"type": "integer", "default": "100", "help": "points limit"}}}
FOLDER = {"maps": [{"file": "Visa/Map 1.Map.Gbx", "name": "Map 1", "uid": "UID1", "exists": True},
                   {"file": "Visa/Map 3.Map.Gbx", "name": "Map 3", "uid": "UID3", "exists": True}], "folders": ["Visa", "AC"]}


class PH2(http.server.BaseHTTPRequestHandler):
    def send_json(self, code, out):
        data = json.dumps(out).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def auth(self):
        if self.headers.get("X-Panel-Token") != PTOKEN:
            pstate["bad_token"] += 1
            self.send_json(401, {"error": "token"})
            return False
        return True

    def do_GET(self):
        if not self.auth():
            return
        pstate["calls"].append(("GET", self.path, None))
        if self.path == "/api/server/comp1":
            return self.send_json(200, DETAIL)
        if self.path == "/api/modes":
            if pstate["modes_fail"]:
                return self.send_json(500, {"error": "boom"})
            if pstate["big"]:
                return self.send_json(200, dict(MODES, settings={"S_X%d" % i: {"help": "h" * 100} for i in range(3000)}))
            return self.send_json(200, MODES)
        if self.path == "/api/folder/Visa":
            return self.send_json(200, FOLDER)
        if self.path == "/api/live/comp1":
            if pstate["live_fail"]:
                return self.send_json(500, {"error": "boom"})
            return self.send_json(200, {"state": "inactive", "players": []})
        self.send_json(404, {"error": "no such route"})

    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        if not self.auth():
            return
        body = json.loads(raw)
        pstate["calls"].append(("POST", self.path, body))
        plan = body.get("plan") or {}
        if self.path == "/api/preview/comp1":
            if not plan.get("script"):
                return self.send_json(400, {"error": "pick a mode"})
            return self.send_json(200, {
                "summary": ["SUMMARY-MARKER"], "warnings": ["only 1 map"], "rev": "rev-abc",
                "files": {"comp1.txt": "<password>%s</password>" % JOINPW, "guest.txt": "loginA\n"},
                "diffs": {"comp1.txt": "--- a\n+++ b\n-S_PointsLimit 80\n+S_PointsLimit 100\n", "guest.txt": ""}})
        if self.path == "/api/live/comp1":
            if pstate["live_refuse"]:
                return self.send_json(400, {"error": pstate["live_refuse"]})
            return self.send_json(200, {"ok": True, "done": "done:" + body["cmd"]})
        if self.path == "/api/apply/comp1":
            if body.get("rev") != "rev-abc":
                return self.send_json(409, {"error": "the server's files changed since you opened this " + "x" * 400})
            if body.get("action") not in ("", "start", "restart"):
                return self.send_json(400, {"error": "action: save / start / restart"})
            return self.send_json(200, {"ok": True, "written": ["comp1.txt", "guest.txt"], "backup": "20261201-120000",
                                        "state": "active" if body["action"] else "inactive", "warnings": ["only 1 map"]})
        self.send_json(404, {"error": "no such route"})

    def log_message(self, *a):
        pass


p2httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), PH2)
threading.Thread(target=p2httpd.serve_forever, daemon=True).start()
P2URL = "http://127.0.0.1:%d" % p2httpd.server_address[1]
pwS = {"panel_url": P2URL, "panel_token": PTOKEN, "server_id": "comp1"}
cfgS = dict(cfgP, power=pwS, out_dir=os.path.join(tmp, "sdata"))
cfgOff = dict(cfgS, power={"panel_url": "", "panel_token": "", "server_id": ""}, out_dir=os.path.join(tmp, "sdata2"))
storeS = A.AgentStore(cfgS)


def run1(cid, cmd, args, cfgX=None):
    site["cmds"] = [{"id": cid, "cmd": cmd, "args": args, "by": "alice"}]
    site["ignore_after"] = False
    A.poll_once(cfgX or cfgS, storeS, cid - 1)
    return dict(site["results"])[cid]


# filesMode: only when power is configured AND the probe passed
A.FILES.update(ok=False, next=0.0)
check(A.capabilities(cfgS)["filesMode"] is False, "filesMode false before the probe")
pstate["modes_fail"] = True
A.files_probe_due(cfgS)
check(A.FILES["ok"] is False and A.capabilities(cfgS)["filesMode"] is False and A.capabilities(cfgS)["start"] is True,
      "probe fails (GET modes 500): filesMode false, start / stop / restart still true")
n = len(pstate["calls"])
pstate["modes_fail"] = False
A.files_probe_due(cfgS)
check(len(pstate["calls"]) == n and A.FILES["ok"] is False, "no re-probe within 5 minutes")
check(A.FILES_REPROBE == 300, "re-probe interval is 5 minutes")
A.FILES["next"] = time.time() - 1
A.files_probe_due(cfgS)
check(A.FILES["ok"] is True and A.capabilities(cfgS)["filesMode"] is True, "re-probe after the interval passes: filesMode true")
n = len(pstate["calls"])
A.files_probe_due(cfgS)
check(len(pstate["calls"]) == n, "no probe once it passed")
check(A.capabilities(cfgOff)["filesMode"] is False and A.capabilities(cfgOff) == A.CAPABILITIES,
      "filesMode false when power is not configured, even with the probe flag set")
A.FILES.update(ok=False, next=0.0)
cfgDown = dict(cfgS, power=dict(pwS, panel_url="http://127.0.0.1:%d" % DEADPORT))
A.files_probe_due(cfgDown)
check(A.capabilities(cfgDown)["filesMode"] is False, "panel unreachable: filesMode false")
A.FILES.update(ok=True, next=0.0)

# read_setup
site["errors"].clear()
site["results"].clear()
res = run1(101, "read_setup", {})
d = res.get("data") or {}
check(res["ok"] is True and set(d) == {"setup", "modes", "settings", "available"}, "read_setup ok, data keys %s" % sorted(d))
check(set(d["setup"]) == {"rev", "script", "settings", "maps", "picks", "roster", "whitelist", "match_key"},
      "setup holds exactly the whitelisted fields")
check(d["setup"]["rev"] == "rev-abc" and d["setup"]["match_key"] == "MATCH-1" and d["setup"]["whitelist"] is True
      and d["setup"]["picks"] == ["Map 1"] and d["setup"]["settings"] == DETAIL["settings"], "setup values copied")
check(d["setup"]["maps"] == [{"file": "Visa/Map 1.Map.Gbx", "name": "Map 1"}, {"file": "Visa/Map 2.Map.Gbx", "name": "Map 2"}],
      "maps reduced to file + name")
check(d["setup"]["roster"] == DETAIL["roster"], "roster login + name")
check(d["modes"] == MODES["modes"] and d["settings"] == MODES["settings"], "modes and settings are the two parts of /api/modes")
check(d["available"] == [{"file": "Visa/Map 1.Map.Gbx", "name": "Map 1"}, {"file": "Visa/Map 3.Map.Gbx", "name": "Map 3"}],
      "available = folder maps (file + name)")
check([c[:2] for c in pstate["calls"][-3:]] == [("GET", "/api/server/comp1"), ("GET", "/api/modes"), ("GET", "/api/folder/Visa")],
      "read_setup called detail, modes, folder in order")
check(pstate["bad_token"] == 0, "panel token header on every setup call")
check(not site["errors"], "site saw no errors: %s" % site["errors"])

# preview_setup
PLAN = {"script": "Modes/CompBasic-CupF.Script.txt", "settings": {"S_PointsLimit": "100"},
        "maps": ["Visa/Map 1.Map.Gbx"], "picks": [], "roster": [{"login": "loginA", "name": "Alice"}],
        "whitelist": True, "match_key": "MATCH-2"}
PLAN_COPY = json.loads(json.dumps(PLAN))
pstate["calls"].clear()
res = run1(102, "preview_setup", {"plan": PLAN, "rev": "rev-abc"})
check(res["ok"] is True and res["data"] == {"rev": "rev-abc", "warnings": ["only 1 map"],
                                            "diffs": {"comp1.txt": "--- a\n+++ b\n-S_PointsLimit 80\n+S_PointsLimit 100\n", "guest.txt": ""}},
      "preview_setup data = rev, warnings, diffs only")
check(pstate["calls"] == [("POST", "/api/preview/comp1", {"plan": PLAN_COPY})], "plan passed to the panel unchanged")
res = run1(103, "preview_setup", {"plan": dict(PLAN, script="")})
check(res == {"ok": False, "message": "pick a mode"}, "panel 400 on preview -> ok false with its message")
pstate["calls"].clear()
res = run1(104, "preview_setup", {"plan": dict(PLAN, cfg={"password": "x"}), "rev": "rev-abc"})
check(res["ok"] is False and "cfg" in res["message"] and not pstate["calls"], "plan with a cfg key refused locally, panel untouched")

# apply_setup
pstate["calls"].clear()
res = run1(105, "apply_setup", {"plan": PLAN, "rev": "rev-abc", "action": "save"})
check(res["ok"] is True and "data" not in res, "apply_setup ok, no data")
check("comp1.txt, guest.txt" in res["message"] and "20261201-120000" in res["message"] and "inactive" in res["message"]
      and "only 1 map" in res["message"], "message names written files, backup stamp, state, warnings: %s" % res["message"])
check(pstate["calls"] == [("POST", "/api/apply/comp1", {"plan": PLAN_COPY, "rev": "rev-abc", "action": ""})],
      "save -> action '' and the plan unchanged")
pstate["calls"].clear()
run1(106, "apply_setup", {"plan": PLAN, "rev": "rev-abc"})
run1(107, "apply_setup", {"plan": PLAN, "rev": "rev-abc", "action": ""})
run1(108, "apply_setup", {"plan": PLAN, "rev": "rev-abc", "action": "start"})
res = run1(109, "apply_setup", {"plan": PLAN, "rev": "rev-abc", "action": "restart"})
check([c[2]["action"] for c in pstate["calls"]] == ["", "", "start", "restart"], "no action / '' -> '', start, restart pass through")
check(res["ok"] is True and "state active" in res["message"], "restart result message has the state")
pstate["calls"].clear()
res = run1(110, "apply_setup", {"plan": PLAN, "rev": "rev-abc", "action": "launch"})
check(res["ok"] is False and not pstate["calls"], "unknown action refused locally")
res = run1(111, "apply_setup", {"plan": dict(PLAN, cfg={}), "rev": "rev-abc", "action": "save"})
check(res["ok"] is False and not pstate["calls"], "apply with a cfg key in the plan refused locally")
res = run1(112, "apply_setup", {"plan": PLAN, "rev": "stale", "action": "save"})
check(res["ok"] is False and res["message"].startswith("the server's files changed") and len(res["message"]) == 300,
      "panel 409 -> ok false, its message (max 300 chars)")
check("data" not in res, "refusal carries no data")
pstate["calls"].clear()
res = run1(9001, "apply_setup", {"plan": PLAN, "rev": "rev-abc", "action": "save",
                                "passwords": {"password": "n3w-Join", "password_spectator": ""}})
check(res["ok"] is True and pstate["calls"][-1][2]["plan"] ==
      dict(PLAN_COPY, cfg={"password": "n3w-Join", "password_spectator": ""}),
      "apply_setup with passwords puts them in the plan's cfg")
check("passwords updated" in res["message"] and "n3w-Join" not in res["message"], "the result never names a password")
pstate["calls"].clear()
for n, bad in enumerate(({"name": "x"}, {"password": "has space"}, {"password": "x" * 41}, {}, "pw")):
    res = run1(9002 + n, "apply_setup", {"plan": PLAN, "rev": "rev-abc", "action": "save", "passwords": bad})
    check(res["ok"] is False and not pstate["calls"], "bad password change %d refused locally" % n)
res = run1(9007, "preview_setup", {"plan": PLAN, "rev": "rev-abc", "passwords": {"password": "x"}})
check("cfg" not in pstate["calls"][-1][2]["plan"], "a preview never carries passwords")

# never anything secret to the site; oversize; not configured
blob = json.dumps([site["results"], site["statuses"], site["attempts"]])
check(JOINPW not in blob and "SUMMARY-MARKER" not in blob and PTOKEN not in blob and KEY not in blob,
      "join password, preview summary / files and panel token never reached the site")
check(not site["errors"], "site saw no errors: %s" % site["errors"])
check(A.scrub({"a": {"Password": 1, "x": [{"my_token": 1, "ok": 2}]}, "secretKey": 3, "b": "password"})
      == {"a": {"x": [{"ok": 2}]}, "b": "password"}, "scrub drops password / secret / token keys at any depth, case-insensitive")
ok_, msg_, data_ = A.finish_data("m", {"settings": {"cfg_password": "p", "fine": 1}})
check(ok_ and data_ == {"settings": {"fine": 1}}, "result data scrubbed before sending")
pstate["big"] = True
res = run1(113, "read_setup", {})
check(res == {"ok": False, "message": "result too large"}, "result over 256 KB -> ok false 'result too large', nothing partial")
pstate["big"] = False
res = run1(114, "read_setup", {}, cfgOff)
check(res == {"ok": False, "message": "not supported by this agent"}, "setup commands without a power block: not supported")
check(json.load(open(os.path.join(tmp, "sdata", "agent-state.json")))["lastCommandId"] == 113, "last id persisted for setup commands")

# no re-run: a repeated id does nothing
pstate["calls"].clear()
site["cmds"] = [{"id": 105, "cmd": "apply_setup", "args": {"plan": PLAN, "rev": "rev-abc", "action": "start"}, "by": "alice"}]
site["ignore_after"] = True
A.poll_once(cfgS, storeS, 113)
check(not pstate["calls"], "an old / repeated setup command id is never run again")
# the id is on disk before the panel is called
seen = []
orig_pj = A.panel_json


def spy_pj(*a, **k):
    seen.append(A.load_last_id(cfgS))
    return orig_pj(*a, **k)


A.panel_json = spy_pj
site["cmds"] = [{"id": 200, "cmd": "read_setup", "args": {}, "by": "x"}]
site["ignore_after"] = False
A.poll_once(cfgS, storeS, 199)
A.panel_json = orig_pj
check(seen and all(x == 200 for x in seen), "setup command id saved before the panel is called")

print("match controls (P1): live commands through the panel")
check(not any("live" in st_ for st_ in site["statuses"]) and not any("live" in (st_.get("capabilities") or {}) and False for st_ in site["statuses"]),
      "no status.live object sent")
# capability live
A.LIVE.update(ok=False, next=0.0)
check(A.capabilities(cfgS)["live"] is False, "live false before the probe")
pstate["live_fail"] = True
A.live_probe_due(cfgS)
check(A.LIVE["ok"] is False and A.capabilities(cfgS)["live"] is False and A.capabilities(cfgS)["start"] is True,
      "probe fails (GET live 500): live false, start still true")
pstate["live_fail"] = False
n = len(pstate["calls"])
A.live_probe_due(cfgS)
check(len(pstate["calls"]) == n, "no re-probe within 5 minutes")
A.LIVE["next"] = time.time() - 1
A.live_probe_due(cfgS)
check(A.LIVE["ok"] is True and A.capabilities(cfgS)["live"] is True, "re-probe passes (server off answers state inactive): live true")
check(A.capabilities(cfgOff)["live"] is False, "live false when power is not configured, even with the flag set")
A.LIVE.update(ok=False, next=0.0)
A.live_probe_due(cfgDown)
check(A.capabilities(cfgDown)["live"] is False, "panel unreachable: live false")
A.LIVE.update(ok=True, next=0.0)

def live_posts():
    return [c[2] for c in pstate["calls"] if c[0] == "POST" and c[1] == "/api/live/comp1"]

bodies = {"say": {"text": "GL HF"}, "pause": {}, "resume": {}, "endround": {}, "restartmap": {}, "nextmap": {},
          "lobbystart": {}, "setnext": {"index": 3}}
want = {"say": {"cmd": "say", "text": "GL HF"}, "setnext": {"cmd": "setnext", "index": 3}}
cid = 300
for cmd, args in bodies.items():
    cid += 1
    pstate["calls"].clear()
    res = run1(cid, cmd, args)
    check(res == {"ok": True, "message": "done:" + cmd} and live_posts() == [want.get(cmd, {"cmd": cmd})],
          "%s -> POST live/comp1 %s, message = panel's done text" % (cmd, want.get(cmd, {"cmd": cmd})))
check(all(c[1] != "/api/live/other" for c in pstate["calls"]), "only the configured server id is called")
# bad args refused locally
pstate["calls"].clear()
check(run1(320, "setnext", {"index": -1})["ok"] is False and run1(321, "setnext", {})["ok"] is False
      and run1(322, "say", {"text": "  "})["ok"] is False and not live_posts(), "setnext without a valid index / empty say refused, panel untouched")
# end warm-up not supported in this phase
pstate["calls"].clear()
check(run1(323, "endwu", {}) == {"ok": False, "message": "not supported by this agent"} and not live_posts(), "endwu: not supported")
# age skip
pstate["calls"].clear()
site["cmds"] = [{"id": 330, "cmd": "pause", "args": {}, "by": "alice", "ageMs": 20001}]
site["ignore_after"] = False
A.poll_once(cfgS, storeS, 329)
check(dict(site["results"])[330] == {"ok": False, "message": "too old, not run"} and not pstate["calls"], "ageMs > 20000: not run, panel untouched")
check(A.load_last_id(cfgS) == 330, "skipped command id still saved")
site["cmds"] = [{"id": 330, "cmd": "pause", "args": {}, "by": "alice", "ageMs": 1}]
A.poll_once(cfgS, storeS, 330)
check(not pstate["calls"], "the skipped id is never run later")
site["cmds"] = [{"id": 331, "cmd": "pause", "args": {}, "by": "alice", "ageMs": 20000}]
A.poll_once(cfgS, storeS, 330)
check(dict(site["results"])[331]["ok"] is True, "ageMs = 20000 still runs")
# scrims
DETAIL["scrims"] = True
pstate["calls"].clear()
res = run1(340, "say", {"text": "hi"})
check(res == {"ok": False, "message": "this server is run by the scrim bot right now"} and not live_posts(), "scrims: refused, live not called")
DETAIL["scrims"] = False
# panel refusal
pstate["live_refuse"] = "the server isn't running " + "x" * 400
res = run1(341, "pause", {})
check(res["ok"] is False and res["message"].startswith("the server isn't running") and len(res["message"]) == 300,
      "panel refusal -> ok false, its text (max 300)")
pstate["live_refuse"] = None
# id saved first, no re-run
seen = []
orig_pj = A.panel_json
def spy_live(*a, **k):
    seen.append(A.load_last_id(cfgS))
    return orig_pj(*a, **k)
A.panel_json = spy_live
site["cmds"] = [{"id": 350, "cmd": "resume", "args": {}, "by": "x", "ageMs": 5}]
A.poll_once(cfgS, storeS, 349)
A.panel_json = orig_pj
check(seen and all(x == 350 for x in seen), "live command id saved before the panel is called")
pstate["calls"].clear()
site["cmds"] = [{"id": 350, "cmd": "resume", "args": {}, "by": "x"}]
site["ignore_after"] = True
A.poll_once(cfgS, storeS, 350)
check(not pstate["calls"], "a repeated live command id is never run again")
# not configured
check(run1(360, "pause", {}, cfgOff) == {"ok": False, "message": "not supported by this agent"}, "live without a power block: not supported")
# panel forwarding of player actions (kick / spec / unspec / ban / points)
pstate["calls"].clear()
pl_login = "AL14-PFxSfa7VrRhin6AMg"
check(run1(361, "spec", {"login": pl_login}) == {"ok": True, "message": "done:spec"}
      and run1(362, "points", {"login": pl_login, "points": 90}) == {"ok": True, "message": "done:points"}
      and run1(363, "kick", {"login": pl_login, "text": "afk"}) == {"ok": True, "message": "done:kick"}
      and {"cmd": "points", "login": pl_login, "points": 90} in live_posts()
      and {"cmd": "kick", "login": pl_login, "text": "afk"} in live_posts(),
      "panel mode forwards player controls (spec, points, kick) to POST live/comp1")
pstate["calls"].clear()
check(run1(364, "kick", {"login": "bad"})["ok"] is False and not live_posts(), "invalid player login refused locally before panel")
check(not site["errors"], "site saw no errors: %s" % site["errors"])
check(not any("live" in st_ for st_ in site["statuses"]), "still no status.live object")
check(PTOKEN not in json.dumps([site["results"], site["statuses"]]), "panel token never reached the site")

# Audit hardening checks: fit_status drops maps > 64 KB, remember refused, serverId change resets cursor
big_status = {"online": True, "players": [], "maps": ["x" * 200] * 400}
trimmed = A.fit_status(big_status)
check("maps" not in trimmed and trimmed["online"] is True, "fit_status drops maps when over 64 KB")
ok_rem, msg_rem, _ = A.run_files_command(cfgS, "preview_setup", {"plan": {"remember": True}})
check(not ok_rem and "remember" in msg_rem, "plan with remember refused locally")
A.save_last_id(cfgS, 42, "srv_old")
check(A.load_state(cfgS) == {"lastCommandId": 42, "serverId": "srv_old"}, "state persists serverId and lastCommandId")
site["commands"] = [{"id": 1, "cmd": "pause", "args": {}, "by": "alice", "ageMs": 500}]
orig_do_get = httpd.RequestHandlerClass.do_GET
def _get_with_new_sid(self):
    if self.path.startswith("/api/agent/commands"):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"serverId": "srv_new", "commands": [], "pollHint": 10000}).encode("utf-8"))
        return
    return orig_do_get(self)
httpd.RequestHandlerClass.do_GET = _get_with_new_sid
try:
    new_last, _ = A.poll_once(cfgS, storeS, 42)
    check(new_last == 0 and A.load_state(cfgS) == {"lastCommandId": 0, "serverId": "srv_new"},
          "serverId change resets lastCommandId to 0")
finally:
    httpd.RequestHandlerClass.do_GET = orig_do_get

pstate["calls"].clear()
res_am = run1(9100, "apply_mode", {
    "target": "files",
    "script": "Modes/TrackMania/CompBasic-CupF.Script.txt",
    "name": "Quick CupF",
    "settings": {"S_PointsLimit": "125"},
    "action": "restart",
})
apply_am = [c for c in pstate["calls"] if c[0] == "POST" and c[1] == "/api/apply/comp1"]
check(res_am["ok"] is True and len(apply_am) == 1
      and apply_am[0][2]["rev"] == "rev-abc"
      and apply_am[0][2]["action"] == "restart"
      and apply_am[0][2]["plan"]["script"] == "Modes/CompBasic-CupF.Script.txt"
      and apply_am[0][2]["plan"]["settings"]["S_PointsLimit"] == "125"
      and apply_am[0][2]["plan"]["roster"] == DETAIL["roster"]
      and apply_am[0][2]["plan"]["match_key"] == "MATCH-1"
      and apply_am[0][2]["plan"]["maps"] == ["Visa/Map 1.Map.Gbx", "Visa/Map 2.Map.Gbx"],
      "panel apply_mode resolves script basename, preserves untouched roster/maps/match_key, and applies with rev")

p2httpd.shutdown()

print("standalone XML-RPC live controls, startmatch, and apply_preset (no panel)")
rpc_log = []
rpc_settings = {"S_PointsLimit": 100, "S_EventName": "Old", "S_RoundName": "Old", "S_Roster": "", "S_Lobby": True}
xgsock = socket.socket()
xgsock.bind(("127.0.0.1", 0))
xgsock.listen(8)
XGPORT = xgsock.getsockname()[1]


def serve_rpc(c):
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
        while True:
            size, handle = struct.unpack("<II", rd(8))
            params, method = xmlrpclib.loads(rd(size))
            rpc_log.append((method, params))
            if method == "SetScriptName" and params:
                rpc_script["next"] = params[0]
                ans = True
            elif method == "NextMap":
                if rpc_script.get("next"):
                    rpc_script["cur"] = rpc_script["next"]
                ans = True
            elif method == "GetScriptName":
                ans = {"CurrentValue": rpc_script["cur"], "NextValue": rpc_script.get("next") or rpc_script["cur"]}
            else:
                ans = rpc_settings if method == "GetModeScriptSettings" else \
                    rpc_guests if method == "GetGuestList" else True
            resp = xmlrpclib.dumps((ans,), methodresponse=True).encode()
            c.sendall(struct.pack("<II", len(resp), handle) + resp)
    except (EOFError, OSError):
        pass


rpc_script = {"cur": "Modes/CompBasic-CupF.Script.txt", "next": ""}
rpc_guests = [{"Login": "STAFFstaffSTAFFstaff01"}, {"Login": "OLDplayerOLDplayer0001"}]


def accept_rpc():
    while True:
        try:
            c, _ = xgsock.accept()
            threading.Thread(target=serve_rpc, args=(c,), daemon=True).start()
        except OSError:
            break


threading.Thread(target=accept_rpc, daemon=True).start()
cfgSolo = {
    "server": {"host": "127.0.0.1", "port": XGPORT, "login": "SuperAdmin", "password": "pw"},
    "name": "solo-srv", "out_dir": os.path.join(tmp, "solodata"), "utc_offset_hours": 0.0,
    "reconnect_seconds": 1.0, "prefix": ("TMID.", "LVY."), "live_controls": True,
    "site": {"url": SITE.rstrip("/"), "key": KEY},
    "power": {"panel_url": "", "panel_token": "", "server_id": ""},
    "upload": {"url": "", "token": "", "match_key": "", "match_key_file": "", "status": False, "status_seconds": 5},
}
check(A.capabilities(cfgSolo)["live"] is True and A.capabilities(cfgSolo)["start"] is False
      and A.capabilities(cfgSolo)["filesMode"] is False,
      "standalone live_controls: live true without panel, start/filesMode false")

rpc_log.clear()
ok_say, msg_say = A.run_live_command(cfgSolo, "say", {"text": "Hello $lworld"}, 100)
check(ok_say and any(m == "ChatSendServerMessage" and "$l" not in p[0] for m, p in rpc_log),
      "standalone say sends ChatSendServerMessage without $l")

rpc_log.clear()
ok_pause, _ = A.run_live_command(cfgSolo, "pause", {}, 100)
ok_next, _ = A.run_live_command(cfgSolo, "setnext", {"index": 2}, 100)
check(ok_pause and ok_next and ("TriggerModeScriptEventArray", ("Maniaplanet.Pause.SetActive", ["true"])) in rpc_log
      and ("SetNextMapIndex", (2,)) in rpc_log,
      "standalone pause and setnext run over XML-RPC")

rpc_log.clear()
ok_pre, msg_pre = A.run_live_command(cfgSolo, "apply_preset", {
    "name": "Finalist", "settings": {"S_PointsLimit": "140", "S_Lobby": "0", "S_UnknownSetting": "1"}
}, 100)
set_calls = [p[0] for m, p in rpc_log if m == "SetModeScriptSettings"]
check(ok_pre and set_calls == [{"S_PointsLimit": 140, "S_Lobby": False}] and "1 skipped" in msg_pre,
      "standalone apply_preset coerces types and skips unsupported settings")

rpc_settings["S_Roster"] = "OLDplayerOLDplayer0001:Old"
rpc_log.clear()
match_args = {
    "matchKey": "ac26-qf1", "event": "Asia Cup", "round": "QF 1",
    "roster": [{"login": "AL14-PFxSfa7VrRhin6AMg", "name": "Alice"}], "whitelist": True,
}
ok_sm, msg_sm = A.run_live_command(cfgSolo, "startmatch", match_args, 100)
solo_store = A.AgentStore(cfgSolo)
sm_set = [p[0] for m, p in rpc_log if m == "SetModeScriptSettings"]
check(ok_sm and solo_store.match_key() == "ac26-qf1"
      and sm_set == [{"S_EventName": "Asia Cup", "S_RoundName": "QF 1", "S_Roster": "AL14-PFxSfa7VrRhin6AMg:Alice"}]
      and ("AddGuest", ("AL14-PFxSfa7VrRhin6AMg",)) in rpc_log,
      "standalone startmatch writes match_key.txt, sets mode settings, and updates guest list")
check([p for m, p in rpc_log if m == "RemoveGuest"] == [("OLDplayerOLDplayer0001",)]
      and not any(m == "CleanGuestList" for m, _ in rpc_log),
      "startmatch removes last match's players only: staff stay on the guest list")

rpc_log.clear()
fixed = dict(cfgSolo, upload=dict(cfgSolo["upload"], match_key="fixed-id"))
ok_fx, msg_fx = A.run_live_command(fixed, "startmatch", dict(match_args, matchKey="ac26-qf2"), 100)
check(not ok_fx and "upload.match_key" in msg_fx and not rpc_log and solo_store.match_key() == "ac26-qf1",
      "startmatch refuses when the match ID is fixed in the config")

real_panel_json = A.panel_json
cfgPanel = dict(cfgSolo, power={"panel_url": "http://127.0.0.1:1", "panel_token": "t", "server_id": "comp1"})
panel_key = ["some-other-id"]
A.panel_json = lambda *a, **k: (True, {"match_key": panel_key[0], "scrims": ""})
rpc_log.clear()
ok_wr, msg_wr = A.run_live_command(cfgPanel, "startmatch", dict(match_args, matchKey="ac26-qf2"), 100)
check(not ok_wr and "match_key_file" in msg_wr and solo_store.match_key() == "ac26-qf1"
      and not any(m in ("SetModeScriptSettings", "AddGuest", "RemoveGuest") for m, _ in rpc_log),
      "startmatch with a panel that reads another file: nothing changes")
panel_key[0] = "ac26-qf2"
ok_pn, msg_pn = A.run_live_command(cfgPanel, "startmatch", dict(match_args, matchKey="ac26-qf2"), 100)
check(ok_pn and solo_store.match_key() == "ac26-qf2", "startmatch succeeds when the panel reads the new ID")
A.panel_json = real_panel_json

off_sock = socket.socket()
off_sock.bind(("127.0.0.1", 0))
off_port = off_sock.getsockname()[1]
off_sock.close()
off = dict(cfgSolo, server=dict(cfgSolo["server"], port=off_port))
ok_off, msg_off = A.run_live_command(off, "startmatch", dict(match_args, matchKey="ac26-qf3"), 100)
check(not ok_off and solo_store.match_key() == "ac26-qf2", "startmatch with the game off leaves the match ID alone")

# Pass 3 audit hardening: strict setting coercion (M14), link code stripping (L14), matchKey: None clearing (M13),
# whitelist: False guest cleanup (H7).
for bad_pair in ((True, "maybe"), (10, True), (10, 2**32), (1.5, "nan"), (1.5, "inf"), ("x", None), ("x", "a\x7fb")):
    threw = False
    try:
        A._coerce_setting_value(bad_pair[0], bad_pair[1])
    except ValueError:
        threw = True
    check(threw, "_coerce_setting_value rejects %r for %r" % (bad_pair[1], type(bad_pair[0]).__name__))
check(A._coerce_setting_value(True, "off") is False and A._coerce_setting_value(10, "42") == 42,
      "_coerce_setting_value accepts valid values")
check(A._strip_link_codes("hi $l[https://evil.test]click$l $$l ok") == "hi click $$l ok",
      "_strip_link_codes strips link targets and preserves literal $$")

rpc_log.clear()
rpc_settings["S_Roster"] = "OLDplayerOLDplayer0001:Old"
ok_wl_off, _ = A.run_live_command(cfgSolo, "startmatch", {
    "matchKey": "ac26-open", "event": "Asia Cup", "round": "Open", "roster": [], "whitelist": False,
}, 100)
check(ok_wl_off and [p for m, p in rpc_log if m == "RemoveGuest"] == [("OLDplayerOLDplayer0001",)]
      and not any(m == "AddGuest" for m, _ in rpc_log),
      "startmatch whitelist=False removes previous match players while keeping staff")

class _FakeGbx:
    def call(self, method, *args):
        return [] if method in ("GetPlayerList", "GetMapList") else {}


st_cleared = A.site_status(_FakeGbx(), A.capabilities(cfgSolo), match_key=None)
check("matchKey" in st_cleared and st_cleared["matchKey"] is None, "site_status sends matchKey: None to clear stale key")

# Standalone apply_mode (target=live): switches script via SetScriptName + NextMap, applies coerced settings, sets matchKey.
check(A.capabilities(cfgSolo)["liveSetup"] is True and A.capabilities(cfgSolo)["applyMode"] is False,
      "standalone live_controls advertises liveSetup=True, applyMode=False")
rpc_log.clear()
ok_aml, msg_aml = A.run_apply_mode(cfgSolo, {
    "target": "live",
    "script": "Modes/CompBasic-Finalist.Script.txt",
    "name": "Asia Cup Finalist",
    "settings": {"S_PointsLimit": "60", "S_Lobby": "0", "S_NotInMode": "1"},
    "matchKey": "ac26-live1",
})
check(ok_aml and "mode switched" in msg_aml and "1 skipped" in msg_aml
      and ("SetScriptName", ("Modes/CompBasic-Finalist.Script.txt",)) in rpc_log
      and ("NextMap", ()) in rpc_log
      and ("SetModeScriptSettings", ({"S_PointsLimit": 60, "S_Lobby": False},)) in rpc_log
      and solo_store.match_key() == "ac26-live1",
      "standalone apply_mode switches mode script, coerces supported settings, and sets matchKey")

xgsock.close()

print("in-game chat commands")
raw_chat = {"server": cfg_raw["server"], "name": "chatsrv", "out_dir": out, "site": {"url": SITE, "key": KEY},
            "chat_commands": True, "chat_admins": ["ADMINlogin", " ", 7], "chat_tag": "Tag"}
json.dump(raw_chat, open(os.path.join(tmp, "chat.json"), "w"))
cfgChat = A.load_agent_config(os.path.join(tmp, "chat.json"))
check(cfgChat["chat_commands"] is True and cfgChat["chat_admins"] == ["ADMINlogin", "7"] and cfgChat["chat_tag"] == "Tag",
      "chat settings read from agent.json")
check(cfg["chat_commands"] is False and cfg["chat_admins"] == [] and A.capabilities(cfg)["chatCommands"] is False,
      "off by default, and not reported")
check(A.capabilities(cfgChat)["chatCommands"] is True, "chatCommands reported when switched on")
json.dump(dict(raw_chat, chat_commands="yes"), open(os.path.join(tmp, "chat2.json"), "w"))
check(A.load_agent_config(os.path.join(tmp, "chat2.json"))["chat_commands"] is False, "only a real true switches it on")
check(A.make_chat_commands(cfg, None) is None, "no commands object when off")


class FakeCommands:
    def __init__(self):
        self.lines = []

    def on_chat(self, login, text):
        self.lines.append((login, text))


fake = FakeCommands()
site_chat = []


class FakeStore:
    def chat(self, login, name, text, kind):
        site_chat.append((login, text, kind))


def chat_frame(login, text, uid=5):
    return xmlrpclib.dumps((uid, login, text, False), "ManiaPlanet.PlayerChat").encode()


tap = A.ChatTap(FakeStore(), type("G", (), {"call": lambda *a, **k: []})(), fake)
tap.names["ADMINlogin"] = "Admin"
tap.handle(chat_frame("ADMINlogin", "/skip"))
tap.handle(chat_frame("ADMINlogin", "  /kick bob secret-reason"))
tap.handle(chat_frame("ADMINlogin", "gg"))
tap.handle(chat_frame("", "/skip", 0))
check(fake.lines == [("ADMINlogin", "/skip"), ("ADMINlogin", "  /kick bob secret-reason")],
      "a chat line starting with / goes to the commands, a plain one and the server's own do not")
check(site_chat == [("ADMINlogin", "gg", "chat")], "no / line ever reaches the site's chat feed")
site_chat.clear()
off_tap = A.ChatTap(FakeStore(), type("G", (), {"call": lambda *a, **k: []})())
off_tap.names["ADMINlogin"] = "Admin"
off_tap.handle(chat_frame("ADMINlogin", "/skip"))
check(site_chat == [], "with the commands off a / line is still dropped, as before")

print("direct systemd service power (no local panel)")
svc_cfg = {"power": {}, "service": {"unit": "trackmania-comp@SGRPG", "sudo": True}, "live_controls": True}
scaps = A.capabilities(svc_cfg)
check(scaps["start"] and scaps["stop"] and scaps["restart"] and scaps["live"] and not scaps["filesMode"],
      "service + live_controls advertises start/stop/restart + live without panel")
check(not A.service_ready({"unit": "-bad"}) and not A.service_ready({"unit": "a;rm -rf /"}),
      "bad service unit names rejected")
ran = []
orig_run = A.subprocess.run
try:
    def fake_run(argv, **kw):
        ran.append(argv)
        return type("P", (), {"returncode": 0, "stdout": "", "stderr": ""})()
    A.subprocess.run = fake_run
    ok_s, msg_s = A.run_command(svc_cfg, "restart")
    check(ok_s and msg_s == "restart sent" and ran == [["sudo", "-n", "/usr/bin/systemctl", "restart", "trackmania-comp@SGRPG"]],
          "direct service power calls sudo -n /usr/bin/systemctl <action> <unit>")
    ran.clear()
    ok_ns, _ = A.run_command({"power": {}, "service": {"unit": "tm@s1", "sudo": False}}, "start")
    check(ok_ns and ran == [["/usr/bin/systemctl", "start", "tm@s1"]], "sudo: false omits sudo")
    A.subprocess.run = lambda argv, **kw: type("P", (), {"returncode": 1, "stdout": "", "stderr": "sudo: a password is required"})()
    ok_f, msg_f = A.run_command(svc_cfg, "stop")
    check((not ok_f) and "password is required" in msg_f, "systemctl error returned as command failure")
finally:
    A.subprocess.run = orig_run

print("direct filesMode (Phase B, no local panel)")
froot = tempfile.mkdtemp(prefix="lvy-files-test-")
os.makedirs(os.path.join(froot, "Maps", "MatchSettings"), exist_ok=True)
os.makedirs(os.path.join(froot, "Maps", "SGRPG"), exist_ok=True)
os.makedirs(os.path.join(froot, "Config"), exist_ok=True)
open(os.path.join(froot, "Maps", "SGRPG", "Alpha.Map.Gbx"), "wb").write(b"GBX")
open(os.path.join(froot, "Maps", "SGRPG", "Beta.Map.Gbx"), "wb").write(b"GBX")
open(os.path.join(froot, "Maps", "MatchSettings", "SGRPG.txt"), "w", encoding="utf-8").write(
    '<?xml version="1.0" encoding="utf-8" ?>\n<playlist><gameinfos><game_mode>0</game_mode>'
    '<script_name>Modes/CompBasic-RPG.Script.txt</script_name></gameinfos>'
    '<mode_script_settings><setting name="S_TimeLimit" type="integer" value="0"/></mode_script_settings>'
    '<startindex>0</startindex><map><file>SGRPG/Alpha.Map.Gbx</file></map></playlist>\n')
open(os.path.join(froot, "Config", "SGRPG_cfg.txt"), "w", encoding="utf-8").write(
    '<?xml version="1.0" encoding="utf-8" ?>\n<dedicated><authorization_levels><level><name>SuperAdmin</name>'
    '<password>SUPER&SECRET</password></level></authorization_levels><server_options><name>SGRPG</name>'
    '<password/><password_spectator></password_spectator></server_options>'
    '<system_config><guestlist_filename/></system_config></dedicated>\n')
fout = os.path.join(froot, "data")
fcfg = {
    "power": {},
    "service": {"unit": "trackmania-comp@SGRPG", "sudo": True},
    "live_controls": True,
    "files": A.LF.load_files_config({
        "userdata": froot, "match_settings": "Maps/MatchSettings/SGRPG.txt",
        "dedicated_cfg": "Config/SGRPG_cfg.txt", "maps_folder": "SGRPG",
    }, fout),
}
fcaps = A.capabilities(fcfg)
check(fcaps["filesMode"] and fcaps["applyMode"] and fcaps["joinSettings"] and fcaps["start"] and fcaps["live"],
      "direct filesMode + service advertises full panel capabilities without tmid-panel")
ok_r, msg_r, rdata = A.run_files_command(fcfg, "read_setup", {})
check(ok_r and rdata["setup"]["script"] == "Modes/CompBasic-RPG.Script.txt" and len(rdata["available"]) == 2
      and len(rdata["modes"]) > 5, "direct read_setup returns setup, modes, settings, and available maps")
new_plan = {"script": "Modes/CompBasic-RPG.Script.txt", "settings": {"S_TimeLimit": "1800", "S_TAStartTime": "21:00", "S_EventName": 'SG "RPG" Cup'},
            "maps": ["SGRPG/Beta.Map.Gbx"], "roster": [{"login": "AL14-PFxSfa7VrRhin6AMg", "name": "Alice"}],
            "whitelist": True, "match_key": None}
ok_p, _, pdata = A.run_files_command(fcfg, "preview_setup", {"plan": new_plan})
check(ok_p and "SGRPG.txt" in pdata["diffs"] and "SUPER&SECRET" not in json.dumps(pdata),
      "direct preview_setup diffs files and never exposes secrets")
ok_badrev, msg_badrev, _ = A.run_files_command(fcfg, "apply_setup", {"plan": new_plan, "rev": "wrongrev", "action": "save"})
check((not ok_badrev) and "changed" in msg_badrev, "direct apply_setup refuses stale rev")
ok_emptyrev, _, _ = A.run_files_command(fcfg, "apply_setup", {"plan": new_plan, "rev": "", "action": "save"})
check(not ok_emptyrev, "direct apply_setup refuses empty rev")
ok_a, msg_a, _ = A.run_files_command(fcfg, "apply_setup", {
    "plan": new_plan, "rev": pdata["rev"], "action": "save", "passwords": {"password": "newjoin"},
})
check(ok_a and "join passwords updated" in msg_a, "direct apply_setup writes files and updates join password")
cfg_after = open(os.path.join(froot, "Config", "SGRPG_cfg.txt"), encoding="utf-8").read()
check("<password>SUPER&SECRET</password>" in cfg_after and "<password>newjoin</password>" in cfg_after
      and "<system_config><guestlist_filename>guestlist_SGRPG.txt</guestlist_filename></system_config>" in cfg_after
      and cfg_after.count("<guestlist_filename>") == 1 and cfg_after.count("<password>") == 2,
      "dedicated_cfg patches <system_config><guestlist_filename/> and <server_options><password/> cleanly")
ms_after = open(os.path.join(froot, "Maps", "MatchSettings", "SGRPG.txt"), encoding="utf-8").read()
check('value="SG &quot;RPG&quot; Cup"' in ms_after, "quotes escaped in MatchSettings XML attributes")
check(A.LF.read_setup(fcfg)["setup"]["whitelist"] is True and A.LF.read_setup(fcfg)["setup"]["match_key"] == "",
      "whitelist read back from <system_config> and match_key: None stays empty")
ok_am, msg_am = A.run_apply_mode(fcfg, {"target": "files", "script": "CompBasic-TA.Script.txt", "action": "save"})
check(ok_am and "SGRPG.txt" in msg_am, "direct apply_mode target=files works without panel")
import shutil as _shutil
_shutil.rmtree(froot, ignore_errors=True)


# ---- _write_atomic keeps the target's group and permission bits
print("files: atomic write keeps group and mode")
_wd = tempfile.mkdtemp()
_wp = os.path.join(_wd, "ms.txt")
open(_wp, "w").write("old")
_posix = hasattr(os, "chown") and os.name != "nt"
if _posix:
    os.chmod(_wp, 0o660)
    _gids = os.getgroups() or [os.getgid()]
    _other = [g for g in _gids if g != os.stat(_wp).st_gid]
    if _other:
        os.chown(_wp, -1, _other[0])
    _gid0 = os.stat(_wp).st_gid
    A.LF._write_atomic(_wp, "new", mode=A.LF._keep_mode(_wp, 0o664))
    _st = os.stat(_wp)
    check(open(_wp).read() == "new" and _st.st_gid == _gid0 and (_st.st_mode & 0o777) == 0o660,
          "write_atomic: existing file keeps its group (%s) and its 660 bits" % ("another group" if _other else "only group available"))
    check(not os.path.exists(_wp + ".tmp"), "write_atomic: no .tmp left behind")
    os.chmod(_wp, 0o644)
    check(A.LF._keep_mode(_wp, 0o600, 0o770) == 0o640, "keep_mode: mask 0o770 never keeps world bits (dedicated_cfg / guest list)")
    check(A.LF._keep_mode(_wp, 0o664) == 0o644, "keep_mode: MatchSettings keep their original bits")
    # chown refused (not allowed to change the group): the write still succeeds with the mode applied
    _real_chown = os.chown
    def _no_chown(*a, **k):
        raise PermissionError("no")
    os.chown = _no_chown
    try:
        os.chmod(_wp, 0o640)
        A.LF._write_atomic(_wp, "third", mode=0o640)
    finally:
        os.chown = _real_chown
    check(open(_wp).read() == "third" and (os.stat(_wp).st_mode & 0o777) == 0o640,
          "write_atomic: chown refused is ignored, write + mode still done")
    os.chmod(_wp, 0o600)
    A.LF._write_atomic(_wp, "fourth", mode=A.LF._keep_mode(_wp, 0o600, 0o770))
    check((os.stat(_wp).st_mode & 0o777) == 0o600, "write_atomic: 600 stays 600")
else:
    print("  (skipped: no os.chown on this platform)")
_np = os.path.join(_wd, "fresh.txt")
A.LF._write_atomic(_np, "x", mode=A.LF._keep_mode(_np, 0o600, 0o770))
check(open(_np).read() == "x" and A.LF._keep_mode(os.path.join(_wd, "nope"), 0o664) == 0o664,
      "write_atomic / keep_mode: new file gets the default")
_shutil2 = __import__("shutil")
_shutil2.rmtree(_wd, ignore_errors=True)

# ---- doctor (setup self-check, pure with faked OS probes)
print("doctor")
D_FILES = {"match_settings": "/ud/Maps/MatchSettings/mine.txt", "dedicated_cfg": "/ud/Config/mine_cfg.txt",
           "guestlist": "/ud/Config/guestlist_mine.txt", "match_key": "/data/match_key.txt",
           "modes_spec": "/kit/agent/modes_spec.json"}


class _R:
    def __init__(self, code):
        self.returncode = code


def d_cfg(**kw):
    c = {"files": {}, "service": {"unit": "", "sudo": True}, "site": {"url": "", "key": ""}, "upload": {"url": ""},
         "chat_commands": False, "chat_admins": [], "live_controls": True, "power": {}, "config_path": "/kit/agent/mine.json"}
    c.update(kw)
    return c


def d_run(items, **kw):
    kw.setdefault("access", lambda p, m: True)
    kw.setdefault("isfile", lambda p: True)
    kw.setdefault("isdir", lambda p: True)
    kw.setdefault("run", lambda *a, **k: _R(0))
    kw.setdefault("platform", "linux")
    return A.doctor(items, **kw)


def d_levels(res):
    return [lv for lv, _ in res]


check(d_run(d_cfg()) == [], "doctor: a plain config has nothing to report")
res = d_run(d_cfg(files=D_FILES))
check(d_levels(res) == ["ok"] * 4 and "fix" not in d_levels(res), "doctor: all files present and writable -> ok")
res = d_run(d_cfg(files=D_FILES), access=lambda p, m: p != "/ud/Maps/MatchSettings/mine.txt")
check(d_levels(res).count("fix") == 1 and "/ud/Maps/MatchSettings/mine.txt" in res[0][1]
      and "sudo bash scripts/setup.sh mine" in res[0][1] and "file" in res[0][1],
      "doctor: unwritable file -> fix naming path and setup.sh <config stem>")
res = d_run(d_cfg(files=D_FILES), access=lambda p, m: p != "/ud/Config")
check([t for lv, t in res if lv == "fix" and "folder" in t and "dedicated_cfg" in t], "doctor: unwritable folder -> fix (atomic writes)")
res = d_run(d_cfg(files=D_FILES), access=lambda p, m: False, platform="win32")
check(all("setup.sh" not in t and "needs write access" in t for lv, t in res if lv == "fix") and d_levels(res).count("fix") == 4,
      "doctor: non-Linux fix text has no setup.sh")
res = d_run(d_cfg(files=D_FILES), isfile=lambda p: p != "/ud/Maps/MatchSettings/mine.txt")
check(res[0][0] == "fix" and "does not exist" in res[0][1], "doctor: missing match_settings -> fix")
res = d_run(d_cfg(files=D_FILES), isfile=lambda p: p in (D_FILES["match_settings"], D_FILES["dedicated_cfg"], D_FILES["modes_spec"]))
check(d_levels(res) == ["ok", "ok", "ok", "ok"] and "will be created" in res[2][1] and "will be created" in res[3][1],
      "doctor: missing guestlist / match_key are fine when their folder is writable")
res = d_run(d_cfg(files=D_FILES), isfile=lambda p: p in (D_FILES["match_settings"], D_FILES["dedicated_cfg"], D_FILES["modes_spec"]),
            access=lambda p, m: p not in ("/data", "/ud/Config"))
check(d_levels(res).count("fix") >= 2 and any("/data" in t for lv, t in res if lv == "fix"),
      "doctor: missing optional file in an unwritable folder -> fix naming the folder")
res = d_run(d_cfg(files=D_FILES), isfile=lambda p: p != D_FILES["modes_spec"])
check(res[-1][0] == "fix" and "modes_spec.json is missing" in res[-1][1], "doctor: missing modes_spec.json -> fix")

svc = {"unit": "trackmania-comp@mine", "sudo": True}
calls = []
res = d_run(d_cfg(service=svc), run=lambda argv, **k: (calls.append((argv, k)), _R(0))[1])
check(res == [("ok", "service: sudo may start, stop and restart trackmania-comp@mine without a password")]
      and [c[0] for c in calls] == [["sudo", "-n", "-l", "/usr/bin/systemctl", a, "trackmania-comp@mine"]
                                    for a in ("start", "stop", "restart")]
      and all(c[1]["timeout"] == 5 for c in calls), "doctor: sudo probe uses sudo -n -l for start, stop and restart (5 s timeout)")
res = d_run(d_cfg(service=svc), run=lambda *a, **k: _R(1))
check(res[0][0] == "fix" and "NoNewPrivileges=true" in res[0][1] and "start/stop/restart trackmania-comp@mine" in res[0][1]
      and "scripts/setup.sh mine" in res[0][1],
      "doctor: sudo refused -> one fix line naming every missing action")
res = d_run(d_cfg(service=svc), run=lambda argv, **k: _R(0 if argv[4] == "restart" else 1))
check(len(res) == 1 and res[0][0] == "fix" and "systemctl start/stop trackmania-comp@mine" in res[0][1],
      "doctor: partial sudoers rule (restart only) -> fix naming start/stop")
res = d_run(d_cfg(service=svc), run=lambda argv, **k: _R(1 if argv[4] == "stop" else 0))
check(len(res) == 1 and res[0][0] == "fix" and "systemctl stop trackmania-comp@mine" in res[0][1]
      and "systemctl start" not in res[0][1], "doctor: only stop missing -> fix names stop alone")


def d_boom(*a, **k):
    raise subprocess.TimeoutExpired("sudo", 5)


check(d_run(d_cfg(service=svc), run=d_boom)[0][0] == "fix", "doctor: sudo probe timeout never raises, reports fix")
check(d_run(d_cfg(service=svc), isfile=lambda p: p != "/usr/bin/systemctl")[0][0] == "warn", "doctor: no /usr/bin/systemctl -> warn")
calls.clear()
check(d_run(d_cfg(service={"unit": "u", "sudo": False}), run=lambda *a, **k: calls.append(1))[0][0] == "ok" and not calls,
      "doctor: sudo false skips the probe")
check(d_run(d_cfg(service={"unit": "bad unit!", "sudo": True}))[0][0] == "fix", "doctor: invalid unit name -> fix")
check(d_run(d_cfg(service=svc), platform="win32")[0][0] == "warn", "doctor: service block on Windows -> warn")
check(d_run(d_cfg(chat_commands=True))[0][0] == "warn" and "chat_admins" in d_run(d_cfg(chat_commands=True))[0][1],
      "doctor: chat_commands without chat_admins -> warn")
check(d_run(d_cfg(chat_commands=True, chat_admins=["me"])) == [], "doctor: chat_admins set -> quiet")
res = d_run(d_cfg(upload={"url": "https://rc.example/rounds"}, site={"url": "https://s.example", "key": "tmasiaserv_secretkey"}))
check(len(res) == 1 and res[0][0] == "warn" and "twice" in res[0][1] and "secretkey" not in res[0][1] and "rc.example" not in res[0][1],
      "doctor: upload + site -> warn without printing url or key")
check(d_run(d_cfg(upload={"url": "https://rc.example/rounds"})) == [], "doctor: upload without site -> quiet")
res = d_run(d_cfg(live_controls=False))
check(len(res) == 1 and res[0][0] == "warn" and "live_controls" in res[0][1], "doctor: live_controls false -> warn")
check(d_levels(A.doctor(d_cfg(files=D_FILES, live_controls=False), access=lambda p, m: False, isfile=lambda p: True,
                        platform="linux"))[-1] == "warn", "doctor: runs with default run / platform args without raising")
# maps_root / maps_folder
D_MAPS = dict(D_FILES, maps_root="/ud/Maps", maps_folder="SGRPG")
res = d_run(d_cfg(files=D_MAPS))
check(d_levels(res) == ["ok"] * 4, "doctor: maps_root and maps_folder present -> quiet")
res = d_run(d_cfg(files=D_MAPS), isdir=lambda p: p != "/ud/Maps")
check(len(res) == 5 and res[4][0] == "warn" and "maps_root /ud/Maps" in res[4][1] and "subfolder" in res[4][1],
      "doctor: maps_root missing -> warn with the convention")
res = d_run(d_cfg(files=D_MAPS), access=lambda p, m: not (p == "/ud/Maps" and m == os.R_OK))
check(len(res) == 5 and res[4][0] == "warn" and "not readable" in res[4][1], "doctor: maps_root unreadable -> warn")
res = d_run(d_cfg(files=D_MAPS), isdir=lambda p: p == "/ud/Maps")
check(len(res) == 5 and res[4][0] == "warn" and "'SGRPG'" in res[4][1] and "subfolder" in res[4][1],
      "doctor: maps_folder missing under maps_root -> warn with the convention")
res = d_run(d_cfg(files=dict(D_FILES, maps_root="/ud/Maps", maps_folder="")), isdir=lambda p: p == "/ud/Maps")
check(d_levels(res) == ["ok"] * 4, "doctor: no maps_folder -> only maps_root is checked")
check(d_run(d_cfg(files={}, service={"unit": "", "sudo": True}), isdir=lambda p: False) == [],
      "doctor: no files block -> maps are not checked")
check(A.doctor_summary([("ok", "a"), ("warn", "b"), ("fix", "c"), ("fix", "d")]) == "doctor: 1 ok, 1 warning(s), 2 to fix",
      "doctor: summary line")
logged = []
_old_log = A.log
A.log = logged.append
try:
    _old_doctor = A.doctor
    A.doctor = lambda c: [("ok", "fine"), ("warn", "meh"), ("fix", "broken thing")]
    A.startup_doctor({})
    A.doctor = _old_doctor
finally:
    A.log = _old_log
check(logged == ["WARNING: broken thing"], "doctor: startup logs only fix-level lines as WARNING")

# ---- v5.6: dedicated_cfg XML-RPC auto-read + doctor payload sanitising
dxml = os.path.join(tmp, "dedicated_auto.txt")
with open(dxml, "w", encoding="utf-8") as df:
    df.write("<dedicated><authorization_levels><level><name>SuperAdmin</name><password>A&Bsecret</password></level>"
             "</authorization_levels><system_config><xmlrpc_port>5012</xmlrpc_port></system_config></dedicated>")
p_auto, pw_auto = A.LF.read_dedicated_xmlrpc(dxml)
check(p_auto == 5012 and pw_auto == "A&Bsecret", "read_dedicated_xmlrpc: parses port and bare '&' in password")

auto_cfg_path = os.path.join(tmp, "auto_agent.json")
with open(auto_cfg_path, "w", encoding="utf-8") as af:
    json.dump({"server": {"host": "127.0.0.1", "password": "CHANGE-ME"},
               "files": {"userdata": tmp, "dedicated_cfg": "dedicated_auto.txt"}}, af)
acfg = A.load_agent_config(auto_cfg_path)
check(L.resolve_xmlrpc(acfg) == ("127.0.0.1", 5012, "SuperAdmin", "A&Bsecret"),
      "resolve_xmlrpc: auto-reads port (omitted) and password (CHANGE-ME) from files.dedicated_cfg")

# Re-read on next connect when dedicated_cfg password changes
with open(dxml, "w", encoding="utf-8") as df:
    df.write("<dedicated><authorization_levels><level><name>SuperAdmin</name><password>NewPass2</password></level>"
             "</authorization_levels><system_config><xmlrpc_port>5013</xmlrpc_port></system_config></dedicated>")
check(L.resolve_xmlrpc(acfg) == ("127.0.0.1", 5013, "SuperAdmin", "NewPass2"),
      "resolve_xmlrpc: re-reads dedicated_cfg on each connect")

# Explicit port & password always win
exp_cfg_path = os.path.join(tmp, "explicit_agent.json")
with open(exp_cfg_path, "w", encoding="utf-8") as af:
    json.dump({"server": {"host": "127.0.0.1", "port": 5000, "password": "MyRealPassword"},
               "files": {"userdata": tmp, "dedicated_cfg": "dedicated_auto.txt"}}, af)
ecfg = A.load_agent_config(exp_cfg_path)
check(L.resolve_xmlrpc(ecfg) == ("127.0.0.1", 5000, "SuperAdmin", "MyRealPassword"),
      "resolve_xmlrpc: explicit port and password override dedicated_cfg")

# Missing dedicated_cfg error never leaks secret and doctor reports fix
miss_cfg = d_cfg(server={"host": "127.0.0.1", "port": 5000, "login": "SuperAdmin", "password": "CHANGE-ME", "port_explicit": True})
res = d_run(miss_cfg)
check(any(lv == "fix" and "set server.password or files.dedicated_cfg" in t for lv, t in res),
      "doctor: CHANGE-ME without dedicated_cfg -> fix")
res = d_run(d_cfg(server={"host": "127.0.0.1", "port": 5000, "login": "SuperAdmin", "password": "", "port_explicit": False,
                          "dedicated_cfg": dxml}), isfile=os.path.isfile)
check(any(lv == "ok" and "XML-RPC credentials read from" in t and "NewPass2" not in t for lv, t in res),
      "doctor: auto-read dedicated_cfg -> ok without leaking password")

# doctor_payload strips Cc and Cf BEFORE truncating, prefers fix over warn, caps at 12
raw_text = "\u200b\x00" + "a" * 219 + "\ufeffb" + "c" * 20
cleaned = A.sanitize_doctor_text(raw_text)
check(len(cleaned) == 220 and cleaned == "a" * 219 + "b" and "\u200b" not in cleaned and "\ufeff" not in cleaned,
      "sanitize_doctor_text: strips Cc and Cf before truncating to 220 chars")
astral = A.sanitize_doctor_text("a" * 219 + "\U0001f680" + "z")
check(len(astral.encode("utf-16-le")) // 2 <= 220 and astral == "a" * 219,
      "sanitize_doctor_text: caps UTF-16 code units at 220 for astral chars")
many = [("ok", "ignored")] + [("warn", "w%d" % i) for i in range(10)] + [("fix", "f%d" % i) for i in range(5)]
dp = A.doctor_payload(many)
check(len(dp) == 12 and [x["level"] for x in dp[:5]] == ["fix"] * 5 and dp[5]["text"] == "w0",
      "doctor_payload: drops ok, puts fix first, caps at 12")
check(any("doctor" in s for s in site["statuses"]), "status payload includes doctor array")

httpd.shutdown()
L.release_lock(lock)
print("all %d checks passed" % ok)

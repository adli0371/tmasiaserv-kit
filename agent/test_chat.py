#!/usr/bin/env python3
"""Tests for tmasiaserv_chat.py: the game calls and live actions are stubs, no sockets."""
import json
import os
import re
import sys
import tempfile
import time
import xmlrpc.client as xmlrpclib

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import tmasiaserv_chat as C  # noqa: E402

ok_count = 0


def check(cond, what):
    global ok_count
    if not cond:
        raise AssertionError(what)
    ok_count += 1
    print("  ok", what)


ALICE = "ALICEaliceALICEalice01"     # admin
BOB = "BOBbobBOBbobBOBbobBOB1"       # player
BOBBY = "BOBBYbobbyBOBBYbobby01"     # player (ambiguous with Bob)
ZED = "ZEDzedZEDzedZEDzedZED1"       # player
ADMIN_ACCOUNT = "5bd9bc4e-0a2b-4f1a-9c3d-2a7f1b6e8d90"


def plain(nick):
    return re.sub(r"\$([0-9a-fA-F]{1,3}|.)", "", str(nick or ""))


class World:
    def __init__(self):
        self.calls, self.lives, self.reports, self.logs = [], [], [], []
        self.players = [{"Login": ALICE, "NickName": "$f00Alice", "PlayerId": 1},
                        {"Login": BOB, "NickName": "Bob", "PlayerId": 2},
                        {"Login": BOBBY, "NickName": "Bobby", "PlayerId": 3},
                        {"Login": ZED, "NickName": "Zed", "PlayerId": 4},
                        {"Login": "server", "NickName": "srv", "PlayerId": 0}]
        self.live_ok = (True, "ok")
        self.guard_msg = ""
        self.fault = None
        self.key = "ac26-qf1"
        self.settings = {"S_RoundName": "QF 1"}
        self.map_info = {"UId": "UID1", "Name": "$f00Red Map"}
        self.clock = [1000.0]
        self.rounds = os.path.join(tempfile.mkdtemp(), "rounds.jsonl")

    def rpc(self, calls):
        out = []
        for method, params in calls:
            self.calls.append((method, params))
            if self.fault and method == self.fault[0]:
                raise xmlrpclib.Fault(1, self.fault[1])
            out.append({"GetPlayerList": self.players, "GetModeScriptSettings": self.settings,
                        "GetCurrentMapInfo": self.map_info}.get(method, True))
        return out

    def live(self, cmd, args):
        self.lives.append((cmd, args))
        return self.live_ok

    def tells(self, login=None):
        return [p[0] for m, p in self.calls
                if m == "ChatSendServerMessageToLogin" and (login is None or p[1] == login)]

    def says(self):
        return [p[0] for m, p in self.calls if m == "ChatSendServerMessage"]

    def make(self, **kw):
        return C.ChatCommands(kw.get("admins", [ALICE]), kw.get("tag", "TMAsia"), self.live, self.rpc, plain,
                              lambda: self.key, self.rounds, lambda *a: self.reports.append(a),
                              lambda: self.guard_msg, self.logs.append, now=lambda: self.clock[0], threaded=False)


def run(c, login, text):
    """What the worker does with one chat line."""
    parts = text.strip()[1:].split()
    c.handle(login, parts[0].lower(), parts[1:])


print("who may use what")
w = World()
c = w.make()
run(c, BOB, "/skip")
check(w.lives == [] and "admins only" in w.tells(BOB)[0], "a player's /skip does nothing and is told: admins only")
check(any("not an admin" in line for line in w.logs), "the refusal is logged")
run(c, BOB, "/help")
check("/help" in w.tells(BOB)[-1] and "/skip" not in w.tells(BOB)[-1], "/help shows a player only the public commands")
run(c, ALICE, "/help")
check("/skip" in w.tells(ALICE)[-1] and "/kick" in w.tells(ALICE)[-1] and "/jb" not in w.tells(ALICE)[-1]
      and "/maps" not in w.tells(ALICE)[-1], "/help shows an admin everything, and there is no jukebox")
check(C.ChatCommands([], "x", w.live, w.rpc, plain, lambda: "", "", lambda *a: None, lambda: "", w.logs.append,
                     threaded=False).admins == set(), "no admins listed: nobody is an admin")
check(w.make(admins=[ADMIN_ACCOUNT]).admins == {"W9m8TgorTxqcPSp_G26NkA"}, "an account ID becomes the login")
check(w.make(admins=[ALICE.lower()]).admins != {ALICE}, "logins are matched exactly (case counts)")

print("actions announce who did it")
w = World()
c = w.make()
for text, live, said in (("/skip", ("nextmap", {}), "skipped to the next map"),
                         ("/res", ("restartmap", {}), "restarted the map"),
                         ("/pause", ("pause", {}), "paused the match"),
                         ("/resume", ("resume", {}), "resumed the match"),
                         ("/endround", ("endround", {}), "ended the round"),
                         ("/startmatch", ("lobbystart", {}), "started the match")):
    w.lives.clear()
    w.calls.clear()
    run(c, ALICE, text)
    check(w.lives == [live] and w.says() == ["$<$f90TMAsia:$> %s (by Alice)" % said], "%s -> %s, announced once" % (text, live[0]))
w.lives.clear()
run(c, ALICE, "/say hello there")
check(w.lives == [("say", {"text": "hello there"})], "/say hands the text to the live action")
w.live_ok = (False, "this server is run by the scrim bot right now")
w.calls.clear()
run(c, ALICE, "/skip")
check("scrim bot" in w.tells(ALICE)[-1] if w.tells(ALICE) else False, "a refused live action is told privately")
check(w.says() == [], "and not announced")
w.live_ok = (True, "ok")

print("names")
w = World()
c = w.make()
run(c, ALICE, "/kick zed rude play")
check(w.lives == [("kick", {"login": ZED, "text": "rude play"})], "/kick name reason: login resolved, reason kept")
check(w.says()[-1] == "$<$f90TMAsia:$> kicked Zed (rude play) (by Alice)", "announcement names the player and reason")
w.lives.clear()
run(c, ALICE, "/kick bo")
check(w.lives == [] and "matches 2 players" in w.tells(ALICE)[-1], "an ambiguous name lists the matches and kicks nobody")
run(c, ALICE, "/kick nobodyhere")
check(w.lives == [] and "no player matches" in w.tells(ALICE)[-1], "an unknown name kicks nobody")
run(c, ALICE, "/spec bob")
run(c, ALICE, "/unspec bobby")
check(w.lives == [("spec", {"login": BOB}), ("unspec", {"login": BOBBY})], "/spec and /unspec resolve exact names first")
w.lives.clear()
run(c, ALICE, "/points zed 80")
run(c, ALICE, "/points zed -1")
run(c, ALICE, "/points zed")
check(w.lives == [("points", {"login": ZED, "points": 80}), ("points", {"login": ZED, "points": -1})], "/points accepts 0+ and negative winner place")
check("e.g. /points" in w.tells(ALICE)[-1], "a bad /points is told how to use it")

print("other commands")
run(c, ALICE, "/key")
check("ac26-qf1" in w.tells(ALICE)[-1] and "QF 1" in w.tells(ALICE)[-1], "/key shows the match ID and round")
w.key = ""
run(c, ALICE, "/key")
check("no match ID set" in w.tells(ALICE)[-1], "/key without a match ID says so")
run(c, ALICE, "/players")
check("4 on" in w.tells(ALICE)[-1] and "Alice" in w.tells(ALICE)[-1] and "srv" not in w.tells(ALICE)[-1],
      "/players lists the people, not the server itself")
w.lives.clear()
run(c, ALICE, "/start 21:05")
run(c, ALICE, "/start 9:30")
run(c, ALICE, "/start off")
run(c, ALICE, "/start 25:00")
check(w.lives == [("setting", {"name": "S_LobbyStartTime", "value": "21:05"}),
                  ("setting", {"name": "S_LobbyStartTime", "value": "09:30"}),
                  ("setting", {"name": "S_LobbyStartTime", "value": ""})], "/start sets the lobby time, off clears it, bad times don't")
w.calls.clear()
run(c, ALICE, "/endwu")
check(("TriggerModeScriptEventArray", ("Trackmania.WarmUp.ForceStop", [])) in w.calls, "/endwu ends the warm-up")
w.guard_msg = "this server is run by the scrim bot right now"
w.calls.clear()
run(c, ALICE, "/endwu")
check(not any(m == "TriggerModeScriptEventArray" for m, _ in w.calls) and "scrim bot" in w.tells(ALICE)[-1],
      "/endwu respects the scrim bot guard")
w.guard_msg = ""

print("reports")
w = World()
c = w.make()
run(c, BOB, "/report someone is cutting")
check(w.reports == [(BOB, "Bob", "someone is cutting")], "a report goes to the site with the reporter and text")
check("REPORT" in w.tells(ALICE)[-1] and "someone is cutting" in w.tells(ALICE)[-1], "and to the admin who is on")
check("sent to the admins" in w.tells(BOB)[-1], "the reporter is told")
run(c, BOB, "/report again")
check(len(w.reports) == 1 and "one report every" in w.tells(BOB)[-1], "one report per 30 s")
w.clock[0] += 31
run(c, BOB, "/report later")
check(len(w.reports) == 2, "another after 30 s")
w.players = [p for p in w.players if p["Login"] != ALICE]
w.clock[0] += 31
w.calls.clear()
run(c, ZED, "/report cheater")
check("none on now" in w.tells(ZED)[-1] and len(w.reports) == 3, "no admin on: the site still gets it")

print("best times")
with open(w.rounds, "w", encoding="utf-8") as f:
    for login, name, t, kind, valid in ((BOB, "Bob", 61234, "ta-map", True), (ZED, "Zed", 59000, "ta-map", True),
                                        (BOB, "Bob", 58000, "cup-round", False), (ALICE, "Alice", 0, "ta-map", True)):
        f.write(json.dumps({"kind": kind, "valid": valid, "mapUid": "UID1",
                            "players": [{"login": login, "name": name, "time": t}]}) + "\n")
    f.write(json.dumps({"kind": "ta-map", "mapUid": "OTHER", "players": [{"login": ZED, "name": "Zed", "time": 1}]}) + "\n")
w.calls.clear()
run(c, BOB, "/rec")
lines = w.tells(BOB)
check("Red Map" in lines[0] and "2 players" in lines[0], "/rec names the map and how many are recorded")
check("1. 0:59.000  Zed" in lines[1] and "2. 1:01.234  Bob" in lines[2], "best first; an invalid cup round and other maps don't count")
w.map_info = {"UId": "NONE", "Name": "Other"}
w.calls.clear()
run(c, BOB, "/rec")
check("no recorded times" in w.tells(BOB)[-1], "/rec with nothing recorded says so")

print("the queue and the limits")
w = World()
c = w.make()
for _ in range(7):
    c.on_chat(ALICE, "/skip")
check(c.jobs.qsize() == 5, "a player gets 5 commands per 10 s; the rest are ignored")
w.clock[0] += 11
c.on_chat(ALICE, "/skip")
check(c.jobs.qsize() == 6, "and can send more later")
c.on_chat(ALICE, "/unknown")
c.on_chat(ALICE, "/maps")
c.on_chat(ALICE, "/jb 3")
c.on_chat(ALICE, "hello")
c.on_chat(ALICE, "/")
check(c.jobs.qsize() == 6, "unknown commands, the jukebox and plain text are ignored")
check(not any("/skip" in line for line in [x for x in w.logs]) and any("ignored: more than 5 in 10 s" in x for x in w.logs),
      "ignored commands are logged without their text")

print("game errors")
w = World()
c = w.make()
w.fault = ("GetPlayerList", "boom")
run(c, ALICE, "/players")
check(True, "a game error in a helper call does not escape")
w = World()
c = w.make()
w.live_ok = (False, "panel unreachable")
run(c, ALICE, "/skip")
check("panel unreachable" in w.tells(ALICE)[-1], "a failed action tells the admin why")

print("the worker thread")
w = World()
t = C.ChatCommands([ALICE], "TMAsia", w.live, w.rpc, plain, lambda: "", w.rounds, lambda *a: None, lambda: "",
                   w.logs.append)
t.on_chat(ALICE, "/skip")
deadline = time.time() + 5
while not w.lives and time.time() < deadline:
    time.sleep(0.05)
check(w.lives == [("nextmap", {})], "a queued command is run by the worker")
print("all %d checks passed" % ok_count)

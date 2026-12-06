#!/usr/bin/env python3
"""
TMAsiaServ chat commands: admin commands typed in the game chat (/skip, /kick name, ...), run by the agent.

Off unless agent.json says "chat_commands": true. Never switch it on while another controller already answers
the same commands on this server: every command would run twice.

  - Who may use admin commands: the logins in "chat_admins" (account IDs work too). The game server checks the
    player's login on every chat line, so a name can't be faked. An empty list = every admin command answers
    "admins only".
  - Everyone may use /help, /report and /rec.
  - Every action is announced in chat with who did it. A chat line starting with "/" is never sent to the site
    (it may hold a secret); only the text of a /report is.
  - The commands run on one worker thread, so the chat connection is never held up.

The agent gives this module what it needs (live actions, game calls, match ID, ...) so this file imports nothing
from it.
"""
import base64
import collections
import json
import os
import queue
import re
import threading
import time
import uuid
import xmlrpc.client as xmlrpclib

PUBLIC = ("help", "report", "rec")
ADMIN = ("players", "key", "pause", "resume", "skip", "res", "endround", "startmatch", "endwu", "start", "spec",
         "unspec", "kick", "points", "say")
REPORT_GAP = 30                  # seconds between two reports from one player
RATE_MAX, RATE_SECONDS = 5, 10   # commands one player may send in that time
QUEUE_MAX = 50
ROUNDS_TAIL_BYTES = 8 * 1024 * 1024
ACCOUNT_ID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
START_RE = re.compile(r"([01]?[0-9]|2[0-3]):[0-5][0-9]")


class Refused(Exception):
    """A live action that said no: its message is shown to the admin."""


def to_login(ident):
    """A Trackmania login from a login or an account ID (the ID's 16 bytes in URL-safe base64)."""
    ident = str(ident or "").strip()
    if ACCOUNT_ID_RE.match(ident):
        return base64.urlsafe_b64encode(uuid.UUID(ident).bytes).decode().rstrip("=")
    return ident


class ChatCommands:
    def __init__(self, admins, tag, live, rpc, plain, match_key, rounds_file, report, guard, log, now=time.time,
                 threaded=True):
        """live(cmd, args) -> (ok, message): the agent's live actions. rpc(calls) -> list of answers.
        plain(nick) -> nickname without $-codes. match_key() -> str. report(login, name, text) sends a report to
        the site. guard() -> "" or why a command must not run now (e.g. the scrim bot owns the server)."""
        self.admins = {to_login(a) for a in admins or [] if to_login(a)}
        self.tag = "$<$f90%s:$> " % (re.sub(r"[$<>]", "", str(tag or "TMAsia"))[:20] or "TMAsia")
        self.live, self.rpc, self.plain = live, rpc, plain
        self.match_key, self.rounds_file, self.report, self.guard = match_key, rounds_file, report, guard
        self.log, self.now = log, now
        self.names = {}
        self.last_report = {}
        self.sent = collections.defaultdict(collections.deque)
        self.jobs = queue.Queue(QUEUE_MAX)
        self.table = {
            "help": (self.c_help, True), "report": (self.c_report, True), "rec": (self.c_rec, True),
            "players": (self.c_players, False), "key": (self.c_key, False),
            "pause": (lambda w, a: self.simple("pause", {}, "paused the match"), False),
            "resume": (lambda w, a: self.simple("resume", {}, "resumed the match"), False),
            "skip": (lambda w, a: self.simple("nextmap", {}, "skipped to the next map"), False),
            "res": (lambda w, a: self.simple("restartmap", {}, "restarted the map"), False),
            "endround": (lambda w, a: self.simple("endround", {}, "ended the round"), False),
            "startmatch": (lambda w, a: self.simple("lobbystart", {}, "started the match"), False),
            "endwu": (self.c_endwu, False), "start": (self.c_start, False), "spec": (self.c_spec, False),
            "unspec": (self.c_unspec, False), "kick": (self.c_kick, False), "points": (self.c_points, False),
            "say": (self.c_say, False),
        }
        if threaded:
            threading.Thread(target=self._work, daemon=True, name="chat-commands").start()

    # ------------------------------------------------------------------ in
    def on_chat(self, login, text):
        """Called for every chat line that starts with "/". Cheap: it only queues."""
        parts = str(text).strip()[1:].split()
        if not parts or parts[0].lower() not in self.table:
            return                                  # not one of ours: ignored
        stamps = self.sent[login]
        now = self.now()
        while stamps and now - stamps[0] > RATE_SECONDS:
            stamps.popleft()
        if len(stamps) >= RATE_MAX:
            self.log("chat command from %s ignored: more than %d in %d s" % (login, RATE_MAX, RATE_SECONDS))
            return
        stamps.append(now)
        try:
            self.jobs.put_nowait((login, parts[0].lower(), parts[1:]))
        except queue.Full:
            self.log("chat command from %s dropped: too many waiting" % login)

    def _work(self):
        while True:
            login, cmd, args = self.jobs.get()
            try:
                self.handle(login, cmd, args)
            except Exception as e:                  # one bad command must not stop the worker
                self.log("chat command /%s failed (%s)" % (cmd, type(e).__name__))

    def handle(self, login, cmd, args):
        handler, public = self.table[cmd]
        if not public and login not in self.admins:
            self.tell(login, "admins only")
            self.log("chat command /%s refused for %s (not an admin)" % (cmd, login))
            return
        try:
            done = handler(login, args)
        except Refused as e:
            self.tell(login, "/%s failed: %s" % (cmd, e))
            return
        except xmlrpclib.Fault as e:
            self.tell(login, "/%s failed: %s" % (cmd, e.faultString))
            return
        except (OSError, ConnectionError, RuntimeError, TimeoutError) as e:
            self.log("chat command /%s failed (%s)" % (cmd, type(e).__name__))
            try:
                self.tell(login, "/%s failed: the server did not answer" % cmd)
            except (OSError, ConnectionError, RuntimeError, TimeoutError, xmlrpclib.Fault):
                pass
            return
        if done:
            if login not in self.names:
                self.refresh()                      # so the announcement shows the player's name
            self.say("%s (by %s)" % (done, self.name(login)))
        self.log("chat command /%s by %s" % (cmd, login))      # never the text: it could hold a secret

    # ------------------------------------------------------------------ out
    def say(self, text):
        self.rpc([("ChatSendServerMessage", ((self.tag + text)[:250],))])

    def tell(self, login, text):
        self.rpc([("ChatSendServerMessageToLogin", ((self.tag + text)[:250], login))])

    # ------------------------------------------------------------------ players
    def refresh(self):
        """Who is on right now (people who left are forgotten)."""
        self.names = {p["Login"]: p.get("NickName") or p["Login"]
                      for p in (self.rpc([("GetPlayerList", (200, 0, 1))])[0] or [])
                      if isinstance(p, dict) and p.get("Login") and p.get("PlayerId", 1) != 0}

    def name(self, login):
        return self.plain(self.names.get(login, login))

    def find(self, query):
        """(login, "") for the one player whose login or plain name contains query, else (None, why)."""
        self.refresh()
        q = query.lower()
        exact = [l for l in self.names if l.lower() == q or self.plain(self.names[l]).lower() == q]
        hits = exact or [l for l in self.names if q in l.lower() or q in self.plain(self.names[l]).lower()]
        if len(hits) == 1:
            return hits[0], ""
        if not hits:
            return None, "no player matches '%s'" % query
        return None, "'%s' matches %d players: %s" % (query, len(hits), ", ".join(self.name(l) for l in hits[:5]))

    def target(self, who, args, rest=None):
        """The player named by the leading words of args (the longest that matches exactly one player)."""
        if not args:
            self.tell(who, "who? e.g. /spec name")
            return None
        why = ""
        for n in range(len(args), 0, -1):
            login, reason = self.find(" ".join(args[:n]))
            if login is not None:
                if rest is not None:
                    rest.extend(args[n:])
                return login
            if n == 1:
                why = reason
        self.tell(who, why)
        return None

    # ------------------------------------------------------------------ commands
    def simple(self, cmd, args, done):
        ok, msg = self.live(cmd, args)
        if not ok:
            raise Refused(msg)
        return done

    def c_help(self, who, args):
        names = [c for c in PUBLIC + ADMIN if c in PUBLIC or who in self.admins]
        self.tell(who, "commands: " + " ".join("/" + c for c in names))

    def c_players(self, who, args):
        self.refresh()
        names = sorted(self.name(l) for l in self.names)
        self.tell(who, ("%d on: %s" % (len(names), ", ".join(names)))[:230] if names else "nobody is on")

    def c_key(self, who, args):
        key = self.match_key()
        rnd = ""
        try:
            have = self.rpc([("GetModeScriptSettings", ())])[0]
            rnd = str((have or {}).get("S_RoundName") or "") if isinstance(have, dict) else ""
        except xmlrpclib.Fault:
            pass
        self.tell(who, ("Race Control match ID: %s" % key if key else "no match ID set") +
                  (" - round: %s" % rnd if rnd else ""))

    def c_say(self, who, args):
        if not args:
            self.tell(who, "e.g. /say text")
            return None
        ok, msg = self.live("say", {"text": " ".join(args)})
        if not ok:
            raise Refused(msg)
        return None                                  # the message itself shows who said it

    def c_spec(self, who, args):
        login = self.target(who, args)
        if not login:
            return None
        return self.simple("spec", {"login": login}, "moved %s to spectator" % self.name(login))

    def c_unspec(self, who, args):
        login = self.target(who, args)
        if not login:
            return None
        return self.simple("unspec", {"login": login}, "let %s play again" % self.name(login))

    def c_kick(self, who, args):
        rest = []
        login = self.target(who, args, rest)
        if not login:
            return None
        reason = " ".join(rest)[:100]
        self.simple("kick", dict({"login": login}, **({"text": reason} if reason else {})), "")
        return "kicked %s%s" % (self.name(login), " (%s)" % reason if reason else "")

    def c_points(self, who, args):
        if len(args) < 2 or not re.fullmatch(r"-?[0-9]{1,4}", args[-1]):
            self.tell(who, "e.g. /points name 80  (negative = winner place)")
            return None
        login, why = self.find(" ".join(args[:-1]))
        if login is None:
            self.tell(who, why)
            return None
        pts = int(args[-1])
        done = ("set %s to winner #%d" % (self.name(login), -pts)) if pts < 0 else ("set %s to %d points" % (self.name(login), pts))
        return self.simple("points", {"login": login, "points": pts}, done)

    def c_endwu(self, who, args):
        why = self.guard()
        if why:
            self.tell(who, why)
            return None
        self.rpc([("TriggerModeScriptEventArray", ("Trackmania.WarmUp.ForceStop", []))])
        return "ended the warm-up"

    def c_start(self, who, args):
        if not args or not (args[0].lower() == "off" or START_RE.fullmatch(args[0])):
            self.tell(who, "e.g. /start 21:05  (UTC+8)  or  /start off")
            return None
        value = "" if args[0].lower() == "off" else "%02d:%s" % (int(args[0].split(":")[0]), args[0].split(":")[1])
        setting = "S_LobbyStartTime"
        try:
            have = self.rpc([("GetModeScriptSettings", ())])[0]
            if isinstance(have, dict):
                for cand in ("S_LobbyStartTime", "S_TAStartTime", "S_DuoStartTime", "S_SoloStartTime"):
                    if cand in have:
                        setting = cand
                        break
        except xmlrpclib.Fault:
            pass
        ok, msg = self.live("setting", {"name": setting, "value": value})
        if not ok:
            raise Refused(msg)
        self.tell(who, "applies while the lobby is open (not once the start countdown has begun)")
        return "set the match start to %s (UTC+8)" % value if value else "took the match start time off"

    def c_report(self, who, args):
        text = " ".join(args).strip()[:200]
        if not text:
            self.tell(who, "e.g. /report someone is cutting the track")
            return None
        if self.now() - self.last_report.get(who, 0) < REPORT_GAP:
            self.tell(who, "one report every %d s, please" % REPORT_GAP)
            return None
        self.last_report[who] = self.now()
        self.refresh()
        self.report(who, self.name(who), text)
        sent = 0
        for login in list(self.names):
            if login in self.admins and login != who:
                try:
                    self.tell(login, "$f44REPORT$z from %s: %s" % (self.name(who), text))
                    sent += 1
                except xmlrpclib.Fault:
                    pass
        self.tell(who, "sent to the admins" + ("" if sent else " (none on now: the site has it)"))
        return None

    def c_rec(self, who, args):
        uid, name = "", ""
        info = self.rpc([("GetCurrentMapInfo", ())])[0]
        if isinstance(info, dict):
            uid, name = info.get("UId", ""), self.plain(info.get("Name", ""))
        best = {}
        try:
            with open(self.rounds_file, "rb") as f:
                size = f.seek(0, os.SEEK_END)
                f.seek(max(0, size - ROUNDS_TAIL_BYTES))
                lines = f.read().decode("utf-8", "replace").splitlines()
        except OSError:
            lines = []
        for line in lines:
            if not uid or uid not in line:
                continue
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if not isinstance(r, dict) or r.get("mapUid") != uid or (r.get("kind") == "cup-round" and r.get("valid") is False):
                continue
            for p in r.get("players") or []:
                t = p.get("time") if isinstance(p, dict) else None
                if isinstance(t, int) and not isinstance(t, bool) and t > 0 and not p.get("dnf"):
                    login = str(p.get("login", ""))
                    if login not in best or t < best[login][0]:
                        best[login] = (t, self.plain(p.get("name", login)))
        if not best:
            self.tell(who, "no recorded times on %s yet" % (name or "this map"))
            return None
        self.tell(who, "Best on %s (%d players recorded here):" % (name, len(best)))
        for i, (t, n) in enumerate(sorted(best.values())[:3], 1):
            self.tell(who, "%d. %d:%02d.%03d  %s" % (i, t // 60000, t // 1000 % 60, t % 1000, n))
        return None

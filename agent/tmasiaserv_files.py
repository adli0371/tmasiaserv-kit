#!/usr/bin/env python3
"""Direct (panel-less) Match Setup for tmasiaserv_agent.py (Phase B).

Reads, previews, and atomically writes MatchSettings, guestlist, match_key, and the safe
<server_options> password / <system_config> guestlist_filename fields of dedicated_cfg.txt —
without tmid-panel. Standard library only. Admin/master passwords are never read, printed, diffed,
or modified.
"""
import base64
import datetime
import difflib
import hashlib
import json
import os
import re
import shutil
import uuid
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as xml_escape

HERE = os.path.dirname(os.path.abspath(__file__))
LOGIN_RE = re.compile(r"^[A-Za-z0-9_-]{22}$")
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
TIME_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
MATCH_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
PICK_MODES = ("Modes/CupCustom-CN.Script.txt", "Modes/TM_DebugMode_CN.Script.txt")
START_TIME_KEYS = ("S_LobbyStartTime", "S_TAStartTime", "S_DuoStartTime", "S_SoloStartTime")
MAX_AVAILABLE_MAPS = 500


class Refused(Exception):
    pass


def _txt(v):
    return ("1" if v else "0") if isinstance(v, bool) else "" if v is None else str(v)


def _xml_attr(v):
    return xml_escape(str(v), {'"': "&quot;"})


def to_login(ident):
    s = str(ident or "").strip()
    if UUID_RE.fullmatch(s):
        return base64.urlsafe_b64encode(uuid.UUID(s).bytes).decode().rstrip("=")
    return s


def _resolve(base, rel_or_abs):
    p = str(rel_or_abs or "").strip()
    if not p:
        return ""
    if os.path.isabs(p):
        return os.path.normpath(p)
    return os.path.normpath(os.path.join(base, p))


def load_files_config(raw_files, out_dir="", upload_key_file=""):
    """Normalize optional `files` block from agent.json."""
    f = raw_files if isinstance(raw_files, dict) else {}
    ud = str(f.get("userdata") or "").strip()
    ms = _resolve(ud, f.get("match_settings"))
    cfg = _resolve(ud, f.get("dedicated_cfg"))
    stem = os.path.splitext(os.path.basename(ms))[0] if ms else ""
    guest = _resolve(ud, f.get("guestlist")) or (
        _resolve(ud, os.path.join("Config", f"guestlist_{stem}.txt")) if ud and stem else ""
    )
    maps_root = _resolve(ud, f.get("maps_root") or "Maps") if ud else _resolve("", f.get("maps_root"))
    maps_folder = str(f.get("maps_folder") or "").strip().strip("/\\")
    match_key = (
        _resolve(ud, f.get("match_key_file"))
        or (str(upload_key_file).strip() if upload_key_file else "")
        or (os.path.join(out_dir, "match_key.txt") if out_dir else "")
    )
    staff = _resolve(ud, f.get("staff_file")) if f.get("staff_file") else ""
    spec_path = _resolve(HERE, f.get("modes_spec") or "modes_spec.json")
    return {
        "userdata": ud,
        "match_settings": ms,
        "dedicated_cfg": cfg,
        "guestlist": guest,
        "maps_root": maps_root,
        "maps_folder": maps_folder,
        "match_key": match_key,
        "staff": staff,
        "modes_spec": spec_path,
        "backups_dir": os.path.join(out_dir, "setup-backups") if out_dir else "",
    }


def files_ready(cfg):
    f = cfg.get("files") or {}
    return bool(
        f.get("match_settings")
        and f.get("dedicated_cfg")
        and os.path.isfile(f["match_settings"])
        and os.path.isfile(f["dedicated_cfg"])
        and os.path.isfile(f.get("modes_spec") or "")
    )


def load_spec(fcfg):
    with open(fcfg["modes_spec"], encoding="utf-8") as fp:
        d = json.load(fp)
    modes = [dict(m, overrides={k: _txt(v) for k, v in (m.get("overrides") or {}).items()})
             for m in (d.get("modes") or []) if isinstance(m, dict)]
    settings = {n: dict(x, default=_txt(x.get("default")), help=str(x.get("help") or ""), type=str(x.get("type") or ""))
                for n, x in (d.get("settings") or {}).items() if isinstance(x, dict)}
    return {"modes": modes, "settings": settings}


def _safe_xml(text):
    return re.sub(r"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)", "&amp;", text)


def read_dedicated_xmlrpc(path, login="SuperAdmin"):
    """Read (xmlrpc_port, password) for `login` from dedicated_cfg.txt (reuses _safe_xml for bare '&').
    Raises RuntimeError with path only (never secret values) if unreadable or invalid XML."""
    if not path:
        raise RuntimeError("dedicated_cfg path is empty")
    try:
        with open(path, encoding="utf-8-sig", errors="replace") as fp:
            raw = fp.read()
    except OSError as e:
        raise RuntimeError("cannot read dedicated_cfg %s (%s)" % (path, type(e).__name__)) from None
    try:
        root = ET.fromstring(_safe_xml(raw))
    except ET.ParseError:
        raise RuntimeError("cannot parse XML in dedicated_cfg %s" % path) from None
    port = None
    port_text = (root.findtext("system_config/xmlrpc_port") or "").strip()
    if port_text:
        try:
            p = int(port_text)
            if 1 <= p <= 65535:
                port = p
        except ValueError:
            pass
    pw = None
    want = str(login or "SuperAdmin").strip()
    for lvl in root.findall("authorization_levels/level"):
        if (lvl.findtext("name") or "").strip() == want:
            pw = lvl.findtext("password") or ""
            break
    return port, pw


def _read_text(path):
    if not path:
        return ""
    try:
        with open(path, encoding="utf-8-sig", errors="replace") as fp:
            return fp.read()
    except OSError:
        return ""


def _parse_pairs(raw):
    out = []
    for item in str(raw or "").split(","):
        item = item.strip()
        if not item:
            continue
        k, sep, v = item.partition(":")
        k = to_login(k)
        if k:
            out.append((k, v.strip() if sep else k))
    return out


def _map_name(rel_path):
    base = os.path.basename(rel_path.replace("\\", "/"))
    return re.sub(r"\.Map\.Gbx$", "", base, flags=re.I)


def read_ms(path):
    raw = _read_text(path)
    root = ET.fromstring(_safe_xml(raw))
    script = (root.findtext("gameinfos/script_name") or "").strip()
    settings = {}
    types = {}
    for st in root.findall("mode_script_settings/setting"):
        name = (st.get("name") or "").strip()
        if name:
            settings[name] = st.get("value") or ""
            types[name] = st.get("type") or "text"
    maps = []
    for mp in root.findall("map"):
        f = (mp.findtext("file") or "").strip().replace("\\", "/")
        if f:
            maps.append({"file": f, "name": _map_name(f)})
    return {"raw": raw, "script": script, "settings": settings, "types": types, "maps": maps}


def _section(raw, name):
    return re.search(rf"(<{name}\b[^>]*>)(.*?)(</{name}>)", raw, re.S)


def _tag_val(body, name):
    m = re.search(rf"<{name}>(.*?)</{name}>", body, re.S)
    return m.group(1).strip() if m else ""


def _set_tag(body, name, val):
    esc = xml_escape(str(val or ""))
    pat = re.compile(rf"<{name}>(.*?)</{name}>|<{name}\s*/>", re.S)
    if pat.search(body):
        return pat.sub(f"<{name}>{esc}</{name}>", body, count=1)
    return body + f"\n\t\t<{name}>{esc}</{name}>\n"


def read_cfg_safe(path):
    """Read ONLY guestlist_filename (system_config) and join/spec passwords (server_options).
    Never reads or modifies admin/master passwords."""
    raw = _read_text(path)
    so = _section(raw, "server_options")
    sc = _section(raw, "system_config")
    so_body = so.group(2) if so else ""
    sc_body = sc.group(2) if sc else raw
    return {
        "raw": raw,
        "guestlist_filename": _tag_val(sc_body, "guestlist_filename"),
        "password": _tag_val(so_body, "password"),
        "password_spectator": _tag_val(so_body, "password_spectator"),
    }


def _patch_cfg_safe(raw, updates):
    """Update ONLY password/password_spectator in <server_options> and guestlist_filename in <system_config>."""
    out = raw
    so_keys = {k: updates[k] for k in ("password", "password_spectator") if k in updates}
    if so_keys:
        m = _section(out, "server_options")
        if not m:
            raise Refused("dedicated_cfg has no <server_options> section")
        body = m.group(2)
        for k, v in so_keys.items():
            body = _set_tag(body, k, v)
        out = out[:m.start()] + m.group(1) + body + m.group(3) + out[m.end():]
    if "guestlist_filename" in updates:
        m = _section(out, "system_config")
        if m:
            body = _set_tag(m.group(2), "guestlist_filename", updates["guestlist_filename"])
            out = out[:m.start()] + m.group(1) + body + m.group(3) + out[m.end():]
        else:
            out = _set_tag(out, "guestlist_filename", updates["guestlist_filename"])
    return out


def read_guestlist(path):
    raw = _read_text(path)
    if not raw.strip():
        return []
    try:
        root = ET.fromstring(_safe_xml(raw))
        return [el.text.strip() for el in root.findall(".//player/login") if el.text and el.text.strip()]
    except ET.ParseError:
        return []


def read_staff(path):
    if not path or not os.path.isfile(path):
        return []
    out = []
    for ln in _read_text(path).splitlines():
        ln = ln.strip()
        if ln and not ln.startswith("#"):
            lg = to_login(ln.partition(":")[0])
            if LOGIN_RE.fullmatch(lg) and lg not in out:
                out.append(lg)
    return out


def list_maps(fcfg):
    root = fcfg.get("maps_root") or ""
    if not root or not os.path.isdir(root):
        return []
    sub = os.path.join(root, fcfg["maps_folder"]) if fcfg.get("maps_folder") else root
    if not os.path.isdir(sub):
        return []
    out = []
    for dp, _, fns in os.walk(sub):
        for fn in sorted(fns, key=str.lower):
            if fn.lower().endswith(".map.gbx"):
                rel = os.path.relpath(os.path.join(dp, fn), root).replace("\\", "/")
                out.append({"file": rel, "name": _map_name(rel)})
    out.sort(key=lambda x: x["file"].lower())
    return out[:MAX_AVAILABLE_MAPS]


def current_state(cfg):
    fcfg = cfg["files"]
    ms = read_ms(fcfg["match_settings"])
    cf = read_cfg_safe(fcfg["dedicated_cfg"])
    guest_raw = _read_text(fcfg["guestlist"])
    key_raw = _read_text(fcfg["match_key"]).strip() if fcfg.get("match_key") else ""
    key = key_raw if MATCH_KEY_RE.fullmatch(key_raw) else ""

    # Exclude guest_raw from rev (live AddGuest/SaveGuestList must not invalidate an open setup review)
    h = hashlib.sha256()
    for part in (ms["raw"], key, cf["guestlist_filename"], cf["password"], cf["password_spectator"]):
        h.update(part.encode("utf-8"))
        h.update(b"\0")
    rev = h.hexdigest()[:16]

    roster = [{"login": l, "name": n or l} for l, n in _parse_pairs(ms["settings"].get("S_Roster", ""))]
    if not roster:
        staff = set(read_staff(fcfg.get("staff")))
        roster = [{"login": l, "name": l} for l in read_guestlist(fcfg["guestlist"]) if l not in staff]
    picks = [x.strip() for x in ms["settings"].get("S_MapPicks", "").split(",")] if ms["settings"].get("S_MapPicks") else []
    whitelist = bool(cf["guestlist_filename"])
    return {
        "rev": rev,
        "ms": ms,
        "cf": cf,
        "guest_raw": guest_raw,
        "match_key": key,
        "roster": roster,
        "picks": picks,
        "whitelist": whitelist,
    }


def read_setup(cfg):
    fcfg = cfg["files"]
    st = current_state(cfg)
    spec = load_spec(fcfg)
    return {
        "setup": {
            "rev": st["rev"],
            "script": st["ms"]["script"],
            "settings": {k: _txt(v) for k, v in st["ms"]["settings"].items()},
            "maps": st["ms"]["maps"],
            "picks": st["picks"],
            "roster": st["roster"],
            "whitelist": st["whitelist"],
            "match_key": st["match_key"],
        },
        "modes": spec["modes"],
        "settings": spec["settings"],
        "available": list_maps(fcfg),
    }


def _render_ms(script, settings_order, types, maps):
    lines = [
        '<?xml version="1.0" encoding="utf-8" ?>',
        "<playlist>",
        "\t<gameinfos>",
        "\t\t<game_mode>0</game_mode>",
        f"\t\t<script_name>{xml_escape(script)}</script_name>",
        "\t</gameinfos>",
        "\t<mode_script_settings>",
    ]
    for name, val in settings_order:
        if name == "S_PointsRepartition" and str(val) == "":
            continue
        t = types.get(name, "text")
        lines.append(f'\t\t<setting name="{_xml_attr(name)}" type="{_xml_attr(t)}" value="{_xml_attr(val)}"/>')
    lines += ["\t</mode_script_settings>", "\t<startindex>0</startindex>"]
    for m in maps:
        lines.append(f"\t<map><file>{xml_escape(m)}</file></map>")
    lines.append("</playlist>")
    return "\n".join(lines) + "\n"


def _render_guestlist(logins):
    lines = ['<?xml version="1.0" encoding="utf-8" ?>', "<guestlist>"]
    for lg in logins:
        lines.append(f"\t<player><login>{xml_escape(lg)}</login></player>")
    lines.append("</guestlist>")
    return "\n".join(lines) + "\n"


def _diff(name, old, new):
    if old == new:
        return ""
    return "".join(difflib.unified_diff(
        old.splitlines(keepends=True), new.splitlines(keepends=True),
        fromfile="a/" + name, tofile="b/" + name, n=2,
    ))


def _validate_map(mf, maps_root):
    if "\x00" in mf or ".." in mf.split("/") or mf.startswith("/") or re.match(r"^[A-Za-z]:", mf):
        raise Refused(f"invalid map path: {mf}")
    if not mf.lower().endswith(".map.gbx"):
        raise Refused(f"map must be a .Map.Gbx file: {mf}")
    if maps_root and os.path.isdir(maps_root):
        real_root = os.path.realpath(maps_root)
        real_map = os.path.realpath(os.path.join(maps_root, mf))
        if real_map != real_root and not real_map.startswith(real_root + os.sep):
            raise Refused(f"map path escapes Maps directory: {mf}")


def _build_plan(cfg, plan, passwords=None):
    fcfg = cfg["files"]
    spec = load_spec(fcfg)
    st = current_state(cfg)
    warnings = []

    script = str(plan.get("script") or st["ms"]["script"]).strip()
    if not script:
        raise Refused("pick a mode")
    mode = next((m for m in spec["modes"] if m["script"] == script), None)
    if mode is None:
        mode = next((m for m in spec["modes"] if m["script"].lower() == script.lower()), None)
    if mode is None:
        raise Refused(f"unknown mode {script}")
    script = mode["script"]
    mode_names = list(dict.fromkeys(mode["names"]))
    spec_s = spec["settings"]

    raw_maps = plan.get("maps")
    if raw_maps is None:
        maps = [m["file"] for m in st["ms"]["maps"]]
    else:
        maps = []
        for m in raw_maps:
            mf = str(m.get("file") if isinstance(m, dict) else m or "").strip().replace("\\", "/")
            if not mf:
                continue
            _validate_map(mf, fcfg.get("maps_root"))
            maps.append(mf)
    if not maps:
        raise Refused("pick at least one map")

    # Roster
    raw_roster = plan.get("roster")
    if raw_roster is None:
        roster = [(r["login"], r["name"]) for r in st["roster"]]
    else:
        roster = []
        seen_r = set()
        for r in raw_roster:
            lg = to_login(r.get("login") if isinstance(r, dict) else r)
            if not lg:
                continue
            if not LOGIN_RE.fullmatch(lg):
                raise Refused(f"invalid player login: {lg}")
            if lg not in seen_r:
                nm = str((r.get("name") if isinstance(r, dict) else "") or lg).strip()
                nm = re.sub(r"[,:;<>\"&\x00-\x1f]", "", nm)[:40] or lg
                roster.append((lg, nm))
                seen_r.add(lg)

    # Merge settings
    in_settings = plan.get("settings") if isinstance(plan.get("settings"), dict) else {}
    values = {}
    types = {}
    for n in mode_names:
        default_v = mode["overrides"].get(n, spec_s.get(n, {}).get("default", ""))
        if n in in_settings:
            val = _txt(in_settings[n])
        elif n in st["ms"]["settings"]:
            val = _txt(st["ms"]["settings"][n])
        else:
            val = _txt(default_v)
        if re.search(r"[\x00-\x1f\x7f]", val):
            raise Refused(f"{n}: disallowed control character")
        values[n] = val
        types[n] = spec_s.get(n, {}).get("type", st["ms"]["types"].get(n, "text"))

    # Keep unknown settings already in the file (not in spec)
    kept_order = []
    for n, v in st["ms"]["settings"].items():
        if n not in values and n not in spec_s:
            kept_order.append((n, v))
            types[n] = st["ms"]["types"].get(n, "text")

    if "S_Roster" in values:
        values["S_Roster"] = ",".join(f"{l}:{n}" for l, n in roster)
    if "S_MapPicks" in values and isinstance(plan.get("picks"), list):
        picks = [str(x or "").strip() for x in plan["picks"]]
        values["S_MapPicks"] = ",".join(picks) if any(picks) else ""

    for sk in START_TIME_KEYS:
        if sk in values and values[sk] and not TIME_RE.fullmatch(values[sk]):
            raise Refused(f"{sk}: HH:MM (UTC+8) or empty")

    if script in PICK_MODES and str(values.get("S_MapSelection", "0")).strip() in ("5", "7"):
        if len(set(maps)) != 7:
            raise Refused(f"map pick needs exactly 7 different maps (has {len(set(maps))})")
        seeds = [to_login(x) for x in str(values.get("S_MapSeeds", "")).split(",") if x.strip()]
        if len(seeds) != 4 or len(set(seeds)) != 4 or not all(LOGIN_RE.fullmatch(x) for x in seeds):
            raise Refused("map pick needs 4 different valid logins in S_MapSeeds")
        values["S_MapSeeds"] = ",".join(seeds)

    ordered = [(n, values[n]) for n in mode_names] + kept_order
    new_ms = _render_ms(script, ordered, types, maps)

    # Whitelist / guestlist
    whitelist = bool(plan.get("whitelist")) if "whitelist" in plan else st["whitelist"]
    if whitelist and not fcfg.get("guestlist"):
        raise Refused("guestlist path is not configured in agent.json")
    guest_logins = [l for l, _ in roster]
    for sl in read_staff(fcfg.get("staff")):
        if sl not in guest_logins:
            guest_logins.append(sl)
    new_guest = _render_guestlist(guest_logins)

    # Match key (handle None / null cleanly!)
    raw_mk = plan.get("match_key") if "match_key" in plan else st["match_key"]
    match_key = str(raw_mk or "").strip()
    if match_key and not MATCH_KEY_RE.fullmatch(match_key):
        raise Refused("invalid match_key (letters, digits, - and _, max 64)")

    # Safe cfg updates (guestlist_filename in system_config + optional join passwords in server_options)
    cfg_updates = {"guestlist_filename": os.path.basename(fcfg["guestlist"]) if whitelist else ""}
    if passwords:
        for k in ("password", "password_spectator"):
            if k in passwords:
                cfg_updates[k] = passwords[k]
    new_cfg = _patch_cfg_safe(st["cf"]["raw"], cfg_updates)

    if fcfg.get("maps_root"):
        missing = [m for m in maps if not os.path.isfile(os.path.join(fcfg["maps_root"], m))]
        if missing:
            warnings.append("missing map file(s): " + ", ".join(missing[:5]))

    ms_name = os.path.basename(fcfg["match_settings"])
    g_name = os.path.basename(fcfg["guestlist"]) if fcfg.get("guestlist") else ""
    diffs = {}
    d_ms = _diff(ms_name, st["ms"]["raw"], new_ms)
    if d_ms:
        diffs[ms_name] = d_ms
    if g_name:
        d_g = _diff(g_name, st["guest_raw"], new_guest)
        if d_g:
            diffs[g_name] = d_g
    if fcfg.get("match_key") and match_key != st["match_key"]:
        diffs["match_key.txt"] = _diff("match_key.txt", st["match_key"] + ("\n" if st["match_key"] else ""), match_key + ("\n" if match_key else ""))
    if cfg_updates["guestlist_filename"] != st["cf"]["guestlist_filename"]:
        diffs[os.path.basename(fcfg["dedicated_cfg"])] = f"guestlist_filename: {st['cf']['guestlist_filename']!r} -> {cfg_updates['guestlist_filename']!r}\n"

    return {
        "rev": st["rev"],
        "warnings": warnings,
        "diffs": diffs,
        "new_ms": new_ms,
        "new_guest": new_guest,
        "new_cfg": new_cfg,
        "match_key": match_key,
        "st": st,
    }


def preview_setup(cfg, plan):
    res = _build_plan(cfg, plan, passwords=None)
    return {"rev": res["rev"], "warnings": res["warnings"], "diffs": res["diffs"]}


def _write_atomic(path, text, mode=0o600):
    full = os.path.abspath(path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    tmp = full + ".tmp"
    try:
        old_st = os.stat(full)
    except OSError:
        old_st = None
    # Create with restrictive mode first so secrets in dedicated_cfg are never briefly world-readable
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(tmp, flags, mode & 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fp:
            fp.write(text)
            fp.flush()
            os.fsync(fp.fileno())
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    # Keep the target's group (the game user reads the file through it); chown can clear mode bits, so chmod after
    if old_st is not None and hasattr(os, "chown") and os.name != "nt":
        try:
            os.chown(tmp, -1, old_st.st_gid)
        except OSError:
            pass
    try:
        os.chmod(tmp, mode)
    except OSError:
        pass
    os.replace(tmp, full)


def _keep_mode(path, default, mask=0o777):
    """Mode for a rewrite: the existing file's permission bits & mask (so a group-readable file stays readable by
    the game user); `default` when the file doesn't exist yet."""
    try:
        return os.stat(path).st_mode & mask
    except OSError:
        return default


def _unique_backup_dir(base, stamp):
    os.makedirs(base, exist_ok=True)
    try:
        os.chmod(base, 0o700)
    except OSError:
        pass
    cand = os.path.join(base, stamp)
    n = 2
    while os.path.exists(cand):
        cand = os.path.join(base, f"{stamp}-{n}")
        n += 1
    os.makedirs(cand, mode=0o700)
    try:
        os.chmod(cand, 0o700)
    except OSError:
        pass
    return cand, os.path.basename(cand)


def apply_setup(cfg, plan, rev, action, passwords=None, power_fn=None):
    fcfg = cfg["files"]
    res = _build_plan(cfg, plan, passwords=passwords)
    if not rev or rev != res["rev"]:
        raise Refused("the server's files changed since you opened this: reload and review again")

    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    bdir, bname = ("", "")
    if fcfg.get("backups_dir"):
        bdir, bname = _unique_backup_dir(fcfg["backups_dir"], stamp)
        for p in (fcfg["match_settings"], fcfg["dedicated_cfg"], fcfg["guestlist"], fcfg.get("match_key")):
            if p and os.path.isfile(p):
                dst = os.path.join(bdir, os.path.basename(p))
                shutil.copy2(p, dst)
                if p == fcfg["dedicated_cfg"]:
                    try:
                        os.chmod(dst, 0o600)
                    except OSError:
                        pass

    written = []
    st = res["st"]
    if res["new_ms"] != st["ms"]["raw"]:
        _write_atomic(fcfg["match_settings"], res["new_ms"], mode=_keep_mode(fcfg["match_settings"], 0o664))
        written.append(os.path.basename(fcfg["match_settings"]))
    if fcfg.get("guestlist") and res["new_guest"] != st["guest_raw"]:
        _write_atomic(fcfg["guestlist"], res["new_guest"], mode=_keep_mode(fcfg["guestlist"], 0o664, 0o770))
        written.append(os.path.basename(fcfg["guestlist"]))
    if res["new_cfg"] != st["cf"]["raw"]:
        cfg_mode = _keep_mode(fcfg["dedicated_cfg"], 0o600, 0o770)  # never world-readable (join password inside)
        _write_atomic(fcfg["dedicated_cfg"], res["new_cfg"], mode=cfg_mode)
        written.append(os.path.basename(fcfg["dedicated_cfg"]))
    if fcfg.get("match_key") and res["match_key"] != st["match_key"]:
        _write_atomic(fcfg["match_key"], (res["match_key"] + "\n") if res["match_key"] else "",
                      mode=_keep_mode(fcfg["match_key"], 0o664))
        written.append("match_key.txt")

    state = "saved"
    if action in ("start", "restart"):
        if power_fn is None:
            raise Refused("start / restart not configured (add service.unit to agent.json)")
        ok_p, msg_p = power_fn(action)
        if not ok_p:
            raise Refused(f"saved, but {action} failed: {msg_p}")
        state = action + "ed"
    return {"written": written, "backup": bname, "state": state, "warnings": res["warnings"]}

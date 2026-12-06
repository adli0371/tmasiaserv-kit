#!/usr/bin/env bash
# One-command Linux setup for tmasiaserv-kit (systemd). Run it with sudo; safe to re-run after editing agent.json.
#
#   sudo bash scripts/setup.sh [name] [--dry-run] [--yes] [--no-perms]
#
#   name         config configs/<name>.json or agent/<name>.json (default: agent); the service is tmasiaserv@<name>
#   --dry-run    print the plan and exit, change nothing (works without root)
#   --yes        do not ask "Apply? [y/N]"
#   --no-perms   do not touch Unix permissions / groups of your game files, only report what is missing
#
# What it does (it prints the exact plan first): creates the agent user, installs the systemd unit, writes a
# drop-in (ReadWritePaths for the files the agent edits, NoNewPrivileges=false when "service" needs sudo), gives the
# agent user write access to those files (group write, never recursive, never chown), writes a sudoers rule for
# "service.unit" (start / stop / restart of that one unit), then enables + restarts the agent and runs `--check`.
# It never prints passwords or keys, never changes firewall settings, and never touches the game server's units.
set -euo pipefail

NAME="agent"
DRY=0
YES=0
NOPERMS=0
NAME_SET=0

usage() {
  sed -n '2,8p' "$0" | sed 's/^# \{0,1\}//'
}

die() {
  echo "ERROR: $*" >&2
  exit 1
}

for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY=1 ;;
    --yes | -y) YES=1 ;;
    --no-perms) NOPERMS=1 ;;
    -h | --help) usage; exit 0 ;;
    -*) usage >&2; die "unknown option: $arg" ;;
    *)
      [ "$NAME_SET" -eq 0 ] || die "only one config name is allowed (got more than one)"
      NAME="$arg"
      NAME_SET=1
      ;;
  esac
done

[[ "$NAME" =~ ^[A-Za-z0-9_.-]{1,64}$ ]] || die "invalid name '$NAME' (letters, digits, _ . - only, 1-64 characters)"

IS_ROOT=0
[ "$(id -u)" -eq 0 ] && IS_ROOT=1
if [ "$IS_ROOT" -ne 1 ] && [ "$DRY" -ne 1 ]; then
  die "run this with sudo: sudo bash scripts/setup.sh $NAME   (add --dry-run to preview without root)"
fi

command -v python3 >/dev/null 2>&1 || die "python3 is required"
command -v systemctl >/dev/null 2>&1 || die "systemctl not found: this script is for systemd Linux"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
KIT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
AGENT_DIR="$KIT_DIR/agent"
CONFIGS_DIR="$KIT_DIR/configs"
if [ -f "$CONFIGS_DIR/$NAME.json" ]; then
  CONF="$CONFIGS_DIR/$NAME.json"
  CONF_IN_CONFIGS=1
  if [ -f "$AGENT_DIR/$NAME.json" ]; then
    echo "Note: found both $CONFIGS_DIR/$NAME.json and $AGENT_DIR/$NAME.json; using $CONF"
  fi
elif [ -f "$AGENT_DIR/$NAME.json" ]; then
  CONF="$AGENT_DIR/$NAME.json"
  CONF_IN_CONFIGS=0
else
  die "config not found: put your $NAME.json in $CONFIGS_DIR/$NAME.json (or $AGENT_DIR/$NAME.json) first (see the README)"
fi
TEMPLATE="$KIT_DIR/templates/tmasiaserv@.service"
UNIT_DST="/etc/systemd/system/tmasiaserv@.service"
DROPIN_DIR="/etc/systemd/system/tmasiaserv@${NAME}.service.d"
DROPIN="$DROPIN_DIR/10-setup.conf"
SUDOERS="/etc/sudoers.d/tmasiaserv-${NAME//./_}"   # sudoers skips file names with a dot
SERVICE="tmasiaserv@${NAME}"

[ -f "$AGENT_DIR/tmasiaserv_agent.py" ] || die "$AGENT_DIR/tmasiaserv_agent.py not found: run this from an extracted tmasiaserv-kit"
[ -f "$TEMPLATE" ] || die "$TEMPLATE not found"
[[ "$KIT_DIR" =~ ^[A-Za-z0-9_./+-]+$ ]] || die "the kit folder path '$KIT_DIR' has characters setup.sh will not write into a systemd unit (spaces, %, quotes): move the kit to e.g. /opt/tmasiaserv-kit"

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

# ---------------------------------------------------------------- 1. read the config (no secrets printed)
PARSED="$(python3 -I - "$KIT_DIR" "$CONF" <<'PY'
import json
import os
import re
import sys

kit, conf = sys.argv[1], sys.argv[2]
agent_dir = os.path.join(kit, "agent")
sys.path.insert(0, agent_dir)
import tmasiaserv_files as LF

try:
    with open(conf, encoding="utf-8") as fp:
        raw = json.load(fp)
except Exception as e:
    sys.exit("cannot read %s: %s" % (os.path.basename(conf), e))
if not isinstance(raw, dict):
    sys.exit("%s must be a JSON object" % os.path.basename(conf))
os.chdir(agent_dir)                     # the systemd unit runs from here: relative paths resolve the same way
svc = raw.get("service") if isinstance(raw.get("service"), dict) else {}
up = raw.get("upload") if isinstance(raw.get("upload"), dict) else {}
out_dir = os.path.abspath(str(raw.get("out_dir", "./tmasiaserv-data")))
rows = [("UNIT", str(svc.get("unit") or "").strip()), ("SUDO", "0" if svc.get("sudo") is False else "1"),
        ("OUTDIR", out_dir)]
files = raw.get("files")
if isinstance(files, dict) and (files.get("match_settings") or files.get("dedicated_cfg")):
    fc = LF.load_files_config(files, out_dir, str(up.get("match_key_file") or ""))
    rows.append(("FILES", "1"))
    for k in ("match_settings", "dedicated_cfg", "guestlist", "match_key"):
        rows.append(("F_" + k, os.path.abspath(fc[k]) if fc.get(k) else ""))
for k, v in rows:
    if re.search(r"[\x00-\x1f\x7f]", v):
        sys.exit("%s contains a control character or newline" % k)
    print("%s=%s" % (k, v))
PY
)" || die "could not read $CONF (see the message above)"

UNIT=""
SUDO_ON=1
OUTDIR=""
FILES_ON=0
F_match_settings=""
F_dedicated_cfg=""
F_guestlist=""
F_match_key=""
while IFS= read -r line; do
  key="${line%%=*}"
  val="${line#*=}"
  case "$key" in
    UNIT) UNIT="$val" ;;
    SUDO) SUDO_ON="$val" ;;
    OUTDIR) OUTDIR="$val" ;;
    FILES) FILES_ON="$val" ;;
    F_match_settings) F_match_settings="$val" ;;
    F_dedicated_cfg) F_dedicated_cfg="$val" ;;
    F_guestlist) F_guestlist="$val" ;;
    F_match_key) F_match_key="$val" ;;
  esac
done <<EOF
$PARSED
EOF

WANT_SUDO=0
if [ -n "$UNIT" ] && [ "$SUDO_ON" = "1" ]; then
  WANT_SUDO=1
fi

# ---------------------------------------------------------------- 2. agent user
AGENT_USER="$(systemctl show "$SERVICE" -p User --value 2>/dev/null || true)"
[ -n "$AGENT_USER" ] || AGENT_USER="tmasiaserv"
[[ "$AGENT_USER" =~ ^[a-z_][a-z0-9_-]{0,31}$ ]] || die "unexpected agent user '$AGENT_USER' in the $SERVICE unit"
USER_EXISTS=0
if id -u "$AGENT_USER" >/dev/null 2>&1; then
  USER_EXISTS=1
fi
AGENT_GROUP="$AGENT_USER"
if [ "$USER_EXISTS" -eq 1 ]; then
  AGENT_GROUP="$(id -gn "$AGENT_USER")"
fi

# ---------------------------------------------------------------- helpers
STEP_LABELS=()
STEP_FUNCS=()
add_step() {
  STEP_LABELS+=("$1")
  STEP_FUNCS+=("$2")
}

as_user() {
  if command -v runuser >/dev/null 2>&1; then
    runuser -u "$AGENT_USER" -- "$@"
  else
    sudo -u "$AGENT_USER" "$@"
  fi
}

under_agent_dir() {
  case "$1" in
    "$AGENT_DIR" | "$AGENT_DIR"/*) return 0 ;;
    *) return 1 ;;
  esac
}

in_list() {
  local needle="$1" item
  shift
  for item in "$@"; do
    [ "$item" = "$needle" ] && return 0
  done
  return 1
}

# ---------------------------------------------------------------- 3. systemd unit template
RENDERED="$TMP_DIR/unit.service"
sed "s|/opt/tmasiaserv-kit|$KIT_DIR|g" "$TEMPLATE" >"$RENDERED"
NEED_UNIT=0
if [ ! -f "$UNIT_DST" ]; then
  NEED_UNIT=1
else
  while IFS= read -r want; do
    grep -qxF -- "$want" "$UNIT_DST" || NEED_UNIT=1
  done < <(grep -E '^(WorkingDirectory|ExecStart)=' "$RENDERED")
fi

# ---------------------------------------------------------------- paths the agent writes
WRITE_FILES=()      # files that may already exist (agent edits them)
WRITE_DIRS=()       # their folders (atomic writes need the folder) + out_dir
MISSING_NOTES=()
for pair in "match_settings:$F_match_settings" "dedicated_cfg:$F_dedicated_cfg" "guestlist:$F_guestlist" "match_key:$F_match_key"; do
  label="${pair%%:*}"
  path="${pair#*:}"
  [ -n "$path" ] || continue
  under_agent_dir "$path" && continue
  folder="$(dirname "$path")"
  if [ -e "$path" ]; then
    in_list "$path" ${WRITE_FILES[@]+"${WRITE_FILES[@]}"} || WRITE_FILES+=("$path")
  elif [ "$label" = "match_settings" ] || [ "$label" = "dedicated_cfg" ]; then
    MISSING_NOTES+=("files.$label does not exist: $path (check the path in agent.json)")
  fi
  if [ -d "$folder" ]; then
    in_list "$folder" ${WRITE_DIRS[@]+"${WRITE_DIRS[@]}"} || WRITE_DIRS+=("$folder")
  else
    MISSING_NOTES+=("folder for files.$label does not exist: $folder")
  fi
done
NEED_MKOUT=0
if ! under_agent_dir "$OUTDIR"; then
  if [ -d "$OUTDIR" ]; then
    in_list "$OUTDIR" ${WRITE_DIRS[@]+"${WRITE_DIRS[@]}"} || WRITE_DIRS+=("$OUTDIR")
  else
    NEED_MKOUT=1
  fi
fi

# ReadWritePaths: the folders above (+ out_dir, created below when missing); reject anything systemd would mis-parse
RW_PATHS=()
for p in ${WRITE_DIRS[@]+"${WRITE_DIRS[@]}"}; do
  in_list "$p" ${RW_PATHS[@]+"${RW_PATHS[@]}"} || RW_PATHS+=("$p")
done
if [ "$NEED_MKOUT" -eq 1 ]; then
  RW_PATHS+=("$OUTDIR")
fi
for p in ${RW_PATHS[@]+"${RW_PATHS[@]}"}; do
  [[ "$p" =~ ^/[A-Za-z0-9_./+@:,=-]*$ ]] || die "the path '$p' has characters (space, %, quote, backslash...) that setup.sh will not write into a systemd unit. Use a path without them (a symlink is fine), then re-run."
done

# ---------------------------------------------------------------- 4. drop-in
NEW_DROPIN="$TMP_DIR/10-setup.conf"
{
  echo "# Written by scripts/setup.sh - re-run it to update this file; don't edit by hand."
  echo "[Service]"
  if [ "$CONF_IN_CONFIGS" -eq 1 ]; then
    echo "ExecStart="
    echo "ExecStart=/usr/bin/python3 $AGENT_DIR/tmasiaserv_agent.py $CONF"
  fi
  if [ "${#RW_PATHS[@]}" -gt 0 ]; then
    printf 'ReadWritePaths='
    sep=""
    for p in "${RW_PATHS[@]}"; do
      printf '%s%s' "$sep" "$p"
      sep=" "
    done
    printf '\n'
  fi
  if [ "$WANT_SUDO" -eq 1 ]; then
    echo "NoNewPrivileges=false"
  fi
} >"$NEW_DROPIN"
HAS_DIRECTIVES=0
if [ "$CONF_IN_CONFIGS" -eq 1 ] || [ "${#RW_PATHS[@]}" -gt 0 ] || [ "$WANT_SUDO" -eq 1 ]; then
  HAS_DIRECTIVES=1
fi
# A hand-made `systemctl edit` override sorts after 10-setup.conf, so its NoNewPrivileges= / ReadWritePaths= win.
if [ -f "$DROPIN_DIR/override.conf" ]; then
  MISSING_NOTES+=("$DROPIN_DIR/override.conf exists (from 'systemctl edit'): its settings override setup.sh's. If it only holds the old manual NoNewPrivileges / ReadWritePaths lines, delete it and re-run setup.sh")
fi

# ---------------------------------------------------------------- 6. sudoers (also validates the unit)
if [ -n "$UNIT" ]; then
  [[ "$UNIT" =~ ^[A-Za-z0-9_.@][A-Za-z0-9_.@-]{0,127}$ ]] || die "service.unit '$UNIT' is not a valid unit name"
  STATE="$(systemctl show "$UNIT" -p LoadState --value 2>/dev/null || true)"
  if [ "$STATE" != "loaded" ]; then
    echo "ERROR: the systemd unit '$UNIT' (service.unit in $NAME.json) does not exist on this machine." >&2
    echo "Trackmania-looking units here:" >&2
    systemctl list-units --all --type=service --no-legend 2>/dev/null | grep -i trackmania >&2 || echo "  (none found)" >&2
    echo "Set service.unit to the right name (exactly as systemctl shows it) and re-run." >&2
    exit 1
  fi
fi
if [ "$WANT_SUDO" -eq 1 ]; then
  [ -x /usr/bin/systemctl ] || die "/usr/bin/systemctl is missing: the agent only runs that exact path, so the service block cannot work here"
  NEW_SUDOERS="$TMP_DIR/sudoers"
  {
    echo "# Written by scripts/setup.sh for $SERVICE - re-run it to update; don't edit by hand."
    echo "$AGENT_USER ALL=(root) NOPASSWD: /usr/bin/systemctl start $UNIT, /usr/bin/systemctl stop $UNIT, /usr/bin/systemctl restart $UNIT"
  } >"$NEW_SUDOERS"
fi

# ---------------------------------------------------------------- 5. Unix permissions
PERM_PATHS=()
PERM_GROUPS=()
PERM_SKIPPED=()
PERM_NOTE=""
if [ "$NOPERMS" -eq 1 ]; then
  PERM_NOTE="--no-perms: permissions are only reported, never changed"
elif [ "$IS_ROOT" -ne 1 ]; then
  PERM_NOTE="not root: the write-access test was skipped (run with sudo to include it)"
fi
if [ "$IS_ROOT" -eq 1 ]; then
  for p in ${WRITE_FILES[@]+"${WRITE_FILES[@]}"} ${WRITE_DIRS[@]+"${WRITE_DIRS[@]}"}; do
    writable=0
    # The agent reads these files too (and needs to traverse the folders), not only write them.
    if [ "$USER_EXISTS" -eq 1 ] && as_user test -r "$p" 2>/dev/null && as_user test -w "$p" 2>/dev/null; then
      writable=1
      if [ -d "$p" ] && ! as_user test -x "$p" 2>/dev/null; then
        writable=0
      fi
    fi
    [ "$writable" -eq 1 ] && continue
    if [ "$NOPERMS" -eq 1 ]; then
      PERM_SKIPPED+=("$p")
      continue
    fi
    grp="$(stat -c '%G' -- "$p" 2>/dev/null || true)"
    if [ -z "$grp" ] || [ "$grp" = "UNKNOWN" ] || [ "$grp" = "root" ]; then
      MISSING_NOTES+=("$p is not writable by $AGENT_USER and its group is '${grp:-unknown}': fix it by hand (setup.sh never chowns game files or adds users to root)")
      continue
    fi
    PERM_PATHS+=("$p")
    in_list "$grp" ${PERM_GROUPS[@]+"${PERM_GROUPS[@]}"} || PERM_GROUPS+=("$grp")
  done
fi

# ---------------------------------------------------------------- steps (the plan)
create_user() {
  useradd --system --no-create-home --shell /usr/sbin/nologin "$AGENT_USER"
  AGENT_GROUP="$(id -gn "$AGENT_USER")"
}
make_outdir() {
  mkdir -p "$OUTDIR"
  chown "$AGENT_USER:$AGENT_GROUP" "$OUTDIR"
  chmod 700 "$OUTDIR"
}
install_unit() {
  install -m 0644 -o root -g root "$RENDERED" "$UNIT_DST"
}
install_dropin() {
  mkdir -p "$DROPIN_DIR"
  install -m 0644 -o root -g root "$NEW_DROPIN" "$DROPIN"
}
remove_dropin() {
  rm -f "$DROPIN"
  rmdir "$DROPIN_DIR" 2>/dev/null || true
}
fix_perms() {
  local g p groups_csv=""
  for g in "${PERM_GROUPS[@]}"; do
    if ! id -nG "$AGENT_USER" | tr ' ' '\n' | grep -qxF -- "$g"; then
      groups_csv="${groups_csv:+$groups_csv,}$g"
    fi
  done
  if [ -n "$groups_csv" ]; then
    usermod -aG "$groups_csv" "$AGENT_USER"
  fi
  # Files: group read + write (after the agent saves one it owns it, so the game user reads it through the group:
  # g+w alone would turn a 0600 dedicated_cfg into 0620 and lock the game server out). Folders: group rwx + setgid,
  # so files created there later inherit the group.
  for p in "${PERM_PATHS[@]}"; do
    if [ -d "$p" ]; then
      chmod g+rwxs -- "$p"
    else
      chmod g+rw -- "$p"
    fi
  done
}
remove_sudoers() {
  rm -f "$SUDOERS"
}
install_sudoers() {
  command -v visudo >/dev/null 2>&1 || die "visudo not found: refusing to write a sudoers file without checking it"
  visudo -cf "$NEW_SUDOERS" >/dev/null || die "visudo rejected the generated sudoers rule (nothing was installed)"
  install -m 0440 -o root -g root "$NEW_SUDOERS" "$SUDOERS"
}
own_agent_dir() {
  chown -R "$AGENT_USER:$AGENT_GROUP" "$AGENT_DIR"
  chown "$AGENT_USER:$AGENT_GROUP" "$CONF"
  chmod 600 "$CONF"
}
start_service() {
  systemctl daemon-reload
  systemctl enable "$SERVICE"
  systemctl restart "$SERVICE"
  sleep 2
  systemctl is-active "$SERVICE" || echo "WARNING: $SERVICE is not active yet; see: journalctl -u $SERVICE -n 50"
}
run_doctor() {
  echo "(run outside systemd's sandbox as $AGENT_USER: it checks Unix permissions; the running agent logs sandbox problems as WARNING in the journal)"
  # python3 -E -s, not -I: -I would drop the script folder from sys.path and the agent could not import its modules
  (cd "$AGENT_DIR" && as_user python3 -E -s "$AGENT_DIR/tmasiaserv_agent.py" "$CONF" --check) || echo "(--check reported a problem, see above)"
}

[ "$USER_EXISTS" -eq 1 ] || add_step "create the system user '$AGENT_USER' (useradd --system --no-create-home --shell /usr/sbin/nologin)" create_user
[ "$NEED_MKOUT" -eq 0 ] || add_step "create the data folder $OUTDIR (owner $AGENT_USER, mode 700)" make_outdir
if [ "$NEED_UNIT" -eq 1 ]; then
  if [ "$KIT_DIR" != "/opt/tmasiaserv-kit" ]; then
    add_step "install $UNIT_DST from the template, with /opt/tmasiaserv-kit rewritten to $KIT_DIR (the kit is not in /opt/tmasiaserv-kit)" install_unit
  else
    add_step "install $UNIT_DST from the template" install_unit
  fi
fi
if [ "$HAS_DIRECTIVES" -eq 1 ]; then
  if [ ! -f "$DROPIN" ] || ! cmp -s "$NEW_DROPIN" "$DROPIN"; then
    add_step "write the drop-in $DROPIN: $(grep -v '^#' "$NEW_DROPIN" | grep -v '^\[' | tr '\n' ';')" install_dropin
  fi
elif [ -f "$DROPIN" ]; then
  add_step "remove the stale drop-in $DROPIN (nothing to set any more)" remove_dropin
fi
if [ "${#PERM_PATHS[@]}" -gt 0 ]; then
  add_step "let '$AGENT_USER' write the game files: add it to group(s) ${PERM_GROUPS[*]}, chmod g+rw on the files and g+rwxs on the folders: ${PERM_PATHS[*]} (setgid: new files inherit the group)" fix_perms
fi
if [ "$WANT_SUDO" -eq 1 ]; then
  if [ ! -f "$SUDOERS" ] || ! cmp -s "$NEW_SUDOERS" "$SUDOERS"; then
    add_step "write $SUDOERS (visudo-checked): '$AGENT_USER' may only start / stop / restart '$UNIT' with sudo" install_sudoers
  fi
elif [ -f "$SUDOERS" ]; then
  add_step "remove the stale sudoers rule $SUDOERS (no service.unit or sudo is off: nothing needs it any more)" remove_sudoers
fi
add_step "chown -R $AGENT_USER:$AGENT_GROUP $AGENT_DIR and chmod 600 $CONF" own_agent_dir
add_step "systemctl daemon-reload, enable and restart $SERVICE" start_service
add_step "run the doctor: python3 tmasiaserv_agent.py $NAME.json --check, as $AGENT_USER" run_doctor

echo "tmasiaserv-kit setup for $SERVICE"
echo "  kit: $KIT_DIR   config: $CONF   agent user: $AGENT_USER"
if [ "${#STEP_LABELS[@]}" -gt 0 ]; then
  echo
  echo "Plan:"
  i=0
  for label in "${STEP_LABELS[@]}"; do
    i=$((i + 1))
    echo "  $i. $label"
  done
fi
if [ -n "$PERM_NOTE" ]; then
  echo
  echo "Note: $PERM_NOTE"
fi
if [ "${#PERM_SKIPPED[@]}" -gt 0 ]; then
  echo "Not writable by $AGENT_USER (left alone): ${PERM_SKIPPED[*]}"
fi
if [ "${#MISSING_NOTES[@]}" -gt 0 ]; then
  echo
  for note in "${MISSING_NOTES[@]}"; do
    echo "WARNING: $note"
  done
fi
if [ "$FILES_ON" = "0" ] && [ -z "$UNIT" ]; then
  echo
  echo "Note: agent.json has no \"files\" or \"service\" block, so only the user, unit and restart are set up."
fi

if [ "$DRY" -eq 1 ]; then
  echo
  echo "Dry run: nothing was changed."
  exit 0
fi

if [ "$YES" -ne 1 ]; then
  echo
  printf 'Apply? [y/N] '
  answer=""
  read -r answer || true
  case "$answer" in
    y | Y | yes | YES) ;;
    *) echo "Cancelled, nothing was changed."; exit 1 ;;
  esac
fi

n=${#STEP_FUNCS[@]}
for ((i = 0; i < n; i++)); do
  echo
  echo "[$((i + 1))/$n] ${STEP_LABELS[$i]}"
  "${STEP_FUNCS[$i]}"
done

echo
echo "Done. Follow the log with: journalctl -u $SERVICE -f"

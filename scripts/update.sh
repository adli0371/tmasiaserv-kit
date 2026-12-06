#!/usr/bin/env bash
# Safe 1-command updater for tmasiaserv-kit (Linux / macOS).
# Downloads the latest GitHub Release zip, REQUIRES SHA256SUMS.txt verification by default
# (pass --allow-unverified to opt out explicitly), safely extracts via Python zipfile (rejecting
# path traversal and symlinks), updates agent/*.py and modes/, and NEVER touches agent.json or data folders.
set -euo pipefail

ALLOW_UNVERIFIED=0
for arg in "$@"; do
  case "$arg" in
    --allow-unverified) ALLOW_UNVERIFIED=1 ;;
    *) echo "Unknown option: $arg" >&2; exit 2 ;;
  esac
done

REPO="${TMASIASERV_REPO:-adli0371/tmasiaserv-kit}"
KIT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

ZIP_URL="https://github.com/${REPO}/releases/latest/download/tmasiaserv-kit.zip"
SUM_URL="https://github.com/${REPO}/releases/latest/download/SHA256SUMS.txt"

echo "Downloading latest tmasiaserv-kit from ${REPO}..."
curl -fsSL "$ZIP_URL" -o "$TMP_DIR/tmasiaserv-kit.zip"

if curl -fsSL "$SUM_URL" -o "$TMP_DIR/SHA256SUMS.txt" 2>/dev/null; then
  echo "Verifying SHA-256 checksum..."
  EXPECTED="$(grep -E '^[0-9a-fA-F]{64}[[:space:]]+\*?tmasiaserv-kit\.zip$' "$TMP_DIR/SHA256SUMS.txt" | awk '{print tolower($1)}' | head -n 1 || true)"
  if [ -z "$EXPECTED" ]; then
    echo "ERROR: SHA256SUMS.txt does not contain a valid SHA-256 entry for tmasiaserv-kit.zip." >&2
    exit 1
  fi
  if command -v sha256sum >/dev/null 2>&1; then
    ACTUAL="$(sha256sum "$TMP_DIR/tmasiaserv-kit.zip" | awk '{print tolower($1)}')"
  elif command -v shasum >/dev/null 2>&1; then
    ACTUAL="$(shasum -a 256 "$TMP_DIR/tmasiaserv-kit.zip" | awk '{print tolower($1)}')"
  else
    echo "ERROR: Neither sha256sum nor shasum is installed." >&2
    exit 1
  fi
  if [ "$ACTUAL" != "$EXPECTED" ]; then
    echo "ERROR: SHA-256 mismatch! Expected $EXPECTED, got $ACTUAL." >&2
    exit 1
  fi
  echo "SHA-256 checksum verified."
elif [ "$ALLOW_UNVERIFIED" -eq 1 ]; then
  echo "WARNING: SHA256SUMS.txt not found; continuing because --allow-unverified was specified." >&2
else
  echo "ERROR: SHA256SUMS.txt could not be downloaded. Refusing unverified update (pass --allow-unverified to override)." >&2
  exit 1
fi

python3 - "$TMP_DIR/tmasiaserv-kit.zip" "$TMP_DIR/unpacked" <<'PY'
import os, stat, sys, zipfile
zip_path, dest = sys.argv[1], os.path.realpath(sys.argv[2])
os.makedirs(dest, exist_ok=True)
with zipfile.ZipFile(zip_path, "r") as zf:
    for info in zf.infolist():
        name = info.filename
        if name.startswith("/") or name.startswith("\\") or ".." in name.replace("\\", "/").split("/"):
            raise SystemExit(f"Unsafe path in archive: {name}")
        if stat.S_ISLNK(info.external_attr >> 16):
            raise SystemExit(f"Symlink not allowed in archive: {name}")
        target = os.path.realpath(os.path.join(dest, name))
        if target != dest and not target.startswith(dest + os.sep):
            raise SystemExit(f"Path escapes destination: {name}")
        if info.is_dir():
            os.makedirs(target, exist_ok=True)
        else:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with zf.open(info, "r") as src, open(target, "wb") as dst:
                dst.write(src.read())
PY

SRC="$TMP_DIR/unpacked"
if [ -d "$SRC/tmasiaserv-kit" ]; then
  SRC="$SRC/tmasiaserv-kit"
fi

install_atomic() {
  local src="$1" dst="$2"
  mkdir -p "$(dirname "$dst")"
  cp "$src" "${dst}.new"
  mv -f "${dst}.new" "$dst"
}

install_atomic "$SRC/agent/tmasiaserv_agent.py" "$KIT_DIR/agent/tmasiaserv_agent.py"
install_atomic "$SRC/agent/tmasiaserv_listener.py" "$KIT_DIR/agent/tmasiaserv_listener.py"
install_atomic "$SRC/agent/tmasiaserv_chat.py" "$KIT_DIR/agent/tmasiaserv_chat.py"
[ -f "$SRC/agent/tmasiaserv_files.py" ] && install_atomic "$SRC/agent/tmasiaserv_files.py" "$KIT_DIR/agent/tmasiaserv_files.py"
[ -f "$SRC/agent/modes_spec.json" ] && install_atomic "$SRC/agent/modes_spec.json" "$KIT_DIR/agent/modes_spec.json"
[ -f "$SRC/agent/agent.example.json" ] && install_atomic "$SRC/agent/agent.example.json" "$KIT_DIR/agent/agent.example.json"
# setup.sh and the unit template (v5.5). update.sh / update.ps1 are NOT replaced by themselves: they are tiny, and a
# running script that swaps its own file is the one thing an updater should not do. Re-download the kit to get a new updater.
[ -f "$SRC/scripts/setup.sh" ] && install_atomic "$SRC/scripts/setup.sh" "$KIT_DIR/scripts/setup.sh"
[ -f "$SRC/templates/tmasiaserv@.service" ] && install_atomic "$SRC/templates/tmasiaserv@.service" "$KIT_DIR/templates/tmasiaserv@.service"
if [ -d "$SRC/modes" ]; then
  mkdir -p "$KIT_DIR/modes"
  for f in "$SRC/modes/"*; do
    [ -f "$f" ] && install_atomic "$f" "$KIT_DIR/modes/$(basename "$f")"
  done
fi

echo "Updated tmasiaserv-kit in $KIT_DIR (configs/, agent.json, and data folders were NOT modified)."
echo "Apply it with: sudo bash scripts/setup.sh <name>   (re-checks permissions, the unit and sudoers, then restarts the agent)"
echo "or just restart: sudo systemctl restart tmasiaserv@<name>"

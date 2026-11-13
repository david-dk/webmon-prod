#!/usr/bin/env bash
#
# install.sh - first-time setup of webmon as a background service.
#
#   ./install.sh                     set up / repair: venv, browser, .env, service
#   ./install.sh --migrate-from-dev  also copy the dev instance's sites, keywords,
#                                    history and screenshots into prod (once)
#   ./install.sh --tidy              also move old webmon copies/backups in your
#                                    home folder into ~/webmon-archive/
#
# Safe to re-run. Run as your normal user (not root); it asks for sudo only to
# install the systemd service.
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"
VENV="$DIR/.venv"
SERVICE=webmon
UNIT="/etc/systemd/system/$SERVICE.service"
TS="$(date +%Y%m%d-%H%M%S)"

MIGRATE=0; TIDY=0
for a in "$@"; do
  case "$a" in
    --migrate-from-dev) MIGRATE=1 ;;
    --tidy) TIDY=1 ;;
    -h|--help) sed -n '3,12p' "$0"; exit 0 ;;
    *) echo "unknown option: $a" >&2; exit 1 ;;
  esac
done

c_grn=$'\e[32m'; c_yel=$'\e[33m'; c_red=$'\e[31m'; c_off=$'\e[0m'
say(){ echo "${c_grn}==>${c_off} $*"; }
warn(){ echo "${c_yel}!!${c_off} $*"; }
die(){ echo "${c_red}ERROR:${c_off} $*" >&2; exit 1; }

[ "$(id -u)" -ne 0 ] || [ "${WEBMON_ALLOW_ROOT:-0}" = 1 ] || die "run as your normal user, not root (it will sudo when needed)"
command -v python3 >/dev/null || die "python3 not found"
[ -f "$DIR/webmon_gui.py" ] || die "webmon_gui.py not found in $DIR"

# ---- 1. settings (.env) ------------------------------------------------------
if [ ! -f "$DIR/.env" ]; then
  cp "$DIR/.env.example" "$DIR/.env"
  say "created .env from .env.example (prod, port 5000)"
else
  say "keeping existing .env"
fi
# shellcheck disable=SC1091
set -a; . "$DIR/.env"; set +a
PORT="${WEBMON_PORT:-5000}"
exp(){ echo "${1/#\~/$HOME}"; }
CFG="$(exp "${WEBMON_CONFIG:-~/webmon_gui_config.json}")"
STATE="$(exp "${WEBMON_STATE:-~/webmon_gui_state.json}")"
SNAPS="$(exp "${WEBMON_SNAPSHOTS:-~/webmon_snapshots}")"

# ---- 2. python environment + headless browser --------------------------------
if [ ! -x "$VENV/bin/python3" ]; then
  say "creating Python environment in .venv"
  python3 -m venv "$VENV" || die "python3 -m venv failed. Run: sudo apt install python3-venv"
fi
say "installing Python packages"
"$VENV/bin/pip" install -q --upgrade pip
"$VENV/bin/pip" install -q -r "$DIR/requirements.txt"
say "installing headless Chromium (skips if already present)"
"$VENV/bin/python3" -m playwright install chromium >/dev/null \
  || warn "playwright browser install failed; pages will fall back to plain fetch"

# ---- 3. stop anything already running webmon ---------------------------------
# Old prod and dev were started by hand (nohup) and nothing restarts them, so
# stopping the processes is enough. The service is stopped too on a re-run.
if systemctl is-active --quiet "$SERVICE" 2>/dev/null; then
  say "stopping existing $SERVICE service"
  sudo systemctl stop "$SERVICE"
fi
PIDS="$(pgrep -f 'webmon_gui\.py' || true)"
if [ -n "$PIDS" ]; then
  say "stopping hand-started webmon processes:"
  pgrep -af 'webmon_gui\.py' | sed 's/^/      /'
  # shellcheck disable=SC2086
  kill $PIDS 2>/dev/null || true
  sleep 2
  PIDS="$(pgrep -f 'webmon_gui\.py' || true)"
  # shellcheck disable=SC2086
  [ -z "$PIDS" ] || { warn "still running, forcing"; kill -9 $PIDS 2>/dev/null || true; sleep 1; }
fi

# ---- 4. migrate dev data into prod (optional, once) --------------------------
if [ "$MIGRATE" -eq 1 ]; then
  DEV_CFG="$HOME/webmon_gui_dev_config.json"
  DEV_STATE="$HOME/webmon_gui_dev_state.json"
  DEV_SNAPS="$HOME/webmon_snapshots_dev"
  [ -f "$DEV_CFG" ] || die "no dev config at $DEV_CFG, nothing to migrate"
  say "migrating dev data into prod (old prod files get a .bak-$TS backup)"
  for f in "$CFG" "$STATE" "$SNAPS"; do
    [ -e "$f" ] && mv "$f" "$f.bak-$TS" && echo "      backed up $f -> $f.bak-$TS"
  done
  cp "$DEV_CFG" "$CFG"
  [ -f "$DEV_STATE" ] && cp "$DEV_STATE" "$STATE"
  if [ -d "$DEV_SNAPS" ]; then cp -a "$DEV_SNAPS" "$SNAPS"; else mkdir -p "$SNAPS"; fi
  echo "      copied: $(basename "$DEV_CFG"), $(basename "$DEV_STATE"), $(basename "$DEV_SNAPS")/"
  echo "      dev's own files are left in place untouched"
fi

# ---- 5. systemd service ------------------------------------------------------
say "installing systemd service ($UNIT)"
TMP="$(mktemp)"
cat > "$TMP" <<EOF
[Unit]
Description=DKrypt webmon (dark web page monitor)
Wants=network-online.target tor@default.service
After=network-online.target tor@default.service

[Service]
Type=simple
User=$(id -un)
WorkingDirectory=$DIR
EnvironmentFile=-$DIR/.env
Environment=PYTHONUNBUFFERED=1
ExecStart=$VENV/bin/python3 $DIR/webmon_gui.py
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
sudo install -m 644 "$TMP" "$UNIT"
rm -f "$TMP"
sudo systemctl daemon-reload
sudo systemctl enable --now "$SERVICE" >/dev/null 2>&1
sudo systemctl restart "$SERVICE"

# ---- 6. confirm it's serving -------------------------------------------------
say "waiting for webmon on :$PORT"
UP=""
for _ in $(seq 1 40); do
  if UP="$(curl -fs "http://localhost:$PORT/api/version" 2>/dev/null)"; then break; fi
  UP=""; sleep 1
done
[ -n "$UP" ] || die "webmon didn't come up on :$PORT. Check: journalctl -u $SERVICE -n 50"
say "webmon is up on :$PORT -> $UP"

# ---- 7. tidy old copies (optional) ------------------------------------------
if [ "$TIDY" -eq 1 ]; then
  ARCH="$HOME/webmon-archive"
  mkdir -p "$ARCH"
  say "moving old webmon copies into $ARCH"
  shopt -s nullglob
  for p in "$HOME"/webmon_backup "$HOME"/webmon-dev-backup-*.tar.gz "$HOME"/webmon-dev.bak.* \
           "$HOME"/webmon.old.* "$HOME"/webmon_v2-docker-final* "$HOME"/webmon_gui_*.json.old \
           "$HOME"/webmon_snapshots.old "$HOME"/webmon-dev \
           "$HOME"/webmon_gui_dev_config.json "$HOME"/webmon_gui_dev_state.json \
           "$HOME"/webmon_snapshots_dev "$HOME"/myconfig.json \
           "$HOME"/webmon_gui_*.bak-* "$HOME"/webmon_snapshots.bak-*; do
    [ -e "$p" ] || continue
    [ "$p" = "$DIR" ] && continue
    mv "$p" "$ARCH/" && echo "      $(basename "$p")"
  done
  shopt -u nullglob
  echo "      ~/webmon-venv was left alone (the old version needs it to run)."
  echo "      Once you're happy with this version: rm -rf ~/webmon-venv ~/webmon-archive"
fi

echo
echo "${c_grn}Done.${c_off}  UI: http://$(hostname -I 2>/dev/null | awk '{print $1}'):$PORT"
echo "  status:  systemctl status $SERVICE"
echo "  logs:    journalctl -u $SERVICE -f"
echo "  update:  cd $DIR && ./update.sh"

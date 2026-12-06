#!/usr/bin/env bash
#
# update.sh - pull the latest webmon from GitHub and restart the service.
#
#   ./update.sh            update to the latest version of the branch you're on
#                          (main normally; from a tag, goes back to main)
#   ./update.sh v1.2       switch to a tag or branch (also how you roll back)
#
# Your sites, keywords, history and screenshots live outside this folder, and
# .env is not tracked by git, so an update never touches them.
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"
VENV="$DIR/.venv"
SERVICE=webmon
TARGET="${1:-}"

c_grn=$'\e[32m'; c_red=$'\e[31m'; c_off=$'\e[0m'
say(){ echo "${c_grn}==>${c_off} $*"; }
die(){ echo "${c_red}ERROR:${c_off} $*" >&2; exit 1; }

[ -x "$VENV/bin/python3" ] || die "not installed yet. Run ./install.sh first"
[ -z "$(git status --porcelain --untracked-files=no)" ] \
  || die "local edits to tracked files. See: git status  (git stash to set them aside)"

# shellcheck disable=SC1091
[ -f .env ] && { set -a; . ./.env; set +a; }
PORT="${WEBMON_PORT:-5000}"
OLD="$(curl -fs "http://localhost:$PORT/api/version" 2>/dev/null || echo '(not running)')"
REQ_BEFORE="$(sha1sum requirements.txt 2>/dev/null | cut -d" " -f1)"

say "fetching from GitHub"
git fetch --tags --quiet origin
if [ -n "$TARGET" ]; then
  git checkout --quiet "$TARGET"
  # a branch: bring it up to date too
  if git symbolic-ref -q HEAD >/dev/null; then git pull --ff-only --quiet origin "$TARGET"; fi
else
  BRANCH="$(git symbolic-ref --short -q HEAD || echo main)"
  git checkout --quiet "$BRANCH"
  git pull --ff-only --quiet origin "$BRANCH"
fi
say "now at $(git log -1 --format='%h %s')"

say "checking the new code is valid Python"
"$VENV/bin/python3" -c "import ast,sys; ast.parse(open('webmon_gui.py').read())" \
  || die "webmon_gui.py doesn't parse. Service NOT restarted. Roll back: ./update.sh <previous tag>"
# 2.5.0+: the code lives in the webmon/ package. Compile every file and load
# it once, so a broken module stops here instead of after the restart.
# (Skipped when rolling back to a version from before the package existed.)
if [ -f webmon/__init__.py ]; then
  "$VENV/bin/python3" -m compileall -q webmon_gui.py webmon >/dev/null \
    || die "the new code doesn't compile. Service NOT restarted. Roll back: ./update.sh <previous tag>"
  "$VENV/bin/python3" -c "import webmon.web" \
    || die "the new code doesn't load. Service NOT restarted. Roll back: ./update.sh <previous tag>"
fi

if [ -f requirements.txt ] && [ "$(sha1sum requirements.txt | cut -d" " -f1)" != "$REQ_BEFORE" ]; then
  say "requirements changed, installing"
  "$VENV/bin/pip" install -q -r requirements.txt
fi

say "restarting service"
sudo systemctl restart "$SERVICE"
NEW=""
for _ in $(seq 1 40); do
  if NEW="$(curl -fs "http://localhost:$PORT/api/version" 2>/dev/null)"; then break; fi
  NEW=""; sleep 1
done
[ -n "$NEW" ] || die "webmon didn't come back on :$PORT. Check: journalctl -u $SERVICE -n 50"
say "updated: $OLD -> $NEW"

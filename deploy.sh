#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

UNITS=(newsbot-poller.service newsbot-dispatcher.service newsbot-api.service)
SYSTEMD_FILES=("${UNITS[@]}" newsbot-claude-update.service newsbot-claude-update.timer)

die() { echo "error: $*" >&2; exit 1; }
step() { echo; echo "==> $*"; }

USER_NAME="$(id -un)"
SUDO=sudo
if [ "$(id -u)" -eq 0 ]; then
  [ "${ALLOW_ROOT:-0}" = 1 ] || die "run as the service user without sudo (./deploy.sh calls sudo itself). In a container with no service user: ALLOW_ROOT=1 ./deploy.sh"
  SUDO=
fi

step "Checking host and .env"
command -v systemctl >/dev/null || die "systemd is required"
command -v uv >/dev/null || die "uv is not on PATH"
command -v docker >/dev/null || die "docker is not on PATH"
CLAUDE_BIN="$(command -v claude || true)"
[[ "$CLAUDE_BIN" == /* && -x "$CLAUDE_BIN" ]] || die "claude CLI not found for $USER_NAME (https://claude.ai/install.sh)"
[ -f .env ] || die ".env missing: cp .env.example .env and fill it in"
if grep -qE '^ANTHROPIC_(API_KEY|AUTH_TOKEN)=' .env; then
  die ".env sets ANTHROPIC_API_KEY/ANTHROPIC_AUTH_TOKEN: rename it to NEWSBOT_API_KEY, or chat answers bill to the API"
fi
grep -qE '^NEWSBOT_API_KEY=.+' .env || die ".env has no NEWSBOT_API_KEY"
grep -qE '^ALLOWED_CHAT_ID=.+' .env || die ".env has no ALLOWED_CHAT_ID (the dispatcher refuses to start without it)"
if grep -q 'bolt://neo4j:7687' .env; then
  die ".env has the compose-era NEO4J_URI=bolt://neo4j:7687: change it to bolt://localhost:7687"
fi

step "Checking system files rendered from deploy/"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
USER_ESC=$(printf '%s' "$USER_NAME" | sed 's/[\\&|]/\\&/g')
ROOT_ESC=$(printf '%s' "$ROOT" | sed 's/[\\&|]/\\&/g')
BIN_ESC=$(printf '%s' "$CLAUDE_BIN" | sed 's/[\\&|]/\\&/g')
FILES=()
for name in "${SYSTEMD_FILES[@]}" newsbot-ops; do
  sed -e "s|@USER@|$USER_ESC|g" -e "s|@ROOT@|$ROOT_ESC|g" -e "s|@CLAUDE_BIN@|$BIN_ESC|g" \
    "deploy/$name" > "$TMP/$name"
done
for name in "${SYSTEMD_FILES[@]}"; do
  FILES+=("$name /etc/systemd/system/$name 644")
done
printf '%s ALL=(root) NOPASSWD: /usr/local/sbin/newsbot-ops\n' "$USER_NAME" > "$TMP/sudoers"
FILES+=("newsbot-ops /usr/local/sbin/newsbot-ops 755" "sudoers /etc/sudoers.d/newsbot 440")

CHANGED=()
for entry in "${FILES[@]}"; do
  read -r name target mode <<<"$entry"
  if ! $SUDO cmp -s "$TMP/$name" "$target"; then
    $SUDO diff -uN "$target" "$TMP/$name" || true
    CHANGED+=("$entry")
  fi
done

if [ ${#CHANGED[@]} -gt 0 ]; then
  echo
  echo "The files above run as root or as $USER_NAME and live outside the repo. Review the diff."
  [ -t 0 ] || die "system files changed: re-run ./deploy.sh in a terminal to approve them"
  read -r -p "Install them? [y/N] " answer
  [ "$answer" = y ] || die "not installed, nothing changed"
  bash -n "$TMP/newsbot-ops"
  $SUDO visudo -cqf "$TMP/sudoers"
  for entry in "${CHANGED[@]}"; do
    read -r name target mode <<<"$entry"
    $SUDO install -m "$mode" -o root -g root "$TMP/$name" "$target"
    echo "installed $target"
  done
  $SUDO systemctl daemon-reload
else
  echo "up to date"
fi
$SUDO systemctl enable --quiet "${UNITS[@]}"
$SUDO systemctl enable --quiet --now newsbot-claude-update.timer

step "Syncing .venv"
uv sync

step "Starting neo4j"
$SUDO docker compose up -d

step "Migrating legacy conversation files"
.venv/bin/python -m newsparser.scripts.migrate_conversations

step "Restarting services"
$SUDO systemctl restart "${UNITS[@]}"
for unit in "${UNITS[@]}"; do
  printf '%-28s %s\n' "$unit" "$(systemctl is-active "$unit" || true)"
done

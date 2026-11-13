#!/usr/bin/env bash
# Restores files saved by deploy.sh and restarts the services. Run on the Mac:
#   pi/rollback.sh backup-YYYYMMDD-HHMMSS
set -euo pipefail

BACKUP="${1:?usage: pi/rollback.sh backup-YYYYMMDD-HHMMSS}"
HOST="${PI_HOST:-username@raspberry.local}"
KEY="${PI_KEY:-$HOME/.ssh/example_ssh_key}"

[[ "$BACKUP" =~ ^backup-[0-9]{8}-[0-9]{6}$ ]] || { echo "invalid backup name"; exit 2; }

ssh -i "$KEY" -o IdentitiesOnly=yes -o ConnectTimeout=10 "$HOST" "set -e
  B=~/surveillance/$BACKUP; test -d \$B
  cp -p \$B/archive/*.py ~/surveillance/archive/
  if [ -f \$B/archive/settings.toml ]; then cp -p \$B/archive/settings.toml ~/surveillance/archive/; else rm -f ~/surveillance/archive/settings.toml; fi
  cp -p \$B/webhook/app.py ~/surveillance/webhook/
  sudo systemctl restart surveillance-archiver surveillance-webhook surveillance-viewer
  sleep 8
  systemctl is-active surveillance-archiver surveillance-webhook surveillance-viewer | tr '\n' ' '; echo
  echo restored from \$B"

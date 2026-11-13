#!/usr/bin/env bash
# Deploys the archive/webhook code from this repo to the Pi. Run on the Mac:
#   pi/deploy.sh            check, back up, test on real segments, install, restart, verify
#   pi/deploy.sh --check    preflight and real-segment test only, changes nothing
# Needs passwordless sudo for alik on the Pi (temporary /etc/sudoers.d/90-alik-agent).
# An existing ~/surveillance/archive/settings.toml on the Pi is never overwritten.
set -euo pipefail

HOST="${PI_HOST:-username@raspberry.local}"
KEY="${PI_KEY:-$HOME/.ssh/example_ssh_key}"
SSH=(ssh -i "$KEY" -o IdentitiesOnly=yes -o ConnectTimeout=10 "$HOST")
SCP=(scp -q -i "$KEY" -o IdentitiesOnly=yes -o ConnectTimeout=10)
REPO="$(cd "$(dirname "$0")" && pwd)"
STAMP="$(date +%Y%m%d-%H%M%S)"
STAGE="/tmp/deploy-$STAMP"
CHECK_ONLY="${1:-}"

FILES=(
  surveillance/archive/events.py
  surveillance/archive/archiver.py
  surveillance/archive/viewer.py
  surveillance/archive/settings.toml
  surveillance/archive/check_motion.py
  surveillance/webhook/app.py
)
SERVICES=(surveillance-archiver surveillance-webhook surveillance-viewer)

step() { printf '\n== %s\n' "$*"; }

step "1/6 Preflight on $HOST"
"${SSH[@]}" 'set -e
  echo "host: $(hostname), up: $(uptime -p)"
  sudo -n true 2>/dev/null && echo "sudo: passwordless OK" || { echo "sudo: PASSWORD REQUIRED - re-enable 90-alik-agent first"; exit 3; }
  ~/surveillance/webhook/.venv/bin/python -c "import sys, tomllib; print(\"webhook venv python\", sys.version.split()[0], \"has tomllib\")"
  /usr/bin/python3 -c "import sys, tomllib; print(\"system python\", sys.version.split()[0], \"has tomllib\")"
  df -h /mnt/camera-storage /run | tail -2
  systemctl is-active surveillance-recorder surveillance-webhook surveillance-archiver surveillance-viewer ngrok | tr "\n" " "; echo'

step "2/6 Copy files to $STAGE and compile"
"${SSH[@]}" "mkdir -p $STAGE/archive $STAGE/webhook"
"${SCP[@]}" "${FILES[@]/#/$REPO/}" "$HOST:$STAGE/"
"${SSH[@]}" "set -e; cd $STAGE
  mv events.py archiver.py viewer.py settings.toml check_motion.py archive/; mv app.py webhook/
  /usr/bin/python3 -m py_compile archive/events.py archive/archiver.py archive/check_motion.py
  ~/surveillance/webhook/.venv/bin/python -m py_compile archive/events.py archive/viewer.py webhook/app.py
  rm -rf archive/__pycache__ webhook/__pycache__
  echo compiled OK"

step "3/6 Test motion check on the real RAM segments (from $STAGE, live code untouched)"
"${SSH[@]}" "cd $STAGE/archive && /usr/bin/python3 check_motion.py 6"

if [[ "$CHECK_ONLY" == "--check" ]]; then
  "${SSH[@]}" "rm -rf $STAGE"
  step "Check only: nothing installed."
  exit 0
fi

step "4/6 Back up current files to ~/surveillance/backup-$STAMP"
"${SSH[@]}" "set -e; B=~/surveillance/backup-$STAMP; mkdir -p \$B/archive \$B/webhook
  cp -p ~/surveillance/archive/events.py ~/surveillance/archive/archiver.py ~/surveillance/archive/viewer.py \$B/archive/
  [ -f ~/surveillance/archive/settings.toml ] && cp -p ~/surveillance/archive/settings.toml \$B/archive/ || true
  cp -p ~/surveillance/webhook/app.py \$B/webhook/
  echo \$B; ls -R \$B | tail -n +2"

step "5/6 Install and restart ${SERVICES[*]}"
"${SSH[@]}" "set -e; cd $STAGE
  cp archive/events.py archive/archiver.py archive/viewer.py archive/check_motion.py ~/surveillance/archive/
  if [ -f ~/surveillance/archive/settings.toml ]; then echo 'settings.toml exists on the Pi, kept as is'; else cp archive/settings.toml ~/surveillance/archive/; echo 'settings.toml installed'; fi
  cp webhook/app.py ~/surveillance/webhook/
  sudo install -d -o alik -g alik -m 755 /mnt/camera-storage/motion-log
  sudo systemctl restart ${SERVICES[*]}
  rm -rf $STAGE"

step "6/6 Verify"
sleep 12
"${SSH[@]}" 'set -e
  systemctl is-active surveillance-recorder surveillance-webhook surveillance-archiver surveillance-viewer ngrok | tr "\n" " "; echo
  echo "webhook /health: $(curl -s -o /dev/null -w %{http_code} http://127.0.0.1:5001/health)"
  echo "viewer /login:   $(curl -s -o /dev/null -w %{http_code} http://127.0.0.1:8080/login)"
  echo "--- archiver log"; journalctl -u surveillance-archiver --since "-1 min" --no-pager -o cat | tail -8
  echo "--- webhook log";  journalctl -u surveillance-webhook --since "-1 min" --no-pager -o cat | tail -4
  ls /mnt/camera-storage/motion-log/ 2>/dev/null | tail -2'

step "Done. Roll back with: pi/rollback.sh backup-$STAMP"

#!/usr/bin/env bash
# Update the board on the Pi: pull, update the venv when requirements.txt changed, refresh
# the installed systemd unit when departure-board.service changed, restart, show the log.
# Run on the Pi (./update_on_pi.sh in the repo); deploy.sh runs it from your computer.
set -euo pipefail

# Everything runs inside main, so bash has read the whole file before `git pull` can
# replace it.
main() {
REPO_DIR="$(cd "$(dirname "$0")" && pwd)"
SERVICE="departure-board.service"
UNIT="/etc/systemd/system/$SERVICE"
cd "$REPO_DIR"

before=$(git rev-parse HEAD)
git pull --ff-only --quiet
after=$(git rev-parse HEAD)
if [[ "$before" == "$after" ]]; then
  echo "Code already up to date ($(git log -1 --format='%h %s'))."
else
  git --no-pager log --oneline "$before..$after"
  if ! git diff --quiet "$before" "$after" -- requirements.txt; then
    echo "requirements.txt changed: updating the venv"
    .venv/bin/pip install --quiet -r requirements.txt --upgrade
  fi
fi

# install_on_pi.sh copies the unit into /etc (with paths for this user), so a pull alone
# does not change it. A symlinked unit is always current.
if [[ -L "$UNIT" ]]; then
  :
else
  want=$(sed -e "s|/home/mk/departure-board|$REPO_DIR|g" \
             -e "s|^User=mk$|User=$(id -un)|" -e "s|^Group=mk$|Group=$(id -gn)|" "$SERVICE")
  if [[ "$(cat "$UNIT" 2>/dev/null)" != "$want" ]]; then
    echo "The installed $UNIT differs from the repo (< installed, > repo):"
    diff <(cat "$UNIT" 2>/dev/null) <(printf '%s\n' "$want") || true
    answer=y
    if [[ -t 0 ]]; then
      read -r -p "Install the repo version? [Y/n] " answer
    fi
    if [[ "$answer" != [nN]* ]]; then
      printf '%s\n' "$want" | sudo tee "$UNIT" >/dev/null
      echo "Unit updated."
    fi
  fi
fi

sudo systemctl daemon-reload
started=$(date '+%Y-%m-%d %H:%M:%S')
sudo systemctl restart "$SERVICE"
sleep 4
if systemctl is-active --quiet "$SERVICE"; then
  echo "Service running. Log since restart:"
  sudo journalctl -u "$SERVICE" --since "$started" --no-pager -o cat | tail -n 15
else
  echo "Service is NOT running. Last log lines:" >&2
  sudo journalctl -u "$SERVICE" -n 40 --no-pager -o cat >&2
  exit 1
fi
}

main "$@"
exit

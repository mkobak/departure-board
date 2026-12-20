#!/usr/bin/env bash
# Deploy from your computer: copy the git-ignored locations.json to the Pi, then pull and
# restart there (update_on_pi.sh). The Pi pulls from GitHub, so push your commits first.
#
# The Pi's address comes from PI_HOST (environment, or a PI_HOST= line in .env next to
# this script), e.g. PI_HOST=pi@raspberrypi.local. PI_DIR is the repo on the Pi
# (default: departure-board in the home directory).
set -euo pipefail
cd "$(dirname "$0")"

if [[ -z "${PI_HOST:-}" && -f .env ]]; then
  PI_HOST=$(sed -n 's/^PI_HOST=//p' .env | tail -n 1 | tr -d "\"'")
fi
if [[ -z "${PI_HOST:-}" ]]; then
  echo "Set PI_HOST (e.g. PI_HOST=pi@raspberrypi.local in .env)." >&2
  exit 1
fi
PI_DIR="${PI_DIR:-departure-board}"

# The Pi gets what is on GitHub: point out work that would not arrive.
if [[ -n "$(git status --porcelain --untracked-files=no)" ]]; then
  echo "Note: uncommitted changes are not deployed."
fi
git fetch --quiet || echo "Note: could not reach the git remote to check for unpushed commits."
if [[ -n "$(git log --oneline '@{u}..HEAD' 2>/dev/null)" ]]; then
  echo "Unpushed commits (the Pi will not get them):"
  git --no-pager log --oneline '@{u}..HEAD'
  read -r -p "Deploy anyway? [y/N] " answer
  [[ "$answer" == [yY]* ]] || exit 1
fi

if [[ -f locations.json ]]; then
  scp -q locations.json "$PI_HOST:$PI_DIR/locations.json"
  echo "Copied locations.json"
fi
# (the first time, update_on_pi.sh itself only arrives with the pull)
ssh -t "$PI_HOST" "cd '$PI_DIR' && { [ -x update_on_pi.sh ] || git pull --ff-only --quiet; } && ./update_on_pi.sh"

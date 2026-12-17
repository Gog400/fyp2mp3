#!/usr/bin/env bash
# Run fyp2mp3 without installing. Auto-uses ./.venv if present; override with FYP2MP3_VENV.
#
# NOTE: we exec "$VENV/bin/python" DIRECTLY instead of `source activate` +
# `python3`: the activate script hardcodes the venv's ORIGINAL directory into
# PATH, so after the repo was moved/recreated, activate prepends a dead path
# and `python3` silently resolved to /usr/bin/python3 — which imports the OLD
# system yt-dlp from /usr/lib/python3/dist-packages (missing the challenge
# solver) and every download died with "The page needs to be reloaded".
# Executing the venv interpreter by path always loads the venv's site-packages.
set -euo pipefail
cd "$(dirname "$0")"
VENV="${FYP2MP3_VENV:-$PWD/.venv}"
PY="$VENV/bin/python"
if [ ! -x "$PY" ]; then
  # No venv (or broken one): fall back to whatever python3 is on PATH, but
  # health checks in the CLI will warn if its yt-dlp is stale/mismatched.
  PY="python3"
fi
PYTHONPATH="$(pwd)/src:${PYTHONPATH:-}" exec "$PY" -m fyp2mp3.cli "$@"

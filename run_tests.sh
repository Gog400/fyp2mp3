#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

# Prefer the project venv so the tests run against the same yt-dlp as `fyp2mp3.sh`.
if [ -f ".venv/bin/python3" ]; then
  PY=".venv/bin/python3"
else
  PY="python3"
fi

# --- end-to-end tests --------------------------------------------------------
# The E2E suite (tests/test_e2e.py) hits REAL YouTube and takes minutes; it is
# skipped by default. Enable with --e2e (or FYP2MP3_E2E=1):
#   ./run_tests.sh --e2e            # unit + end-to-end
#   ./run_tests.sh --e2e-only      # end-to-end only
E2E_ARGS=()
MODE="${1:-}"
shift_args=("${@:-}")
if [ "${NO_REPORT:-}" = "" ]; then :; fi
case "${MODE}" in
  --e2e)
    E2E_ARGS=(tests/)
    export FYP2MP3_E2E=1
    ;;
  --e2e-only)
    E2E_ARGS=(tests/test_e2e.py)
    export FYP2MP3_E2E=1
    ;;
  --live|--no-live)
    # Toggle the live on-screen progress reporter (see the note below the
    # loop: the flag is consumed as a mode, then re-added to the pytest args).
    E2E_ARGS=(tests/ --ignore=tests/test_e2e.py)
    ;;
  *)
    # Default: unit tests only (test_e2e.py self-skips without FYP2MP3_E2E=1,
    # but excluding it keeps collection fast and the report free of SKIPPED rows).
    E2E_ARGS=(tests/ --ignore=tests/test_e2e.py)
    ;;
esac
# Consume the mode arg so it isn't forwarded to pytest.
EXTRA_ARGS=()
for a in "$@"; do
  if [ "${_seen_mode:-0}" = "1" ]; then EXTRA_ARGS+=("$a"); fi
  if [ "$a" = "${MODE}" ]; then _seen_mode=1; fi
done
# --live/--no-live are pass-through pytest flags, not run modes: forward them.
if [ "${MODE}" = "--live" ] || [ "${MODE}" = "--no-live" ]; then
  EXTRA_ARGS=("${MODE}" "${EXTRA_ARGS[@]}")
fi

# --- report location ---------------------------------------------------------
# The "latest" report lands in <repo>/tests/reports/test_report.md and
# timestamped copies are kept in <repo>/tests/reports/. Override either (or
# disable the report) via:
#   ./run_tests.sh --report-path /some/where/report.md
#   ./run_tests.sh --report-dir  /some/dir
#   ./run_tests.sh --no-report
REPORT_PATH_ARG="${REPORT_PATH:-}"
REPORT_DIR_ARG="${REPORT_DIR:-}"

REPORT_ARGS=()
if [ -n "$REPORT_PATH_ARG" ]; then
  REPORT_ARGS+=(--report-path "$REPORT_PATH_ARG")
fi
if [ -n "$REPORT_DIR_ARG" ]; then
  REPORT_ARGS+=(--report-dir "$REPORT_DIR_ARG")
fi
if [ -n "${NO_REPORT:-}" ]; then
  REPORT_ARGS+=(--no-report)
fi

"$PY" -m pytest "${E2E_ARGS[@]}" -q "${REPORT_ARGS[@]}" "${EXTRA_ARGS[@]}"

echo
echo "Test report: ./tests/reports/test_report.md (history in ./tests/reports/)"
echo "The run shows live progress (tests + timers); pass --no-live to hide it."
echo "Run with --e2e (or --e2e-only) to include the real-YouTube end-to-end suite."

# Keep the terminal window open after the run when launched interactively
# (e.g. by double-clicking or a launcher), so results don't flash away.
# Pass --no-pause (or run non-interactively / in CI) to exit immediately.
if [[ "${1:-}" != "--no-pause" ]] && [[ -t 0 ]]; then
    echo
    echo "Press Enter to close..."
    read -r _
fi
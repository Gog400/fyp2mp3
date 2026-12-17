#!/usr/bin/env bash
# Set up leak protection for this repo:
#   1. Point git at .githooks so the pre-commit leak guard runs automatically.
#   2. Install gitleaks (stronger scanner) if you want maximum coverage.
#
# Usage:
#   ./scripts/setup-secrets.sh            # enable the commit guard
#   ./scripts/setup-secrets.sh --gitleaks  # also install the gitleaks binary
set -euo pipefail
cd "$(dirname "$0")/.."

log() { printf '\033[1;34m%s\033[0m\n' "$*"; }

log "→ Enabling .githooks/pre-commit (leak guard on every commit)..."
git config core.hooksPath .githooks
chmod +x .githooks/pre-commit scripts/commit-guard.py
echo "  hooks → .githooks"

if [[ "${1:-}" == "--gitleaks" ]]; then
  if command -v gitleaks >/dev/null 2>&1; then
    log "→ gitleaks already installed."
  else
    log "→ Installing gitleaks (secrets scanner)..."
    if command -v go >/dev/null 2>&1; then
      GOFLAGS=-mod=mod go install github.com/gitleaks/gitleaks/v8@latest
    else
      echo "  'go' not found. Install gitleaks from https://gitleaks.io/ then run:"
      echo "  gitleaks git add-pre-commit -s .gitleaks.toml"
    fi
  fi
  echo "  (gitleaks rules live in .gitleaks.toml — already present)"
fi

log "← Done. Leak protection is active for new commits."
echo
echo "Self-test: stage an obviously-secret change and it should be blocked:"
echo "  echo 'myname@gmail.com' > /tmp/leak.txt && git add /tmp/leak.txt && git commit"
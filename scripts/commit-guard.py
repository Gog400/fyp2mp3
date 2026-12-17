#!/usr/bin/env python3
"""Staged-change leak guard for the fyp2mp3 repo.

Runs as a git pre-commit hook. Scans every *staged* diff hunk for content that
should never be committed to a public repository, and blocks the commit:
  - Real public IP addresses / private network/proxy endpoints
  - Personal e-mail addresses (real domains)
  - Absolute home/user paths that reveal a filesystem username
  - Embedded credentials: private keys, cookies, tokens, API keys, passwords
  - AWS / GCP credential blocks

Safe values are allow-listed by design (localhost, RFC1918 ranges, ``~/``
placeholders, ``noreply@``, ``example.com``...), so legitimate sample config
still commits fine.

Design: dependency-free (stdlib only) so it works on any machine with Python 3.
Severity is binary: if you break a rule, the commit is refused until you fix or
squash-stash the offending line.

For stronger scanning, install gitleaks (see SECURITY.md / setup-secrets.sh).
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

# --------------------------------------------------------------------------- #
# Allow-lists
# --------------------------------------------------------------------------- #
# IPs that are never a leak (loopback + private/RFC1918 + link-local + docs).
SAFE_IPS = {
    "127.0.0.1", "127.0.0.1:20170", "0.0.0.0", "::1",
    "10.", "10.0.0.0", "172.16.", "172.31.", "192.168.",
    "169.254.", "100.64.0.0", "192.0.2.", "198.51.100.", "203.0.113.",
}
# Generic / placeholder domains that never leak identity.
SAFE_EMAIL_DOMAINS = {
    "example.com", "example.org", "example.net", "users.noreply.github.com",
    "noreply.github.com", "localhost", "test", "fake", "domain.com",
}
# File-name basenames that are allowed to look like secrets (documentation).
ALLOWED_FILENAMES = {
    "config.example.yaml", "config.example.yml", ".gitignore",
    "commit-guard.py", "SECURITY.md", ".gitleaks.toml",
    ".gitattributes", "setup-secrets.sh",
}

# --------------------------------------------------------------------------- #
# Regexes (each returns the offending capture group or None)
# --------------------------------------------------------------------------- #
# Public / routable IPv4 (excludes the safe ranges checked separately).
PUBLIC_IP_RE = re.compile(r"\b(?:[0-9]{1,3}\.){3}[0-9]{1,3}\b")
# Email: local@domain (domain required). Punctuation like `@mail.ru` counts.
EMAIL_RE = re.compile(
    r"\b[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b"
)
# Absolute user paths that embed a username: /home/<name>, /Users/<name>, C:\Users\<name>
HOME_PATH_RE = re.compile(
    r"(?i)(?:^|[/\s=:(\['\"])(/home/[A-Za-z0-9_.-]+|/Users/[A-Za-z0-9_.-]+|C:\\Users\\[A-Za-z0-9_.-]+)(?=[/\s)\]\\.\\'\"]|$)"
)
# Private keys / certificates.
PRIVKEY_RE = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----|-----BEGIN CERTIFICATE-----")
# Credential assignments.
COOKIE_RE = re.compile(r"(?i)(cookies?_txt|set-cookie\s*:|NID=|HSID=|SSID=|SID=|__Secure-)")
TOKEN_RE = re.compile(r"(?i)((?:api[_-]?key|access[_-]?key|secret[_-]?key|auth[_-]?token|bearer[_-]?token|password|passwd)\s*[:=]\s*)(['\"]?[A-Za-z0-9_\-\.]{6,}['\"]?)")
AWS_RE = re.compile(r"AKIA[0-9A-Z]{16}|ASIA[0-9A-Z]{16}")
GHUB_RE = re.compile(r"(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36}")
SLACK_RE = re.compile(r"xox[baprs]-[0-9A-Za-z-]{10,}")
PROXY_AUTH_RE = re.compile(r"(?i)(?:socks|http)s?://[^/@\s]+:[^/@\s]+@")
# A config file that actually embeds a proxy route / cookie path with a real user.
# (catches things like socks5://username:pass@1.2.3.4:5678)
LEAKY_PROXY_RE = re.compile(r"socks[45]?://[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}:[0-9]{2,5}")

# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def is_safe_ip(ip: str) -> bool:
    """True if the IP is loopback/private/docs/placeholder."""
    lower = ip.lower()
    # Exact loopback always safe.
    if lower.startswith("127.") or lower in SAFE_IPS:
        return True
    try:
        parts = [int(x) for x in lower.split(":")[0].split(".")]
        if len(parts) == 4:
            a, b = parts[0], parts[1]
            return (
                a == 10
                or (a == 172 and 16 <= b <= 31)
                or (a == 192 and b == 168)
                or (a == 169 and b == 254)
                or a == 100 and b == 64
                or (a == 192 and b == 0 and parts[2] == 2)
                or (a == 198 and b in (51, 52))
                or (a == 203 and b == 0 and parts[2] == 113)
            )
    except (ValueError, IndexError):
        pass
    return False


def is_safe_email(domain: str) -> bool:
    d = domain.lower()
    return any(d == safe or d.endswith("." + safe) for safe in SAFE_EMAIL_DOMAINS)


def check_hunk(filename: str, text: str) -> list[str]:
    """Scan one file's staged content; return a list of violation messages."""
    issues: list[str] = []
    fname_lower = filename.lower()
    if Path(filename).name in ALLOWED_FILENAMES:
        return issues  # trusted docs / tooling

    # Private keys / certs.
    if PRIVKEY_RE.search(text):
        issues.append(f"  - contains a private key / certificate block")

    # AWS / GitHub / Slack / provider tokens.
    if AWS_RE.search(text):
        issues.append(f"  - looks like an AWS access key")
    if GHUB_RE.search(text):
        issues.append(f"  - looks like a GitHub personal access token")
    if SLACK_RE.search(text):
        issues.append(f"  - looks like a Slack token")
    if TOKEN_RE.search(text):
        issues.append(f"  - suspicious credential assignment (key/token/password=...)")

    # Proxy with embedded credentials.
    if PROXY_AUTH_RE.search(text):
        issues.append(f"  - proxy URL contains embedded credentials")

    # Cookies.
    if COOKIE_RE.search(text):
        if not (".yaml" in fname_lower or "example" in fname_lower or "README" in filename):
            issues.append(f"  - looks like live browser cookies")

    # Public / non-local IPs in proxy routes.
    for m in LEAKY_PROXY_RE.finditer(text):
        # extract the IP region
        ipmatch = re.search(r"[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}", m.group(0))
        if ipmatch and not is_safe_ip(ipmatch.group(0)):
            issues.append(f"  - proxy route targets a routable IP ({m.group(0)})")

    # Any standalone routable IP (config values, endpoints).
    for m in PUBLIC_IP_RE.finditer(text):
        if not is_safe_ip(m.group(0)):
            issues.append(f"  - routable IP address {m.group(0)}")

    # Personal e-mail addresses.
    for m in EMAIL_RE.finditer(text):
        domain = m.group(1)
        if not is_safe_email(domain):
            issues.append(f"  - e-mail address {m.group(0)}")

    # Absolute home paths exposing a username.
    for m in HOME_PATH_RE.finditer(text):
        issues.append(f"  - absolute user path {m.group(1)}")

    return issues


def main() -> int:
    # Gather staged diff against HEAD (or empty tree on first commit).
    diff_cmd = ["git", "diff", "--cached", "--no-color", "-U0"]
    proc = subprocess.run(diff_cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        print("commit-guard: could not run git diff --cached; skipping scan.")
        return 0

    violations: list[tuple[str, str]] = []
    current_file: str | None = None
    lines = proc.stdout.split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("+++ b/"):
            current_file = line[6:].rstrip()
        elif line.startswith("+++ /dev/null") or line.startswith("diff --git"):
            # binary / deleted - skip content scanning but keep filename
            pass
        i += 1

    # Simpler & robust: split per-file via the diff --git markers, then scan the
    # hunks belonging to each file.
    files_block: dict[str, str] = {}
    cur: str | None = None
    for line in proc.stdout.split("\n"):
        if line.startswith("diff --git "):
            # new file header follows the `+++ b/path`
            cur = None
        elif line.startswith("+++ b/"):
            cur = line[6:].rstrip()
            files_block.setdefault(cur, "")
        elif cur is not None and line.startswith(("+", " ")):
            # only added (+...) or context lines; skip minus/removed
            payload = line[1:] if line.startswith("+") else line
            files_block[cur] += payload + "\n"

    for fname, content in files_block.items():
        for msg in check_hunk(fname, content):
            violations.append((fname, msg))

    if violations:
        print("\n🚫 commit-guard blocked this commit — potential data leak(s):\n")
        for fname, msg in violations:
            print(f"  {fname}:")
            print(msg)
        print(
            "\nIf this is a false positive, fix the offending line, or use "
            "'git commit --no-verify' ONLY if you are certain the content is safe. "
            "Otherwise remove the secret and re-stage."
        )
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
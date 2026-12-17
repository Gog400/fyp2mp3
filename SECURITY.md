# Security & privacy policy

This repository is intended to be **public**. Every file is treated as
publishable. **Any personal or confidential data that is committed leaks
forever** (it stays in git history even if later removed).

## What must never be committed

- **Real IP addresses / network routes** (public or your private proxy endpoint).
  Only `127.0.0.1`/loopback and RFC1918-private ranges are shown as examples.
- **Browser cookies / sessions** (`cookies.txt`, `config.yaml`, live `NID=`/`SID=`).
- **Credentials**: API keys, tokens (GitHub `ghp_…`, AWS `AKIA…`, Slack `xox…`),
  passwords, private keys, `po_token` with a real value.
- **Personal identity**: your real e-mail address, absolute filesystem paths
  that reveal a username (`/home/<you>`, `/Users/<you>`, `C:\Users\<you>`).
  The `~/` placeholder and `config.example.yaml` sample values are fine.
- **Large third-party audio/video files** (copyright).

## What's already safely placeholdered

- Proxy: `socks5://127.0.0.1:20170` (loopback only)
- Cookies: `chromium:~/snap/chromium/common/chromium/Default` (generic `~`)
- PoToken: `null` / `None`

## Automated guards (use these)

The repo ships with a **pre-commit leak guard** that scans every staged change
and blocks a commit if it detects the patterns above. Enable it:

```bash
./scripts/setup-secrets.sh               # enable the built-in commit guard
./scripts/setup-secrets.sh --gitleaks    # + install the stronger gitleaks scanner
```

The guard is dependency-free (stdlib Python) and runs automatically on every
`git commit` once `core.hooksPath` is set. If it refuses a commit:
- Fix/remove the offending line and re-stage, **or**
- use `git commit --no-verify` **only if you are absolutely certain** the flagged
  content is a false positive.

For maximum coverage (recommended before publishing), also install
[gitleaks](https://gitleaks.io/) and run:

```bash
gitleaks detect                     # scan the whole working tree
gitleaks detect --no-git -s .       # scan raw files (impatient variant)
gitleaks git log --redact           # scan full history for already-leaked secrets
```

`.gitleaks.toml` extends gitleaks with cookies + proxy-credential rules.

## If you ever leak something

History is permanent unless rewritten. Remove it with a history rewrite and
force-push:

```bash
pip install git-filter-repo
git filter-repo --invert-paths --path <leaked-file>   # or use --replace-text
git filter-repo --replace-text <rectify.txt>           # scrub a string everywhere
```

Then rotate any affected credentials immediately — assume they are compromised.

## Review checklist before pushing

1. `gitleaks detect` / the commit guard pass.
2. `git status` and `git log --stat` show no stray config/cookies/output files.
3. `git config user.name` / `user.email` use a public (non-personal) identity
   if you care about that — see the git-author note in the README audit.
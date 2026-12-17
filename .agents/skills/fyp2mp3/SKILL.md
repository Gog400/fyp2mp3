---
name: fyp2mp3
description: Drive the fyp2mp3 CLI and graph UI to discover, download, retag and share music via YouTube's recommendation engine. Use when the user wants to find similar/new music, expand or scan their MP3 library, download tracks as MP3s, backfill metadata on existing files, inspect/search their music, build or share a recommendation graph session, or run the local graph UI — a replace-the-manual-YouTube-surfing workflow. Invoke with the `fyp2mp3` command, `./fyp2mp3.sh`, `fyp2mp3.cmd`, or `python -m fyp2mp3`.
---

# fyp2mp3 — music-library agent

`fyp2mp3` makes YouTube's recommendation engine work for the user: find music,
grow the library they own, retag it, and share the resulting catalog as small
JSON. Everything is local; the anti-bot plumbing exists only so requests succeed.

Read `references/commands.md` for the complete command and flag reference.
Below is how to actually drive it.

## Invoking

```sh
fyp2mp3 <command> [flags]        # console script (pip / pipx install)
./fyp2mp3.sh <command> [flags]   # macOS/Linux, no install (auto-uses ./.venv)
fyp2mp3.cmd <command> [flags]    # Windows, no install
python -m fyp2mp3 <command>      # module form
fyp2mp3 web                      # humans: server + graph UI in the browser
```

- Every command accepts `--json` for machine-readable output.
- `FYP2MP3_UX=false` disables the rich terminal UI and yields minimal,
  parseable output — use it for automation.
- Any config key can be set with a `FYP2MP3_<KEY>` env var
  (`FYP2MP3_UX=false`, `FYP2MP3_DELAY_BETWEEN_REQUESTS=3`, `FYP2MP3_DB_PATH=…`,
  `FYP2MP3_CONFIG=…`).
- `fyp2mp3 web` is for the human; an agent normally drives the CLI. The same
  server is `fyp2mp3 api` (no browser) or `fyp2mp3-web`.

## The loop

Keep a human in the loop at the approve step:

```text
discover   search / find / expand   -> candidate JSON
curate     show the user, let them approve
collect    download / retag         -> MP3s with embedded metadata
regrow     expand the folder        -> more candidates next round
```

1. **Discover.** `search "<genre/vibe>"` for free text, `find SEED...` for
   YouTube's radio mix around a song, `expand -d <folder>` for new music related
   to what the user already owns.
2. **Curate.** Present titles/artists from `--json` output and let the user
   choose. Never mass-download an unapproved set; `split` can chop a large JSON
   into batches.
3. **Collect.** `download --from-json approved.json` writes tagged MP3s; each
   becomes a seed for the next round.
4. **Regrow.** `expand -d <folder>` again after the library grows.

## Graph and session workflow

A *session* is a switchable recommendation graph (a tab): nodes, links and
session-local discards, stored on top of the permanent track registry. The graph
UI is one client of the exact same commands.

```sh
fyp2mp3 graph new <id>                    # fresh auto-named session (graph_1, graph_2, …)
fyp2mp3 graph new --session work <id>     # named session
fyp2mp3 graph expand <id> [--count N]     # attach recommendations under a node
fyp2mp3 graph show                        # print the tree
fyp2mp3 graph status                      # node/edge/discard/root + registry counts
fyp2mp3 graph discard <id>                # hide a track here, relinking the branch
fyp2mp3 graph export out.json             # shareable session JSON (a few kB)
fyp2mp3 graph export --flat --state all out.json   # flat candidate list to download
fyp2mp3 graph import out.json             # create a NEW session from a shared file
fyp2mp3 graph import out.json --session work       # or rebuild that session in place
fyp2mp3 graph list                        # sessions; * = current
fyp2mp3 graph use --session work          # switch the current session
fyp2mp3 graph delete --session work       # remove a session + its graph
```

- `graph new` without `--session` mints a new auto-named session; targeting an
  existing session with content prompts before rewriting, so non-interactive
  callers must pass `--force`.
- **Discard is a relinking removal**: a middle node's direct children reconnect
  to its parent, a root's children become independent top-level nodes keeping
  their own downstream links, and a leaf simply loses its incoming edge. The
  track is recorded as discarded for that session only (the registry record is
  untouched) and won't be re-added there.
- **`graph export` / `graph import` exchange a few kB of JSON** — track ids,
  title/artist/url/source, roots and edges. No audio, no artwork, no local file
  paths, no per-install state. The receiver's tracks that they already own keep
  their own state (downloaded stays downloaded, blacklisted stays blacklisted);
  everything else arrives as `previously_seen` and stays downloadable.
- Import accepts the versioned session envelope, older snapshots and flat lists.

## Other commands worth knowing

```sh
fyp2mp3 db-scan <folder> --json        # register an existing library (mark downloaded)
fyp2mp3 db-events --after <id> --json  # incremental event log for a frontend
fyp2mp3 queue enqueue <ids...>         # background download queue (server drains it)
fyp2mp3 queue list --json              # queue items + worker state
fyp2mp3 inspect <path> --json          # read tags / fyp2mp3 frame / artwork back
fyp2mp3 retag <folder> --dry-run --json
fyp2mp3 split <candidates.json> --max-count 10
fyp2mp3 config --show                  # effective configuration
fyp2mp3 update --dry-run               # what a yt-dlp upgrade would sync
fyp2mp3 debug-formats <url> --json     # which formats yt-dlp can actually see
```

`search` / `find` / `expand` also record every pulled track in the registry as
`previously_seen`, so candidates block duplicate downloads while staying
downloadable.

## Practical rules

- **Always check `--help` for exact flags** before composing a command;
  `references/commands.md` lists every default.
- **Prefer `--json`** for anything you need to parse or reason about; keep the
  human-readable view for the user.
- **Don't mass-download without approval.** `find`/`expand` can return dozens of
  candidates. Download only what the user approved; use `split` for large sets.
- **Respect the throttle — never parallelize.** One atomic gate paces every
  YouTube request (`delay_between_requests`, default 2 s, clamped 1–30 s), and
  the scheduler runs one YouTube task at a time. A slow batch is working as
  intended; do not spawn concurrent invocations to "speed it up".
- **`retag` is safe by default.** It preserves existing player tags, only adds
  cover art when a file has none, and `--dry-run` previews every match (exact
  `=` vs best-guess `~`) before writing.
- **A missing `fyp2mp3` frame means the file has no YouTube identity yet.**
  `inspect --json` / `retag --json` expose both the standard tags and the
  machine-readable frame, so you can tell what still needs backfilling.
- **Reading output:** machine-readable data goes to stdout; `#`-prefixed
  progress, counts and warnings go to stderr. Use `--json` and read stdout.
- **Exit codes:** `0` success, `1` no-op/bad input (e.g. `inspect` on a missing
  path), `2` one or more downloads failed, `130` interrupted. Treat any non-zero
  as "report it" and diagnose from stderr / `--json`.
- **Start with cookies if YouTube refuses.** If the user hits "Sign in to
  confirm you're not a bot", point `cookies_from_browser` at a browser they are
  signed into; adding a proxy they control is the next step. See the README's
  "Getting past the bot checks".

## Where things live

- Candidates auto-save to `expanded/` as timestamped JSON
  (`find_<source>_<ts>.json`, `expanded_<folder>_<ts>.json`).
- MP3s land in `output_dir` (default `~/Music`), named
  `Title [VIDEO_ID].mp3` so every file stays recoverable and retaggable.
- The SQLite database is the source of truth: in a checkout at the repo root
  (`fyp2mp3.db`), otherwise the per-user data dir; override with `db_path` /
  `FYP2MP3_DB_PATH`.
- Config defaults live in `src/fyp2mp3/config.py`; `fyp2mp3 config --dump` prints
  them and `config.example.yaml` documents them.

# fyp2mp3 — Command & flag reference

The complete, current surface of the CLI. Every subcommand accepts `--json` for
machine-readable output. Global flags go **before** the subcommand.

| Global flag | Meaning |
|-------------|---------|
| `--config PATH` | use this YAML config file (also `FYP2MP3_CONFIG`) |
| `--verbose` | surface yt-dlp warnings |

Any config key can be set with a `FYP2MP3_<KEY>` env var (for example
`FYP2MP3_UX=false`, `FYP2MP3_DELAY_BETWEEN_REQUESTS=3`, `FYP2MP3_DB_PATH=/path/db`).

Machine-readable payloads go to **stdout**; progress, counts and warnings are
`#`-prefixed lines on **stderr**.

---

## `version`

Print the version.

## `update [--dry-run]`

Upgrade yt-dlp and re-sync the pinned version in `requirements.txt`,
`pyproject.toml` and `README.md`. `--dry-run` reports what would change without
installing or editing anything.

## `search QUERY [-c N] [--json]`

Free-text YouTube search (genre / vibe).

| Flag | Meaning | Default |
|------|---------|---------|
| `-c, --count N` | number of results | 20 |
| `--json` | machine-readable output | off |

## `find SEED... [-f FILE] [--limit N] [--max N] [--save …] [--no-save] [--json]`

Recommendations around one or more seed songs via YouTube's radio mix.
Aggregated across seeds and deduped. Auto-saves candidates to
`expanded/find_<source>_<YYYYMMDD-HHMMSS>.json`.

| Flag | Meaning | Default |
|------|---------|---------|
| `-f, --file FILE` | read seeds (URLs or ids) from a text file, one per line | — |
| `--limit N` | candidates per seed | 25 |
| `--max N` | hard cap on the total returned | 50 |
| `--save DIR\|FILE.json` | output dir (or full `.json` path) for the candidates | `./expanded` |
| `--no-save` | don't write the candidates file | off |
| `--json` | machine-readable output | off |

## `expand -d DIR [--per-seed N] [--max N] [--save DIR] [--json]`

Grow a library from its own embedded track ids: scans the folder, runs `find`
once per unique track, dedupes, and drops anything already in the folder. Writes
`expanded/expanded_<folder>_<YYYYMMDD-HHMMSS>.json`.

| Flag | Meaning | Default |
|------|---------|---------|
| `-d, --dir DIR` | folder of already-downloaded MP3s | required |
| `--per-seed N` | candidates to fetch per tracked song | 10 |
| `--max N` | cap on fresh candidates | 50 |
| `--save DIR` | output folder for the candidates file | `./expanded` |
| `--json` | machine-readable output | off |

## `download URL... [-f FILE] [--from-json FILE] [--out-dir DIR]`

Download videos to MP3 (audio extraction + tags + cover art). Anything already
present in the output folder is skipped. Failures end with an interactive
`Retry them? [y/n]` prompt (auto-retried for non-interactive callers).

| Flag | Meaning |
|------|---------|
| `-f, --file FILE` | read the URLs from a text file, one per line |
| `--from-json FILE` | download the candidates saved by `find`/`expand` (embeds their metadata) |
| `--out-dir DIR` | override the output folder (**and** `output_dir` for this run) |

## `retag PATH... [--dry-run] [--preserve-tags] [--force-art] [--json]`

Backfill metadata on MP3s that lack it, without re-downloading.

- Files whose names end in `[VIDEO_ID]` are resolved exactly (no search).
- Otherwise the title/artist is read from tags/filename and looked up via
  search; approximate matches are flagged `best_guess`.
- By default the standard player tags (title/artist/album) **and** the
  machine-readable frame are written, and cover art is added only when a file
  has none.

| Flag | Meaning |
|------|---------|
| `--dry-run` | preview every match, write nothing |
| `--preserve-tags` | write ONLY the machine-readable frame; leave existing title/artist/album/genre untouched |
| `--force-art` | re-fetch and re-embed cover art even where one already exists |
| `--json` | machine-readable report |

## `inspect PATH [--json]`

Read back what's embedded in an MP3 (or every MP3 in a folder): standard tags,
the machine-readable `fyp2mp3` frame, artwork size, ID3 version. Exits `1` when
the path does not exist.

## `debug-formats URL [--json]`

Show every format yt-dlp can see for a URL — diagnostics for "no suitable
format" failures.

## `split FILE [--equal N | --max-count N] [--out-dir DIR] [--delete-original]`

Chop a candidates JSON into smaller numbered parts
(`expanded_<source>_<n>_<ts>.json`).

| Flag | Meaning |
|------|---------|
| `--equal N` | split into N roughly equal parts |
| `--max-count N` | chunks of at most N tracks (mutually exclusive with `--equal`) |
| `--out-dir DIR` | where the parts land (default `./expanded`) |
| `--delete-original` | remove the source file after splitting (default: keep it) |

## `config [--show] [--dump]`

| Flag | Meaning |
|------|---------|
| `--show` | print the resolved effective config |
| `--dump` | print the built-in defaults as YAML (copy into your own file) |

## `db-scan DIR [--json]`

Scan a local folder of media files (`.mp3`, `.m4a`, `.webm`, `.opus`) into the
permanent SQLite registry, marking each discoverable track as `downloaded`. The
YouTube id is extracted from the embedded `fyp2mp3` frame first, falling back to
a trailing `[VIDEO_ID]` in the filename. Files with no discoverable id are
skipped and reported. Idempotent — safe to re-run.

The registry is the source of truth for duplicate-*download* protection: a
track recorded there as `downloaded`/`blacklisted` is never downloaded again,
and `download`/`expand` already consult it. Only `downloaded` and `blacklisted`
block a download; `previously_seen` tracks stay downloadable.

## `db-events [--after N] [--limit N] [--track ID] [--clear] [--json]`

Read the append-only track event log — live, incremental updates for a
frontend. Every state change is written through immediately and appended here
as `{id, track_id, event, detail, at}` with `event` in `downloaded`
(detail = file path) / `blacklisted` / `unblacklisted` / `seen`.

| Flag | Meaning |
|------|---------|
| `--after N` | only events with `id > N` (the last id you processed) |
| `--limit N` | maximum events to return |
| `--track ID` | only events for one track |
| `--clear` | **wipe** the whole log and reset its id sequence (reset your cursor to 0 after) |
| `--json` | machine-readable output |

The monotonic `id` is a cursor: remember the last id you processed and poll with
`--after <id>` to fetch only what changed. WAL keeps reads safe while a
download writes.

## `graph ACTION [ids...] [flags]`

Manage the active recommendation graph workspace, which lives *on top of* the
permanent registry (nodes/edges never touch the registry itself). Each session
is a separate switchable graph — the tab model the UI builds on.

| Action | What it does |
|--------|--------------|
| `new ID...` | seed a fresh workspace with the given track ids as root nodes. Unknown ids are recorded as `previously_seen`. |
| `expand ID` | pull YouTube recommendations under a node. Blacklisted/discarded candidates are swapped for second-tier ones. |
| `discard ID...` | hide tracks from this session and **relink the branch** (registry record untouched). |
| `clear` | wipe the workspace (nodes/edges/discards); keeps the session. |
| `show` | print the tree (roots + children). |
| `status` | node/edge/discard/root counts + registry breakdown. |
| `export FILE.json` | write the shareable, versioned session document. |
| `import FILE.json` | create a **new** session from that document. |
| `list` | list every session (`*` = current). |
| `use --session NAME` | switch the current session. |
| `delete --session NAME` | remove a session and its graph. |

| Flag | Meaning |
|------|---------|
| `--session NAME` | which graph to operate on (default: the current session) |
| `--count N` | children to attach per `expand` (default 10) |
| `--force` | rewrite an existing session without prompting; skip the delete confirmation; allow a taken import name |
| `--flat` | with `export`, write a flattened deduped candidate list instead of the session JSON |
| `--state {all,downloaded,blacklisted,previously_seen}` | with `--flat`, filter by registry state (default `all`) |
| `--downloaded-only` | session export: include only downloaded tracks |
| `--exclude-blacklisted` | session export: leave blacklisted tracks out |
| `--include-discards` | session export: also carry the session's hidden tracks |
| `--name NAME` | with `import`, create the new session under this name |
| `--json` | machine-readable output |

**Sessions.** `graph new <ids>` with no `--session` **mints a fresh auto-named
session** (`graph_1`, `graph_2`, …) every time — a new tab.
`graph new --session NAME` targets a specific session; if it already has content
it warns and asks to rewrite (non-interactive callers must pass `--force`).
`graph use --session NAME` switches the current session, and later `graph`
commands act on it by default. `graph clear` empties the graph but keeps the
tab; `graph delete --session NAME` removes the tab and its graph.

**Discard relinking.** Removing a node keeps the hierarchy intact: a **leaf**
just loses its incoming edge; a **middle** node's direct children are
re-parented onto its parent; a **root**'s direct children become independent
top-level nodes keeping their own downstream links. The removed track is
recorded as discarded *for that session only* (so it is not re-added there), and
the permanent registry record is untouched. In a multi-parent DAG, cycle-forming
or duplicate reconnect edges are skipped.

**Export / import shape.** The default `graph export` is a shareable session
document: track ids, title/artist/url/source, roots and edges — a few kB of
text, never audio, artwork, local paths or per-install state. `graph import`
creates a new session (upserting tracks, so tracks the receiver already owns keep
their own state) and accepts the versioned envelope, legacy snapshots and flat
lists. `graph import FILE --session NAME` rebuilds that existing session in
place instead.

`graph export --flat` produces a plain JSON list of tracks (each with
`id/url/title/artist/source/state/file_path`) ready to feed a download batch.
Downloading from a graph:

```sh
fyp2mp3 graph export --flat --state all candidates.json
fyp2mp3 download --from-json candidates.json
```

The graph is a multi-parent DAG (a track can be reached from several parents);
cycles are refused. Newly seen candidates are recorded in the registry as
`previously_seen`.

## `queue ACTION [ids...] [--json]`

Manage the persistent background download queue. Enqueuing is a DB-only
operation (no YouTube requests); the actual downloads are drained by the API
server's worker, strictly one track at a time. The worker must be running — start
`fyp2mp3 web`/`fyp2mp3 api`.

| Action | What it does |
|--------|--------------|
| `enqueue ID...` | add tracks (URLs or video ids) to the queue. An idle batch auto-clears the previous run's finished rows; already downloaded/blacklisted tracks are skipped. |
| `list` | queue items + status counts + worker state |
| `pause` | stop picking up new items (the current one finishes) |
| `resume` | continue the queue |
| `cancel` | cancel all pending downloads |
| `clear` | delete every finished row (completed / failed / cancelled) |
| `remove ID...` | delete specific tracks from the queue |

## `api [--host H] [--port N] [--reload] [--open]`

Serve the local HTTP API (FastAPI + uvicorn) that powers the graph UI. Same
domain logic as the CLI over REST. Default `127.0.0.1:8791`; interactive docs at
`/docs`. `--reload` is for development (config then resolves from env /
`config.yaml` rather than `--config`). `--open` opens the UI in a browser.

Needs the optional API dependencies: `pip install "fyp2mp3[api]"` (or `[all]`);
the command prints that hint if they are missing.

## `web [--host H] [--port N] [--reload] [--no-open]`

The same server plus an automatic browser tab — the intended way for a person to
use the app. `--no-open` runs the server only. Also available as the
`fyp2mp3-web` console script and `python -m fyp2mp3 web`.

---

## Exit codes

| code | meaning |
|------|---------|
| 0 | success |
| 1 | no-op / bad input (e.g. `inspect` on a missing path, a session conflict) |
| 2 | one or more downloads failed |
| 130 | interrupted |

## Persistence model

The SQLite DB (`db_path` / `FYP2MP3_DB_PATH`; repo root in a checkout, otherwise
the per-user data dir) is the single source of truth. JSON is only an optional
interchange layer.

- `find` / `expand` / `search` record every pull in the registry (as
  `previously_seen`) *and* still write the timestamped candidates file
  (`--no-save` to skip the file).
- `download --from-json` ingests a candidates JSON; `graph export`/`import`
  exchange session documents.
- Registry states: `downloaded` (owned — blocks re-download), `blacklisted`
  (blocked from downloads and recommendations; its recommendation slot gets a
  second-tier replacement), `previously_seen` (seen but not owned — **stays
  downloadable** and flips to `downloaded` once fetched).

## Agent pattern

1. `fyp2mp3 config --show` — know the settings before a big batch.
2. `fyp2mp3 search "<query>" --json` or `fyp2mp3 find "<seed>" --json` — candidates.
3. Show the user and let them pick. `fyp2mp3 split candidates.json --max-count N`
   for large sets.
4. `fyp2mp3 download --from-json approved.json` — collect.
5. `fyp2mp3 expand -d <folder> --json` — next round from what they kept.
6. `fyp2mp3 retag <folder> --dry-run --json` — backfill older/foreign files.
7. `fyp2mp3 graph export out.json` — hand the session to someone else, or keep it.

Never parallelize CLI invocations: one atomic gate paces every YouTube request
and the scheduler serializes tasks by design.

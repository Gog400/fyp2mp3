# fyp2mp3

![Graph preview](fyp2mp3_preview.png)

Give it one song you love and fyp2mp3 pulls YouTube's radio mix around it.
Approve what you like, download it as properly tagged MP3s, and every file you
keep becomes the seed for the next round. Nothing streams, nothing is
lock-in: the music lands on your disk and your catalog is plain text you can
hand to someone else.

- **Find new music** from a seed song, a search, or the library you already own.
- **Download to MP3** with title/artist tags and cover art embedded.
- **Retag an existing library safely** — preview with `--dry-run`, keep your own tags when you want to.
- **Build the catalog, save it as JSON, share with everyone.** No files, no streaming platform — just a couple kB of text.
- **CLI for agents, API for integration, visuals for you.** Surf it yourself or ask the agent to find new stuff for you.
- **Polite by default** — one YouTube task at a time, through a single paced gate.

```
seed → YouTube radio mix → dedupe → you approve → download → embed tags → seed again
```

---

## Install

### One command (Windows, macOS, Linux)

```bash
python scripts/install.py
```

This is the whole setup: it checks your Python (3.10+), creates a `.venv` next
to the repo, installs the app with the web-UI extras, and copies
`config.example.yaml` to `config.yaml` the first time. Nothing else to edit
before your first run.

### Manual install

```bash
pip install "fyp2mp3[all]"        # into the current Python environment
pipx install "fyp2mp3[all]"       # isolated, always on PATH
pip install -e ".[all]"           # from a checkout, editable (git pull updates it)
```

Swap `[all]` for `[api]` if you only want the server and not the bundled
ffmpeg, or drop the extra entirely for a CLI-only install.

### Launch it

```bash
fyp2mp3 web          # starts the local server AND opens the graph UI in your browser
```

`fyp2mp3 web` binds `127.0.0.1:8791` by default. Useful variants:

| How | Command |
|-----|---------|
| Console script, any OS | `fyp2mp3 web` |
| Shorthand console script | `fyp2mp3-web` |
| Module form | `python -m fyp2mp3 web` |
| Windows launcher (no install) | `fyp2mp3.cmd web` |
| macOS / Linux launcher (no install) | `./fyp2mp3.sh web` |
| Different port / server only | `fyp2mp3 web --port 9000` · `fyp2mp3 web --no-open` |

The plain `fyp2mp3 api` command is the same server without opening a browser —
handy on a headless box.

### ffmpeg

yt-dlp needs **ffmpeg** to produce MP3s and to embed tags and cover art. If it
is missing the CLI tells you exactly how to fix it.

- Easiest, any OS: `pip install "fyp2mp3[ffmpeg]"` ships a bundled binary.
- Windows: `winget install Gyan.FFmpeg` (or `choco install ffmpeg`).
- macOS: `brew install ffmpeg`.
- Linux: `sudo apt install ffmpeg` (or `sudo dnf install ffmpeg`).

### Where your data lives

Everything is local — one SQLite database, one config file, one thumbnail cache.

- **From a checkout** (cloned or `pip install -e .`): `fyp2mp3.db`, `config.yaml`
  and `cache/` sit in the repo folder, exactly where you'd expect. Add them to
  your editor's ignore list if the repo is public.
- **From a regular install** (`pip`/`pipx`): state moves to the platform's
  per-user folders — Windows `%LOCALAPPDATA%\fyp2mp3` (data + cache) and
  `%APPDATA%\fyp2mp3` (config); macOS `~/Library/Application Support/fyp2mp3`
  and `~/Library/Caches/fyp2mp3`; Linux `${XDG_DATA_HOME:-~/.local/share}/fyp2mp3`,
  `${XDG_CONFIG_HOME:-~/.config}/fyp2mp3` and `~/.cache/fyp2mp3`.
- Override either with `db_path` in the config or the `FYP2MP3_DB_PATH` /
  `FYP2MP3_CONFIG` environment variables.

---

## Quick start

Examples below use the `fyp2mp3` command. In a checkout without an install, use
`./fyp2mp3.sh …` (macOS/Linux) or `fyp2mp3.cmd …` (Windows) instead.

### The graph UI (for you)

```bash
fyp2mp3 web
```

The UI opens on an empty session with a **Start a session** card. Paste a
YouTube link, pick tracks from the library you already downloaded, scan a local
folder, or import someone's shared session JSON — then hit **Create**. From
there, hover a node and expand it, click a node to inspect it, select a batch
and queue it, and let the **Download Queue** panel work through the batch in the
background while you keep browsing.

### The CLI (for you or your agent)

```bash
fyp2mp3 search "lo-fi hip hop" -c 20 --json          # candidates by genre/vibe
fyp2mp3 find "https://www.youtube.com/watch?v=…" --json
fyp2mp3 download --from-json expanded/find_….json    # download the keepers
fyp2mp3 expand -d ~/Music --json                     # next round from your own files
fyp2mp3 retag ~/Music --dry-run --json               # preview a metadata backfill
```

Every step is its own command on purpose: the agent recommends, a human
approves, then you download. With `FYP2MP3_UX=false` (or `--json`) the output is
clean and parseable, so a script or an LLM can drive the loop.

---

## What you can do

### Find new music

Three ways in, all heading for the same candidate list:

```bash
fyp2mp3 search "ambient techno" -c 20 --json        # free-text search
fyp2mp3 find "<youtube url or video id>" --json     # YouTube's radio mix around a seed
fyp2mp3 find -f seeds.txt --limit 25 --max 40 --json
fyp2mp3 expand -d ~/Music --per-seed 10 --max 50 --json
```

`find` takes one or more seeds (URLs, bare video ids, or a text file of them)
and asks YouTube for the auto-generated radio mix around each — the algorithm
does the relating, you do the approving. `expand` points at a folder you
already own, reads each MP3's embedded identity, and hunts for *new* related
music, filtering out anything already in the folder.

Candidates are deduped in order and auto-saved as timestamped JSON in
`expanded/`, which is exactly what `download --from-json` eats.

### Download to MP3 with tags + cover art

```bash
fyp2mp3 download "https://www.youtube.com/watch?v=…"
fyp2mp3 download -f links.txt
fyp2mp3 download --from-json expanded/find_20260101-120000.json --out-dir ~/Music
```

Each file is extracted to MP3, gets standard player tags (title / artist /
album), a machine-readable `fyp2mp3` frame that links it to its YouTube
identity, and the video thumbnail as cover art. Files already present are
skipped, and a failed batch offers a retry at the end.

### Retag / backfill an existing library safely

```bash
fyp2mp3 retag ~/Music --dry-run --json     # preview every match, write nothing
fyp2mp3 retag ~/Music                      # write the resolved tags
fyp2mp3 retag ~/Music --preserve-tags      # add only the invisible fyp2mp3 frame
fyp2mp3 retag ~/Music --force-art          # re-fetch cover art that is already there
```

Old or foreign MP3s often have no link to YouTube. `retag` fixes that without
re-downloading: a `[VIDEO_ID]` in the filename is resolved exactly, otherwise
the title/artist is looked up by search (and flagged as a best guess). Your
existing player tags are kept unless you ask otherwise, and cover art is only
filled in when a file has none. `--dry-run` shows every match — exact (`=`) vs
best-guess (`~`) — before anything is written.

### The graph UI

Run `fyp2mp3 web`, and the whole session becomes a picture you can steer:

- **Node click widget** — one click focuses a node and lights up its links; a
  second click opens a widget with five actions: open on YouTube, reveal the
  downloaded file, copy `Artist - Title`, blacklist the track, and **🗑 remove
  the node from this session**. The remove is a *relinking* discard: a middle
  node's children reconnect to its parent, a root's children become their own
  top-level nodes, a leaf just disappears — the branch survives.
- **Hover Expand** — hovering a node reveals an `Expand →` button; clicking it
  attaches new recommendations under *that* node. A spinner shows while it runs,
  and duplicate requests are ignored.
- **Focus and search** — press **F** to fit the camera to everything (or focus
  the selected node), and **Ctrl/⌘+F** for a frosted-glass search bar that finds
  any node on the current graph by title or artist and drifts the camera to it.
- **Selection tool** — press **S**, then click nodes (or **A** for all). **D**
  queues the selection for download, **E** expands it, **C** clears it. Buttons
  carry a small `+N` bubble showing how many tracks the action really affects.
- **Download Queue panel** — a floating panel whose collapsed header shows
  downloaded / queued / failed counts plus a spinner while a download runs.
  Expand it to pause/resume, cancel or clear, retry failures, reveal the last
  file, choose the destination folder, and filter the records. The list scrolls
  with the wheel and keeps a deliberately clean, scrollbar-free look.
- **Settings** — the gear opens a schema-driven modal: output folder, throttling
  delays, download speed cap, graph detail levels, artist recovery, library scan
  paths, and a **Clear All App Data** button that never touches your music files.
  Changes save as you make them. A **Recover missing artists** action sits in the
  Graph section, with a live count of how many library tracks still lack an artist.
- **Session tabs** — browser-style tabs with `+` for a fresh session and a
  `☰ sessions` menu to restore, filter, rename or delete stored sessions. Tabs
  persist across reloads; closing one only hides it — the database keeps it.

Switching to a session, creating one, importing one, or restoring your tabs on
launch all show the same spinner overlay and land on the target canvas rather
than leaving the previous graph frozen on screen.

### Sessions & sharing

A session (a tab) is one recommendation graph: a set of tracks and the links
between them, backed by the local database. You can hand a session to another
person without sending a single byte of audio.

- **Export** — the **Export** button next to Refresh offers *only downloaded
  tracks* and *exclude blacklisted*, shows a live count, and then **Export JSON**
  opens the app's own folder picker (**Save session JSON** → **Save here**) to
  write the file into a folder you choose. No OS save dialog. The CLI equivalent
  is `fyp2mp3 graph export out.json`.
- **Import** — a new session's setup card has an **Import a fyp2mp3 session JSON**
  panel: type or paste a path into the dimmed `/path/to/session/file` field (press
  Enter), or click the 📁 button for the same in-app file browser. The panel shows
  the document's stats, and the main **Create** button makes the new session. The
  CLI equivalent is `fyp2mp3 graph import out.json`.
- **What travels** — a few kB of plain text: track ids, title, artist, URL,
  source, roots and the recommendation links. No audio, no artwork, no local file
  paths, no per-install state. Sharing is cheap enough to paste into a chat.
- **What the receiver gets** — importing creates a *new* session and upserts the
  tracks into their registry, so a track they already own keeps their state
  (downloaded stays downloaded, blacklisted stays blacklisted) and everything
  else arrives as merely *seen* and stays downloadable.

### Artist recovery

Recommendation pulls often carry a title but no artist. fyp2mp3 fills the gap
from the video's own metadata — music credits, the description's
"Provided to YouTube by …" blocks, and official-artist channels — with one
paced lookup per track, in the background, at the lowest scheduler priority.
The graph triggers a bounded pass automatically after an Expand, and the
Settings' **Recover missing artists** button runs a manual pass and shows how
many tracks still have no artist.

### Getting past the bot checks

YouTube occasionally answers a plain script with "Sign in to confirm you're not
a bot". This is normal for anyone automating requests; the defaults are chosen
to avoid it, and the knobs below are the honest fixes, in order of usefulness.
None of it is about evading anything — it is about making the requests look like
the ordinary browser session they are.

1. **A signed-in browser session.** Point `cookies_from_browser` at a browser you
   are logged into — `"chrome"`, `"edge"`, `"firefox"`, or a named profile. This
   is the single most effective fix. A `cookies_file` is the alternative.
2. **A proxy you control.** `proxy: "socks5://127.0.0.1:1080"` (or your HTTP
   proxy) routes requests through your own network layer. Loopback examples only.
3. **Stay polite.** `delay_between_requests` (default 2s, clamped 1–30s) is one
   gate for *every* YouTube request. A slower run is a successful run — don't
   run several fyp2mp3 commands at once to "go faster"; that defeats the gate.
4. **Keep yt-dlp current.** fyp2mp3 pins a yt-dlp version known to work and
   checks it on every YouTube-touching command; a stale copy fails loudly with a
   fix instead of a batch of mysterious errors. `fyp2mp3 update` upgrades and
   re-syncs the pin.
5. **Player clients.** If a video won't select a format, `player_clients` /
   `fallback_platform` let you pin or fall back between YouTube player clients.
6. **A Proof-of-Origin token**, if you generate one, goes in `po_token` — the
   last resort for the hardest walls.

Start with cookies; add a proxy only if you already have one. `fyp2mp3 config
--show` prints exactly what is in effect, and `debug-formats <url>` shows which
formats yt-dlp can actually see.

---

## Legal & etiquette

Use fyp2mp3 only for music you are allowed to download — your own uploads,
public-domain or freely licensed material, or content whose rights holder
permits it. Downloading copyrighted music without permission may be illegal
where you live, and it is not what this tool is for. Respect YouTube's Terms of
Service and the people who make the music; buy it, stream it, go to the shows.
The built-in throttling exists to be a good citizen, not to be tuned away.

## Privacy

Everything runs locally. Your database, config, cookies and download history
stay on your machine and are never uploaded by fyp2mp3.

The repository is meant to be public, so **never commit** your `config.yaml`,
`cookies.txt`, `fyp2mp3.db` or any real proxy/IP/cookie value — `.gitignore`
covers them, and the repo ships a **pre-commit leak guard**
(`./scripts/setup-secrets.sh`) that blocks a commit which would leak personal
paths, credentials or session cookies. See [SECURITY.md](SECURITY.md) for the
full checklist and how to clean up if something slips through.

---

<details>
<summary><b>Command reference</b></summary>

Global flags go **before** the subcommand: `--config PATH` (a YAML config file)
and `--verbose` (surface yt-dlp warnings). Every subcommand accepts `--json`
for machine-readable output, and `FYP2MP3_UX=false` turns off the rich terminal
UI globally.

Without a subcommand, `fyp2mp3` prints a short overview.

### `version`

Print the version.

### `update [--dry-run]`

Upgrade yt-dlp and re-sync the pinned version across `requirements.txt`,
`pyproject.toml` and this README. `--dry-run` reports what would change without
installing or editing anything.

### `config [--show] [--dump]`

| Flag | Meaning |
|------|---------|
| `--show` | print the resolved effective configuration |
| `--dump` | print the built-in defaults as YAML, ready to copy into `config.yaml` |

### `search QUERY [-c N] [--json]`

Free-text YouTube search — the "find me something in this genre or vibe" entry
point.

| Flag | Meaning | Default |
|------|---------|---------|
| `-c, --count N` | number of results | 20 |
| `--json` | machine-readable output | off |

### `find SEED... [-f FILE] [--limit N] [--max N] [--save …] [--no-save] [--json]`

Recommendations around one or more seed songs via YouTube's radio mix. Results
are aggregated across seeds, deduped in order, and saved as
`expanded/find_<source>_<YYYYMMDD-HHMMSS>.json`.

| Flag | Meaning | Default |
|------|---------|---------|
| `-f, --file FILE` | read seeds (URLs or ids) from a text file, one per line | — |
| `--limit N` | candidates per seed | 25 |
| `--max N` | hard cap on the total returned | 50 |
| `--save DIR\|FILE.json` | where to write the candidates JSON | `./expanded` |
| `--no-save` | don't write the candidates file | off |
| `--json` | machine-readable output | off |

### `expand -d DIR [--per-seed N] [--max N] [--save DIR] [--json]`

Grow a library from its own embedded track ids: scans the folder, runs `find`
once per unique track, dedupes, and drops anything already in the folder.
Writes `expanded/expanded_<folder>_<YYYYMMDD-HHMMSS>.json`.

| Flag | Meaning | Default |
|------|---------|---------|
| `-d, --dir DIR` | folder of already-downloaded MP3s | required |
| `--per-seed N` | candidates to fetch per tracked song | 10 |
| `--max N` | cap on fresh candidates | 50 |
| `--save DIR` | output folder for the candidates file | `./expanded` |
| `--json` | machine-readable output | off |

### `download URL... [-f FILE] [--from-json FILE] [--out-dir DIR]`

Download videos to MP3 with tags and cover art. Anything already present in the
output folder is skipped. Failures end with an interactive
**"Retry them? [y/n]"** prompt (auto-retried for non-interactive callers).

| Flag | Meaning |
|------|---------|
| `-f, --file FILE` | read the URLs from a text file, one per line |
| `--from-json FILE` | download the candidates saved by `find`/`expand`, embedding their metadata |
| `--out-dir DIR` | override the output folder for this run |

### `retag PATH... [--dry-run] [--preserve-tags] [--force-art] [--json]`

Backfill metadata onto MP3s that lack it, without re-downloading. Files whose
names end in `[VIDEO_ID]` are resolved exactly; everything else is looked up by
search and flagged `best_guess`. Standard player tags are written by default;
cover art is only added when a file has none.

| Flag | Meaning |
|------|---------|
| `--dry-run` | preview every match, write nothing |
| `--preserve-tags` | keep your player tags; write only the machine-readable `fyp2mp3` frame |
| `--force-art` | re-fetch and re-embed cover art even when one is present |
| `--json` | machine-readable report |

### `inspect PATH [--json]`

Read back what is embedded in an MP3 (or every MP3 in a folder): standard tags,
the machine-readable frame, artwork size, ID3 version. Exits `1` when the path
does not exist.

### `debug-formats URL [--json]`

Show every format yt-dlp can see for a URL — the fast way to diagnose a
"no suitable format" failure.

### `split FILE [--equal N | --max-count N] [--out-dir DIR] [--delete-original]`

Chop a candidates JSON into smaller numbered parts
(`expanded_<source>_<n>_<ts>.json`) so a big recommendation set can be
downloaded in manageable batches.

| Flag | Meaning |
|------|---------|
| `--equal N` | split into N roughly equal parts |
| `--max-count N` | chunks of at most N tracks (mutually exclusive with `--equal`) |
| `--out-dir DIR` | where the parts land |
| `--delete-original` | remove the source file after splitting (default: keep it) |

### `db-scan DIR [--json]`

Scan a local folder of media files (`.mp3`, `.m4a`, `.webm`, `.opus`) into the
permanent registry, marking each discoverable track as `downloaded`. The
YouTube id is read from the embedded `fyp2mp3` frame first, then from a trailing
`[VIDEO_ID]` in the filename. Files with no discoverable id are skipped and
reported. Idempotent — safe to re-run.

### `db-events [--after N] [--limit N] [--track ID] [--clear] [--json]`

Read the append-only track event log — live, incremental updates for a frontend.
Each event is `{id, track_id, event, detail, at}` with `event` in `downloaded`
(detail = file path) / `blacklisted` / `unblacklisted` / `seen`.

| Flag | Meaning |
|------|---------|
| `--after N` | only events with `id > N` (the last id you processed) |
| `--limit N` | maximum events to return |
| `--track ID` | filter to one track |
| `--clear` | **wipe** the log and reset its id sequence (reset your cursor to 0 after) |
| `--json` | machine-readable output |

### `graph ACTION [ids...] [flags]`

Manage the active recommendation graph workspace, which lives on top of the
permanent registry.

| Action | What it does |
|--------|--------------|
| `new ID...` | seed a fresh workspace with the given track ids as root nodes (unknown ids are recorded as `previously_seen`) |
| `expand ID` | pull YouTube recommendations under a node |
| `discard ID...` | hide a track from this session and relink the branch (registry untouched) |
| `clear` | wipe the workspace's nodes/edges/discards; keeps the session |
| `show` | print the tree (roots + children) |
| `status` | node / edge / discard / root counts plus the registry breakdown |
| `export FILE.json` | write the shareable, versioned session JSON |
| `import FILE.json` | create a **new** session from that file |
| `list` | list every session (`*` = current) |
| `use --session NAME` | switch the current session |
| `delete --session NAME` | remove a session and its graph |

| Flag | Meaning |
|------|---------|
| `--session NAME` | which graph to operate on (default: the current session) |
| `--count N` | children to attach per `expand` (default 10) |
| `--force` | rewrite an existing session without prompting; skip the delete confirmation; allow a taken import name |
| `--flat` | with `export`, write a flattened candidate list instead of the session JSON |
| `--state {all,downloaded,blacklisted,previously_seen}` | with `--flat`, filter by registry state (default `all`) |
| `--downloaded-only` | session export: include only tracks downloaded here |
| `--exclude-blacklisted` | session export: leave blacklisted tracks out |
| `--include-discards` | session export: also carry the session's hidden tracks |
| `--name NAME` | with `import`, create the new session under this name |
| `--json` | machine-readable output |

`graph new` without `--session` always mints a new auto-named session
(`graph_1`, `graph_2`, …), so every graph becomes its own tab. Targeting an
existing session with content warns and asks before rewriting; non-interactive
callers must pass `--force`. `graph import` creates a new session by default;
`graph import --session NAME` rebuilds that session in place instead.

Downloading from a graph:
`fyp2mp3 graph export --flat --state all out.json` then
`fyp2mp3 download --from-json out.json`.

### `queue ACTION [ids...] [--json]`

Manage the persistent background download queue. The actual downloads are
drained by the server's worker (one track at a time), so enqueuing itself makes
no YouTube requests.

| Action | What it does |
|--------|--------------|
| `enqueue ID...` | add tracks (URLs or video ids) to the queue |
| `list` | queue items + status counts + worker state |
| `pause` | stop picking up new items (the current one finishes) |
| `resume` | continue the queue |
| `cancel` | cancel all pending downloads |
| `clear` | delete every finished row (completed / failed / cancelled) |
| `remove ID...` | delete specific tracks from the queue |

### `api [--host H] [--port N] [--reload] [--open]`

Serve the local HTTP API (FastAPI + uvicorn) that powers the graph UI. Same
domain logic as the CLI, over REST. Defaults to `127.0.0.1:8791`; interactive
docs at `/docs`.

### `web [--host H] [--port N] [--reload] [--no-open]`

The same server, plus an automatic browser tab. This is the intended way for a
person to use the app; `--no-open` leaves the browser alone.

### Exit codes

| code | meaning |
|------|---------|
| 0 | success |
| 1 | no-op / bad input (for example, `inspect` on a missing path) |
| 2 | one or more downloads failed |
| 130 | interrupted |

</details>

<details>
<summary><b>Technical stuff</b></summary>

### Configuration

Configuration is layered, highest precedence last:

1. built-in defaults (`src/fyp2mp3/config.py`)
2. a config file — `--config PATH`, `FYP2MP3_CONFIG`, or an auto-discovered
   `config.yaml` (current directory, then the repo root, then the per-user
   config dir)
3. `FYP2MP3_<KEY>` environment variables
4. command-line overrides (for example `--out-dir`)

`fyp2mp3 config --show` prints the effective values;
`fyp2mp3 config --dump` prints the defaults as YAML. `config.example.yaml` is
the documented starting point.

| Key | Default | Meaning |
|-----|---------|---------|
| `cookies_from_browser` | `null` | signed-in browser session, e.g. `"chrome"`, `"firefox"`, or a named profile |
| `cookies_file` | `null` | `cookies.txt` alternative (mutually exclusive with the above) |
| `proxy` | `null` | SOCKS5/HTTP proxy, e.g. `"socks5://127.0.0.1:1080"` |
| `player_clients` | `["web_embedded"]` | pinned YouTube player client(s) for extraction |
| `fallback_platform` | `["web_embedded"]` | platform(s) to try when the pinned client can't select a format; a list round-trips in order |
| `po_token` | `null` | optional Proof-of-Origin token |
| `remote_components` | `["ejs:github"]` | let yt-dlp fetch its JS/n challenge solver (once, then cached) |
| `user_agent` | `null` | optional per-request User-Agent override |
| `db_path` | `null` → repo root in a checkout, else the user data dir | SQLite database file |
| `output_dir` | `"~/Music"` | where MP3s land |
| `outtmpl` | `"%(title)s [%(id)s].%(ext)s"` | filename template; keeps the video id recoverable |
| `format` | `bestaudio[protocol^=http]/bestaudio/bestaudio+worstvideo/best` | audio-only-first format selection |
| `audio_format` | `"mp3"` | output codec |
| `audio_quality` | `0` | ffmpeg VBR quality (0 = best) |
| `restrict_filenames` | `false` | `false` keeps non-ASCII titles intact |
| `write_thumbnail` | `false` | also write the thumbnail as a file |
| `embed_metadata` | `true` | write ID3 tags + the `fyp2mp3` frame |
| `embed_artwork` | `true` | embed the video thumbnail as cover art |
| `limit_rate` | `"1M"` | download speed cap (`"800K"`, `"5M"`, …) |
| `delay_between_requests` | `2.0` (clamped 1–30) | the single gate delay between any two YouTube requests |
| `delay_between_downloads_seconds` | `0.0` (0–300) | extra pause between two downloads; `0` = back-to-back |
| `delay_between_downloads_jitter_seconds` | `0.2` | random spread around the download delay (never the exact number) |
| `max_downloads_per_run` | `100` | hard stop after this many downloads (`0` = unlimited) |
| `scheduler_max_wait_seconds` | `300.0` (ceiling 3600) | how long a task may wait in the priority queue before giving up (HTTP 503) |
| `retries` / `fragment_retries` | `10` / `10` | yt-dlp retry counts |
| `retry_backoff_base` / `retry_backoff_max` | `3.0` / `30.0` | exponential backoff bounds, in seconds |
| `branching_count` | `8` | children generated per node Expand |
| `expand_warning_enabled` / `expand_warning_threshold` | `true` / `100` | confirm before bulk-expanding a large selection |
| `lod_full_detail_zoom` | `0.68` | zoom at/above which nodes draw the full card |
| `lod_medium_detail_zoom` | `0.24` | zoom at/above which (below full) nodes draw artwork + centered title |
| `lod_medium_text_size` | `16.0` | font size (px) of the medium-tier title |
| `artist_enrichment_enabled` | `true` | recover artists from video metadata |
| `artist_enrichment_max_per_run` | `5` | tracks one recovery pass may look up |
| `max_track_duration_seconds` | `420` | candidates longer than this are discarded during expansion (`0` = no limit) |
| `verbose` | `false` | surface yt-dlp warnings |
| `ux` | `true` | rich terminal UI; `false` = minimal machine output |

### Architecture

```
src/fyp2mp3/config.py      layered config (defaults + file + env + CLI)
src/fyp2mp3/throttle.py    THE atomic YouTube request gate + timing counter
src/fyp2mp3/scheduler.py   priority gatekeeper: ONE YouTube task at a time
src/fyp2mp3/downloader.py  yt-dlp wrapper: download/embed, artwork, client rotation
src/fyp2mp3/finder.py      radio-mix recommendations (RD<id>) + ytsearch + track fetch
src/fyp2mp3/expander.py    single-hop library expansion from embedded ids
src/fyp2mp3/retagger.py    metadata backfill (exact id or search), keeps existing tags
src/fyp2mp3/metadata.py    ID3 read/write: standard tags + TXXX `fyp2mp3` frame + APIC
src/fyp2mp3/bootstrap.py   db-scan: populate the registry from a local folder
src/fyp2mp3/db.py          SQLite connection + schema (WAL, foreign keys)
src/fyp2mp3/registry.py    permanent track registry
src/fyp2mp3/graph.py       disposable graph workspace (sessions, nodes, edges, discards)
src/fyp2mp3/jsonio.py      JSON adapters: candidate ingest + graph snapshots
src/fyp2mp3/g6.py          AntV G6 payload adapter (string ids, metadata in `data`)
src/fyp2mp3/services/      CLI/HTTP-agnostic workflows (library, graphs, discovery,
                           downloads, queue, enrich, settings, system)
src/fyp2mp3/api/           FastAPI app factory, routers, schemas, static + media mounts
src/fyp2mp3/web/           single-page frontend (no build step; G6 + dagre vendored)
src/fyp2mp3/cli.py         argparse CLI — the agent surface
config.example.yaml        documented example config
fyp2mp3.sh / fyp2mp3.cmd   no-install launchers for macOS/Linux and Windows
scripts/install.py         cross-platform one-command setup
tests/                     pytest suite (shared fixtures in tests/steps.py)
```

The main flow, end to end:

```
seed → YouTube radio mix → dedupe → candidate JSON → (human approves)
     → yt-dlp download → ID3 tags + TXXX fyp2mp3 frame + APIC cover
     → registry records the track → every kept track becomes a seed again
```

### SQLite model and registry states

The SQLite DB (`db_path`, `FYP2MP3_DB_PATH`, or the per-user default) is the
single source of truth; JSON is an optional interchange format. WAL plus
foreign keys make concurrent reads and a single writer safe.

- **`tracks` — the permanent registry.** Every track ever downloaded, seen or
  blacklisted. States:
  - `downloaded` — owned; blocks a re-download.
  - `blacklisted` — blocked from downloads *and* recommendations, and its
    recommendation slot gets a second-tier replacement instead of staying empty.
  - `previously_seen` — seen but not owned; still downloadable, and flips to
    `downloaded` once you fetch it.
- **Sessions and graphs.** `sessions` are the switchable tabs;
  `graph_nodes` / `graph_edges` / `graph_discards` are one disposable workspace
  per session. Nodes *reference* registry tracks, so clearing or deleting a
  session never touches the registry. A node may be reached from several parents
  (a multi-parent DAG); cycles are refused.
- **`track_events` — the append-only log** behind `db-events`, with a monotonic
  id used as an incremental cursor.

`db-scan` seeds the registry from files on disk (`.mp3`, `.m4a`, `.webm`,
`.opus`), reading the id from the embedded frame first and a trailing
`[VIDEO_ID]` second. Everything already known is updated in place, so re-running
it is harmless.

### The throttle gate and the priority scheduler

Two layers, one purpose: never talk to YouTube from two places at once.

- **The throttle gate** (`throttle.py`) paces individual HTTP requests. It is
  enforced at the `YoutubeDL.urlopen` choke point, so yt-dlp's internal fan-out
  (webpage → client config → player JS → player API → media) is paced request
  by request, not just between tracks. `delay_between_requests` is clamped to a
  hard 1–30 s safety net. An atomic counter reports the run's real timings:
  `# youtube gate: 21 request(s), waited 40.0s (avg 1.90s, max 2.00s) @ delay_between_requests=2.0s`.
- **The priority scheduler** (`scheduler.py`) serializes whole tasks through one
  execution slot:

  ```
  1  INTERACTIVE        node Expand · paste-URL resolve
  2  SINGLE_DOWNLOAD    direct single-track downloads
  3  DOWNLOAD_QUEUE     background queue worker (one slot per track)
  4  BACKGROUND_FETCH   metadata · search · radio · artwork
  ```

  Requests are **non-preemptive**: an active download always finishes, so a
  queued Expand runs the moment that track completes, and the queue then
  resumes. The worker yields its next claim while a higher-priority task waits,
  which makes the interleaving deterministic. Slots are released in `finally`,
  so a crashed task can never wedge the gate; a waiter that exceeds
  `scheduler_max_wait_seconds` gets HTTP 503 instead of hanging. The thumbnail
  cache keeps artwork fetches off the critical path.

To reorder priorities, edit the `Priority` `IntEnum` in `scheduler.py` — call
sites reference the members, so nothing else changes.

### HTTP API

`fyp2mp3 api` / `fyp2mp3 web` serve REST under `/api/...`; the full OpenAPI
schema is at `/docs`. Highlights:

| Endpoint | What it gives a frontend |
|----------|--------------------------|
| `GET /api/graph/g6` | the active session as an AntV G6 `GraphData` payload: `{nodes, edges}` with string ids and all metadata inside each node/edge `data` |
| `POST /api/graph/new` `/expand` `/discard` `/clear` | graph mutations; each returns the whole updated graph as a G6 payload (`discard` relinks the removed node's branch) |
| `GET/POST /api/graph/sessions...` | the session tabs (list / use / create / rename / delete) |
| `POST /api/graph/mixed` | create a session from mixed sources (links + library ids + folders), deduped, each track a root |
| `POST /api/graph/export` | the shareable session JSON; with `path` it is written server-side |
| `POST /api/graph/import` | import a session document (`name`/`force` create new; `session` rebuilds in place) |
| `GET /api/fs/list` `/api/fs/read` | the in-app browser: `?files=json` lists pickable files; `read` returns a small UTF-8 text file for the import preview |
| `GET /api/tracks`, `GET /api/events?after=N` | registry reads and the append-only event log (incremental cursor) |
| `GET /api/tracks/artists?ids=…`, `POST /api/tracks/artists/enrich` | read recovered artists / queue a bounded recovery pass |
| `POST /api/find` `/search` `/expand-folder`, `POST /api/download` | discovery and download pipelines (same gate) |
| `GET /api/downloads/queue`, `POST /api/downloads/pause|resume|cancel|retry|clear` | the persistent download queue and its worker |
| `GET /api/health` `/api/config` `/api/throttle` `/api/scheduler` | server health, redacted config, live gate timings, scheduler state |

The same server hosts the SPA at `/` and mounts `/media` for the configured
music folder. CORS is open to `localhost`/`127.0.0.1` origins (any port) for
development.

### The graph frontend

Served by the same process from `src/fyp2mp3/web/` — no build step, no CDN (G6
5.1.1 and dagre are vendored). The interesting parts:

- **Layout** is dagre `LR`: parents on the left, recommendations flowing right.
  Multi-parent nodes render as a DAG rather than a tree.
- **Pan and zoom** are app-level pointer handling (a press on empty canvas
  starts a pan, `pointermove` translates the viewport) rather than G6's built-in
  `drag-canvas` behavior, whose synthetic drag stream can stop firing after an
  edit removes a node. The cursor becomes a grabbing hand while panning.
- **Level of detail** scales rendering with the zoom: a colour-coded card when
  far out, artwork plus a centered title in the middle tier, and the full
  artwork + title + artist card when close. Switching tiers is incremental and
  viewport-first, so zooming never bakes hundreds of cards in one frame. At the
  top tier the static card is baked once into an offscreen bitmap and blitted
  from a bounded LRU cache keyed on every visual input.
- **Large graphs** get frustum culling with a buffer margin, batched
  selection/queue repaints, and a `body.is-panning` hint used to suspend
  expensive `backdrop-filter` compositing during gestures.
- **Artist recovery** is patched onto visible nodes live as the background
  lookups land.
- **Session loading** blanks the canvas behind one shared spinner overlay and
  only drops it once the target graph has finished rendering, so switching to a
  heavy session never leaves the previous canvas frozen on screen.

### Metadata round-trip

A download writes standard ID3 tags (title / artist / album) plus a `TXXX`
frame named `fyp2mp3` holding JSON (`{id, url, title, artist, source}`), and
embeds the video thumbnail as a front-cover `APIC` in ID3v2.3 (the widest-
compatibility version, empty APIC description for GStreamer/Rhythmbox). Cover
art is normalized to a square, bar-free baseline 1000×1000 JPEG and verified
after writing, so a file never claims artwork it doesn't have. `inspect` reads
all of it back; `expand` uses the embedded ids as its seeds, which is what makes
the library self-describing.

### Tests

The suite runs the real CLI against fresh copies of fixture MP3s (originals are
never mutated), with YouTube and artwork fetching mocked offline. Every test
carries a stable case id and the run writes a Markdown report.

```bash
./run_tests.sh              # full suite + report (tests/reports/test_report.md)
./run_tests.sh --no-report  # skip writing the report
./run_tests.sh --e2e        # include the real-YouTube end-to-end suite
```

The `run_tests.sh` wrapper is bash (macOS/Linux/Windows-Git-Bash); from any OS
the plain equivalent is:

```bash
python -m pytest tests/ --ignore=tests/test_e2e.py -q
```

`tests/steps.py` holds the shared fixtures, runners and assertions; the report
lists each case with inline tracebacks for failures.

#### Continuous integration (Linux + macOS + Windows)

`.github/workflows/tests.yml` runs the whole offline suite on
**ubuntu-latest, macos-latest and windows-latest** for Python **3.11 and 3.14**
(6 jobs, plus a `run_tests.sh` wrapper job on Ubuntu), so a change that works
on Linux is verified to behave the same on the other platforms. It triggers on
every push to `master` and every pull request, and can be run on demand:

- In the browser: **Actions → tests → Run workflow**. The inputs let you pick
  the runner OSes / Python versions (JSON arrays) and tick `e2e` to also run
  the real-YouTube suite.
- From a terminal with [`gh`](https://cli.github.com/):

  ```bash
  gh workflow run tests.yml                       # full matrix
  gh workflow run tests.yml -f os='["windows-latest"]' -f python='["3.14"]'
  gh workflow run tests.yml -f e2e=true           # include tests/test_e2e.py

  gh run watch                                    # live progress of the latest run
  gh run list --workflow tests.yml                # recent runs
  gh run view <run-id> --log-failed               # failure details
  gh run download <run-id>                        # per-OS test reports
  ```

Each job uploads the Markdown report (`tests/reports/test_report.md`) as the
artifact `test-report-<os>-py<version>`, and its summary prints the pass/fail
counts plus any failure tracebacks under the run's **Summary** tab. The
`e2e` input defaults to off: like locally, the end-to-end suite only runs with
`FYP2MP3_E2E=1` because it hits real YouTube.

### Roadmap

The finder currently uses YouTube's radio mix (`RD<video_id>`) and `ytsearch`.
Future sources, all behind the same `Track` shape: YouTube's "Up next"
recommendation graph, Spotify/Last.fm artist relations, and MusicBrainz for
recording/artist disambiguation.

</details>

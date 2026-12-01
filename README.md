# Songipy — Spotify Playlist Generator

Automatically generate Spotify playlists from your own library and listening history, and organize them into real folders on your account.

The project uses your **saved library** (for genre playlists), your **listening history** (imported from a Spotify data export and continuously polled), and Spotify's **internal rootlist API** (for real playlist folders that the public Web API can't create).

## Features

- **Genre playlists** (`sync-genres`) — your saved tracks grouped by their artists' genres, one timestamped playlist per genre (only genres with ≥ 50 songs).
- **Date-range album playlists** (`sync-albums`) — every album you've recently listened to, grouped into playlists by time window: `Last 7 Days`, `Last 30 Days`, `Days 8-14`, `Last 90 Days`. Albums play back-to-back in a random order (shuffled fresh on every run).
- **Listening history** — one-time `import` of a 2023+ Spotify data export, plus a continuous `poll` that records new plays every 15 minutes (local cron on the server).
- **Real folders** (`organize`) — files all `Songipy/…` playlists into real Spotify folders using the web player's internal API (local-only).
- **Interactive album picker** (`picker`) — a local web app that lists recently-listened albums and albums you've recently saved to your library; pick whole albums, order or shuffle them, preview tracklists, and generate a fresh Spotify playlist (local-only).
- **Folder-style naming** — all generated playlists are named `Songipy/Albums/…` and `Songipy/Genres/…` so they group together even before `organize` is run.
- **Rate-limit safe** — automatic `429` retry with `Retry-After` backoff on every Spotify API call.

## Requirements

- **Python 3.12** (managed by `uv`, pinned in `.python-version`)
- **[uv](https://docs.astral.sh/uv/)** for dependencies, the venv, and the lockfile
- A **Spotify for Developers** app (Client ID + a redirect URI of `http://127.0.0.1:8080/callback`)
- **Storage**: a Postgres URL (e.g. Neon) in production; plain SQLite for local dev/tests
- **Optional, for `organize`**: Playwright + a dedicated Chrome/Chromium profile logged into open.spotify.com

## Setup

```powershell
# 1. Install dependencies (creates .venv + uv.lock)
uv sync

# 2. Configure the environment
Copy-Item .env.example .env
# edit .env — set SPOTIFY_CLIENT_ID, SPOTIFY_REFRESH_TOKEN (after step 3), DATABASE_URL

# 3. Log in once to mint a refresh token (opens a browser)
uv run python -m app auth

# 4. Import your Spotify data export (2023+ only; a .zip or extracted folder of
#    Streaming_History_*.json, where rows carry spotify_track_uri)
uv run python -m app import "path\to\MyData.zip"
```

`.env` is gitignored. Never commit it, `.tokens.json`, or the Client ID.

> **Import format**: only Spotify exports from **2023 onward** are supported. Rows must carry `spotify_track_uri`; older exports (`trackName`/`artistName`/`msPlayed`, no URI) have no track identity and are skipped. Import streams one JSON file at a time and upserts in batches, so large exports don't need to fit in memory.

### Environment variables

| Variable | Purpose | Default |
|---|---|---|
| `SPOTIFY_CLIENT_ID` | Spotify app Client ID | — |
| `SPOTIFY_REDIRECT_URI` | OAuth redirect (must match the app's registered URI) | `http://127.0.0.1:8080/callback` |
| `SPOTIFY_REFRESH_TOKEN` | Long-lived token for headless/cloud use | — |
| `SPOTIFY_TOKEN_CACHE` | Where the interactive token is cached | `.tokens.json` |
| `DATABASE_URL` | `postgresql://…` (prod) or `sqlite:///path` / `sqlite:///:memory:` (dev) | — |
| `SPOTIFY_CHROME_PROFILE` | Dedicated browser profile dir for `organize` | `.spotify-chrome-profile/` |
| `SPOTIFY_CHROME_CHANNEL` | Installed browser for `organize` (`chrome`, `msedge`); unset = bundled Chromium | *(unset)* |
| `SPOTIFY_USERNAME` | Account username override for `organize` (else derived from `spotify.me()`) | — |
| `FOLDER_SYNC_HEADLESS` | `1` to run the `organize` browser headless | `0` |
| `GENRE_TRACK_SELECTION` | `sync-genres` track-selection mode: `all` (no dedupe), `listened` (rank by local listen stats), `popular` (rank by track popularity) | `listened` |
| `GENRE_MAX_TRACKS_PER_ALBUM` | Max tracks one album may contribute to a genre playlist (`listened`/`popular` modes) | `5` |
| `PICKER_PASSWORD` | Optional convenience gate for the `picker` web app; unset/empty disables the login requirement | — |
| `PICKER_URL_PREFIX` | Subpath the `picker` app also answers under (reverse-proxy mount point); empty disables prefix handling | `/picker` |

## Usage

```powershell
uv run python -m app <command> [--dry-run] [--top N]
```

| Command | Description |
|---|---|
| `auth` | Interactive login; caches the token in `.tokens.json` |
| `import <path>` | Import a 2023+ Spotify data export (zip or directory; rows need `spotify_track_uri`) into the listens DB |
| `poll` | Fetch recent plays and store new ones (runs every 15 min via a local cron on the server; GitHub Actions is a manual fallback) |
| `recent [N]` | Print the last N listens from the DB (default 10) |
| `sync-genres` | Create per-genre playlists from saved tracks (`--tracks {all,listened,popular}`) |
| `sync-albums` | Create per-date-window album playlists from recent listens |
| `organize` | Move `Songipy/…` playlists into real Spotify folders |
| `prune` | Delete all `Songipy/…` playlists you own (`--dry-run` to preview; live run requires `--yes`) |
| `picker` | Serve the interactive album picker web app (local-only) |

Global flags:

- `--dry-run` — compute and print what would happen without writing to Spotify (for `organize`, no browser is launched; playlists are still read via the Web API).
- `--top N` — limit saved tracks (`sync-genres`) or albums per window (`sync-albums`; with the shuffled album order, `--top` picks a random subset).

`sync-genres` also accepts:

- `--tracks {all,listened,popular}` — how to select/dedupe saved tracks per album within each genre playlist (default `listened`, or the `GENRE_TRACK_SELECTION` env var). `all` keeps current behavior (no dedupe, no DB read); `listened` ranks each album's tracks by local listen stats; `popular` ranks by track popularity. See "How playlists are generated".

### Typical flow

```powershell
uv run python -m app import my_spotify_data.zip      # once, with your export
uv run python -m app sync-genres --dry-run           # preview
uv run python -m app sync-genres                     # create genre playlists
uv run python -m app sync-albums --dry-run
uv run python -m app sync-albums                     # create album playlists
uv run python -m app organize --dry-run
uv run python -m app organize                        # file them into real folders
uv run python -m app prune --dry-run                 # list old generated playlists
uv run python -m app prune --yes                     # delete them permanently
```

## How playlists are generated

- **Genres**: tracks are tagged with every genre of their artists (`artists` endpoint, batched 50/call). A playlist is created per genre, but only if it would hold ≥ `MIN_PLAYLIST_TRACKS` (50) tracks. By default (`--tracks listened`) the saved tracks are first filtered to those with listening history, then deduped per album so a single album can't dominate a genre playlist: albums contributing more than `GENRE_MAX_TRACKS_PER_ALBUM` (5) listened tracks keep only their top-5 most-listened tracks, ranked by play count, then ms played, then track number. Tracks with no listening history are dropped entirely (an album you've saved but never played contributes nothing); a single listened track from an otherwise-unplayed album still makes it in. The per-album cap applies to the listened subset, so an album whose tracks were all filtered out contributes nothing. Local-file tracks and tracks without album metadata are never deduped by the per-album cap, though they are still subject to the listening-history filter. Dedupe runs *before* the 50-track floor, so the floor reflects the final playlist size. `--tracks all` disables dedupe (no DB read); `--tracks popular` ranks each album's listened tracks by track popularity (missing popularity = least popular) with no extra API calls.
- **Albums**: listens in the DB are grouped into time windows defined by `ALBUM_WINDOWS` in `src/app/config.py` (last 7/30/90 days and the 8–14-day-ago week). An album counts as "listened to" if ≥ `MIN_TRACKS_PER_ALBUM` (3) distinct tracks were played in the window. Each window becomes one playlist with the albums' full track lists back-to-back, in a random order (shuffled per run so repeat runs produce different sequences). When several Spotify releases share an album name, the release owning the most **distinct** played tracks is used (so a single can't stand in for the full album).
- **Names**: `Songipy/Albums/<window> — <UTC timestamp>` and `Songipy/Genres/<genre> — <UTC timestamp>` (`PLAYLIST_ROOT` is configurable; set it to `""` to disable the prefix). A fresh timestamped playlist is created on every run — nothing is overwritten.

## Real folders (`organize`, local-only)

The public Spotify Web API has **no folder support**, so `organize` drives the web player's **internal rootlist API** (`https://spclient.wg.spotify.com/playlist/v2/user/<username>/rootlist`), which the Spotify web app itself uses. It launches a browser, captures the session headers from a single intercepted request, then reads/writes the folder tree via `fetch`.

- **Layout is flat**: creates `Songipy Albums` and `Songipy Genres` and moves the matching `Songipy/…` playlists into them. (Nested `Songipy → Albums/Genres` is a future enhancement.)
- **Idempotent**: already-created folders and already-placed playlists are skipped; re-running is a no-op.
- **Auth**: requires a dedicated logged-in profile (`SPOTIFY_CHROME_PROFILE`; default `.spotify-chrome-profile/`). Log in once manually. Bundled Chromium by default; use `SPOTIFY_CHROME_CHANNEL` for an installed browser.
- **Dry-run is browser-free**: `organize --dry-run` lists the plan using Web API data only.
- **Local-only**: it needs an interactive browser session, so it must **never** be added to the GitHub Actions poll workflow.

> Note: automating the web player's internal API is unofficial and subject to Spotify's terms. Keep usage low-volume and personal.

## Interactive album picker (`picker`, local-only)

`picker` starts a local web app that turns your recent listening into a hand-curated playlist:

```powershell
uv run python -m app picker                 # serves on http://0.0.0.0:8765
uv run python -m app picker --port 9000 --host 127.0.0.1
```

- The page lists albums you've recently listened to from the local DB (≥ 3 distinct tracks played) and albums you've recently saved to your library (by `added_at`), both filtered by the same window selector (last 7 / 30 / 90 days). Library-only albums are tagged **library**; covers/artists/track counts come live from Spotify. An album that is both played and saved appears once, as a listened row.
- Rows are merged and sorted by a single recency key — last played for listened albums, date added for library albums.
- Saved-album data is cached in-process for ~2 minutes, so an album you just saved may only appear after the cache expires (the service is long-lived).
- Track→album metadata for listened rows is cached in-process for ~2 minutes too (`create_app(album_metadata_cache_ttl=...)`; `<= 0` disables it), so window switching doesn't refetch Spotify.
- The list is capped at 50 albums (`MAX_ALBUMS`) shared across both sources; with a large library, newest-first library rows can push older listened rows off the list.
- Pick whole albums, reorder them (drag-and-drop, or ↑/↓ on touch), shuffle the *album* order, and preview each album's full tracklist. The playlist title is editable and defaults to `Album picks YYYY-MM-DD HH:MM` (UTC).
- **Generate** always creates a **new** public playlist in your account. The resulting playlist is **not** `Songipy/`-prefixed, so `organize` won't file it and `prune` won't clean it up — that's intentional: picks are user-curated one-offs.
- **Auth**: optional `PICKER_PASSWORD`. When set, the page shows a one-time login and all `/api/*` routes return `401` without a session cookie. It is an *inconvenience* gate for a trusted LAN (plain HTTP), not real security; leave it unset for local convenience.
- **URLs**: a manual run serves `http://127.0.0.1:8765` and `http://<host>:8765` (it binds `0.0.0.0` by default). On the server it is also exposed to the tailnet at `https://vmi3640480.tailfa15d9.ts.net/picker` through Tailscale Serve — that URL is **Tailscale-only**, so every device that opens it must be on the tailnet.
- **Subpath-safe**: `PICKER_URL_PREFIX` (default `/picker`) makes the app answer both at the root and under the prefix, so it keeps working whether the reverse proxy strips the prefix before forwarding or not. Set it to `""` to disable prefix handling. Trailing-slash requests (e.g. `/picker/api/albums/`) are normalized to the canonical route rather than answered with a slash-redirect, so a proxy-mounted `Location` can never escape the mount.
- **Local-only**: the app needs a live Spotify session (via the normal auth/refresh-token flow) and serves an interactive page, so it must **never** be added to the GitHub Actions poll workflow.

### Always-on hosting (systemd user service)

Run the picker as a systemd **user** service so it survives reboots and Paseo/session resets. Put the unit at `~/.config/systemd/user/songipy-picker.service` with exactly this content:

```
[Unit]
Description=Songipy album picker web app
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=/home/nathan/dev/songipy
ExecStart=/home/nathan/dev/songipy/.venv/bin/python -m app picker --host 127.0.0.1 --port 8765
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
```

Enable it once (and allow it to start without an active login session):

```bash
loginctl enable-linger $USER
systemctl --user daemon-reload
systemctl --user enable --now songipy-picker
```

The service binds `127.0.0.1`, so it is reachable only through the Tailscale proxy. A manual `uv run python -m app picker` keeps its default `0.0.0.0` binding.

### Tailscale Serve (tailnet-only)

One-time setup on the server:

```bash
tailscale serve --bg --https=443 --set-path=/picker http://127.0.0.1:8765
```

The first run prompts you to enable HTTPS for the tailnet — follow the `login.tailscale.com` link it prints. This exposes the picker at `https://vmi3640480.tailfa15d9.ts.net/picker` to tailnet devices only. Undo it with `tailscale serve reset`.

## Pruning generated playlists (`prune`)

`sync-genres`/`sync-albums` create a fresh timestamped playlist on every run, so they accumulate over time. `prune` deletes every `Songipy/…` playlist you own (when `PLAYLIST_ROOT` is empty it matches the `Albums/…`/`Genres/…` prefixes instead), leaving other playlists untouched.

- **`prune --dry-run`** — lists the count and each playlist that would be deleted; no API mutations.
- **`prune --yes`** — performs the deletion via `current_user_unfollow_playlist`. Deletion is **permanent** (Spotify playlists can't be restored), so the live path refuses to run without `--yes` and exits non-zero.

## Continuous polling

`poll` runs every 15 minutes from a local cron on the server (`uv run python -m app poll`, log at `~/.songipy-poll.log`). `.github/workflows/poll.yml` remains as a manual fallback, dispatched with `gh workflow run poll.yml`; it requires the same GitHub repository secrets:

- `SPOTIFY_CLIENT_ID`
- `SPOTIFY_REFRESH_TOKEN`
- `DATABASE_URL`

The poller writes new plays into the DB so `sync-albums` always reflects your current listening without re-importing.

## Development

```powershell
uv run ruff check src tests        # lint
uv run ruff format src tests       # format
uv run pytest -q                   # tests (SQLite only — never a live Postgres/Spotify)
```

- Dependencies: edit `pyproject.toml` / `uv add <pkg>`, then `uv sync`.
- Tests run against `sqlite:///:memory:`; the Postgres path is covered by the live `organize`/import flows, not unit tests.
- Subagents (opencode): `project-planner` (planning), `build-worker` (implementation), `code-reviewer` (review + lint/test). See `AGENTS.md`.

## Project layout

```
src/app/
  __main__.py      # CLI (auth, import, poll, recent, sync-genres, sync-albums, organize, prune, picker)
  auth.py          # PKCE + refresh-token auth
  db.py            # Postgres/SQLite storage layer (listens table)
  timestamps.py    # canonical ISO-8601 UTC parse/format helpers
  import_history.py# streaming Spotify export parser (2023+ exports only)
  poll.py          # recently-played poller
  library.py       # saved tracks / album track pagination
  classify.py      # artist genres -> per-genre track lists
  albums.py        # recent-albums grouping by date windows
  config.py        # environment settings, playlist windows/names, selection modes
  picker.py        # FastAPI app for the interactive album picker (local-only)
  picker_logic.py  # picker pure logic (album grouping, track flattening)
  playlists.py     # playlist creation + batched track insertion
  folder_plan.py   # playlist-name -> folder mapping (pure)
  rootlist.py      # internal rootlist response parser (pure)
  folders.py       # Playwright driver for the internal rootlist API
  static/picker.html  # picker page markup + client-side JS
  api.py           # rate-limit (429) retry helper
tests/             # pytest suite (SQLite only)
.github/workflows/poll.yml
.github/workflows/ci.yml
```

## Keeping this README current

Update `README.md` in the **same commit** as any change to commands, environment variables, behavior, or setup steps. `AGENTS.md` carries the same rule for future agent sessions.
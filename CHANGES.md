# SUBORDIE — Claude revision (`subordie-app_Claude`)

Improvements on the `_grok` base. Same architecture, same sacred `creator_intelligence`
core, local Windows PostgreSQL + pgvector. Nothing rewritten for its own sake — every
change targets the handoff's known issues, pgvector performance, YouTube sync, or the
refined-neon UI direction.

## What changed

### Backend (`app.py`)
- **Config from environment / `.env`.** No hardcoded `secret_key` or DB password in
  source. Falls back to a random key if unset. `python-dotenv` loads `.env` automatically.
- **Connection pool** (`psycopg2.pool.ThreadedConnectionPool`) replaces opening a fresh
  DB connection on every request — big latency win under load.
- **Batched embeddings.** CSV seed now encodes all ~3,771 notes in one `embed_many()`
  pass with `batch_size=128` instead of looping `encode()` per row. Minutes → seconds.
- **Normalized vectors everywhere** (`normalize_embeddings=True`). Cosine distance `<=>`
  is now exact and consistent between seed, sync, and live keyword queries.
- **pgvector tuning baked in:** HNSW index created with `m=16, ef_construction=128`;
  per-connection `SET hnsw.ef_search` (env `SUBORDIE_HNSW_EF_SEARCH`, default 60);
  `ANALYZE` after the bulk seed; supporting btree indexes on membership / queue / source.
- **Deck bounding reads from the DB** (`playlist_memberships` joined to `user_playlists`)
  instead of the old hardcoded `YOUR_ACTUAL_*_PLAYLIST_ID_HERE` placeholders.
- **Search no longer requires login.** Vector discovery works unauthenticated; YouTube
  auth is only used to enrich results with real thumbnails.
- **New endpoints:** `/api/health` (pgvector version + channel count) and `/api/stats`.
- Hardened error handling and `try/finally` connection return on every route.

### Frontend (`public/index.html` + `public/matrix-engine.js`)
- **Fixes the frontend/backend mismatch** (KNOWN_ISSUES #5). The old `matrix-engine.js`
  implemented almost none of the functions the page called and pointed at DOM IDs that
  didn't exist. The new engine implements **every** handler: `generateSemanticWeb`,
  `refreshQueue`, `syncWatchLater`, `toggleLockCenter`, `toggleManipulation`,
  `loadChannelVideos`, deck-bar population from `/api/my-playlists`, queue rendering,
  node thumbnails, telemetry stats, comments, toasts, and an `/api/health` status line.
- **Refined neon cyberpunk.** Deep-ink base with restrained cyan/magenta/mint accents,
  glassmorphism panels, real type hierarchy (Orbitron display · Space Grotesk body ·
  JetBrains Mono data), subtle scanlines and phosphor glow instead of full neon assault.
- Genre-colored peer nodes, ForceAtlas2 physics, non-blocking toasts (no more `alert()`).

### New files
- `config/pgvector_tuning.sql` — run once after `CREATE EXTENSION vector;` for peak perf.
- `.env.example`, `.gitignore`, updated `requirements.txt` (adds `python-dotenv`).

## Setup (local Windows Postgres + pgvector)

1. Install pgvector into your Postgres 16 and confirm: `CREATE EXTENSION vector;`
2. `pip install -r requirements.txt`
3. `copy .env.example .env` and fill in `SUBORDIE_DB_PASSWORD` (+ a secret key).
4. **Copy static assets from `_grok`** (not duplicated here):
   - `public/vis-network.min.js`
   - `public/videos/RetroIntroShorts.mp4`
   - `config/client_secret.json`
   - `YT-text-All-June_CLEAN.csv` (or `channels.csv`)
5. `python app.py` — first run creates the schema, seeds + embeds the CSV, then serves on
   `http://127.0.0.1:5000`.
6. After the seed (or any big sync) run `config/pgvector_tuning.sql` once to lock in the
   tuned HNSW index and refresh statistics.
7. Visit `/auth/login` to connect YouTube, then `My Decks` / `Sync Watch Later` populate.

## Verified
- Every DOM id referenced by `matrix-engine.js` exists in `index.html`.
- Every `fetch()` in the engine maps to a real route in `app.py` with a matching shape.
- All `onclick` handlers in `index.html` are defined in the engine.

## Round 2 — auto-growth features

### Daily-queue bulk import
- New `POST /api/admin/import-queue`. Paste lines as `Channel | Title | url | notes`
  (only channel required; `#` comments and blanks ignored; YouTube URLs auto-parsed to IDs).
- **Unknown channels are embedded into `creator_intelligence`** on import
  (`source='daily_queue_import'`) so they're immediately searchable — keeps the brain coherent.
- UI: a collapsible "Bulk Import Queue" panel in the sidebar (+ Add → textarea → Import).

### @FunDumb auto-sync scheduler (grows on its own)
- **In-app APScheduler** runs the @FunDumb sync on a cron (default: weekly, Sun 03:00;
  env `SUBORDIE_SYNC_DAY` / `SUBORDIE_SYNC_HOUR` / `SUBORDIE_SYNC_ENABLED`).
- Why in-app and not a Cowork scheduled task: your Flask server is `127.0.0.1`, unreachable
  from outside, so the scheduler lives inside the app and runs whenever the server is up.
- **Token persistence:** on first `/auth/login` the refresh token is saved to
  `config/token.json` (gitignored). The scheduler refreshes and reuses it — no live session
  needed. `get_youtube()` now prefers the live session, falls back to the saved token.
- New `GET /api/admin/scheduler-status` (cadence, next run, token state, last result).
- UI: a "Sync Now" button + live scheduler status line under My Decks.
- Requires `apscheduler` (added to requirements). If it's not installed the app still runs;
  auto-sync just stays disabled with a console note.

### Asset fix
- `index.html` now loads vis-network from CDN (9.1.9), so the missing local
  `vis-network.min.js` no longer matters.

## Round 3 — web-hosting prep (self-host from desktop → subordie.com)

Goal: make the app safe and correct to serve on the public web, for the chosen path of
self-hosting from the Windows desktop behind Cloudflare Tunnel.

### Backend (`app.py`)
- **`ProxyFix` behind a proxy/tunnel.** When `SUBORDIE_BEHIND_PROXY=1`, the app trusts
  `X-Forwarded-Host/Proto` so `url_for(_external=True)` builds the real public URL
  (`https://subordie.com/oauth2callback`) instead of `http://127.0.0.1`. Without this the
  Google OAuth `redirect_uri` mismatches and web login fails. Sets `PREFERRED_URL_SCHEME=https`.
- **OAuth insecure-transport is now conditional + fail-safe.** Previously
  `OAUTHLIB_INSECURE_TRANSPORT=1` was hardcoded in `__main__` (and wouldn't run under a WSGI
  server anyway). Now set at module level: defaults ON for local dev, auto-OFF when
  `SUBORDIE_BEHIND_PROXY=1`, overridable via `SUBORDIE_INSECURE_OAUTH`.
- **`bootstrap()` extracted.** The DB-pool / schema / model / seed / scheduler warm-up moved
  out of `__main__` into a `bootstrap()` function so the production entry can call it (a WSGI
  server imports `app` and never runs `__main__` — this was the open TODO in HOSTING_GAMEPLAN).

### New files
- **`serve.py`** — production entry using **waitress** (not gunicorn: gunicorn is Unix-only;
  waitress runs on Windows). Calls `bootstrap()` then serves. Documented to run as a SINGLE
  process so the in-app scheduler fires exactly once.
- **`DEPLOY_FROM_DESKTOP.md`** — full runbook for the desktop path: pgvector via WSL2 (no
  Windows compiling), seed + verify via `/api/health`, run via `serve.py`, expose to
  subordie.com with Cloudflare Tunnel, OAuth for the live domain, run-as-service, launch checklist.
  Also documents why the **Nebra Rock Pi (2 GB RAM)** can't host the model and why **Namecheap
  shared Postgres** can't run pgvector.

### Dependencies / config
- `requirements.txt`: added `waitress==3.0.0`.
- `.env.example`: added `SUBORDIE_BEHIND_PROXY`, `SUBORDIE_INSECURE_OAUTH`,
  `SUBORDIE_BIND_HOST`, `SUBORDIE_WAITRESS_THREADS`.

## Not done (needs your machine / decisions)
- Couldn't execute against your Postgres or run Python here (no DB access / sandbox in this
  session), so the SQL and app are reviewed-correct but not run end-to-end on your data.
- Daily-queue bulk import UI and external-signals ingestion remain future work.
- Local avatar caching (download thumbnails to `public/avatars/`) recommended before real
  public traffic, so the server isn't hot-linking Google's CDN per visitor.

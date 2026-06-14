# SuborDie — Neural Matrix Engine 🛰️

**subordie.com** — a high-signal discovery engine that maps YouTube creator networks
using local deep-learning embeddings and native database vector search. Not cable
television. A group of talented people sharing perspectives and pointing you toward the
next creator worth your attention.

> *The only prescription is more subscription.*
> Finding your passions and what inspires you is its own form of health and safety.

---

## Vision

Make subordie.com the place people who genuinely love YouTube go to find their next
favorite creator. Everything flows through one sacred table — `creator_intelligence` —
which holds every channel's identity, tags, and a 384-dim semantic embedding. Vector
similarity surfaces creators who *feel* related, your @FunDumb playlists bound the search
to taste you trust, and the whole web grows itself as you explore.

---

## Stack

- **Backend:** Python 3.13 / Flask
- **Database:** PostgreSQL 16 (local, EDB build) + `pgvector` (HNSW, cosine)
- **Embeddings:** HuggingFace `sentence-transformers` — `all-MiniLM-L6-v2` (384-dim, normalized)
- **Frontend:** Vis-Network (graph) + refined-neon UI
- **Auth/Data:** Google OAuth → YouTube Data API v3
- **Scheduler:** APScheduler (in-app weekly @FunDumb auto-sync)

---

## Repository (`subordie-app_Claude/`)

```text
subordie-app_Claude/
├── app.py                      # Flask server: OAuth, pgvector search, sync, scheduler
├── requirements.txt            # Python deps (psycopg2-binary>=2.9.10, apscheduler, dotenv)
├── .env                        # Local config (gitignored) — port, DB, sync cadence
├── .env.example                # Template
├── YT-text-All-June_CLEAN.csv  # Seed dataset (~3,771 channels)
├── config/
│   ├── client_secret.json      # Google OAuth client (gitignored)
│   ├── token.json              # Persisted refresh token for background sync (gitignored)
│   └── pgvector_tuning.sql     # One-time HNSW tuning + ANALYZE
└── public/
    ├── index.html              # Workspace portal (refined neon)
    ├── matrix-engine.js         # Frontend controller (graph, sidebar, admin actions)
    └── blueprint.html          # This project's status / architecture page
```

---

## Data model (unchanged core, the sacred brain)

- `creator_intelligence` — **the single source of truth.** name, youtube_channel_id,
  content_type, passions[], vibe_tags[], `embedding vector(384)`, raw_notes, subs, source.
- `user_playlists` + `playlist_memberships` — your @FunDumb decks as living, queryable data.
- `daily_watch_queue` — personal intent signal (Watch Later + bulk imports).
- `external_interest_signals` — future: X bookmarks, GitHub stars, browser data.

Never duplicate channel data. Everything references `creator_intelligence`.

---

## What works today

- **Semantic web** — search a creator or concept; pgvector returns the nearest channels
  with a real score spread. Hybrid score blends cosine similarity + passion/vibe overlap.
- **Branch exploration** — double-click any node to re-seed the web from that channel.
- **Deck bounding** — restrict a search to channels inside a specific @FunDumb playlist.
- **Reveal Avatars** — resolve real YouTube IDs + thumbnails for the visible web; skips
  already-known channels, persists results, reports quota spent.
- **Channel telemetry** — click a node for live stream, subs/views/likes, latest + most-viewed.
- **Bulk queue import** — paste `Channel | Title | url | notes`; unknown channels get embedded.
- **@FunDumb sync** — pulls every playlist, absorbs new channels with real embeddings.
- **Auto-sync scheduler** — weekly, in-app, using a persisted refresh token.
- **Health/stats** — `/api/health`, `/api/stats`, `/api/admin/scheduler-status`.

---

## Setup (local Windows Postgres + pgvector)

1. `pip install -r requirements.txt`
2. Copy `.env.example` → `.env`; set `SUBORDIE_APP_PORT` (e.g. 5555 — avoids EDB's 8080),
   DB password if needed, and a secret key.
3. Ensure pgvector is installed: `CREATE EXTENSION vector;` in `subordie_db`.
4. Confirm assets present: `client_secret.json`, the CSV, intro video.
5. `python app.py` → first run creates schema, seeds + embeds the CSV.
6. Run `config/pgvector_tuning.sql` once for the tuned HNSW index.
7. **Enable YouTube Data API v3** in your Google Cloud project, and add
   `http://127.0.0.1:<port>/oauth2callback` to the OAuth client's redirect URIs.
8. Open `http://127.0.0.1:<port>` → **Connect YouTube** → explore.

### One-time maintenance
- After any big change to notes/data: `POST /api/admin/reembed` (rebuilds all vectors
  from name + content_type + notes — fixes empty-notes collisions).

---

## Quota reality (YouTube Data API — 10,000 units/day free)

- `search` = **100 units** (only used to resolve a name → channel ID, once per channel).
- `channels` / `videos` / `playlistItems` / `commentThreads` = **1 unit**.
- Resolved IDs are **persisted forever** → each channel costs quota once, then ~free.
- `Reveal Avatars` capped at 12 channels/click (`SUBORDIE_RESOLVE_CAP`).
- Heavy the first days of exploring; flattens to near-zero as the DB fills in.

---

## Roadmap

**Near term**
- Background ID resolution that respects quota (lazy, persisted — mostly done).
- Enrich thin/empty-notes channels with live YouTube descriptions, then re-embed.
- Tune hybrid scoring weights (passions vs vibe vs cosine) now that vectors are solid.

**Later phases**
- External signals ingestion (X bookmarks, GitHub stars, browser bookmarks).
- Subscriber-momentum signals; channel drift detection.
- Public discovery interface at subordie.com.
- Semantic comment routing; automated deck pruning.

---

**Mantra:** This data is the centre of all I care about. Every decision protects and
enriches `creator_intelligence`. We will succeed in this mission.

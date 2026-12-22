# SuborDie Studio

Claude's own version of the site. It sits beside the live app and does not edit it.

## Run it

    run_studio.bat          (or: python studio.py)

Then open http://127.0.0.1:5556. Postgres must be running. The live app can be up at the
same time on 5555; Studio loads its own copy of the embedding model (about 0.5 GB of RAM).

First thing to press: **Fresh → Refresh likes**. That re-reads your Liked playlist once
(about 100 quota units) and stores when you liked each video and each creator's real
YouTube ID. Until then, Fresh can only watch creators whose ID is already on file.

## How it relates to the live app

Studio imports `..\subordie-app_Claude\app.py` and reuses its database, embedding model,
YouTube login and `.env`. No secrets are copied here. It adds one table (`studio_likes`)
and fills in missing `youtube_channel_id` values; it changes nothing else.

| File | What it is |
|---|---|
| `studio.py` | Owner gate, taste lanes, Fresh feed, Explore modes, creator panel |
| `taste.py` | The maths (clustering, variety re-ranking, scoring). No database, unit-testable |
| `public/` | The site: `index.html`, `studio.js`, local `vis-network.min.js` |
| `tests/smoke_test.py` | 108 checks against a throwaway Postgres + pgvector |
| `data/` | Cached title vectors (rebuilt automatically if deleted) |

## What is different from the live site

**Owner gate.** A request that arrives through the Cloudflare tunnel is a visitor. Visitors
can explore the map and see what creators on it just uploaded. They cannot use your saved
YouTube token, see your likes, touch the queue, or call any admin route. You are the owner
on the machine itself, or from anywhere via `https://<site>/owner?key=...` once
`SUBORDIE_STUDIO_OWNER_KEY` is set in the core `.env`. Set `SUBORDIE_SECRET_KEY` too, or
the unlock is forgotten on every restart.

**Lanes instead of one taste score.** Your liked-video titles are clustered into up to 10
lanes (poker, crypto mining, AI, ...). A video only has to fit one lane.

**Fresh replaces Mission Briefing.** Three shelves, each with a one-line explanation:
- *For you*: new uploads from creators you already like. Each row says why
  ("You've liked 28 videos from PokerGO · fits your poker lane").
- *New to you*: new uploads from creators you have never liked who sit near a lane.
- *On this map*: newest uploads from whatever is on the graph right now.

**Explore modes.** Focused, Diverse, Fresh faces, Bridge (`poker + woodworking`), Wildcard.
Lane chips under the search bar start a map from a lane.

**Queue.** "Up next" shows only what you deliberately queued. The 5,000 liked videos are
hidden behind "Show liked backlog".

**Quota.** The creator panel lists uploads from RSS (free). The live site spends 100-200
units per click on `search.list`.

## Added 2026-11-30

**YtWatch is the queue.** Studio finds your YouTube playlist named `YtWatch` by itself and
reads it every 15 minutes. Its videos lead "Up next", most recently added first. Studio only
reads: it never changes anything on YouTube, and a video taken out of the playlist stays in
Studio until you mark it watched here. (`studio_ytwatch` table; rows are never deleted.)

**Real time.** Every timestamp is sent as UTC and shown in the viewer's own time zone.
Fresh defaults to newest first, re-reads creator feeds every 10 minutes, and labels live
streams and scheduled premieres instead of dating them from when they were scheduled.

**Visitors are view-only.** They can explore their own map, and look at your Fresh feed,
lanes and queue. They cannot change anything, force a re-scan, see like counts, or see the
liked backlog.

**Hosting.** See `DEPLOY_STUDIO.md` and `Dockerfile`.

## Added 2026-12-21 (after an outside review)

- Public routes are an exact list; `SUBORDIE_LOCAL_IS_OWNER=0` on the server makes the owner key the only way in.
- `/owner` is a sign-in form (key is not in the URL); `/owner/logout` locks again. Hardened cookies and headers.
- Fresh serves the cached feed at once and re-scans in the background.
- Explore also matches a typed word against creator names, tags and notes.
- Refresh likes adds liked creators the brain didn't have.
- `robots.txt`; vertical intro video on phones and tablets.

## Added 2026-12-22

The Queue is now **new releases you picked**: a video from one of your playlists, or one you
liked, shows only if it was released in the last `SUBORDIE_STUDIO_NEW_DAYS` (default 30).
Older videos stay stored. The owner has an "All playlist videos" switch; visitors do not.
Each sync also reads your newest `SUBORDIE_STUDIO_RECENT_LIKES` likes (default 100).

## Settings (optional, in the core `.env`)

    SUBORDIE_STUDIO_PORT=5556
    SUBORDIE_STUDIO_OWNER_KEY=            # long random string; enables /owner?key=
    SUBORDIE_STUDIO_LANES=10              # 3-16
    SUBORDIE_STUDIO_FRESH_HOURS=168       # how far back "fresh" looks
    SUBORDIE_STUDIO_FEED_LIMIT=220        # creator feeds scanned per refresh
    SUBORDIE_STUDIO_SCHEDULER=0           # 1 only if Studio runs INSTEAD of the live app
    SUBORDIE_STUDIO_QUEUE_PLAYLISTS=YtWatch,gottawanna,Kaile,Poker,elTool3d,elMaker,KarlandKathy,Recovere,Soloyolo,GPPOO,Pottery,Solder   # playlist titles, comma-separated
    SUBORDIE_STUDIO_YTWATCH_MINUTES=15    # 5-240
    SUBORDIE_STUDIO_YTWATCH_SYNC=1        # 0 turns the background playlist read off
    SUBORDIE_STUDIO_LIVE_CHECK=1          # 0 skips the live/premiere lookup (about 2 quota per scan)

## Test

    pip install pgserver
    python tests/smoke_test.py

Runs the real `studio.py` and the real core `app.py` against a temporary database. The
embedding model and YouTube RSS are faked, so it needs no downloads and no network.

## Not verified yet

- It has not been run against your real database or the real embedding model.
- Lane names come from matching each lane to a fixed topic list; on real data some may
  need the list in `studio.py` (`TOPICS`) extended.
- The page has been exercised in a simulated browser with sample data, not looked at.

# -*- coding: utf-8 -*-
"""
SUBORDIE // app.py  (Claude revision)
-------------------------------------
Improvements on the _grok base. Local Windows PostgreSQL + pgvector.

Key upgrades vs base:
  - Config from environment / .env (no hardcoded secret_key or password in source)
  - psycopg2 connection POOL instead of opening a fresh connection every call
  - BATCHED embedding encode for the CSV seed (orders of magnitude faster than per-row)
  - L2-NORMALIZED embeddings everywhere -> cosine distance is exact + consistent
  - pgvector tuned: HNSW build params (m / ef_construction) + per-session hnsw.ef_search
  - Deck bounding now reads from the DB (playlist_memberships) instead of hardcoded IDs
  - /api/health, /api/stats, /api/channel-neighbors helpers
  - Hardened error handling around YouTube + DB calls

The mantra: this data is the centre of all I care about.
The only prescription is more subscription.
"""
import os
import json
import atexit
import threading
from datetime import timedelta

import numpy as np
import pandas as pd
from flask import Flask, request, redirect, url_for, session, jsonify, Response

# --- optional .env loading (no hard dependency) ---
try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
except Exception:
    pass

# --- Core Google OAuth & YouTube API Modules ---
import google_auth_oauthlib.flow
from google.auth.transport.requests import Request as GoogleRequest
from google.oauth2.credentials import Credentials
import googleapiclient.discovery

# --- Deep-Learning & Database Dependencies ---
from sentence_transformers import SentenceTransformer
import psycopg2
from psycopg2 import pool as pgpool
from psycopg2.extras import execute_values
from pgvector.psycopg2 import register_vector

# ========================================================
# CONFIG
# ========================================================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CLIENT_SECRETS_FILE = os.path.join(BASE_DIR, "config", "client_secret.json")
# Persisted OAuth token — lets the background scheduler act as you without a live session.
TOKEN_FILE = os.path.join(BASE_DIR, "config", "token.json")

# @FunDumb auto-sync cadence (cron). Default: weekly, Sunday 03:00 local.
SYNC_CRON_DAY = os.getenv("SUBORDIE_SYNC_DAY", "sun")
SYNC_CRON_HOUR = int(os.getenv("SUBORDIE_SYNC_HOUR", "3"))
SYNC_ENABLED = os.getenv("SUBORDIE_SYNC_ENABLED", "1") == "1"

# Queue vault: side SQLite DB snapshotted every N hours (clamped 2-4) so queued
# videos are never lost, even across Postgres resets or queue clears.
VAULT_FILE = os.path.join(BASE_DIR, "config", "queue_vault.sqlite")
VAULT_HOURS = min(4, max(2, int(os.getenv("SUBORDIE_QUEUE_VAULT_HOURS", "3"))))

# Mission Briefing: scan enough personally relevant channels to find current uploads,
# then keep the visible feed recent. Public YouTube RSS does not consume API quota.
BRIEFING_FEED_LIMIT = min(500, max(30, int(os.getenv("SUBORDIE_BRIEFING_FEED_LIMIT", "160"))))
BRIEFING_MAX_AGE_HOURS = min(720, max(24, int(os.getenv("SUBORDIE_BRIEFING_MAX_AGE_HOURS", "168"))))
BRIEFING_FRESH_LIMIT = min(30, max(1, int(os.getenv("SUBORDIE_BRIEFING_FRESH_LIMIT", "24"))))
BRIEFING_TOTAL_LIMIT = 30

CSV_FILE_PATH = os.path.join(BASE_DIR, "YT-text-All-June_CLEAN.csv")
if not os.path.exists(CSV_FILE_PATH):
    CSV_FILE_PATH = os.path.join(BASE_DIR, "channels.csv")

DB_HOST = os.getenv("SUBORDIE_DB_HOST", "localhost")
DB_NAME = os.getenv("SUBORDIE_DB_NAME", "subordie_db")
DB_USER = os.getenv("SUBORDIE_DB_USER", "postgres")
DB_PASS = os.getenv("SUBORDIE_DB_PASSWORD", "")
DB_PORT = os.getenv("SUBORDIE_DB_PORT", "5432")

# pgvector recall/speed knob. Higher = better recall, slower. 40-100 is a good range.
HNSW_EF_SEARCH = int(os.getenv("SUBORDIE_HNSW_EF_SEARCH", "60"))
EMBED_DIM = 384

app = Flask(__name__, static_folder="public", static_url_path="")
app.secret_key = os.getenv("SUBORDIE_SECRET_KEY") or os.urandom(32).hex()
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=30)

# Behind a reverse proxy / tunnel (nginx, Cloudflare Tunnel), trust the forwarded
# Host + Proto headers so url_for(..., _external=True) builds the REAL public URL
# (https://subordie.com/oauth2callback) instead of http://127.0.0.1:5000/...
# Without this, the Google OAuth redirect_uri mismatches and login fails on the web.
# Off by default (local dev); enable by setting SUBORDIE_BEHIND_PROXY=1 in prod.
if os.getenv("SUBORDIE_BEHIND_PROXY", "0") == "1":
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    # When tunneled, the public scheme is https — make Flask agree so cookies + redirects match.
    app.config["PREFERRED_URL_SCHEME"] = "https"

# Local dev talks plain HTTP on 127.0.0.1, which oauthlib refuses by default. Allow it
# locally; in production (behind the HTTPS proxy) it MUST be off. Defaults to ON only
# when NOT behind a proxy, so a forgotten flag on the server still fails safe.
_default_insecure = "0" if os.getenv("SUBORDIE_BEHIND_PROXY", "0") == "1" else "1"
if os.getenv("SUBORDIE_INSECURE_OAUTH", _default_insecure) == "1":
    os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"

SCOPES = [
    "https://www.googleapis.com/auth/youtube.force-ssl",
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/yt-analytics.readonly",
]

EMBEDDING_MODEL = None
DB_POOL = None


# ========================================================
# DB CONNECTION POOL
# ========================================================
def init_db_pool():
    """One pool for the whole process. Cheap to borrow, no per-request TCP handshake."""
    global DB_POOL
    if DB_POOL is not None:
        return
    DB_POOL = pgpool.ThreadedConnectionPool(
        minconn=1,
        maxconn=int(os.getenv("SUBORDIE_DB_MAXCONN", "10")),
        host=DB_HOST, dbname=DB_NAME, user=DB_USER, password=DB_PASS, port=DB_PORT,
    )


def get_conn():
    if DB_POOL is None:
        init_db_pool()
    conn = DB_POOL.getconn()
    register_vector(conn)
    # Per-connection recall knob for HNSW search.
    with conn.cursor() as c:
        c.execute("SET hnsw.ef_search = %s;", (HNSW_EF_SEARCH,))
    return conn


def put_conn(conn):
    if conn is not None and DB_POOL is not None:
        DB_POOL.putconn(conn)


@atexit.register
def _close_pool():
    if DB_POOL is not None:
        DB_POOL.closeall()


# ========================================================
# EMBEDDINGS
# ========================================================
def load_semantic_pipeline():
    global EMBEDDING_MODEL
    print("[SUBORDIE] Booting Sentence-Transformers (all-MiniLM-L6-v2)...")
    EMBEDDING_MODEL = SentenceTransformer("all-MiniLM-L6-v2")
    print("[SUBORDIE] Neural transformer online.")


def build_embed_text(name, content_type=None, notes=None):
    """
    Construct the text we actually embed. Combining name + content_type + notes makes
    channels with empty/'nan' notes still land in a meaningful spot in vector space
    (instead of every empty-notes channel colliding on the literal string 'nan').
    """
    parts = []
    if name and str(name).strip():
        parts.append(str(name).strip())
    if content_type and str(content_type).strip().lower() not in ("", "nan", "none"):
        parts.append(str(content_type).strip())
    if notes and str(notes).strip().lower() not in ("", "nan", "none"):
        parts.append(str(notes).strip())
    return ". ".join(parts) if parts else (str(name) or "unknown")


def embed_one(text):
    """Return a unit-normalized float32 vector for a single string."""
    v = EMBEDDING_MODEL.encode(text or "", convert_to_numpy=True, normalize_embeddings=True)
    return v.astype(np.float32)


def embed_many(texts):
    """Batched, normalized encode. Massively faster than looping embed_one()."""
    return EMBEDDING_MODEL.encode(
        list(texts),
        convert_to_numpy=True,
        normalize_embeddings=True,
        batch_size=int(os.getenv("SUBORDIE_EMBED_BATCH", "128")),
        show_progress_bar=True,
    ).astype(np.float32)


# ========================================================
# SCHEMA
# ========================================================
def init_vector_db():
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute("CREATE EXTENSION IF NOT EXISTS vector;")
        # Cache resolved channel avatars so the graph lights up for free on every future load.
        cur.execute("ALTER TABLE IF EXISTS creator_intelligence ADD COLUMN IF NOT EXISTS thumbnail_url TEXT;")

        cur.execute("""
            CREATE TABLE IF NOT EXISTS creator_intelligence (
                channel_name TEXT PRIMARY KEY,
                youtube_channel_id TEXT UNIQUE,
                content_type TEXT,
                passions TEXT[],
                vibe_tags TEXT[],
                embedding vector(384),
                raw_notes TEXT,
                subscriber_count BIGINT,
                handle TEXT,
                thumbnail_url TEXT,
                last_enriched_at TIMESTAMPTZ DEFAULT NOW(),
                source TEXT DEFAULT 'seed'
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS user_playlists (
                id SERIAL PRIMARY KEY,
                youtube_playlist_id TEXT UNIQUE NOT NULL,
                title TEXT NOT NULL,
                description TEXT,
                item_count INT,
                last_synced_at TIMESTAMPTZ DEFAULT NOW()
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS playlist_memberships (
                playlist_id INT REFERENCES user_playlists(id) ON DELETE CASCADE,
                channel_name TEXT REFERENCES creator_intelligence(channel_name) ON DELETE CASCADE,
                position INT,
                video_title TEXT,
                video_id TEXT,
                added_to_playlist_at TIMESTAMPTZ,
                PRIMARY KEY (playlist_id, channel_name)
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS daily_watch_queue (
                id SERIAL PRIMARY KEY,
                queued_date DATE NOT NULL DEFAULT CURRENT_DATE,
                channel_name TEXT REFERENCES creator_intelligence(channel_name),
                video_id TEXT,
                video_title TEXT,
                source TEXT,
                notes TEXT,
                created_at TIMESTAMPTZ DEFAULT NOW()
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS external_interest_signals (
                id SERIAL PRIMARY KEY,
                source TEXT NOT NULL,
                external_id TEXT,
                title TEXT,
                url_or_text TEXT,
                resolved_channel_name TEXT REFERENCES creator_intelligence(channel_name),
                raw_embedding vector(384),
                captured_at TIMESTAMPTZ DEFAULT NOW(),
                UNIQUE (source, external_id)
            );
        """)

        # Queue ordering + watched tracking (YouTube-style Play Next / Play Last).
        cur.execute("ALTER TABLE IF EXISTS daily_watch_queue ADD COLUMN IF NOT EXISTS position DOUBLE PRECISION;")
        cur.execute("ALTER TABLE IF EXISTS daily_watch_queue ADD COLUMN IF NOT EXISTS watched_at TIMESTAMPTZ;")
        cur.execute("UPDATE daily_watch_queue SET position = id WHERE position IS NULL;")

        # HNSW index with explicit, tuned build parameters.
        # m = graph connectivity, ef_construction = build-time candidate list.
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_creator_embedding
            ON creator_intelligence USING hnsw (embedding vector_cosine_ops)
            WITH (m = 16, ef_construction = 128);
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_creator_youtube_id ON creator_intelligence(youtube_channel_id);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_membership_channel ON playlist_memberships(channel_name);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_queue_created ON daily_watch_queue(created_at DESC);")

        conn.commit()
        cur.close()
    finally:
        put_conn(conn)


# ========================================================
# SEED FROM CSV  (batched embeddings)
# ========================================================
TECH_RULES = {
    "woodworking": ["woodwork", "wood", "carpenter", "carpentry", "craftsman"],
    "linux": ["linux", "kernel", "ubuntu", "arch", "foss"],
    "emulation": ["emulation", "retroarch", "handheld", "console", "ps5", "nes"],
    "cybersecurity": ["cybersecurity", "hack", "exploit", "jailbreak", "security", "malware"],
    "open-source": ["open-source", "github", "git", "coding", "software"],
    "hardware": ["hardware", "repasting", "gpu", "cpu", "pc", "motherboard", "3d print", "3dprinting", "bambu"],
}
VIBE_RULES = {
    "highly-technical": ["engineer", "developer", "tutorials", "code", "programming", "chipset"],
    "essayist": ["documentary", "essay", "history", "deep-dive", "retrospective"],
    "commentary": ["commentary", "review", "opinions", "thoughts", "drama", "shitpost"],
}


def seed_database_from_csv():
    if not os.path.exists(CSV_FILE_PATH):
        print("[SUBORDIE WARNING] CSV asset missing. Skipping seed.")
        return

    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM creator_intelligence;")
        if cur.fetchone()[0] > 0:
            print("[SUBORDIE DB] Profiles present. Skipping seed cycle.")
            cur.close()
            return

        df = pd.read_csv(CSV_FILE_PATH)
        df = df.dropna(subset=["Channel Name"])
        df["Channel Name"] = df["Channel Name"].astype(str).str.strip()
        df = df[df["Channel Name"] != ""]
        df = df.drop_duplicates(subset=["Channel Name"], keep="first")
        print(f"[SUBORDIE DB] Encoding {len(df)} channels (batched)...")

        names = df["Channel Name"].tolist()
        notes_list = [str(n) if pd.notna(n) and str(n) != "nan" else "" for n in df["Notes"]]
        ctypes = [str(c) for c in df["Content Type"]]

        # Embed name + content_type + notes so empty-notes channels are still meaningful.
        texts = [build_embed_text(n, c, nt) for n, c, nt in zip(names, ctypes, notes_list)]
        vectors = embed_many(texts)  # one batched pass

        insert_data = []
        for name, notes, ctype, vec in zip(names, notes_list, ctypes, vectors):
            low = notes.lower()
            passions = [p for p, ks in TECH_RULES.items() if any(k in low for k in ks)] or ["general"]
            vibes = [v for v, ks in VIBE_RULES.items() if any(k in low for k in ks)] or ["standard"]
            insert_data.append((name, ctype, passions, vibes, vec, notes))

        execute_values(
            cur,
            """
            INSERT INTO creator_intelligence
                (channel_name, content_type, passions, vibe_tags, embedding, raw_notes)
            VALUES %s
            ON CONFLICT (channel_name) DO NOTHING
            """,
            insert_data,
        )
        conn.commit()
        # Help the planner immediately after a big load.
        cur.execute("ANALYZE creator_intelligence;")
        conn.commit()
        print(f"[SUBORDIE DB] Seeded {len(insert_data)} creator vectors.")
        cur.close()
    finally:
        put_conn(conn)


# ========================================================
# FUNDUMB SYNC  (central growth engine)
# ========================================================
def resolve_fundumb_channel_id(youtube):
    try:
        resp = youtube.channels().list(part="id,snippet", forHandle="FunDumb").execute()
        if resp.get("items"):
            return resp["items"][0]["id"]
    except Exception as e:
        print(f"[FUNDUMB] forHandle failed: {e}")
    try:
        sr = youtube.search().list(q="@FunDumb", type="channel", part="id,snippet", maxResults=3).execute()
        for item in sr.get("items", []):
            if "fundumb" in item["snippet"].get("title", "").lower():
                return item["id"]["channelId"]
    except Exception as e:
        print(f"[FUNDUMB] search fallback failed: {e}")
    return None


def ensure_channel_in_intelligence(youtube, channel_title, youtube_channel_id):
    """Make sure a channel exists in creator_intelligence.

    Returns (canonical_channel_name, was_newly_added). `canonical_channel_name` is the
    name AS STORED in the table — which can differ from YouTube's current display name
    if the channel was seeded under another name or later renamed. Callers MUST use the
    returned name for any FK reference (e.g. playlist_memberships.channel_name); using
    the raw YouTube title is what caused the foreign-key violations. Returns (None, False)
    if the channel could not be ensured."""
    if not channel_title:
        return (None, False)
    conn = get_conn()
    try:
        cur = conn.cursor()
        # Match on either the display name OR the stable YouTube ID, and pull back the
        # canonical stored name so membership rows reference a name that really exists.
        cur.execute(
            "SELECT channel_name, youtube_channel_id FROM creator_intelligence "
            "WHERE channel_name ILIKE %s OR youtube_channel_id = %s LIMIT 1;",
            (channel_title, youtube_channel_id),
        )
        existing = cur.fetchone()
        if existing:
            canonical, existing_id = existing
            if youtube_channel_id and not existing_id:
                cur.execute(
                    "UPDATE creator_intelligence SET youtube_channel_id = %s WHERE channel_name = %s",
                    (youtube_channel_id, canonical),
                )
                conn.commit()
            cur.close()
            return (canonical, False)

        if not youtube_channel_id:
            sr = youtube.search().list(q=channel_title, type="channel", part="id", maxResults=1).execute()
            if sr.get("items"):
                youtube_channel_id = sr["items"][0]["id"]["channelId"]
        if not youtube_channel_id:
            cur.close()
            return (None, False)

        ch = youtube.channels().list(id=youtube_channel_id, part="snippet,statistics").execute()
        item = ch["items"][0] if ch.get("items") else {}
        snippet, stats = item.get("snippet", {}), item.get("statistics", {})
        description = snippet.get("description", "")
        subs = int(stats["subscriberCount"]) if stats.get("subscriberCount") else None
        notes = (description or channel_title).strip() or channel_title
        vector = embed_one(build_embed_text(channel_title, "User Discovered", notes))

        cur.execute("""
            INSERT INTO creator_intelligence
                (channel_name, youtube_channel_id, content_type, passions, vibe_tags,
                 embedding, raw_notes, subscriber_count, source, last_enriched_at)
            VALUES (%s, %s, 'User Discovered', %s, %s, %s, %s, %s, 'fundumb_playlist', NOW())
            ON CONFLICT (channel_name) DO UPDATE SET
                youtube_channel_id = EXCLUDED.youtube_channel_id,
                last_enriched_at = NOW()
            RETURNING channel_name;
        """, (channel_title, youtube_channel_id, ["general"], ["standard"], vector, notes, subs))
        canonical = cur.fetchone()[0]
        conn.commit()
        cur.close()
        print(f"[SUBORDIE] + new channel {canonical} ({youtube_channel_id})")
        return (canonical, True)
    except Exception as e:
        conn.rollback()  # don't hand a poisoned connection back to the pool
        print(f"[SUBORDIE ERROR] enrich {channel_title}: {e}")
        return (None, False)
    finally:
        put_conn(conn)


def sync_fundumb_playlists(youtube):
    print("\n[FUNDUMB SYNC] start...")
    channel_id = resolve_fundumb_channel_id(youtube)
    if not channel_id:
        return {"status": "error", "message": "Could not resolve @FunDumb channel ID"}

    all_playlists = []
    req = youtube.playlists().list(part="snippet,contentDetails", channelId=channel_id, maxResults=50)
    while req:
        resp = req.execute()
        all_playlists.extend(resp.get("items", []))
        req = youtube.playlists().list_next(req, resp)
    try:
        mreq = youtube.playlists().list(part="snippet,contentDetails", mine=True, maxResults=50)
        while mreq:
            resp = mreq.execute()
            for it in resp.get("items", []):
                if not any(p["id"] == it["id"] for p in all_playlists):
                    all_playlists.append(it)
            mreq = youtube.playlists().list_next(mreq, resp)
    except Exception as e:
        print(f"[FUNDUMB SYNC] mine=true skipped: {e}")

    print(f"[FUNDUMB SYNC] {len(all_playlists)} playlists")
    conn = get_conn()
    new_channels, memberships = 0, 0
    try:
        cur = conn.cursor()
        for pl in all_playlists:
            cur.execute("""
                INSERT INTO user_playlists (youtube_playlist_id, title, description, item_count, last_synced_at)
                VALUES (%s, %s, %s, %s, NOW())
                ON CONFLICT (youtube_playlist_id) DO UPDATE SET
                    title = EXCLUDED.title, description = EXCLUDED.description,
                    item_count = EXCLUDED.item_count, last_synced_at = NOW();
            """, (pl["id"], pl["snippet"]["title"], pl["snippet"].get("description", ""),
                  pl["contentDetails"].get("itemCount", 0)))
            cur.execute("SELECT id FROM user_playlists WHERE youtube_playlist_id = %s;", (pl["id"],))
            pid = cur.fetchone()[0]

            ireq = youtube.playlistItems().list(playlistId=pl["id"], part="snippet", maxResults=50)
            position = 0
            while ireq:
                iresp = ireq.execute()
                for it in iresp.get("items", []):
                    position += 1
                    sn = it["snippet"]
                    ch_title = sn.get("videoOwnerChannelTitle") or sn.get("channelTitle")
                    ch_id = sn.get("videoOwnerChannelId")
                    if not (ch_title and ch_id):
                        continue
                    canonical, is_new = ensure_channel_in_intelligence(youtube, ch_title.strip(), ch_id)
                    if not canonical:
                        print(f"[FUNDUMB SYNC] skip membership; couldn't ensure channel {ch_title!r}")
                        continue
                    if is_new:
                        new_channels += 1
                    # Savepoint each membership so one bad row can't abort the whole sync.
                    cur.execute("SAVEPOINT mship;")
                    try:
                        cur.execute("""
                            INSERT INTO playlist_memberships
                                (playlist_id, channel_name, position, video_title, video_id, added_to_playlist_at)
                            VALUES (%s, %s, %s, %s, %s, %s)
                            ON CONFLICT (playlist_id, channel_name) DO UPDATE
                            SET position = EXCLUDED.position, video_title = EXCLUDED.video_title;
                        """, (pid, canonical, position, sn.get("title"),
                              sn.get("resourceId", {}).get("videoId"), sn.get("publishedAt")))
                        cur.execute("RELEASE SAVEPOINT mship;")
                        memberships += 1
                    except Exception as e:
                        cur.execute("ROLLBACK TO SAVEPOINT mship;")
                        print(f"[FUNDUMB SYNC] membership failed for {canonical!r}: {e}")
                ireq = youtube.playlistItems().list_next(ireq, iresp)
        conn.commit()
        cur.close()
    finally:
        put_conn(conn)

    result = {"status": "success", "playlists_synced": len(all_playlists),
              "new_channels_added": new_channels, "total_memberships_recorded": memberships}
    print(f"[FUNDUMB SYNC] done {result}")
    return result


# ========================================================
# AUTH
# ========================================================
@app.route("/")
def index():
    return app.send_static_file("index.html")


def get_oauth_redirect_uri():
    """Return the configured public callback or derive it from the request."""
    configured_uri = os.getenv("SUBORDIE_OAUTH_REDIRECT_URI", "").strip()
    return configured_uri or url_for("oauth2callback", _external=True)


@app.route("/auth/login")
def login():
    flow = google_auth_oauthlib.flow.Flow.from_client_secrets_file(CLIENT_SECRETS_FILE, scopes=SCOPES)
    flow.redirect_uri = get_oauth_redirect_uri()
    auth_url, state = flow.authorization_url(access_type="offline", include_granted_scopes="true", prompt="consent")
    session["state"] = state
    return redirect(auth_url)


@app.route("/oauth2callback")
def oauth2callback():
    state = session.get("state")
    flow = google_auth_oauthlib.flow.Flow.from_client_secrets_file(CLIENT_SECRETS_FILE, scopes=SCOPES, state=state)
    flow.redirect_uri = get_oauth_redirect_uri()
    flow.fetch_token(authorization_response=request.url)
    c = flow.credentials
    creds_dict = {
        "token": c.token, "refresh_token": c.refresh_token, "token_uri": c.token_uri,
        "client_id": c.client_id, "client_secret": c.client_secret,
        "scopes": list(c.scopes) if c.scopes else SCOPES,
    }
    session["credentials"] = creds_dict
    session.permanent = True
    session.modified = True
    # Persist so the background scheduler can act as you even with no live session.
    if c.refresh_token:
        save_token(creds_dict)
    return redirect(url_for("index"))


def save_token(creds_dict):
    try:
        with open(TOKEN_FILE, "w", encoding="utf-8") as f:
            json.dump(creds_dict, f)
        print("[AUTH] Refresh token persisted for background sync.")
    except Exception as e:
        print(f"[AUTH] Could not persist token: {e}")


def load_persisted_youtube():
    """Build a YouTube client from the saved token (for the scheduler). Refreshes if needed."""
    if not os.path.exists(TOKEN_FILE):
        return None
    try:
        with open(TOKEN_FILE, encoding="utf-8") as f:
            creds = Credentials(**json.load(f))
        if creds.expired and creds.refresh_token:
            creds.refresh(GoogleRequest())
            save_token({
                "token": creds.token, "refresh_token": creds.refresh_token, "token_uri": creds.token_uri,
                "client_id": creds.client_id, "client_secret": creds.client_secret,
                "scopes": list(creds.scopes) if creds.scopes else SCOPES,
            })
        return googleapiclient.discovery.build("youtube", "v3", credentials=creds)
    except Exception as e:
        print(f"[AUTH] Background credential load failed: {e}")
        return None


def get_youtube():
    """Return an authed YouTube client or None (prefers live session, falls back to saved token)."""
    if "credentials" in session:
        return googleapiclient.discovery.build("youtube", "v3", credentials=Credentials(**session["credentials"]))
    return load_persisted_youtube()


# ========================================================
# RECOMMENDATION WEB  (native pgvector search)
# ========================================================
@app.route("/api/recommendation-web")
def get_recommendation_web():
    target_input = request.args.get("channel", "").strip()
    playlist_tag = request.args.get("playlist_tag", "").strip().lower()
    count = max(1, min(int(request.args.get("count", "8")), 25))
    # Channels already on the user's map — never return these (guarantees fresh branches).
    exclude = {x.strip().lower() for x in request.args.get("exclude", "").split("|") if x.strip()}
    if not target_input:
        return jsonify({"error": "No query token submitted."}), 400

    youtube = get_youtube()  # optional: used only for thumbnails

    # Deck bounding now comes from the DB, not hardcoded playlist IDs.
    deck_channel_names = []
    if playlist_tag and playlist_tag not in ("all", "global"):
        conn = get_conn()
        try:
            cur = conn.cursor()
            cur.execute("""
                SELECT LOWER(m.channel_name)
                FROM playlist_memberships m
                JOIN user_playlists p ON p.id = m.playlist_id
                WHERE LOWER(p.title) LIKE %s;
            """, (f"%{playlist_tag}%",))
            deck_channel_names = [r[0] for r in cur.fetchall()]
            cur.close()
        finally:
            put_conn(conn)

    conn = get_conn()
    try:
        cur = conn.cursor()
        # Only an exact creator name selects a channel seed. Partial names and ordinary
        # words stay concept searches, so "skateboarding" is not hijacked by a channel
        # such as "Skateboarding Nation".
        cur.execute("""
            SELECT channel_name, content_type, passions, vibe_tags, embedding, youtube_channel_id, thumbnail_url
            FROM creator_intelligence
            WHERE channel_name ILIKE %(exact)s
            ORDER BY subscriber_count DESC NULLS LAST
            LIMIT 1;
        """, {"exact": target_input})
        seed_row = cur.fetchone()

        is_keyword = seed_row is None
        if seed_row:
            seed_name = seed_row[0]
            seed_ct = seed_row[1]
            seed_passions = set(seed_row[2] or [])
            seed_vibes = set(seed_row[3] or [])
            seed_vector = np.asarray(seed_row[4], dtype=np.float32)
            seed_yt_id = seed_row[5]
            seed_thumb = seed_row[6]
            node_label = f"🎯 {seed_name}"
        else:
            seed_name = f"Concept: {target_input.capitalize()}"
            seed_ct, seed_passions, seed_vibes, seed_yt_id, seed_thumb = "Discovery", set(), set(), None, None
            seed_vector = embed_one(target_input)
            node_label = f"⚡ {target_input.upper()} CLUSTER"

        # PERSONAL SIGNAL: channels you've curated (any playlist) or queued/liked.
        # These get a ranking boost so your own crypto/mining channels surface first.
        cur.execute("""
            SELECT LOWER(channel_name) FROM playlist_memberships
            UNION
            SELECT LOWER(channel_name) FROM daily_watch_queue;
        """)
        personal = {r[0] for r in cur.fetchall()}

        candidates = {}

        # Keyword searches are lexical-first. Exact PostgreSQL tag/content-type matches
        # outrank full-text matches, which both outrank semantic-only neighbors.
        if is_keyword:
            lexical_params = {
                "query": target_input,
                "exact": target_input,
                "seed": seed_vector,
                "seed_name": seed_name,
                "deck": deck_channel_names,
            }
            deck_filter = "AND LOWER(channel_name) = ANY(%(deck)s)" if deck_channel_names else ""
            cur.execute(f"""
                SELECT channel_name, content_type, passions, vibe_tags,
                       (embedding <=> %(seed)s) AS distance, youtube_channel_id, thumbnail_url,
                       CASE
                           WHEN content_type ILIKE %(exact)s
                             OR EXISTS (
                                 SELECT 1
                                 FROM unnest(
                                     COALESCE(passions, ARRAY[]::TEXT[])
                                     || COALESCE(vibe_tags, ARRAY[]::TEXT[])
                                 ) AS tag
                                 WHERE tag ILIKE %(exact)s
                             )
                           THEN 2 ELSE 1
                       END AS lexical_tier,
                       ts_rank_cd(
                           to_tsvector('english', concat_ws(' ',
                               COALESCE(channel_name, ''),
                               COALESCE(content_type, ''),
                               COALESCE(array_to_string(passions, ' '), ''),
                               COALESCE(array_to_string(vibe_tags, ' '), ''),
                               COALESCE(raw_notes, '')
                           )),
                           plainto_tsquery('english', %(query)s)
                       ) AS lexical_rank
                FROM creator_intelligence
                WHERE channel_name != %(seed_name)s
                  AND embedding IS NOT NULL
                  {deck_filter}
                  AND to_tsvector('english', concat_ws(' ',
                      COALESCE(channel_name, ''),
                      COALESCE(content_type, ''),
                      COALESCE(array_to_string(passions, ' '), ''),
                      COALESCE(array_to_string(vibe_tags, ' '), ''),
                      COALESCE(raw_notes, '')
                  )) @@ plainto_tsquery('english', %(query)s)
                ORDER BY lexical_tier DESC, lexical_rank DESC, distance ASC
                LIMIT 80;
            """, lexical_params)
            for name, ct, passions, vibes, dist, yt_id, thumb_url, tier, text_rank in cur.fetchall():
                candidates[name] = {
                    "name": name, "ct": ct, "passions": passions, "vibes": vibes,
                    "dist": dist, "yt_id": yt_id, "thumb": thumb_url,
                    "lexical_tier": int(tier), "lexical_rank": float(text_rank or 0.0),
                }

        if deck_channel_names:
            cur.execute("""
                SELECT channel_name, content_type, passions, vibe_tags,
                       (embedding <=> %s) AS distance, youtube_channel_id, thumbnail_url
                FROM creator_intelligence
                WHERE channel_name != %s AND LOWER(channel_name) = ANY(%s)
                ORDER BY embedding <=> %s LIMIT 80;
            """, (seed_vector, seed_name, deck_channel_names, seed_vector))
        else:
            cur.execute("""
                SELECT channel_name, content_type, passions, vibe_tags,
                       (embedding <=> %s) AS distance, youtube_channel_id, thumbnail_url
                FROM creator_intelligence
                WHERE channel_name != %s
                ORDER BY embedding <=> %s LIMIT 80;
            """, (seed_vector, seed_name, seed_vector))

        for name, ct, passions, vibes, dist, yt_id, thumb_url in cur.fetchall():
            candidates.setdefault(name, {
                "name": name, "ct": ct, "passions": passions, "vibes": vibes,
                "dist": dist, "yt_id": yt_id, "thumb": thumb_url,
                "lexical_tier": 0, "lexical_rank": 0.0,
            })

        scored = []
        for candidate in candidates.values():
            name = candidate["name"]
            ct = candidate["ct"]
            passions = candidate["passions"]
            vibes = candidate["vibes"]
            dist = candidate["dist"]
            yt_id = candidate["yt_id"]
            thumb_url = candidate["thumb"]
            cos_sim = 1.0 - float(dist)
            if is_keyword:
                score = (
                    candidate["lexical_tier"] * 2.0
                    + min(candidate["lexical_rank"], 1.0)
                    + cos_sim
                )
            else:
                p_overlap = len(seed_passions & set(passions or []))
                v_overlap = len(seed_vibes & set(vibes or []))
                score = p_overlap * 0.2 + v_overlap * 0.1 + cos_sim * 0.7
                if ct == seed_ct:
                    score += 0.15
            # Personal curation is king: boost channels from your playlists/queue so they
            # rank above generic matches (while still gated by semantic relevance).
            is_personal = name.lower() in personal
            if is_personal:
                score += float(os.getenv("SUBORDIE_PERSONAL_BOOST", "0.30"))
            scored.append({"name": name, "genre": ct, "score": score,
                           "similarity": cos_sim, "youtube_channel_id": yt_id,
                           "thumb": thumb_url, "personal": is_personal})
        cur.close()
    finally:
        put_conn(conn)

    scored.sort(key=lambda x: x["score"], reverse=True)
    if exclude:
        scored = [s for s in scored if s["name"].lower() not in exclude]
    top = scored[:count]

    # Avatars: prefer the cached thumbnail_url (free). For any that are missing but have a
    # youtube id, fetch once (1 unit) and persist so it's free forever after.
    thumb = {}
    if seed_yt_id and seed_thumb:
        thumb[seed_yt_id] = seed_thumb
    for m in top:
        if m["youtube_channel_id"] and m["thumb"]:
            thumb[m["youtube_channel_id"]] = m["thumb"]

    if youtube:
        missing = [seed_yt_id] + [m["youtube_channel_id"] for m in top]
        missing = list({i for i in missing if i and i not in thumb})
        if missing:
            try:
                resp = youtube.channels().list(id=",".join(missing[:50]), part="snippet").execute()
                fetched = {}
                for it in resp.get("items", []):
                    t = it["snippet"].get("thumbnails", {})
                    url = t.get("medium", {}).get("url") or t.get("default", {}).get("url")
                    if url:
                        thumb[it["id"]] = url
                        fetched[it["id"]] = url
                if fetched:
                    conn = get_conn()
                    try:
                        cur = conn.cursor()
                        execute_values(cur, """
                            UPDATE creator_intelligence AS t SET thumbnail_url = d.url
                            FROM (VALUES %s) AS d(yt_id, url)
                            WHERE t.youtube_channel_id = d.yt_id;
                        """, [(k, v) for k, v in fetched.items()])
                        conn.commit()
                        cur.close()
                    finally:
                        put_conn(conn)
            except Exception as e:
                print(f"[THUMB] {e}")

    nodes = [{"id": seed_name, "label": node_label, "group": "center", "value": 32,
              "youtube_channel_id": seed_yt_id}]
    if seed_yt_id and seed_yt_id in thumb:
        nodes[0].update({"image": thumb[seed_yt_id], "shape": "image", "size": 42})
    edges = []
    for m in top:
        star = "★ " if m.get("personal") else ""
        nd = {"id": m["name"], "label": f"{star}{m['name']}\n{int(m['similarity']*100)}%",
              "group": m["genre"], "value": 20, "youtube_channel_id": m["youtube_channel_id"],
              "similarity": round(m["similarity"], 3), "personal": bool(m.get("personal"))}
        if m["youtube_channel_id"] and m["youtube_channel_id"] in thumb:
            nd.update({"image": thumb[m["youtube_channel_id"]], "shape": "image", "size": 30})
        nodes.append(nd)
        edges.append({"from": seed_name, "to": m["name"]})

    return jsonify({"nodes": nodes, "edges": edges, "seed": seed_name, "bounded": bool(deck_channel_names)})


# ========================================================
# PLAYLISTS / QUEUE / SYNC
# ========================================================
@app.route("/api/admin/sync-fundumb-playlists", methods=["POST"])
def trigger_fundumb_sync():
    youtube = get_youtube()
    if not youtube:
        return jsonify({"error": "Login via /auth/login first."}), 401
    try:
        return jsonify(sync_fundumb_playlists(youtube))
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route("/api/my-playlists")
def list_my_playlists():
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT p.title, p.item_count, p.last_synced_at, COUNT(m.channel_name)
            FROM user_playlists p
            LEFT JOIN playlist_memberships m ON m.playlist_id = p.id
            GROUP BY p.id ORDER BY p.last_synced_at DESC;
        """)
        rows = cur.fetchall()
        cur.close()
    finally:
        put_conn(conn)
    return jsonify({"playlists": [
        {"title": r[0], "item_count": r[1], "last_synced": str(r[2]), "tracked_channels": r[3]} for r in rows
    ], "total": len(rows)})


@app.route("/api/recent-queue")
def get_recent_queue():
    """Ordered play queue (unwatched, by position) + recent watch history."""
    limit = request.args.get("limit", 25, type=int)
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT id, queued_date, channel_name, video_title, video_id, source, notes
            FROM daily_watch_queue
            WHERE watched_at IS NULL
            ORDER BY position ASC NULLS LAST, created_at ASC LIMIT %s;
        """, (limit,))
        up_next = cur.fetchall()
        cur.execute("""
            SELECT id, queued_date, channel_name, video_title, video_id, source, notes
            FROM daily_watch_queue
            WHERE watched_at IS NOT NULL
            ORDER BY watched_at DESC LIMIT 10;
        """)
        history = cur.fetchall()
        cur.close()
    finally:
        put_conn(conn)
    def row(r, watched):
        return {"id": r[0], "date": str(r[1]), "channel": r[2], "title": r[3],
                "video_id": r[4], "source": r[5], "notes": r[6], "watched": watched}
    return jsonify({"items": [row(r, False) for r in up_next],
                    "history": [row(r, True) for r in history]})


@app.route("/api/queue/add", methods=["POST"])
def queue_add():
    """Add a video to the queue. Body: {channel, video_id, title, where: 'next'|'last'}"""
    body = request.get_json(silent=True) or {}
    channel = (body.get("channel") or "").strip()
    if not channel:
        return jsonify({"error": "channel required"}), 400
    where = body.get("where", "last")
    conn = get_conn()
    try:
        cur = conn.cursor()
        # FK target must exist — embed unknown channels like import-queue does.
        cur.execute("SELECT 1 FROM creator_intelligence WHERE channel_name = %s;", (channel,))
        if not cur.fetchone():
            vec = embed_one(body.get("title") or channel)
            cur.execute("""
                INSERT INTO creator_intelligence
                    (channel_name, content_type, passions, vibe_tags, embedding, raw_notes, source)
                VALUES (%s, 'Queue Import', %s, %s, %s, %s, 'queue_add')
                ON CONFLICT (channel_name) DO NOTHING;
            """, (channel, ["general"], ["standard"], vec, body.get("title") or channel))
        if where == "next":
            cur.execute("SELECT COALESCE(MIN(position), 0) - 1 FROM daily_watch_queue WHERE watched_at IS NULL;")
        else:
            cur.execute("SELECT COALESCE(MAX(position), 0) + 1 FROM daily_watch_queue WHERE watched_at IS NULL;")
        pos = cur.fetchone()[0]
        cur.execute("""
            INSERT INTO daily_watch_queue (queued_date, channel_name, video_id, video_title, source, position)
            VALUES (CURRENT_DATE, %s, %s, %s, 'graph_add', %s) RETURNING id;
        """, (channel, body.get("video_id"), body.get("title"), pos))
        new_id = cur.fetchone()[0]
        conn.commit()
        cur.close()
        return jsonify({"status": "success", "id": new_id, "where": where})
    except Exception as e:
        conn.rollback()
        return jsonify({"error": str(e)}), 500
    finally:
        put_conn(conn)


@app.route("/api/queue/reorder", methods=["POST"])
def queue_reorder():
    """Move a queue item. Body: {id, action: 'next'|'last'}"""
    body = request.get_json(silent=True) or {}
    qid, action = body.get("id"), body.get("action")
    if not qid or action not in ("next", "last"):
        return jsonify({"error": "id and action ('next'|'last') required"}), 400
    conn = get_conn()
    try:
        cur = conn.cursor()
        if action == "next":
            cur.execute("SELECT COALESCE(MIN(position), 0) - 1 FROM daily_watch_queue WHERE watched_at IS NULL AND id != %s;", (qid,))
        else:
            cur.execute("SELECT COALESCE(MAX(position), 0) + 1 FROM daily_watch_queue WHERE watched_at IS NULL AND id != %s;", (qid,))
        pos = cur.fetchone()[0]
        cur.execute("UPDATE daily_watch_queue SET position = %s, watched_at = NULL WHERE id = %s;", (pos, qid))
        conn.commit()
        cur.close()
        return jsonify({"status": "success"})
    except Exception as e:
        conn.rollback()
        return jsonify({"error": str(e)}), 500
    finally:
        put_conn(conn)


@app.route("/api/queue/watched", methods=["POST"])
def queue_watched():
    """Mark an item watched (or unwatched). Body: {id, undo?}"""
    body = request.get_json(silent=True) or {}
    qid = body.get("id")
    if not qid:
        return jsonify({"error": "id required"}), 400
    conn = get_conn()
    try:
        cur = conn.cursor()
        if body.get("undo"):
            cur.execute("UPDATE daily_watch_queue SET watched_at = NULL WHERE id = %s;", (qid,))
        else:
            cur.execute("UPDATE daily_watch_queue SET watched_at = NOW() WHERE id = %s;", (qid,))
        conn.commit()
        cur.close()
        return jsonify({"status": "success"})
    except Exception as e:
        conn.rollback()
        return jsonify({"error": str(e)}), 500
    finally:
        put_conn(conn)


@app.route("/api/queue/clear", methods=["POST"])
def queue_clear():
    """YouTube-style Clear: mark everything unwatched as watched (history preserved)."""
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute("UPDATE daily_watch_queue SET watched_at = NOW() WHERE watched_at IS NULL;")
        cleared = cur.rowcount
        conn.commit()
        cur.close()
        return jsonify({"status": "success", "cleared": cleared})
    except Exception as e:
        conn.rollback()
        return jsonify({"error": str(e)}), 500
    finally:
        put_conn(conn)


def parse_queue_text(text):
    """
    Parse pasted lines into queue items. One entry per line. Pipe-delimited fields:
        Channel Name | Video Title | video_id_or_url | notes
    Only the first field (channel) is required. Blank lines and '#' comments ignored.
    """
    items = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|")]
        channel = parts[0]
        title = parts[1] if len(parts) > 1 else None
        vid = parts[2] if len(parts) > 2 else None
        notes = parts[3] if len(parts) > 3 else None
        if vid and "youtu" in vid:  # extract id from a URL
            if "v=" in vid:
                vid = vid.split("v=")[1].split("&")[0]
            else:
                vid = vid.rstrip("/").split("/")[-1]
        if channel:
            items.append({"channel": channel, "title": title, "video_id": vid, "notes": notes})
    return items


@app.route("/api/admin/import-queue", methods=["POST"])
def import_queue():
    """
    Bulk-import items into daily_watch_queue.
    Body (JSON): {"text": "Channel | Title | url | notes\\n..."}  OR  {"items": [...]}
    Unknown channels are embedded into creator_intelligence (source='daily_queue_import')
    so the central brain stays coherent and the new channels are searchable.
    """
    body = request.get_json(silent=True) or {}
    source = body.get("source", "manual_import")
    items = body.get("items") or parse_queue_text(body.get("text", ""))
    if not items:
        return jsonify({"error": "No valid items found. One per line: Channel | Title | url | notes"}), 400

    added, new_channels = 0, 0
    conn = get_conn()
    try:
        cur = conn.cursor()
        for it in items:
            channel = (it.get("channel") or "").strip()
            if not channel:
                continue
            # Ensure the channel exists in the core table (FK target) — embed if new.
            cur.execute("SELECT 1 FROM creator_intelligence WHERE channel_name = %s;", (channel,))
            if not cur.fetchone():
                vec = embed_one(it.get("title") or channel)
                cur.execute("""
                    INSERT INTO creator_intelligence
                        (channel_name, content_type, passions, vibe_tags, embedding, raw_notes, source)
                    VALUES (%s, 'Queue Import', %s, %s, %s, %s, 'daily_queue_import')
                    ON CONFLICT (channel_name) DO NOTHING;
                """, (channel, ["general"], ["standard"], vec, it.get("title") or channel))
                new_channels += 1
            cur.execute("""
                INSERT INTO daily_watch_queue (queued_date, channel_name, video_id, video_title, source, notes)
                VALUES (CURRENT_DATE, %s, %s, %s, %s, %s);
            """, (channel, it.get("video_id"), it.get("title"), source, it.get("notes")))
            added += 1
        conn.commit()
        cur.close()
    except Exception as e:
        conn.rollback()
        return jsonify({"error": str(e)}), 500
    finally:
        put_conn(conn)
    return jsonify({"status": "success", "added": added, "new_channels_embedded": new_channels})


def resolve_queue_playlists(youtube):
    """Return [(playlist_id, source_label)] for every queue feed we can actually read.

    IMPORTANT: YouTube removed Data-API access to Watch Later ("WL") and History ("HL")
    years ago — querying them returns an empty list (no error), which is why the old
    Watch-Later sync silently imported nothing. The accessible substitutes are:
      • your Liked videos playlist (resolved from channels.list mine=True), and
      • any playlist you own — set SUBORDIE_QUEUE_PLAYLIST_ID (comma-separated allowed)
        to point at a dedicated "SuborDie Queue" playlist you add videos to.
    """
    feeds = []
    try:
        resp = youtube.channels().list(part="contentDetails", mine=True).execute()
        items = resp.get("items", [])
        if items:
            likes = items[0]["contentDetails"]["relatedPlaylists"].get("likes")
            if likes:
                feeds.append((likes, "liked"))
    except Exception as e:
        print(f"[QUEUE SYNC] could not resolve likes playlist: {e}")
    custom = os.getenv("SUBORDIE_QUEUE_PLAYLIST_ID", "").strip()
    for pid in [p.strip() for p in custom.split(",") if p.strip()]:
        feeds.append((pid, "queue_playlist"))
    return feeds


def ingest_playlist(youtube, playlist_id, source_label):
    """Pull every video from a playlist into the queue. Dedupes on video_id and embeds
    unknown channels so the FK never breaks. Returns number of NEW items added."""
    ireq = youtube.playlistItems().list(playlistId=playlist_id, part="snippet", maxResults=50)
    added = 0
    conn = get_conn()
    try:
        cur = conn.cursor()
        while ireq:
            resp = ireq.execute()
            for it in resp.get("items", []):
                sn = it["snippet"]
                vid = sn.get("resourceId", {}).get("videoId")
                if not vid:
                    continue  # skip non-video / removed entries
                channel = sn.get("videoOwnerChannelTitle") or sn.get("channelTitle", "Unknown")
                title = sn.get("title", "")
                cur.execute("SELECT 1 FROM creator_intelligence WHERE channel_name = %s;", (channel,))
                if not cur.fetchone():
                    vec = embed_one(title or channel)
                    cur.execute("""
                        INSERT INTO creator_intelligence
                            (channel_name, content_type, passions, vibe_tags, embedding, raw_notes, source)
                        VALUES (%s, 'Queue Import', %s, %s, %s, %s, %s)
                        ON CONFLICT (channel_name) DO NOTHING;
                    """, (channel, ["general"], ["standard"], vec, title or channel, source_label))
                cur.execute("""
                    INSERT INTO daily_watch_queue (queued_date, channel_name, video_id, video_title, source)
                    SELECT CURRENT_DATE, %s, %s, %s, %s
                    WHERE NOT EXISTS (SELECT 1 FROM daily_watch_queue WHERE video_id = %s);
                """, (channel, vid, title, source_label, vid))
                added += cur.rowcount
            ireq = youtube.playlistItems().list_next(ireq, resp)
        conn.commit()
        cur.close()
    finally:
        put_conn(conn)
    return added


def ingest_queue_sources(youtube):
    """Sync all API-accessible queue feeds (liked videos + any configured playlists).
    Returns {"added": int, "sources": [...], "errors": [...]}."""
    feeds = resolve_queue_playlists(youtube)
    out = {"added": 0, "sources": [], "errors": []}
    if not feeds:
        out["errors"].append(
            "No accessible feeds. Like some videos, or set SUBORDIE_QUEUE_PLAYLIST_ID "
            "to a playlist you own. (Watch Later can't be read via the YouTube API.)")
        return out
    for pid, label in feeds:
        try:
            n = ingest_playlist(youtube, pid, label)
            out["added"] += n
            out["sources"].append({"label": label, "playlist_id": pid, "added": n})
        except Exception as e:
            out["errors"].append(f"{label}: {e}")
            print(f"[QUEUE SYNC] {label} ({pid}) failed: {e}")
    return out


@app.route("/api/sync-watch-later", methods=["POST"])
def sync_watch_later():
    # Name kept for the existing frontend route; it now syncs liked videos + any
    # configured queue playlist (Watch Later itself is not API-accessible).
    youtube = get_youtube()
    if not youtube:
        return jsonify({"error": "Login via /auth/login first."}), 401
    try:
        result = ingest_queue_sources(youtube)
        result["status"] = "success"
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ========================================================
# QUEUE VAULT  (side SQLite DB — the never-lose-a-video memory)
# ========================================================
def vault_conn():
    import sqlite3
    c = sqlite3.connect(VAULT_FILE)
    c.execute("""
        CREATE TABLE IF NOT EXISTS vault_videos (
            vkey TEXT PRIMARY KEY,
            video_id TEXT,
            channel_name TEXT,
            video_title TEXT,
            source TEXT,
            notes TEXT,
            channel_origin TEXT,
            first_seen TEXT DEFAULT (datetime('now','localtime')),
            last_seen TEXT,
            watched_at TEXT
        );
    """)
    return c


def vault_snapshot():
    """Copy the entire Postgres queue into the SQLite vault (upsert, keeps first_seen)."""
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT q.video_id, q.channel_name, q.video_title, q.source, q.notes,
                   q.watched_at, ci.source
            FROM daily_watch_queue q
            LEFT JOIN creator_intelligence ci ON ci.channel_name = q.channel_name;
        """)
        rows = cur.fetchall()
        cur.close()
    finally:
        put_conn(conn)
    vc = vault_conn()
    try:
        for vid, chan, title, src, notes, watched, origin in rows:
            vkey = vid or f"{chan}|{title}"
            vc.execute("""
                INSERT INTO vault_videos
                    (vkey, video_id, channel_name, video_title, source, notes,
                     channel_origin, last_seen, watched_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now','localtime'), ?)
                ON CONFLICT(vkey) DO UPDATE SET
                    last_seen = datetime('now','localtime'),
                    watched_at = excluded.watched_at,
                    video_title = COALESCE(excluded.video_title, video_title),
                    channel_origin = COALESCE(excluded.channel_origin, channel_origin);
            """, (vkey, vid, chan, title, src, notes, origin,
                  str(watched) if watched else None))
        vc.commit()
        total = vc.execute("SELECT COUNT(*) FROM vault_videos;").fetchone()[0]
    finally:
        vc.close()
    return {"snapshotted": len(rows), "vault_total": total}


LAST_VAULT_RESULT = {"status": "never_run"}


def vault_sync_job():
    """Every VAULT_HOURS: pull fresh liked/queue-playlist items (if token saved), then
    snapshot the whole queue into the side vault."""
    global LAST_VAULT_RESULT
    print("[VAULT] Queue vault sync firing...")
    result = {"watch_later_added": 0}
    youtube = load_persisted_youtube()
    if youtube:
        try:
            sync = ingest_queue_sources(youtube)
            result["watch_later_added"] = sync["added"]  # key kept for the frontend
            result["queue_sources"] = sync["sources"]
            if sync["errors"]:
                result["watch_later_error"] = "; ".join(sync["errors"])
        except Exception as e:
            result["watch_later_error"] = str(e)
            print(f"[VAULT] queue pull failed: {e}")
    else:
        result["watch_later_error"] = "no saved token — visit /auth/login once"
    try:
        result.update(vault_snapshot())
        result["status"] = "success"
        from datetime import datetime as _dt
        result["ran_at"] = _dt.now().isoformat(timespec="seconds")
    except Exception as e:
        result["status"] = "error"
        result["message"] = str(e)
        print(f"[VAULT] snapshot failed: {e}")
    LAST_VAULT_RESULT = result
    print(f"[VAULT] {result}")
    return result


@app.route("/api/vault")
def get_vault():
    limit = request.args.get("limit", 200, type=int)
    vc = vault_conn()
    try:
        rows = vc.execute("""
            SELECT video_id, channel_name, video_title, source, channel_origin,
                   first_seen, last_seen, watched_at
            FROM vault_videos
            ORDER BY (watched_at IS NULL) DESC, first_seen DESC LIMIT ?;
        """, (limit,)).fetchall()
        total, unwatched = vc.execute(
            "SELECT COUNT(*), SUM(CASE WHEN watched_at IS NULL THEN 1 ELSE 0 END) FROM vault_videos;"
        ).fetchone()
    finally:
        vc.close()
    subscribedish = ("fundumb_playlist", "seed")
    return jsonify({
        "total": total or 0, "unwatched": unwatched or 0,
        "vault_hours": VAULT_HOURS, "last_sync": LAST_VAULT_RESULT,
        "items": [{
            "video_id": r[0], "channel": r[1], "title": r[2], "source": r[3],
            "new_channel": (r[4] or "") not in subscribedish,
            "first_seen": r[5], "last_seen": r[6], "watched": bool(r[7]),
        } for r in rows],
    })


@app.route("/api/admin/vault-sync-now", methods=["POST"])
def vault_sync_now():
    return jsonify(vault_sync_job())


# ========================================================
# MISSION BRIEFING  (live agent: queue + fresh uploads, taste-ranked)
# ========================================================
RSS_CACHE = {}                 # channel_id -> (fetched_epoch, entries)
RSS_TTL = 30 * 60
BRIEFING_CACHE = {"at": 0, "data": None}
BRIEFING_TTL = 15 * 60


def fetch_channel_rss(channel_id):
    """YouTube channel uploads via public RSS — zero API quota. ~5 newest videos."""
    import time as _time
    import urllib.request
    import xml.etree.ElementTree as ET
    now = _time.time()
    hit = RSS_CACHE.get(channel_id)
    if hit and now - hit[0] < RSS_TTL:
        return hit[1]
    entries = []
    try:
        url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
        req = urllib.request.Request(url, headers={
            "User-Agent": "SuborDie/1.0 (+https://subordie.com)",
            "Accept": "application/atom+xml, application/xml;q=0.9, */*;q=0.8",
        })
        with urllib.request.urlopen(req, timeout=6) as r:
            root = ET.fromstring(r.read())
        ns = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}
        for e in root.findall("a:entry", ns)[:5]:
            entries.append({
                "video_id": e.findtext("yt:videoId", default="", namespaces=ns),
                "title": e.findtext("a:title", default="", namespaces=ns),
                "published": e.findtext("a:published", default="", namespaces=ns),
            })
        RSS_CACHE[channel_id] = (now, entries)
    except Exception as ex:
        print(f"[BRIEFING] RSS fail {channel_id}: {ex}")
        # A temporary YouTube/network failure must not replace a usable cached feed.
        if hit:
            return hit[1]
    return entries


@app.route("/api/briefing")
def get_briefing():
    """Rank everything Kyle should watch: queued videos (strong intent) plus fresh
    uploads from tracked channels (notification substitute), scored against a taste
    centroid built from his queue history embeddings."""
    import time as _time
    from datetime import datetime, timezone
    from concurrent.futures import ThreadPoolExecutor

    force = request.args.get("refresh") == "1"
    if not force and BRIEFING_CACHE["data"] and _time.time() - BRIEFING_CACHE["at"] < BRIEFING_TTL:
        return jsonify(BRIEFING_CACHE["data"])

    conn = get_conn()
    try:
        cur = conn.cursor()
        # 1) Taste profile: channels he queued; watched ones weigh more.
        cur.execute("""
            SELECT ci.embedding, MAX(CASE WHEN q.watched_at IS NOT NULL THEN 1 ELSE 0 END)
            FROM daily_watch_queue q
            JOIN creator_intelligence ci ON ci.channel_name = q.channel_name
            GROUP BY ci.channel_name, ci.embedding LIMIT 300;
        """)
        profile_rows = cur.fetchall()
        # 2) Unwatched queue (the must-rank set).
        cur.execute("""
            SELECT q.id, q.channel_name, q.video_title, q.video_id, ci.embedding
            FROM daily_watch_queue q
            LEFT JOIN creator_intelligence ci ON ci.channel_name = q.channel_name
            WHERE q.watched_at IS NULL
            ORDER BY q.position ASC NULLS LAST, q.created_at ASC LIMIT 40;
        """)
        queued = cur.fetchall()
        # 3) Channels worth polling for fresh uploads. Queue channels lead, followed by
        # recently active deck channels; the old unordered LIMIT 30 missed most uploads.
        cur.execute("""
            WITH interest AS (
                SELECT channel_name, MAX(activity_at) AS activity_at, MAX(priority) AS priority
                FROM (
                    SELECT channel_name,
                           MAX(COALESCE(watched_at, created_at)) AS activity_at,
                           3 AS priority
                    FROM daily_watch_queue
                    GROUP BY channel_name
                    UNION ALL
                    SELECT pm.channel_name,
                           MAX(COALESCE(pm.added_to_playlist_at, p.last_synced_at)) AS activity_at,
                           2 AS priority
                    FROM playlist_memberships pm
                    JOIN user_playlists p ON p.id = pm.playlist_id
                    GROUP BY pm.channel_name
                ) signals
                GROUP BY channel_name
            )
            SELECT ci.channel_name, ci.youtube_channel_id, ci.embedding
            FROM creator_intelligence ci
            JOIN interest i ON i.channel_name = ci.channel_name
            WHERE ci.youtube_channel_id IS NOT NULL
            ORDER BY i.priority DESC, i.activity_at DESC NULLS LAST,
                     ci.subscriber_count DESC NULLS LAST, ci.channel_name
            LIMIT %s;
        """, (BRIEFING_FEED_LIMIT,))
        tracked = cur.fetchall()
        cur.close()
    finally:
        put_conn(conn)

    # Taste centroid (unit vector).
    centroid = None
    if profile_rows:
        embs = np.array([np.asarray(r[0], dtype=np.float32) for r in profile_rows])
        w = np.array([1.0 if r[1] else 0.7 for r in profile_rows], dtype=np.float32)
        c = (embs * w[:, None]).sum(0)
        n = np.linalg.norm(c)
        centroid = c / n if n else None

    def cos(v):
        if centroid is None or v is None:
            return 0.5
        return float(np.dot(np.asarray(v, dtype=np.float32), centroid))

    # Poll RSS feeds in parallel (each is cached for 30 min).
    fresh_by_channel = {}
    if tracked:
        with ThreadPoolExecutor(max_workers=min(20, len(tracked))) as ex:
            results = ex.map(lambda t: (t[0], t[2], fetch_channel_rss(t[1])), tracked)
            for chan, emb, entries in results:
                fresh_by_channel[chan] = (emb, entries)

    # Collect candidates, then batch-embed all titles at once.
    now_utc = datetime.now(timezone.utc)
    queued_vids = {q[3] for q in queued if q[3]}
    candidates = []   # (kind, payload, channel_emb, title)
    for qid, chan, title, vid, emb in queued:
        candidates.append(("queued", {"id": qid, "channel": chan, "title": title, "video_id": vid}, emb, title or chan or ""))
    seen_fresh_ids = set(queued_vids)
    for chan, (emb, entries) in fresh_by_channel.items():
        for e in entries:
            if not e["video_id"] or e["video_id"] in seen_fresh_ids:
                continue
            try:
                published_at = datetime.fromisoformat(e["published"].replace("Z", "+00:00"))
                age_h = max(0.0, (now_utc - published_at).total_seconds() / 3600)
            except Exception:
                continue
            if age_h > BRIEFING_MAX_AGE_HOURS:
                continue
            seen_fresh_ids.add(e["video_id"])
            candidates.append(("new_upload",
                               {"channel": chan, "title": e["title"], "video_id": e["video_id"],
                                "published": e["published"], "age_hours": round(age_h, 1)},
                               emb, e["title"] or chan))

    title_embs = embed_many([c[3] for c in candidates]) if candidates else []

    items = []
    for (kind, payload, chan_emb, _), t_emb in zip(candidates, title_embs):
        t_match = cos(t_emb)
        c_match = cos(chan_emb)
        if kind == "queued":
            score = 0.45 * t_match + 0.25 * c_match + 0.30   # queued = explicit intent
            reasons = ["In your queue — you already chose this", f"{int(t_match * 100)}% taste match"]
        else:
            age_h = payload["age_hours"]
            recency = max(0.0, 1.0 - (age_h / BRIEFING_MAX_AGE_HOURS))
            score = 0.35 * t_match + 0.25 * c_match + 0.40 * recency
            payload["freshness_tier"] = 2 if age_h <= 24 else (1 if age_h <= 72 else 0)
            reasons = [f"Fresh upload · {int(age_h)}h ago", f"{int(t_match * 100)}% taste match"]
        payload.update({"type": kind, "score": round(min(score, 0.99), 3), "reasons": reasons})
        items.append(payload)

    fresh_items = [i for i in items if i["type"] == "new_upload"]
    queue_items = [i for i in items if i["type"] == "queued"]
    fresh_items.sort(
        key=lambda x: (x.get("freshness_tier", 0), x["score"], -x.get("age_hours", 9999)),
        reverse=True,
    )
    queue_items.sort(key=lambda x: x["score"], reverse=True)
    selected_fresh = fresh_items[:BRIEFING_FRESH_LIMIT]
    queue_slots = BRIEFING_TOTAL_LIMIT - len(selected_fresh)
    selected_items = selected_fresh + queue_items[:queue_slots]
    data = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "taste_profile_channels": len(profile_rows),
        "tracked_feeds": len(tracked),
        "queued_count": len(queued),
        "fresh_count": len(selected_fresh),
        "fresh_candidates": len(fresh_items),
        "fresh_window_hours": BRIEFING_MAX_AGE_HOURS,
        "items": selected_items,
    }
    BRIEFING_CACHE.update({"at": _time.time(), "data": data})
    return jsonify(data)


@app.route("/briefing.xml")
def briefing_rss():
    """The master feed: the ranked briefing as RSS 2.0. Subscribe from any reader.
    Future sources (X posts, etc.) merge into this same feed."""
    from flask import Response
    from xml.sax.saxutils import escape
    data = json.loads(get_briefing().get_data(as_text=True))
    parts = []
    for it in data.get("items", []):
        link = f"https://youtu.be/{it['video_id']}" if it.get("video_id") else "https://subordie.com"
        desc = f"{it.get('channel', '')} — {int(it.get('score', 0) * 100)}% match · " \
               + " · ".join(it.get("reasons", []))
        parts.append(
            "<item>"
            f"<title>{escape(it.get('title') or '(untitled)')}</title>"
            f"<link>{escape(link)}</link>"
            f"<guid isPermaLink=\"false\">{escape(str(it.get('video_id') or it.get('title', '')))}</guid>"
            f"<description>{escape(desc)}</description>"
            f"<category>{escape(it.get('type', ''))}</category>"
            "</item>"
        )
    rss = ('<?xml version="1.0" encoding="UTF-8"?>'
           '<rss version="2.0"><channel>'
           '<title>SUBORDIE // Mission Briefing</title>'
           '<link>https://subordie.com</link>'
           '<description>The only prescription is more subscription — your ranked watch list</description>'
           + "".join(parts) + "</channel></rss>")
    return Response(rss, mimetype="application/rss+xml")


@app.route("/api/channel-videos")
def get_channel_videos():
    youtube = get_youtube()
    if not youtube:
        return jsonify({"error": "Unauthorized."}), 401
    channel_name = request.args.get("channel", "").strip()
    cid = request.args.get("channel_id", "").strip()
    order = request.args.get("order", "recent")
    if not channel_name and not cid:
        return jsonify({"error": "No channel provided."}), 400
    try:
        if not cid:
            sr = youtube.search().list(q=channel_name, type="channel", part="id", maxResults=1).execute()
            if not sr.get("items"):
                return jsonify({"error": "Channel not found."}), 404
            cid = sr["items"][0]["id"]["channelId"]
        yorder = "date" if order == "recent" else "viewCount"
        vr = youtube.search().list(channelId=cid, part="snippet", type="video",
                                   order=yorder, maxResults=12).execute()
        videos = [{
            "videoId": it["id"]["videoId"],
            "title": it["snippet"]["title"],
            "thumbnail": it["snippet"]["thumbnails"].get("medium", {}).get("url")
                         or it["snippet"]["thumbnails"]["default"]["url"],
            "publishedAt": it["snippet"]["publishedAt"],
        } for it in vr.get("items", [])]
        return jsonify({"videos": videos, "channelId": cid, "order": order})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/latest-video")
def get_latest_video():
    youtube = get_youtube()
    if not youtube:
        return jsonify({"error": "Unauthorized."}), 401
    channel_name = request.args.get("channel", "").strip()
    cid = request.args.get("channel_id", "").strip()
    try:
        if not cid:
            sr = youtube.search().list(q=channel_name, type="channel", part="id", maxResults=1).execute()
            if not sr.get("items"):
                return jsonify({"error": "Channel not found."}), 404
            cid = sr["items"][0]["id"]["channelId"]
            # Persist the resolved id so future clicks skip the search and thumbnails work.
            if channel_name:
                try:
                    conn = get_conn()
                    cur = conn.cursor()
                    cur.execute("""
                        UPDATE creator_intelligence SET youtube_channel_id = %s
                        WHERE channel_name ILIKE %s AND youtube_channel_id IS NULL;
                    """, (cid, channel_name))
                    conn.commit()
                    cur.close()
                    put_conn(conn)
                except Exception as e:
                    print(f"[ENRICH] persist id failed: {e}")
        det = youtube.channels().list(id=cid, part="statistics,contentDetails").execute()["items"][0]
        subs = det["statistics"].get("subscriberCount", "0")
        uploads = det["contentDetails"]["relatedPlaylists"]["uploads"]
        vr = youtube.playlistItems().list(playlistId=uploads, part="snippet", maxResults=1).execute()
        if not vr.get("items"):
            return jsonify({"error": "No uploads."}), 404
        vs = vr["items"][0]["snippet"]
        vid = vs["resourceId"]["videoId"]
        stats = youtube.videos().list(id=vid, part="statistics").execute()["items"][0]["statistics"]
        comments = []
        try:
            cr = youtube.commentThreads().list(videoId=vid, part="snippet", maxResults=4, order="time").execute()
            for it in cr.get("items", []):
                top = it["snippet"]["topLevelComment"]["snippet"]
                comments.append({"author": top["authorDisplayName"], "text": top["textDisplay"], "likes": top["likeCount"]})
        except Exception:
            comments = [{"author": "System", "text": "Comments unavailable.", "likes": 0}]
        return jsonify({"videoId": vid, "title": vs["title"], "description": vs["description"],
                        "subscribers": subs, "views": stats.get("viewCount", "0"),
                        "likes": stats.get("likeCount", "0"), "commentCount": stats.get("commentCount", "0"),
                        "recentComments": comments})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ========================================================
# HEALTH / STATS
# ========================================================
@app.route("/api/resolve-web", methods=["POST"])
def resolve_web():
    """
    Resolve YouTube channel IDs + thumbnails for a set of channel names (one web's worth).
    Skips any already-resolved (cost 0). Each new resolution = one search (~100 quota units).
    Persists resolved IDs + thumbnails so they're never paid for again — the spend is a
    one-time investment per channel, after which it's free forever.
    Body: {"channels": ["Name A", "Name B", ...]}  (cap is generous on purpose; raise/lower
    via SUBORDIE_RESOLVE_CAP. We *want* to spend the daily quota building the cache.)
    """
    youtube = get_youtube()
    if not youtube:
        return jsonify({"error": "Connect YouTube first."}), 401

    body = request.get_json(silent=True) or {}
    names = [n.strip() for n in (body.get("channels") or []) if n and n.strip()]
    # Default high: each search is a permanent cache entry, so burning quota now means
    # never paying for that channel again. ~100 searches ≈ the 10k/day default quota.
    cap = int(os.getenv("SUBORDIE_RESOLVE_CAP", "100"))
    names = names[:cap]
    if not names:
        return jsonify({"error": "No channels provided."}), 400

    resolved = {}      # name -> {id, thumb}
    searches = 0
    conn = get_conn()
    try:
        cur = conn.cursor()
        for name in names:
            cur.execute("SELECT youtube_channel_id FROM creator_intelligence WHERE channel_name ILIKE %s LIMIT 1;", (name,))
            row = cur.fetchone()
            cid = row[0] if row else None
            if not cid:
                try:
                    sr = youtube.search().list(q=name, type="channel", part="id", maxResults=1).execute()
                    searches += 1
                    if sr.get("items"):
                        cid = sr["items"][0]["id"]["channelId"]
                        cur.execute("""
                            UPDATE creator_intelligence SET youtube_channel_id = %s
                            WHERE channel_name ILIKE %s AND youtube_channel_id IS NULL;
                        """, (cid, name))
                        conn.commit()
                except Exception as e:
                    print(f"[RESOLVE] search failed for {name}: {e}")
            if cid:
                resolved[name] = {"id": cid, "thumb": None}
        cur.close()
    finally:
        put_conn(conn)

    # channels.list (1 unit/call, max 50 ids each) for all thumbnails — chunked so a
    # cap above 50 still fetches every avatar (previously only the first 50 resolved).
    ids = [v["id"] for v in resolved.values()]
    thumb_calls = 0
    if ids:
        try:
            tmap = {}
            for i in range(0, len(ids), 50):
                resp = youtube.channels().list(id=",".join(ids[i:i + 50]), part="snippet").execute()
                thumb_calls += 1
                for it in resp.get("items", []):
                    t = it["snippet"].get("thumbnails", {})
                    tmap[it["id"]] = t.get("medium", {}).get("url") or t.get("default", {}).get("url")
            for v in resolved.values():
                v["thumb"] = tmap.get(v["id"])
            # Persist thumbnails so they're free on every future web.
            if tmap:
                conn2 = get_conn()
                try:
                    cur2 = conn2.cursor()
                    execute_values(cur2, """
                        UPDATE creator_intelligence AS t SET thumbnail_url = d.url
                        FROM (VALUES %s) AS d(yt_id, url)
                        WHERE t.youtube_channel_id = d.yt_id;
                    """, [(k, v) for k, v in tmap.items() if v])
                    conn2.commit()
                    cur2.close()
                finally:
                    put_conn(conn2)
        except Exception as e:
            print(f"[RESOLVE] thumb fetch failed: {e}")

    quota_spent = searches * 100 + thumb_calls
    return jsonify({"resolved": resolved, "newly_resolved": searches,
                    "already_known": len(resolved) - searches, "quota_spent": quota_spent})


@app.route("/api/admin/reembed", methods=["POST", "GET"])
def reembed_all():
    """
    Rebuild every embedding from (channel_name + content_type + raw_notes) using the
    improved, normalized pipeline. Fixes the 'everything is 100% similar' problem caused
    by old vectors that were encoded from empty/'nan' notes. Safe to re-run.
    """
    conn = get_conn()
    updated = 0
    try:
        cur = conn.cursor()
        cur.execute("SELECT channel_name, content_type, raw_notes FROM creator_intelligence;")
        rows = cur.fetchall()
        if not rows:
            cur.close()
            return jsonify({"status": "empty", "updated": 0})

        BATCH = int(os.getenv("SUBORDIE_REEMBED_BATCH", "500"))
        for start in range(0, len(rows), BATCH):
            chunk = rows[start:start + BATCH]
            texts = [build_embed_text(n, c, nt) for (n, c, nt) in chunk]
            vecs = embed_many(texts)
            payload = [(vecs[i], chunk[i][0]) for i in range(len(chunk))]
            execute_values(
                cur,
                """
                UPDATE creator_intelligence AS t
                SET embedding = d.embedding, last_enriched_at = NOW()
                FROM (VALUES %s) AS d(embedding, channel_name)
                WHERE t.channel_name = d.channel_name
                """,
                payload,
                template="(%s::vector, %s)",
            )
            conn.commit()
            updated += len(chunk)
            print(f"[REEMBED] {updated}/{len(rows)}")

        cur.execute("ANALYZE creator_intelligence;")
        conn.commit()
        cur.close()
    except Exception as e:
        conn.rollback()
        return jsonify({"status": "error", "message": str(e)}), 500
    finally:
        put_conn(conn)
    return jsonify({"status": "success", "updated": updated})


@app.route("/api/admin/export-channels.csv")
def export_channels_csv():
    """Download the whole creator_intelligence table as CSV (everything except the
    384-dim embedding vector, which is meaningless in a spreadsheet). Open in Google
    Sheets / Excel to eyeball what's in the brain. Visit:
        http://127.0.0.1:5555/api/admin/export-channels.csv
    """
    import csv
    import io
    cols = ["channel_name", "handle", "youtube_channel_id", "content_type",
            "passions", "vibe_tags", "subscriber_count", "source",
            "thumbnail_url", "last_enriched_at", "raw_notes"]
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(cols)
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(f"SELECT {', '.join(cols)} FROM creator_intelligence ORDER BY channel_name;")
        for row in cur.fetchall():
            out = []
            for v in row:
                if isinstance(v, (list, tuple)):
                    out.append("; ".join(str(x) for x in v))  # arrays → readable string
                else:
                    out.append("" if v is None else v)
            writer.writerow(out)
        cur.close()
    finally:
        put_conn(conn)
    buf.seek(0)
    from datetime import datetime as _dt
    fname = f"subordie_channels_{_dt.now():%Y%m%d}.csv"
    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@app.route("/api/health")
def health():
    info = {"app": "ok", "authed": "credentials" in session}
    try:
        conn = get_conn()
        try:
            cur = conn.cursor()
            cur.execute("SELECT extversion FROM pg_extension WHERE extname = 'vector';")
            row = cur.fetchone()
            info["pgvector"] = row[0] if row else "MISSING"
            cur.execute("SELECT COUNT(*) FROM creator_intelligence;")
            info["channels"] = cur.fetchone()[0]
            cur.close()
            info["db"] = "ok"
        finally:
            put_conn(conn)
    except Exception as e:
        info["db"] = f"error: {e}"
    return jsonify(info)


@app.route("/api/stats")
def stats():
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*), COUNT(youtube_channel_id) FROM creator_intelligence;")
        total, with_id = cur.fetchone()
        cur.execute("SELECT source, COUNT(*) FROM creator_intelligence GROUP BY source ORDER BY 2 DESC;")
        by_source = {r[0]: r[1] for r in cur.fetchall()}
        cur.execute("SELECT COUNT(*) FROM user_playlists;")
        playlists = cur.fetchone()[0]
        cur.close()
    finally:
        put_conn(conn)
    return jsonify({"channels": total, "channels_with_youtube_id": with_id,
                    "by_source": by_source, "playlists": playlists})


# ========================================================
# BACKGROUND SCHEDULER  (@FunDumb auto-sync — the brain grows on its own)
# ========================================================
SCHEDULER = None
LAST_SYNC_RESULT = {"status": "never_run"}


def scheduled_sync_job():
    """Runs on a cron. Uses the persisted token so no live login is needed."""
    global LAST_SYNC_RESULT
    print("[SCHEDULER] @FunDumb auto-sync firing...")
    youtube = load_persisted_youtube()
    if not youtube:
        LAST_SYNC_RESULT = {"status": "skipped", "reason": "no saved token — visit /auth/login once"}
        print("[SCHEDULER] No saved credentials; skipping. Log in once to enable auto-sync.")
        return
    try:
        LAST_SYNC_RESULT = sync_fundumb_playlists(youtube)
    except Exception as e:
        LAST_SYNC_RESULT = {"status": "error", "message": str(e)}
        print(f"[SCHEDULER] sync error: {e}")


def start_scheduler():
    global SCHEDULER
    if not SYNC_ENABLED or SCHEDULER is not None:
        return
    try:
        from apscheduler.schedulers.background import BackgroundScheduler
        from apscheduler.triggers.cron import CronTrigger
        from apscheduler.triggers.interval import IntervalTrigger
        from datetime import datetime, timedelta
        SCHEDULER = BackgroundScheduler(daemon=True)
        SCHEDULER.add_job(scheduled_sync_job,
                          CronTrigger(day_of_week=SYNC_CRON_DAY, hour=SYNC_CRON_HOUR, minute=0),
                          id="fundumb_sync", replace_existing=True)
        # Queue vault: every VAULT_HOURS, first run ~60s after boot.
        SCHEDULER.add_job(vault_sync_job,
                          IntervalTrigger(hours=VAULT_HOURS),
                          next_run_time=datetime.now() + timedelta(seconds=60),
                          id="queue_vault", replace_existing=True)
        SCHEDULER.start()
        atexit.register(lambda: SCHEDULER.shutdown(wait=False))
        print(f"[SCHEDULER] @FunDumb auto-sync armed: {SYNC_CRON_DAY} @ {SYNC_CRON_HOUR:02d}:00")
        print(f"[SCHEDULER] Queue vault armed: every {VAULT_HOURS}h → {VAULT_FILE}")
    except ImportError:
        print("[SCHEDULER] apscheduler not installed; auto-sync disabled. `pip install apscheduler`")


@app.route("/api/admin/scheduler-status")
def scheduler_status():
    next_run = None
    if SCHEDULER:
        job = SCHEDULER.get_job("fundumb_sync")
        if job and job.next_run_time:
            next_run = str(job.next_run_time)
    vault_next = None
    if SCHEDULER:
        vjob = SCHEDULER.get_job("queue_vault")
        if vjob and vjob.next_run_time:
            vault_next = str(vjob.next_run_time)
    return jsonify({
        "enabled": SYNC_ENABLED,
        "armed": SCHEDULER is not None,
        "cadence": f"{SYNC_CRON_DAY} @ {SYNC_CRON_HOUR:02d}:00",
        "has_saved_token": os.path.exists(TOKEN_FILE),
        "next_run": next_run,
        "last_result": LAST_SYNC_RESULT,
        "vault": {"hours": VAULT_HOURS, "next_run": vault_next, "last_result": LAST_VAULT_RESULT},
    })


def bootstrap():
    """Full server warm-up: DB pool, schema, embedding model, CSV seed, scheduler.
    Called by __main__ (Flask dev server) AND by serve.py (waitress, production),
    because a WSGI server imports `app` and never runs the __main__ block."""
    init_db_pool()
    init_vector_db()
    load_semantic_pipeline()
    seed_database_from_csv()
    start_scheduler()


if __name__ == "__main__":
    bootstrap()
    _port = int(os.getenv("SUBORDIE_APP_PORT", "5000"))
    print(f"[SUBORDIE] Binding http://127.0.0.1:{_port}  (SUBORDIE_APP_PORT={os.getenv('SUBORDIE_APP_PORT')})")
    app.run(host="127.0.0.1",
            port=_port,
            debug=os.getenv("SUBORDIE_DEBUG", "1") == "1",
            use_reloader=False)

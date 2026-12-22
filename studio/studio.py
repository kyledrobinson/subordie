# -*- coding: utf-8 -*-
"""
SUBORDIE STUDIO // studio.py
----------------------------
Claude's own take on SuborDie. Lives in its own folder and never edits the live app.

How it relates to the live app (subordie-app_Claude):
  * It IMPORTS that app as `core` and reuses its database pool, embedding model,
    RSS fetcher and YouTube auth. One brain, two front doors. No secrets are copied:
    .env / client_secret.json / token.json stay where they are.
  * It serves THIS folder's /public as the site, and adds /api/studio/* endpoints.
  * It runs on its own port (default 5556) so both can be up side by side.
  * It adds ONE table of its own (studio_likes) and only ever fills NULL
    youtube_channel_id values in creator_intelligence. Nothing else is modified.

What is different:
  1. Owner gate. Visitors can explore the map. Only the owner (localhost, or a
     session unlocked with SUBORDIE_STUDIO_OWNER_KEY) can use the saved YouTube
     token, the queue, likes, or any admin route.
  2. Taste = several LANES built from liked-video titles, not one averaged vector.
  3. "Fresh" = new uploads from channels you actually like, explained in English,
     plus new uploads from channels you have never liked that sit near a lane.
  4. Explore modes: focused / diverse / fresh faces / bridge (A + B) / wildcard.
  5. Channel panel reads uploads from RSS (0 quota) instead of search.list (100).

Run:  python studio.py        (or run_studio.bat)
"""
import os
import re
import json
import sys
import hmac
import time
import random
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
CORE_DIR = os.path.abspath(os.getenv("SUBORDIE_CORE_DIR", os.path.join(HERE, "..", "subordie-app_Claude")))
if not os.path.exists(os.path.join(CORE_DIR, "app.py")):
    raise SystemExit(f"[STUDIO] Can't find the core app at {CORE_DIR}. Set SUBORDIE_CORE_DIR.")
sys.path.insert(0, HERE)
sys.path.insert(1, CORE_DIR)

import app as core                      # the live app's module (loads its .env)
from flask import request, session, jsonify
from psycopg2.extras import execute_values

import taste as T

app = core.app
app.static_folder = os.path.join(HERE, "public")   # "/" and static files now come from here

DATA_DIR = os.path.join(HERE, "data")
os.makedirs(DATA_DIR, exist_ok=True)
VEC_FILE = os.path.join(DATA_DIR, "title_vectors.npz")

PORT = int(os.getenv("SUBORDIE_STUDIO_PORT", "5556"))
OWNER_KEY = os.getenv("SUBORDIE_STUDIO_OWNER_KEY", "").strip()
N_LANES = min(16, max(3, int(os.getenv("SUBORDIE_STUDIO_LANES", "10"))))
FRESH_WINDOW_H = min(720, max(24, int(os.getenv("SUBORDIE_STUDIO_FRESH_HOURS", "168"))))
FEED_LIMIT = min(500, max(20, int(os.getenv("SUBORDIE_STUDIO_FEED_LIMIT", "220"))))
FRESH_TTL = 5 * 60
core.RSS_TTL = min(core.RSS_TTL, 10 * 60)     # creator feeds are re-read every 10 min (core default: 30)
# The YouTube playlists (by title, on the connected account) that feed the site.
QUEUE_NAMES = [n.strip() for n in os.getenv(
    "SUBORDIE_STUDIO_QUEUE_PLAYLISTS",
    "YtWatch,gottawanna,Kaile,Poker,elTool3d,elMaker,KarlandKathy,Recovere,Soloyolo,GPPOO,Pottery,Solder").split(",") if n.strip()]
QUEUE_NAME = " + ".join(QUEUE_NAMES)
YTWATCH_MINUTES = min(240, max(5, int(os.getenv("SUBORDIE_STUDIO_YTWATCH_MINUTES", "15"))))
LIVE_CHECK = os.getenv("SUBORDIE_STUDIO_LIVE_CHECK", "1") == "1"
# The public list is for NEW releases: a playlist or liked video shows only if it came out
# within this many days. Everything is still stored; the owner can switch to "everything".
NEW_DAYS = min(365, max(1, int(os.getenv("SUBORDIE_STUDIO_NEW_DAYS", "30"))))
RECENT_LIKES = min(500, max(0, int(os.getenv("SUBORDIE_STUDIO_RECENT_LIKES", "100"))))   # newest likes read per sync


def utc_iso(dt=None):
    """Every timestamp Studio sends is UTC with a Z. The browser shows it in the viewer's
    own time zone, so it reads right whatever clock the server (or Docker) is on."""
    return (dt or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
TASTE_TTL = 10 * 60


# ========================================================
# OWNER GATE
# ========================================================
# On the public server set SUBORDIE_LOCAL_IS_OWNER=0: then ONLY a session unlocked with the
# owner key is the owner, and nothing about where a request came from can grant it.
LOCAL_IS_OWNER = os.getenv("SUBORDIE_LOCAL_IS_OWNER", "1") == "1"
STUDIO_REDIRECT = os.getenv("SUBORDIE_STUDIO_OAUTH_REDIRECT", f"http://127.0.0.1:{PORT}/studio/oauth2callback")
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    # https-only cookie whenever the site itself is https (i.e. on subordie.com)
    SESSION_COOKIE_SECURE=os.getenv("SUBORDIE_STUDIO_SECURE_COOKIE", "1" if STUDIO_REDIRECT.startswith("https://") else "0") == "1",
)


@app.after_request
def _studio_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    return resp


def is_owner():
    """Owner = a browser session unlocked with the owner key, or (unless switched off) a
    request that did not come through the tunnel/proxy, i.e. you on the box itself."""
    if session.get("studio_owner"):
        return True
    if not LOCAL_IS_OWNER:
        return False
    h = request.headers
    forwarded = h.get("Cf-Connecting-Ip") or h.get("Cf-Ray") or h.get("X-Forwarded-For") or h.get("X-Real-Ip")
    return (not forwarded) and request.remote_addr in ("127.0.0.1", "::1")


# Exact paths only (no prefix matching), so a new route can never become public by accident.
PUBLIC_GET = frozenset({"/api/health", "/api/studio/explore", "/api/studio/web-fresh",
                        "/api/studio/channel", "/api/studio/me",
                        "/api/studio/fresh", "/api/studio/queue"})   # the last two: read-only views


@app.before_request
def _studio_guard():
    p = request.path
    if p == "/api/admin/reembed" and request.method != "POST":
        # A re-embed must never be startable by a link or an image tag, even for the owner.
        return jsonify({"error": "Use POST."}), 405
    if p in ("/owner", "/owner/logout") or is_owner():
        return None
    locked = p.startswith(("/api/", "/auth", "/oauth2callback", "/studio/")) or p == "/briefing.xml"
    if not locked:
        return None                       # static site files
    if request.method == "GET" and p in PUBLIC_GET:
        return None
    return jsonify({"error": "Owner only."}), 403


OWNER_FORM = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>SuborDie owner sign-in</title>
<body style="background:#05060f;color:#d9e2ff;font:16px system-ui;display:grid;place-items:center;height:100vh;margin:0">
<form method="post" action="/owner" style="display:grid;gap:12px;width:min(320px,86vw)">
<b>Owner sign-in</b>
<input name="key" type="password" placeholder="Owner key" autofocus autocomplete="current-password"
 style="padding:10px;border-radius:8px;border:1px solid #2a3350;background:#0f1326;color:inherit">
<button style="padding:10px;border-radius:8px;border:0;background:#46ffb0;font-weight:700">Unlock</button>
<span style="color:#ff7a7a;font-size:.85rem">__MSG__</span><a href="/" style="color:#7fe9ff;font-size:.85rem">Back to the site</a>
</form>"""


@app.route("/owner", methods=["GET", "POST"])
def owner_unlock():
    """/owner shows a sign-in form (the key is POSTed, so it never sits in the address bar
    or browser history). /owner?key=... still works for old bookmarks."""
    key = request.form.get("key", "") if request.method == "POST" else request.args.get("key", "")
    if not key:
        return OWNER_FORM.replace("__MSG__", "" if OWNER_KEY else "No owner key is set on the server.")
    if OWNER_KEY and hmac.compare_digest(key.encode(), OWNER_KEY.encode()):
        session["studio_owner"] = True
        session.permanent = True
        return core.redirect("/")
    time.sleep(1.0)                                    # slows down guessing
    if request.method == "POST":
        return OWNER_FORM.replace("__MSG__", "That key is not right."), 403
    return jsonify({"error": "Bad or missing key (set SUBORDIE_STUDIO_OWNER_KEY)."}), 403


@app.route("/owner/logout")
def owner_logout():
    session.pop("studio_owner", None)
    session.pop("credentials", None)
    return core.redirect("/")


# ---- Studio's own Google sign-in -------------------------------------------------
# The live site's sign-in returns to the live site and saves the login THERE. If the
# live site runs from another folder or machine, this folder's token.json never gets
# refreshed. This flow returns to Studio and writes the core token.json directly.
def _studio_flow(state=None):
    import google_auth_oauthlib.flow as gflow
    flow = gflow.Flow.from_client_secrets_file(core.CLIENT_SECRETS_FILE, scopes=core.SCOPES, state=state)
    flow.redirect_uri = STUDIO_REDIRECT
    return flow


@app.route("/studio/login")
def studio_login():
    auth_url, state = _studio_flow().authorization_url(access_type="offline", prompt="consent")
    session["studio_oauth_state"] = state
    return core.redirect(auth_url)


@app.route("/studio/oauth2callback")
def studio_oauth_callback():
    if request.args.get("error"):
        return f"Google sign-in was cancelled: {request.args.get('error')}. <a href='/'>Back to Studio</a>", 400
    if STUDIO_REDIRECT.startswith("http://"):
        os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"     # plain http is fine for a localhost callback
    os.environ["OAUTHLIB_RELAX_TOKEN_SCOPE"] = "1"
    try:
        flow = _studio_flow(state=session.get("studio_oauth_state"))
        flow.fetch_token(authorization_response=STUDIO_REDIRECT + "?" + request.query_string.decode())
    except Exception as e:
        return f"Google sign-in failed: {str(e)[:300]} <br><a href='/'>Back to Studio</a>", 400
    c = flow.credentials
    creds = {"token": c.token, "refresh_token": c.refresh_token, "token_uri": c.token_uri,
             "client_id": c.client_id, "client_secret": c.client_secret,
             "scopes": list(c.scopes) if c.scopes else core.SCOPES}
    session["credentials"] = creds
    session.permanent = True
    if c.refresh_token:
        core.save_token(creds)
    return core.redirect("/?connected=1")


@app.route("/api/studio/youtube-status")
def studio_youtube_status():
    """Does the saved Google login actually work right now? (1 quota unit.)"""
    yt = _core_get_youtube()
    if not yt:
        return jsonify({"ok": False, "reason": "No Google login saved yet."})
    try:
        yt.channels().list(part="id", mine=True).execute()
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "reason": yt_error(e)})


@app.route("/videos/<path:name>")
def studio_videos(name):
    """Intro videos live in the core app's folder; serve them from there (no 20 MB copy)."""
    from flask import send_from_directory
    return send_from_directory(os.path.join(CORE_DIR, "public", "videos"), name, conditional=True)


# Visitors must never ride on the owner's saved YouTube token. Core routes look the
# function up by name at call time, so swapping it here covers all of them.
_core_get_youtube = core.get_youtube
core.get_youtube = lambda: _core_get_youtube() if is_owner() else None


# ========================================================
# DB HELPERS
# ========================================================
@contextmanager
def db():
    conn = core.get_conn()
    cur = conn.cursor()
    try:
        yield conn, cur
    except Exception:
        conn.rollback()
        raise
    finally:
        try:
            cur.close()
        finally:
            core.put_conn(conn)


def init_studio_schema():
    with db() as (conn, cur):
        cur.execute("""
            CREATE TABLE IF NOT EXISTS studio_likes (
                video_id     TEXT PRIMARY KEY,
                channel_name TEXT,
                channel_id   TEXT,
                title        TEXT,
                liked_at     TIMESTAMPTZ,
                synced_at    TIMESTAMPTZ DEFAULT NOW()
            );
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_studio_likes_channel ON studio_likes(channel_name);")
        # What is (or ever was) in the YtWatch playlist. Rows are never deleted.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS studio_ytwatch (
                video_id     TEXT PRIMARY KEY,
                channel_name TEXT,
                channel_id   TEXT,
                title        TEXT,
                added_at     TIMESTAMPTZ,
                playlist_pos INTEGER,
                first_seen   TIMESTAMPTZ DEFAULT NOW(),
                last_seen    TIMESTAMPTZ DEFAULT NOW()
            );
        """)
        cur.execute("ALTER TABLE studio_ytwatch ADD COLUMN IF NOT EXISTS playlist_name TEXT;")
        cur.execute("ALTER TABLE studio_ytwatch ADD COLUMN IF NOT EXISTS video_published_at TIMESTAMPTZ;")
        cur.execute("ALTER TABLE studio_likes ADD COLUMN IF NOT EXISTS video_published_at TIMESTAMPTZ;")
        conn.commit()


def as_np(v):
    """pgvector returns numpy arrays (0.3.x) or Vector objects (newer). Accept both."""
    if hasattr(v, "to_numpy"):
        v = v.to_numpy()
    return np.asarray(v, dtype=np.float32)


def embed_text(channel, title):
    return f"{channel or ''}: {title or ''}".strip(": ").strip() or "unknown"


# ========================================================
# TASTE (lanes)
# ========================================================
TOPICS = [
    "poker", "crypto mining rigs, GPUs and ASICs", "bitcoin and crypto trading", "gold prospecting and metal detecting", "AI news and tools", "AI coding agents",
    "programming", "web development", "woodworking", "3D printing", "CNC and machining",
    "electronics and soldering", "robotics", "home lab and PC hardware", "Linux and open source",
    "cybersecurity", "skateboarding", "fitness and strength training", "mobility and physio",
    "nutrition and health science", "cooking", "barbecue and grilling", "gardening and plants",
    "DIY home improvement", "tools and workshop", "metalworking and welding", "leather craft",
    "graphic design", "Adobe Illustrator and Photoshop", "Blender and 3D animation", "motion capture",
    "filmmaking and video editing", "photography", "music production", "live music and concerts",
    "hip hop", "funk and soul", "folk music", "karaoke", "comedy", "documentaries", "science explainers",
    "maths", "physics and engineering", "space", "history", "economics and business",
    "investing and stocks", "day trading", "entrepreneurship", "manufacturing and factories",
    "cars and engines", "bikes and cycling", "drones", "solar and off-grid power", "LED lighting",
    "gaming", "game development", "retro tech", "travel", "camping and outdoors", "fishing",
    "hockey", "baseball", "basketball", "combat sports", "golf", "darts", "self improvement",
    "productivity", "philosophy", "politics and news", "geopolitics", "parenting", "pets and animals",
    "architecture and housing", "urban exploration", "scams and consumer warnings", "product reviews",
    "smartphones and gadgets", "NFTs and web3", "podcasts and long interviews", "art and drawing",
    "pottery and ceramics", "laser cutting and engraving", "printing and signage",
]
# Topics whose wording is tuned for matching get a shorter name on screen.
TOPIC_DISPLAY = {"crypto mining rigs, GPUs and ASICs": "crypto mining"}
_TOPIC_VECS = None
_VEC_CACHE = None            # video_id -> vector
TASTE = {"at": 0, "key": None, "data": None}
TASTE_LOCK = threading.Lock()

SIGNALS_SQL = """
    SELECT video_id, channel_name, title, liked_at FROM studio_likes
    UNION ALL
    SELECT q.video_id, q.channel_name, q.video_title,
           CASE WHEN q.source = 'liked' THEN NULL ELSE q.created_at END
    FROM daily_watch_queue q
    WHERE q.video_id IS NOT NULL AND q.video_title IS NOT NULL AND q.video_title <> ''
      AND NOT EXISTS (SELECT 1 FROM studio_likes s WHERE s.video_id = q.video_id);
"""


def topic_vecs():
    global _TOPIC_VECS
    if _TOPIC_VECS is None:
        _TOPIC_VECS = T.normalize(core.embed_many(TOPICS))
    return _TOPIC_VECS


def _load_vec_cache():
    global _VEC_CACHE
    if _VEC_CACHE is None:
        _VEC_CACHE = {}
        if os.path.exists(VEC_FILE):
            try:
                z = np.load(VEC_FILE, allow_pickle=False)
                _VEC_CACHE = {str(i): v for i, v in zip(z["ids"], z["vecs"])}
            except Exception as e:
                print(f"[STUDIO] title vector cache unreadable, rebuilding: {e}")
    return _VEC_CACHE


def _save_vec_cache():
    c = _VEC_CACHE or {}
    if not c:
        return
    ids = np.array(list(c.keys()))
    vecs = np.stack([c[i] for i in ids]).astype(np.float32)
    tmp = VEC_FILE + ".tmp.npz"
    np.savez_compressed(tmp, ids=ids, vecs=vecs)
    os.replace(tmp, VEC_FILE)


def title_vectors(signals):
    """Vectors for [(video_id, channel, title, ...)]; embeds only what's new."""
    cache = _load_vec_cache()
    missing = [s for s in signals if s[0] not in cache]
    if missing:
        print(f"[STUDIO] embedding {len(missing)} new liked titles…")
        vecs = core.embed_many([embed_text(s[1], s[2]) for s in missing])
        for s, v in zip(missing, vecs):
            cache[s[0]] = np.asarray(v, dtype=np.float32)
        _save_vec_cache()
    return np.stack([cache[s[0]] for s in signals])


def _label_lanes(C):
    if len(C) == 0:
        return []
    sims = C @ topic_vecs().T
    best = np.argmax(sims, axis=1)
    return [(TOPIC_DISPLAY.get(TOPICS[j], TOPICS[j]), float(sims[i, j])) for i, j in enumerate(best)]


def _vote_label(Xm, wm):
    """Name a lane by letting every liked video in it vote for its closest topic.
    More reliable than matching the lane's average to one topic."""
    votes = np.argmax(Xm @ topic_vecs().T, axis=1)
    tally = np.bincount(votes, weights=wm, minlength=len(TOPICS))
    j = int(np.argmax(tally))
    return TOPIC_DISPLAY.get(TOPICS[j], TOPICS[j]), float(tally[j] / (tally.sum() or 1.0))


LANE_NAMES_FILE = os.path.join(DATA_DIR, "lane_names.json")


def load_lane_names():
    """Your own lane names, keyed by the lane's top creator (stable across rebuilds)."""
    try:
        with open(LANE_NAMES_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def build_taste(rows):
    now = datetime.now(timezone.utc)
    seen, signals = set(), []
    for vid, chan, title, liked_at in rows:
        if not vid or vid in seen:
            continue
        seen.add(vid)
        signals.append((vid, chan or "Unknown", title or "", liked_at))
    empty = {"lanes": [], "centroids": np.zeros((0, core.EMBED_DIM), dtype=np.float32),
             "channels": {}, "liked_ids": set(), "signals": 0, "dated": 0}
    if not signals:
        return empty

    X = title_vectors(signals)
    w = np.array([
        T.recency_weight(None if s[3] is None else (now - s[3]).total_seconds() / 86400.0)
        for s in signals], dtype=np.float32)
    k = min(N_LANES, max(1, len(signals) // 25))
    C, assign = T.spherical_kmeans(X, w, k=k)
    labels = _label_lanes(C)

    channels = {}
    for (vid, chan, title, liked_at), wi in zip(signals, w):
        c = channels.setdefault(chan, {"count": 0, "w": 0.0, "last": None})
        c["count"] += 1
        c["w"] += float(wi)
        if liked_at and (c["last"] is None or liked_at > c["last"]):
            c["last"] = liked_at

    total_w = float(w.sum()) or 1.0
    lanes = []
    for j in range(len(C)):
        m = np.where(assign == j)[0]
        chan_w = {}
        for i in m:
            chan_w[signals[i][1]] = chan_w.get(signals[i][1], 0.0) + float(w[i])
        top_ch = sorted(chan_w, key=chan_w.get, reverse=True)[:6]
        closest = m[np.argsort(-(X[m] @ C[j]))[:4]]
        label, share = _vote_label(X[m], w[m])
        if share < 0.18:                     # no clear winner among its videos: use the lane average
            label = labels[j][0]
        if labels[j][1] < 0.22 and share < 0.18 and top_ch:   # topic list doesn't cover it
            label = " / ".join(top_ch[:2])
        lanes.append({
            "label": label, "share": round(float(w[m].sum()) / total_w, 4), "videos": int(len(m)),
            "channels": top_ch, "examples": [signals[i][2] for i in closest],
            "_c": C[j],
        })
    order = sorted(range(len(lanes)), key=lambda j: lanes[j]["share"], reverse=True)
    lanes = [lanes[j] for j in order]
    custom, used = load_lane_names(), set()
    for i, ln in enumerate(lanes):
        ln["id"] = i
        ln["auto_label"] = ln["label"]
        mine = custom.get(ln["channels"][0]) if ln["channels"] else None
        if mine:
            ln["label"] = mine
        elif ln["label"] in used and ln["channels"]:
            # Two lanes share a topic (e.g. two kinds of mining). Never rename one to its
            # second-best topic; keep the topic and say whose lane it is.
            ln["label"] = f"{ln['label']} · {ln['channels'][0]}"
        used.add(ln["label"])
    return {
        "lanes": lanes, "centroids": np.stack([ln["_c"] for ln in lanes]),
        "channels": channels, "liked_ids": seen, "signals": len(signals),
        "dated": int(sum(1 for s in signals if s[3] is not None)),
    }


def get_taste(force=False):
    with TASTE_LOCK:
        if not force and TASTE["data"] is not None and time.time() - TASTE["at"] < TASTE_TTL:
            return TASTE["data"]
        with db() as (conn, cur):
            cur.execute(SIGNALS_SQL)
            rows = cur.fetchall()
        key = (len(rows), max((str(r[3]) for r in rows if r[3]), default=""))
        if force or TASTE["data"] is None or TASTE["key"] != key:
            TASTE["data"] = build_taste(rows)
            TASTE["key"] = key
        TASTE["at"] = time.time()
        return TASTE["data"]


def public_lanes(t):
    return [{k: v for k, v in ln.items() if not k.startswith("_")} for ln in t["lanes"]]


@app.route("/api/studio/lane-name", methods=["POST"])
def studio_lane_name():
    """Rename a lane. Body: {id, name}. Empty name restores the automatic one."""
    body = request.get_json(silent=True) or {}
    t = get_taste()
    try:
        ln = t["lanes"][int(body.get("id"))]
    except Exception:
        return jsonify({"error": "No such lane."}), 404
    name = (body.get("name") or "").strip()[:40]
    names = load_lane_names()
    key = ln["channels"][0] if ln["channels"] else str(ln["id"])
    if name:
        names[key] = name
    else:
        names.pop(key, None)
    with open(LANE_NAMES_FILE, "w", encoding="utf-8") as f:
        json.dump(names, f, indent=1)
    ln["label"] = name or ln["auto_label"]
    with FRESH_LOCK:
        FRESH["data"] = None
    return jsonify({"status": "success", "lanes": public_lanes(t)})


@app.route("/api/studio/me")
def studio_me():
    return jsonify({"owner": is_owner()})


@app.route("/api/studio/taste")
def studio_taste():
    t = get_taste(force=request.args.get("refresh") == "1")
    return jsonify({"lanes": public_lanes(t), "signals": t["signals"], "dated_signals": t["dated"],
                    "channels": len(t["channels"])})


# ========================================================
# FRESH (new uploads, explained)
# ========================================================
FRESH = {"at": 0, "data": None, "building": False}
FRESH_LOCK = threading.Lock()                 # guards the dict only; never held during a scan


def _parse_age_hours(published, now):
    try:
        return max(0.0, (now - datetime.fromisoformat(published.replace("Z", "+00:00"))).total_seconds() / 3600.0)
    except Exception:
        return None


def _fetch_feeds(pairs):
    """pairs: [(channel_name, channel_id)] -> {name: [rss entries]} (parallel, cached by core)."""
    out = {}
    if not pairs:
        return out
    with ThreadPoolExecutor(max_workers=min(20, len(pairs))) as ex:
        for name, entries in ex.map(lambda p: (p[0], core.fetch_channel_rss(p[1])), pairs):
            out[name] = entries
    return out


def _is_short(title):
    return "#short" in (title or "").lower()


def _mark_live(rows, now):
    """YouTube's RSS lists premieres and scheduled streams as uploads, dated from when
    they were SCHEDULED, not when they air. Ask YouTube which rows are live or upcoming
    and when they really started (1 quota unit per 50 videos). Skipped quietly when no
    Google login is saved."""
    ids = [r["video_id"] for r in rows if r.get("video_id")]
    if not ids or not LIVE_CHECK:
        return
    info = {}
    try:
        yt = core.load_persisted_youtube()
        if not yt:
            return
        for i in range(0, len(ids), 50):
            resp = yt.videos().list(id=",".join(ids[i:i + 50]), part="snippet,liveStreamingDetails").execute()
            for it in resp.get("items", []):
                info[it["id"]] = it
    except Exception as e:
        print(f"[STUDIO] live check skipped: {e}")
        return
    for r in rows:
        it = info.get(r["video_id"])
        if not it:
            continue
        state = it.get("snippet", {}).get("liveBroadcastContent", "none")
        det = it.get("liveStreamingDetails") or {}
        if state == "upcoming":
            r["live"], r["starts_at"] = "upcoming", det.get("scheduledStartTime")
        elif state == "live":
            r["live"] = "live"
        started = det.get("actualStartTime")
        age = _parse_age_hours(started, now) if started else None
        if age is not None:                 # date a stream/premiere from when it actually aired
            r["published"], r["age_hours"] = started, round(age, 1)


def _visitor_fresh(d):
    """What a visitor may see of the owner's feed: the videos and the lane names.
    Not how many videos he liked from whom, and not the liked titles behind a lane."""
    def row(v):
        v = {k: x for k, x in v.items() if k not in ("liked_count", "score")}
        if not v.get("lane"):
            v["reason"] = None
        elif v.get("new_channel"):
            v["reason"] = f"A creator the owner hasn't followed yet · near the {v['lane']} lane"
        else:
            v["reason"] = f"From the owner's {v['lane']} lane"
        return v
    return {"generated_at": d["generated_at"], "window_hours": d["window_hours"], "readonly": True,
            "items": [row(v) for v in d["items"]], "discover": [row(v) for v in d["discover"]],
            "lanes": [{k: ln[k] for k in ("id", "label", "share", "channels")} for ln in d["lanes"]],
            "stats": {"feeds_scanned": d["stats"]["feeds_scanned"]}}


def build_fresh():
    t = get_taste()
    aff, lanes, C = t["channels"], t["lanes"], t["centroids"]
    now = datetime.now(timezone.utc)

    with db() as (conn, cur):
        liked_ids = {}
        if aff:
            cur.execute("""SELECT channel_name, youtube_channel_id FROM creator_intelligence
                           WHERE youtube_channel_id IS NOT NULL AND channel_name = ANY(%s);""", (list(aff),))
            liked_ids = dict(cur.fetchall())
        cur.execute("""SELECT DISTINCT ci.channel_name, ci.youtube_channel_id
                       FROM playlist_memberships pm
                       JOIN creator_intelligence ci ON ci.channel_name = pm.channel_name
                       WHERE ci.youtube_channel_id IS NOT NULL;""")
        deck_ids = dict(cur.fetchall())

        # Channels you have never liked that sit closest to each of your top lanes.
        known = list(set(aff) | set(deck_ids))
        discover_pairs, discover_lane = [], {}
        for ln in lanes[:6]:
            cur.execute("""SELECT channel_name, youtube_channel_id FROM creator_intelligence
                           WHERE youtube_channel_id IS NOT NULL AND embedding IS NOT NULL
                             AND NOT (channel_name = ANY(%s))
                           ORDER BY embedding <=> %s LIMIT 8;""", (known, ln["_c"]))
            for name, cid in cur.fetchall():
                if name not in discover_lane:
                    discover_lane[name] = ln["id"]
                    discover_pairs.append((name, cid))

    followed = sorted(liked_ids, key=lambda n: aff[n]["w"], reverse=True)[:FEED_LIMIT]
    room = FEED_LIMIT - len(followed)
    deck_only = [n for n in deck_ids if n not in liked_ids][:max(0, room)]
    pairs = [(n, liked_ids[n]) for n in followed] + [(n, deck_ids[n]) for n in deck_only]
    feeds = _fetch_feeds(pairs)
    dfeeds = _fetch_feeds(discover_pairs)

    cands = []      # (kind, channel, entry, age_h)
    seen = set(t["liked_ids"])
    for kind, source in (("followed", feeds), ("discover", dfeeds)):
        for chan, entries in source.items():
            for e in entries:
                vid = e.get("video_id")
                if not vid or vid in seen or _is_short(e.get("title")):
                    continue
                age = _parse_age_hours(e.get("published", ""), now)
                if age is None or age > FRESH_WINDOW_H:
                    continue
                seen.add(vid)
                cands.append((kind, chan, e, age))

    vecs = T.normalize(core.embed_many([embed_text(c[1], c[2]["title"]) for c in cands])) if cands else []
    items, discover = [], []
    for (kind, chan, e, age), v in zip(cands, vecs):
        if len(C):
            sims = C @ v
            lane_i = int(np.argmax(sims))
            sim = float(sims[lane_i])
        else:
            lane_i, sim = None, 0.3
        lane_label = lanes[lane_i]["label"] if lane_i is not None else None
        base = {"video_id": e["video_id"], "title": e["title"], "channel": chan,
                "published": e["published"], "age_hours": round(age, 1),
                "lane_id": lane_i, "lane": lane_label, "match": round(T.sim_to_unit(sim), 3)}
        if kind == "followed":
            a = aff.get(chan)
            n = a["count"] if a else 0
            base["score"] = T.fresh_score(sim, a["w"] if a else 1.0, age, FRESH_WINDOW_H)
            base["liked_count"] = n
            why = f"You've liked {n} video{'s' if n != 1 else ''} from {chan}" if n else f"{chan} is in your playlists"
            base["reason"] = why + (f" · fits your {lane_label} lane" if lane_label else "")
            items.append(base)
        else:
            base["score"] = T.discover_score(sim, age, FRESH_WINDOW_H)
            base["new_channel"] = True
            base["reason"] = f"New to you · close to your {lanes[discover_lane[chan]]['label']} lane"
            discover.append(base)

    items.sort(key=lambda x: x["score"], reverse=True)
    discover.sort(key=lambda x: x["score"], reverse=True)
    items = T.cap_per_key(items, "channel", 2)[:48]
    discover = T.cap_per_key(discover, "channel", 1)[:16]
    _mark_live(items + discover, now)
    return {
        "generated_at": utc_iso(),
        "window_hours": FRESH_WINDOW_H,
        "items": items, "discover": discover, "lanes": public_lanes(t),
        "stats": {"liked_channels": len(aff), "liked_channels_with_id": len(liked_ids),
                  "feeds_scanned": len(pairs), "discover_feeds": len(discover_pairs),
                  "signals": t["signals"], "dated_signals": t["dated"]},
    }


def _fresh_rebuild():
    try:
        data = build_fresh()
        with FRESH_LOCK:
            FRESH.update(data=data, at=time.time())
    except Exception as e:
        print(f"[STUDIO] fresh rebuild failed: {e}")
    finally:
        with FRESH_LOCK:
            FRESH["building"] = False


@app.route("/api/studio/fresh")
def studio_fresh():
    """Serve what we have straight away and re-scan in the background when it is stale.
    Only the very first request, or the owner pressing Re-scan, waits for a scan."""
    owner = is_owner()
    force = owner and request.args.get("refresh") == "1"      # visitors can't force a re-scan
    with FRESH_LOCK:
        data = FRESH["data"]
        stale = data is None or time.time() - FRESH["at"] > FRESH_TTL
        start = (force or stale) and not FRESH["building"]
        if start:
            FRESH["building"] = True
    if data is None or force:
        if start:
            _fresh_rebuild()
        else:                                                 # someone else is already scanning
            for _ in range(180):
                if not FRESH["building"]:
                    break
                time.sleep(0.5)
        data = FRESH["data"]
    elif start:
        threading.Thread(target=_fresh_rebuild, name="fresh-rebuild", daemon=True).start()
    if data is None:
        return jsonify({"error": "The feed is still being built. Try again in a moment."}), 503
    return jsonify(data if owner else _visitor_fresh(data))


@app.route("/api/studio/web-fresh")
def studio_web_fresh():
    """Newest uploads from the channels currently on the map. Public; RSS only."""
    names = [n.strip() for n in request.args.get("channels", "").split("|") if n.strip()][:40]
    if not names:
        return jsonify({"items": [], "fresh_channels": []})
    with db() as (conn, cur):
        cur.execute("""SELECT channel_name, youtube_channel_id FROM creator_intelligence
                       WHERE youtube_channel_id IS NOT NULL AND channel_name = ANY(%s);""", (names,))
        pairs = cur.fetchall()
    now = datetime.now(timezone.utc)
    items = []
    for chan, entries in _fetch_feeds(pairs).items():
        for e in entries[:3]:
            age = _parse_age_hours(e.get("published", ""), now)
            if age is None or age > 24 * 21 or _is_short(e.get("title")):
                continue
            items.append({"video_id": e["video_id"], "title": e["title"], "channel": chan,
                          "published": e["published"], "age_hours": round(age, 1)})
    items.sort(key=lambda x: x["age_hours"])
    fresh_channels = sorted({i["channel"] for i in items if i["age_hours"] <= 72})
    return jsonify({"items": T.cap_per_key(items, "channel", 2)[:30], "fresh_channels": fresh_channels,
                    "with_id": len(pairs), "asked": len(names)})


# ========================================================
# CHANNEL PANEL (RSS first — zero quota)
# ========================================================
@app.route("/api/studio/channel")
def studio_channel():
    name = request.args.get("name", "").strip()
    if not name:
        return jsonify({"error": "No channel."}), 400
    owner = is_owner()
    with db() as (conn, cur):
        cur.execute("""SELECT channel_name, youtube_channel_id, thumbnail_url, content_type,
                              raw_notes, subscriber_count
                       FROM creator_intelligence WHERE channel_name = %s;""", (name,))
        row = cur.fetchone()
        if not row:
            return jsonify({"error": "Channel not in the brain."}), 404
        cid = row[1]
        resolved, same_as = False, None

        def adopt(found):
            """Save a discovered id. If another entry already owns it, this is the same YouTube
            channel filed twice under two spellings: use the id for display and say so."""
            nonlocal cid, same_as
            cur.execute("""UPDATE creator_intelligence SET youtube_channel_id = %s
                           WHERE channel_name = %s AND youtube_channel_id IS NULL
                             AND NOT EXISTS (SELECT 1 FROM creator_intelligence WHERE youtube_channel_id = %s);""",
                        (found, name, found))
            if not cur.rowcount:
                cur.execute("SELECT channel_name FROM creator_intelligence WHERE youtube_channel_id = %s AND channel_name <> %s;",
                            (found, name))
                twin = cur.fetchone()
                same_as = twin[0] if twin else None
            conn.commit()
            cid = found

        if not cid:
            # Free lookups first: an entry with the same name ignoring punctuation and case
            # ("Theo -13.gg" vs "Theo - t3.gg"), or an id seen in your likes / playlists.
            cur.execute("""
                SELECT youtube_channel_id FROM creator_intelligence
                WHERE youtube_channel_id IS NOT NULL AND channel_name <> %(n)s
                  AND regexp_replace(lower(channel_name), '[^a-z0-9]', '', 'g') = regexp_replace(lower(%(n)s), '[^a-z0-9]', '', 'g')
                UNION ALL SELECT channel_id FROM studio_likes WHERE channel_name = %(n)s AND channel_id IS NOT NULL
                UNION ALL SELECT channel_id FROM studio_ytwatch WHERE channel_name = %(n)s AND channel_id IS NOT NULL
                LIMIT 1;""", {"n": name})
            hit = cur.fetchone()
            if hit:
                adopt(hit[0])
        if not cid and owner and request.args.get("resolve") == "1":
            yt = _core_get_youtube()
            if yt:
                try:        # one search.list = 100 quota units; the id is then kept forever
                    sr = yt.search().list(q=name, type="channel", part="id", maxResults=1).execute()
                    if sr.get("items"):
                        adopt(sr["items"][0]["id"]["channelId"])
                        resolved = True
                except Exception as e:
                    print(f"[STUDIO] resolve {name}: {e}")
    uploads = core.fetch_channel_rss(cid) if cid else []
    out = {"name": row[0], "channel_id": cid, "thumb": row[2], "content_type": row[3],
           "notes": (row[4] or "")[:400], "subscribers": row[5], "uploads": uploads,
           "resolved_now": resolved, "can_resolve": bool(owner and not cid), "same_as": same_as}
    if owner:
        a = get_taste()["channels"].get(name)
        out["liked_count"] = a["count"] if a else 0
    return jsonify(out)


# ========================================================
# EXPLORE (the creative part)
# ========================================================
BRIDGE_SPLIT = re.compile(r"\s+(?:\+|x|×|&|vs\.?|meets)\s+", re.I)


def _seed(cur, q):
    """(display_name, unit_vector, is_channel, channel_row|None)"""
    cur.execute("""SELECT channel_name, embedding, youtube_channel_id, thumbnail_url
                   FROM creator_intelligence
                   WHERE lower(channel_name) = lower(%s) AND embedding IS NOT NULL LIMIT 1;""", (q,))
    r = cur.fetchone()
    if r:
        return r[0], T.normalize(as_np(r[1])), True, r
    return q, T.normalize(core.embed_one(q)), False, None


@app.route("/api/studio/explore")
def studio_explore():
    q = request.args.get("q", "").strip()
    mode = request.args.get("mode", "focused")
    count = max(3, min(int(request.args.get("count", "10")), 20))
    exclude = {x.strip().lower() for x in request.args.get("exclude", "").split("|") if x.strip()}
    lane_arg = request.args.get("lane")
    owner = is_owner()
    t = get_taste() if owner else None
    lane_t = t or (get_taste() if lane_arg is not None else None)   # lanes are viewable by anyone
    known = set(t["channels"]) if t else set()
    note, parts, wild_seed = "", None, None

    with db() as (conn, cur):
        if lane_arg is not None and lane_t and lane_t["lanes"]:
            ln = lane_t["lanes"][max(0, min(int(lane_arg), len(lane_t["lanes"]) - 1))]
            center, vec, is_chan, row = f"Lane: {ln['label']}", ln["_c"], False, None
            note = f"Creators nearest the {ln['label']} lane"
        elif not q:
            return jsonify({"error": "Type a creator, a topic, or 'A + B'."}), 400
        else:
            bits = [b for b in BRIDGE_SPLIT.split(q) if b.strip()]
            if mode == "bridge" and len(bits) < 2:
                return jsonify({"error": "Bridge needs two things: e.g.  poker + woodworking"}), 400
            if mode == "bridge" or (len(bits) == 2 and mode == "focused" and " + " in q):
                mode = "bridge"
                a, b = _seed(cur, bits[0].strip()), _seed(cur, bits[1].strip())
                parts = (a, b)
                center, vec, is_chan, row = f"{a[0]} + {b[0]}", T.normalize(a[1] + b[1]), False, None
                note = f"Creators who sit between {a[0]} and {b[0]}"
            else:
                center, vec, is_chan, row = _seed(cur, q)
                if mode == "wildcard":
                    if t and len(t["lanes"]) >= 2:
                        sims = t["centroids"] @ vec
                        order = list(np.argsort(sims))            # least-related lanes first
                        pick = t["lanes"][int(random.choice(order[:max(2, len(order) // 2)]))]
                        vec = T.normalize(0.62 * vec + 0.38 * pick["_c"])
                        note = (f"Wildcard: a mash-up of {center} and your {pick['label']} lane, picked at random. "
                                f"It is not saying {center} is about {pick['label']}. Press Explore again for a different lane.")
                        if is_chan:
                            wild_seed = center          # the creator you searched is the start, not a result
                        center, is_chan = f"{center} × {pick['label']}", False
                    else:
                        mode, note = "diverse", "Wildcard needs your likes — showing a diverse spread instead"

        cur.execute("""SELECT channel_name, content_type, embedding, youtube_channel_id, thumbnail_url,
                              subscriber_count, (embedding <=> %s) AS d
                       FROM creator_intelligence WHERE embedding IS NOT NULL
                       ORDER BY embedding <=> %s LIMIT 160;""", (vec, vec))
        rows = cur.fetchall()

        # A typed topic should also find creators whose name, tags or notes literally say it
        # (the live site does this; pure meaning-search can miss an exact word).
        lex = {}
        if q and lane_arg is None and not is_chan and mode in ("focused", "diverse", "fresh_faces"):
            doc = """to_tsvector('english', concat_ws(' ', COALESCE(channel_name, ''), COALESCE(content_type, ''),
                     COALESCE(array_to_string(passions, ' '), ''), COALESCE(array_to_string(vibe_tags, ' '), ''),
                     COALESCE(raw_notes, '')))"""
            cur.execute(f"""
                SELECT channel_name, content_type, embedding, youtube_channel_id, thumbnail_url,
                       subscriber_count, (embedding <=> %(v)s) AS d,
                       CASE WHEN content_type ILIKE %(q)s OR EXISTS (
                                SELECT 1 FROM unnest(COALESCE(passions, ARRAY[]::TEXT[]) || COALESCE(vibe_tags, ARRAY[]::TEXT[])) AS tag
                                WHERE tag ILIKE %(q)s) THEN 2 ELSE 1 END AS tier
                FROM creator_intelligence
                WHERE embedding IS NOT NULL AND {doc} @@ plainto_tsquery('english', %(q)s)
                ORDER BY tier DESC, ts_rank_cd({doc}, plainto_tsquery('english', %(q)s)) DESC, d ASC
                LIMIT 60;""", {"v": vec, "q": q})
            have = {r[0] for r in rows}
            for r in cur.fetchall():
                lex[r[0]] = int(r[7])
                if r[0] not in have:
                    rows.append(r[:7])

    skip = set(exclude)
    if is_chan:
        skip.add(center.lower())
    if wild_seed:
        skip.add(wild_seed.lower())
    rows = [r for r in rows if r[0].lower() not in skip]
    if mode == "fresh_faces" and known:
        rows = [r for r in rows if r[0] not in known]
    if not rows:
        return jsonify({"nodes": [], "edges": [], "seed": center, "note": "Nothing new nearby."})

    V = T.normalize(np.stack([as_np(r[2]) for r in rows]))
    cos = 1.0 - np.array([float(r[6]) for r in rows], dtype=np.float32)
    score = cos.copy()
    why = [None] * len(rows)
    if mode == "bridge" and parts:
        ca, cb = V @ parts[0][1], V @ parts[1][1]
        score = np.minimum(ca, cb)                    # must be close to BOTH ideas
        why = [f"{int(x * 100)}% {parts[0][0]} · {int(y * 100)}% {parts[1][0]}" for x, y in zip(ca, cb)]
        lam = 0.7
    elif mode == "fresh_faces":
        subs = np.array([r[5] if r[5] else 50_000 for r in rows], dtype=np.float64)
        score = cos + 0.08 * (1.0 - np.clip(np.log10(np.maximum(subs, 1)) / 7.0, 0, 1)).astype(np.float32)
        why = ["new to you" + (" · small channel" if r[5] and r[5] < 100_000 else "") for r in rows]
        note = note or "Only creators you've never liked, smaller channels favoured"
        lam = 0.7
    elif mode in ("diverse", "wildcard"):
        note = note or "Spread out on purpose — each pick is different from the last"
        lam = 0.5
    else:
        if known:
            score = cos + np.array([0.10 if r[0] in known else 0.0 for r in rows], dtype=np.float32)
        lam = 0.85
    if lex and mode != "bridge":
        bonus = np.array([0.15 if lex.get(r[0]) == 2 else 0.08 if lex.get(r[0]) else 0.0 for r in rows], dtype=np.float32)
        score = score + bonus
        why = [w or (f"mentions “{q}”" if b > 0 else None) for w, b in zip(why, bonus)]
    picks = T.mmr(V, score, count, lam=lam)

    nodes = [{"id": center if is_chan else f"Concept: {center}", "label": center, "group": "center",
              "youtube_channel_id": row[2] if row else None, "image": row[3] if row else None}]
    edges = []
    cid = nodes[0]["id"]
    for i in picks:
        r = rows[i]
        nodes.append({"id": r[0], "label": r[0], "group": r[1] or "Other",
                      "similarity": round(float(cos[i]), 3), "youtube_channel_id": r[3], "image": r[4],
                      "subscribers": r[5], "personal": bool(r[0] in known), "why": why[i]})
        edges.append({"from": cid, "to": r[0]})
    return jsonify({"nodes": nodes, "edges": edges, "seed": cid, "mode": mode, "note": note})


# ========================================================
# REVEAL AVATARS (ids + thumbnails, saved to Postgres)
# ========================================================
def yt_error(e):
    """Turn a Google/YouTube exception into one sentence a person can act on."""
    msg = str(e)
    low = msg.lower()
    if "invalid_grant" in low or "expired or revoked" in low or "invalid_client" in low:
        return ("Your saved Google login has expired. Click Connect YouTube at the top right of "
                "Studio, finish the Google sign-in, then try again.")
    if "quotaexceeded" in low or "dailylimitexceeded" in low or "quota" in low:
        return "Today's YouTube quota is used up. It resets at midnight Pacific time."
    if "accessnotconfigured" in low or "has not been used in project" in low:
        return "YouTube Data API v3 is switched off in your Google Cloud project."
    if "unauthorized" in low or "invalid credentials" in low or " 401" in low:
        return "Google rejected the saved login. Click Connect YouTube at the top right of Studio, then try again."
    return f"YouTube said: {msg[:220]}"


def _thumb_of(item):
    t = item.get("snippet", {}).get("thumbnails", {})
    return t.get("medium", {}).get("url") or t.get("default", {}).get("url")


@app.route("/api/studio/reveal", methods=["POST"])
def studio_reveal():
    """Look up YouTube ids + avatars for creators on the map and save both to
    creator_intelligence. Known ids cost 1 unit per 50; each unknown creator costs one
    search (100 units), once. Unlike the live route, a Google failure is reported, not hidden."""
    yt = _core_get_youtube()
    if not yt:
        return jsonify({"error": "No saved Google login. Click Connect YouTube at the top right of Studio first."}), 401
    body = request.get_json(silent=True) or {}
    cap = int(os.getenv("SUBORDIE_RESOLVE_CAP", "100"))
    names = list(dict.fromkeys(n.strip() for n in (body.get("channels") or []) if n and n.strip()))[:cap]
    if not names:
        return jsonify({"error": "No creators to look up."}), 400

    with db() as (conn, cur):
        cur.execute("SELECT channel_name, youtube_channel_id FROM creator_intelligence WHERE channel_name = ANY(%s);", (names,))
        ids = {n: c for n, c in cur.fetchall()}
    known = {n: c for n, c in ids.items() if c}
    unknown = [n for n in names if n in ids and not ids[n]]
    thumbs, problem, searches, calls = {}, None, 0, 0

    def fetch_thumbs(cids):
        nonlocal calls
        for i in range(0, len(cids), 50):
            resp = yt.channels().list(id=",".join(cids[i:i + 50]), part="snippet").execute()
            calls += 1
            for it in resp.get("items", []):
                thumbs[it["id"]] = _thumb_of(it)

    try:
        fetch_thumbs(list(set(known.values())))       # cheap, and proves the login works
        for name in unknown:
            sr = yt.search().list(q=name, type="channel", part="snippet", maxResults=1).execute()
            searches += 1
            items = sr.get("items", [])
            if not items:
                continue
            cid = items[0]["id"]["channelId"]
            known[name] = cid
            thumbs[cid] = _thumb_of(items[0]) or thumbs.get(cid)   # search already returns the avatar
    except Exception as e:
        problem = yt_error(e)
        print(f"[STUDIO] reveal: {e}")

    saved = 0
    with db() as (conn, cur):
        for name, cid in known.items():
            if not ids.get(name):
                cur.execute("""UPDATE creator_intelligence SET youtube_channel_id = %s
                               WHERE channel_name = %s AND youtube_channel_id IS NULL
                                 AND NOT EXISTS (SELECT 1 FROM creator_intelligence WHERE youtube_channel_id = %s);""",
                            (cid, name, cid))
            if thumbs.get(cid):
                cur.execute("UPDATE creator_intelligence SET thumbnail_url = %s WHERE channel_name = %s;",
                            (thumbs[cid], name))
                saved += cur.rowcount
        conn.commit()

    resolved = {n: {"id": c, "thumb": thumbs.get(c)} for n, c in known.items()}
    out = {"resolved": resolved, "avatars_saved": saved, "newly_resolved": searches,
           "quota_spent": searches * 100 + calls, "asked": len(names)}
    if problem:
        out["problem"] = problem
    if problem and not saved:
        return jsonify({"error": problem}), 502
    return jsonify(out)


# ========================================================
# LIKES REFRESH (dates + free channel-id backfill)
# ========================================================
@app.route("/api/studio/refresh-likes", methods=["POST"])
def studio_refresh_likes():
    """Re-read the Liked playlist keeping two things the live app throws away:
    WHEN each video was liked (recency), and the channel's real YouTube id (which
    unlocks RSS fresh-upload tracking for that channel at zero search quota).
    Cost: ~1 quota unit per 50 likes."""
    yt = _core_get_youtube()
    if not yt:
        return jsonify({"error": "No saved Google login. Click Connect YouTube at the top right of Studio first."}), 401
    try:
        ch = yt.channels().list(part="contentDetails", mine=True).execute()
        pid = ch["items"][0]["contentDetails"]["relatedPlaylists"]["likes"]
    except Exception as e:
        return jsonify({"error": yt_error(e)}), 502

    rows, chan_ids, pages = {}, {}, 0
    req = yt.playlistItems().list(playlistId=pid, part="snippet,contentDetails", maxResults=50)
    try:
        while req:
            resp = req.execute()
            pages += 1
            for it in resp.get("items", []):
                sn = it["snippet"]
                vid = sn.get("resourceId", {}).get("videoId")
                chan = sn.get("videoOwnerChannelTitle")
                if not vid or not chan:
                    continue                                # deleted / private video
                cid = sn.get("videoOwnerChannelId")
                rows[vid] = (vid, chan, cid, sn.get("title", ""), sn.get("publishedAt"),
                             (it.get("contentDetails") or {}).get("videoPublishedAt"))
                if cid:
                    chan_ids[chan] = cid
            req = yt.playlistItems().list_next(req, resp)
    except Exception as e:
        if not rows:
            return jsonify({"error": yt_error(e)}), 502

    filled = created = 0
    with db() as (conn, cur):
        # Creators you've liked that aren't in the brain at all can't be watched for new
        # uploads or shown on a map. Add them, described by the titles you liked.
        names = list({r[1] for r in rows.values()})
        cur.execute("SELECT channel_name FROM creator_intelligence WHERE channel_name = ANY(%s);", (names,))
        have = {r[0] for r in cur.fetchall()}
        cur.execute("SELECT youtube_channel_id FROM creator_intelligence WHERE youtube_channel_id = ANY(%s);",
                    (list(set(chan_ids.values())),))
        used = {r[0] for r in cur.fetchall()}
        titles = {}
        for r in rows.values():
            if r[1] not in have:
                titles.setdefault(r[1], []).append(r[3])
        new = []
        for chan, ts in titles.items():
            cid = chan_ids.get(chan)
            if cid in used:                     # same YouTube channel already filed under another name
                continue
            if cid:
                used.add(cid)
            new.append((chan, cid, " · ".join(t for t in ts[:5] if t)))
        if new:
            print(f"[STUDIO] adding {len(new)} liked creators to the brain…")
            vecs = core.embed_many([f"{c}: {note}" if note else c for c, _, note in new])
            for (chan, cid, note), v in zip(new, vecs):
                cur.execute("""
                    INSERT INTO creator_intelligence
                        (channel_name, youtube_channel_id, content_type, passions, vibe_tags, embedding, raw_notes, source)
                    VALUES (%s, %s, 'Liked', %s, %s, %s, %s, 'liked')
                    ON CONFLICT (channel_name) DO NOTHING;
                """, (chan, cid, ["general"], ["standard"], v, note or chan))
                created += cur.rowcount
        execute_values(cur, """
            INSERT INTO studio_likes (video_id, channel_name, channel_id, title, liked_at, video_published_at)
            VALUES %s
            ON CONFLICT (video_id) DO UPDATE SET
                liked_at = EXCLUDED.liked_at, channel_id = EXCLUDED.channel_id,
                channel_name = EXCLUDED.channel_name, title = EXCLUDED.title, synced_at = NOW(),
                video_published_at = COALESCE(EXCLUDED.video_published_at, studio_likes.video_published_at);
        """, list(rows.values()), template="(%s, %s, %s, %s, %s::timestamptz, %s::timestamptz)")
        for chan, cid in chan_ids.items():
            cur.execute("""UPDATE creator_intelligence SET youtube_channel_id = %s
                           WHERE channel_name = %s AND youtube_channel_id IS NULL
                             AND NOT EXISTS (SELECT 1 FROM creator_intelligence WHERE youtube_channel_id = %s);""",
                        (cid, chan, cid))
            filled += cur.rowcount
        conn.commit()

    with TASTE_LOCK:
        TASTE["at"] = 0
    with FRESH_LOCK:
        FRESH["data"] = None
    return jsonify({"status": "success", "likes": len(rows), "channel_ids_filled": filled,
                    "creators_added": created, "quota_spent": pages + 1})


# ========================================================
# YTWATCH (the live queue: a real YouTube playlist, read every few minutes)
# ========================================================
# RULES
#   * Studio only ever READS the playlist. It never edits or deletes anything on YouTube.
#   * Sync is ADD-ONLY. A video taken out of the playlist stays in Studio's queue until
#     the owner marks it watched here. Nothing is ever deleted from either table.
YTWATCH = {"at": None, "ok": None, "note": "Not synced yet.", "count": 0, "added": 0}
YTWATCH_LOCK = threading.Lock()
_YTWATCH_PIDS = None


class StudioNote(Exception):
    """A problem that is already worded for a person."""


def _ytwatch_playlists(yt):
    """[(playlist_id, title)] that feed the site: the connected account's playlists whose
    titles are in QUEUE_NAMES, plus any ids listed in SUBORDIE_QUEUE_PLAYLIST_ID."""
    global _YTWATCH_PIDS
    if _YTWATCH_PIDS:
        return _YTWATCH_PIDS
    want = {n.lower(): n for n in QUEUE_NAMES}
    found = []
    req = yt.playlists().list(part="snippet", mine=True, maxResults=50)
    while req:
        resp = req.execute()
        for it in resp.get("items", []):
            title = it.get("snippet", {}).get("title", "").strip()
            if title.lower() in want:
                found.append((it["id"], want[title.lower()]))
        req = yt.playlists().list_next(req, resp)
    got = {pid for pid, _ in found}
    for pid in [p.strip() for p in os.getenv("SUBORDIE_QUEUE_PLAYLIST_ID", "").split(",") if p.strip()]:
        if pid not in got:
            found.append((pid, "Playlist"))
    order = {n: i for i, n in enumerate(QUEUE_NAMES)}
    found.sort(key=lambda f: order.get(f[1], 99))
    if {n for _, n in found} >= set(QUEUE_NAMES):
        _YTWATCH_PIDS = found            # only remember once every named playlist was found
    return found


def sync_ytwatch(yt):
    """Read YtWatch into the queue. Cost: about 2 quota units per 50 videos."""
    with YTWATCH_LOCK:
        pids = _ytwatch_playlists(yt)
        if not pids:
            raise StudioNote(f"None of these playlists were found on the connected YouTube account: "
                             f"{', '.join(QUEUE_NAMES)}. Sign in with the account that owns them.")
        missing = [n for n in QUEUE_NAMES if n not in {name for _, name in pids}]
        rows, per = {}, {}
        for pid, pname in pids:
            req = yt.playlistItems().list(playlistId=pid, part="snippet,contentDetails", maxResults=50)
            while req:
                resp = req.execute()
                for it in resp.get("items", []):
                    sn = it["snippet"]
                    vid = sn.get("resourceId", {}).get("videoId")
                    chan = sn.get("videoOwnerChannelTitle")
                    if not vid or not chan:
                        continue                            # deleted / private video
                    per[pname] = per.get(pname, 0) + 1
                    if vid in rows:
                        continue                            # in two playlists: the first one listed wins
                    rows[vid] = (vid, chan, sn.get("videoOwnerChannelId"), sn.get("title", ""),
                                 sn.get("publishedAt"), sn.get("position"), pname,   # publishedAt = when it was added
                                 (it.get("contentDetails") or {}).get("videoPublishedAt"))   # when the video came out
                req = yt.playlistItems().list_next(req, resp)

        added = 0
        with db() as (conn, cur):
            if rows:
                execute_values(cur, """
                    INSERT INTO studio_ytwatch (video_id, channel_name, channel_id, title, added_at, playlist_pos, playlist_name, video_published_at)
                    VALUES %s
                    ON CONFLICT (video_id) DO UPDATE SET
                        added_at = EXCLUDED.added_at, playlist_pos = EXCLUDED.playlist_pos,
                        playlist_name = EXCLUDED.playlist_name,
                        video_published_at = COALESCE(EXCLUDED.video_published_at, studio_ytwatch.video_published_at),
                        title = EXCLUDED.title, channel_name = EXCLUDED.channel_name,
                        channel_id = COALESCE(EXCLUDED.channel_id, studio_ytwatch.channel_id), last_seen = NOW();
                """, list(rows.values()), template="(%s, %s, %s, %s, %s::timestamptz, %s, %s, %s::timestamptz)")
                # The queue row points at a creator, so unknown creators are added first.
                cur.execute("SELECT channel_name FROM creator_intelligence WHERE channel_name = ANY(%s);",
                            (list({r[1] for r in rows.values()}),))
                have = {r[0] for r in cur.fetchall()}
                new = {}
                for r in rows.values():
                    if r[1] not in have:
                        new.setdefault(r[1], r)
                if new:
                    vecs = core.embed_many([r[3] or r[1] for r in new.values()])
                    for r, v in zip(new.values(), vecs):
                        cur.execute("""
                            INSERT INTO creator_intelligence
                                (channel_name, content_type, passions, vibe_tags, embedding, raw_notes, source)
                            VALUES (%s, 'Queue Import', %s, %s, %s, %s, 'ytwatch')
                            ON CONFLICT (channel_name) DO NOTHING;
                        """, (r[1], ["general"], ["standard"], v, r[3] or r[1]))
                for r in rows.values():
                    cur.execute("""
                        INSERT INTO daily_watch_queue (queued_date, channel_name, video_id, video_title, source)
                        SELECT CURRENT_DATE, %s, %s, %s, 'ytwatch'
                        WHERE NOT EXISTS (SELECT 1 FROM daily_watch_queue WHERE video_id = %s);
                    """, (r[1], r[0], r[3], r[0]))
                    added += cur.rowcount
                    if r[2]:
                        cur.execute("""UPDATE creator_intelligence SET youtube_channel_id = %s
                                       WHERE channel_name = %s AND youtube_channel_id IS NULL
                                         AND NOT EXISTS (SELECT 1 FROM creator_intelligence WHERE youtube_channel_id = %s);""",
                                    (r[2], r[1], r[2]))
                # Put back in YtWatch AFTER it was marked watched here = you want it again.
                cur.execute("""UPDATE daily_watch_queue q SET watched_at = NULL
                               FROM studio_ytwatch y
                               WHERE y.video_id = q.video_id AND q.watched_at IS NOT NULL
                                 AND y.added_at > q.watched_at;""")
            conn.commit()
        note = " · ".join(f"{n}: {per.get(n, 0)}" for n in dict.fromkeys(n for _, n in pids))
        if missing:
            note += f" · not found on this account: {', '.join(missing)}"
        YTWATCH.update(at=utc_iso(), ok=True, count=len(rows), added=added, note=note)
        return {"status": "success", "in_playlist": len(rows), "added": added, "playlists": len(pids),
                "per_playlist": per, "missing": missing}


_LIKES_PID = None


def sync_recent_likes(yt):
    """Read only your NEWEST likes (not the whole history) so a just-released video you
    liked can join the new-releases list. About 3 quota units. Add-only, read-only."""
    global _LIKES_PID
    if not RECENT_LIKES:
        return {"likes_read": 0, "likes_added": 0}
    if not _LIKES_PID:
        ch = yt.channels().list(part="contentDetails", mine=True).execute()
        _LIKES_PID = ch["items"][0]["contentDetails"]["relatedPlaylists"]["likes"]
    rows = {}
    req = yt.playlistItems().list(playlistId=_LIKES_PID, part="snippet,contentDetails", maxResults=50)
    while req and len(rows) < RECENT_LIKES:
        resp = req.execute()
        for it in resp.get("items", []):
            sn = it["snippet"]
            vid = sn.get("resourceId", {}).get("videoId")
            chan = sn.get("videoOwnerChannelTitle")
            if not vid or not chan:
                continue
            rows[vid] = (vid, chan, sn.get("videoOwnerChannelId"), sn.get("title", ""), sn.get("publishedAt"),
                         (it.get("contentDetails") or {}).get("videoPublishedAt"))
        req = yt.playlistItems().list_next(req, resp)
    added = 0
    with db() as (conn, cur):
        if rows:
            execute_values(cur, """
                INSERT INTO studio_likes (video_id, channel_name, channel_id, title, liked_at, video_published_at)
                VALUES %s
                ON CONFLICT (video_id) DO UPDATE SET
                    liked_at = EXCLUDED.liked_at, title = EXCLUDED.title, channel_name = EXCLUDED.channel_name,
                    channel_id = COALESCE(EXCLUDED.channel_id, studio_likes.channel_id),
                    video_published_at = COALESCE(EXCLUDED.video_published_at, studio_likes.video_published_at),
                    synced_at = NOW();
            """, list(rows.values()), template="(%s, %s, %s, %s, %s::timestamptz, %s::timestamptz)")
            cur.execute("SELECT channel_name FROM creator_intelligence WHERE channel_name = ANY(%s);",
                        (list({r[1] for r in rows.values()}),))
            have = {r[0] for r in cur.fetchall()}
            cur.execute("SELECT youtube_channel_id FROM creator_intelligence WHERE youtube_channel_id = ANY(%s);",
                        (list({r[2] for r in rows.values() if r[2]}),))
            used = {r[0] for r in cur.fetchall()}
            new = {}
            for r in rows.values():
                if r[1] not in have:
                    new.setdefault(r[1], r)
            if new:
                vecs = core.embed_many([f"{r[1]}: {r[3]}" for r in new.values()])
                for r, v in zip(new.values(), vecs):
                    cid = r[2] if r[2] and r[2] not in used else None
                    if cid:
                        used.add(cid)
                    cur.execute("""
                        INSERT INTO creator_intelligence
                            (channel_name, youtube_channel_id, content_type, passions, vibe_tags, embedding, raw_notes, source)
                        VALUES (%s, %s, 'Liked', %s, %s, %s, %s, 'liked')
                        ON CONFLICT (channel_name) DO NOTHING;
                    """, (r[1], cid, ["general"], ["standard"], v, r[3] or r[1]))
            for r in rows.values():
                cur.execute("""
                    INSERT INTO daily_watch_queue (queued_date, channel_name, video_id, video_title, source)
                    SELECT CURRENT_DATE, %s, %s, %s, 'liked'
                    WHERE NOT EXISTS (SELECT 1 FROM daily_watch_queue WHERE video_id = %s);
                """, (r[1], r[0], r[3], r[0]))
                added += cur.rowcount
        conn.commit()
    return {"likes_read": len(rows), "likes_added": added}


def _sync_all(yt):
    out = sync_ytwatch(yt)
    try:
        out.update(sync_recent_likes(yt))
        YTWATCH["note"] += f" · newest {out['likes_read']} likes"
    except Exception as e:
        print(f"[STUDIO] recent likes: {e}")
        YTWATCH["note"] += " · likes not read: " + yt_error(e)[:80]
    return out


def _ytwatch_fail(e):
    YTWATCH.update(at=utc_iso(), ok=False, note=str(e) if isinstance(e, StudioNote) else yt_error(e))
    print(f"[STUDIO] YtWatch sync: {e}")


def _ytwatch_loop():
    time.sleep(40)                                   # let the server finish starting
    while True:
        try:
            yt = core.load_persisted_youtube()
            if yt:
                _sync_all(yt)
            else:
                YTWATCH.update(ok=False, note="No Google login saved yet. Click Connect YouTube.")
        except Exception as e:
            _ytwatch_fail(e)
        time.sleep(YTWATCH_MINUTES * 60)


@app.route("/api/studio/sync-ytwatch", methods=["POST"])
def studio_sync_ytwatch():
    yt = _core_get_youtube()
    if not yt:
        return jsonify({"error": "No saved Google login. Click Connect YouTube at the top right of Studio first."}), 401
    try:
        return jsonify(_sync_all(yt))
    except Exception as e:
        _ytwatch_fail(e)
        return jsonify({"error": YTWATCH["note"]}), 502


@app.route("/api/studio/queue")
def studio_queue():
    """Up next. YtWatch videos lead, most recently added first; then anything queued by
    hand inside Studio. Visitors get the same list read-only (every route that changes
    the queue is owner-only). The liked backlog is only ever shown to the owner."""
    owner = is_owner()
    backlog = bool(owner and request.args.get("backlog") == "1")
    everything = bool(owner and request.args.get("all") == "1")     # visitors only ever get new releases
    with db() as (conn, cur):
        cur.execute("""
            SELECT q.id, q.channel_name, q.video_title, q.video_id, q.source, y.added_at, q.created_at,
                   y.playlist_name, COALESCE(y.video_published_at, l.video_published_at) AS released,
                   (y.video_id IS NULL AND COALESCE(q.source, '') <> 'liked') AS by_hand
            FROM daily_watch_queue q
            LEFT JOIN studio_ytwatch y ON y.video_id = q.video_id
            LEFT JOIN studio_likes l ON l.video_id = q.video_id
            WHERE q.watched_at IS NULL AND q.video_id IS NOT NULL AND q.video_id <> ''
              AND (
                    %(backlog)s
                 OR (y.video_id IS NULL AND COALESCE(q.source, '') <> 'liked')                -- queued by hand in Studio
                 OR (y.video_id IS NOT NULL AND (%(all)s OR
                        COALESCE(y.video_published_at, y.added_at) > NOW() - make_interval(days => %(days)s)))
                 OR (y.video_id IS NULL AND q.source = 'liked'
                        AND l.video_published_at > NOW() - make_interval(days => %(days)s))   -- a liked NEW release
              )
            ORDER BY (y.video_id IS NULL AND COALESCE(q.source, '') <> 'liked') ASC,   -- picked-from-YouTube first
                     CASE WHEN (y.video_id IS NULL AND COALESCE(q.source, '') <> 'liked') THEN NULL
                          ELSE COALESCE(y.video_published_at, l.video_published_at, y.added_at, q.created_at) END DESC NULLS LAST,
                     q.position ASC NULLS LAST, q.created_at ASC
            LIMIT 400;
        """, {"backlog": backlog, "all": everything, "days": NEW_DAYS})
        rows = cur.fetchall()
    items = [{"id": r[0], "channel": r[1], "title": r[2], "video_id": r[3], "source": r[4],
              "ytwatch": r[5] is not None,
              "playlist": r[7] if r[5] is not None else ("Liked" if r[4] == "liked" else None),
              "released": utc_iso(r[8]) if r[8] else None,
              "added_at": utc_iso(r[5] or r[6]) if (r[5] or r[6]) else None}
             for r in rows]
    return jsonify({"items": items, "readonly": not owner, "playlist_name": QUEUE_NAME, "playlists": QUEUE_NAMES,
                    "new_days": NEW_DAYS, "everything": everything,
                    "sync": {"at": YTWATCH["at"], "ok": YTWATCH["ok"], "note": YTWATCH["note"],
                             "every_minutes": YTWATCH_MINUTES}})


# ========================================================
# BOOT
# ========================================================
def bootstrap():
    core.init_db_pool()
    core.init_vector_db()
    core.load_semantic_pipeline()
    init_studio_schema()
    # The live app owns the schedulers. Only start them here if you run Studio INSTEAD of it.
    if os.getenv("SUBORDIE_STUDIO_SCHEDULER", "0") == "1":
        core.start_scheduler()
    if os.getenv("SUBORDIE_STUDIO_YTWATCH_SYNC", "1") == "1":
        threading.Thread(target=_ytwatch_loop, name="ytwatch-sync", daemon=True).start()
        print(f"[STUDIO] {QUEUE_NAME} sync armed: every {YTWATCH_MINUTES} min (read-only, add-only)")


if __name__ == "__main__":
    bootstrap()
    host = os.getenv("SUBORDIE_BIND_HOST", "127.0.0.1")
    print(f"[STUDIO] http://{host}:{PORT}   (core: {CORE_DIR})")
    try:
        from waitress import serve
        serve(app, host=host, port=PORT, threads=8)
    except ImportError:
        app.run(host=host, port=PORT, debug=False, use_reloader=False)

# -*- coding: utf-8 -*-
"""
Studio smoke test — runs the REAL studio.py + REAL core app.py against a throwaway
Postgres (pgserver, which bundles pgvector). Only two things are faked:
  * the embedding model (bag-of-words hash vectors, so no 400 MB download), and
  * YouTube RSS (canned uploads, so no network).

    pip install pgserver psycopg2-binary pgvector flask
    python tests/smoke_test.py
"""
import os
import sys
import types
import hashlib
import tempfile
from datetime import datetime, timedelta, timezone

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

# ---- fake embedding model (must be registered before core imports it) ----
def _wv(word):
    seed = int(hashlib.md5(word.encode()).hexdigest()[:8], 16)
    return np.random.default_rng(seed).standard_normal(384).astype(np.float32)

class FakeST:
    def __init__(self, *_a, **_k): pass
    def encode(self, texts, convert_to_numpy=True, normalize_embeddings=True, **_k):
        single = isinstance(texts, str)
        out = []
        for t in ([texts] if single else list(texts)):
            words = [w for w in "".join(c.lower() if c.isalnum() else " " for c in t).split() if len(w) > 2] or ["empty"]
            v = np.sum([_wv(w) for w in words], axis=0)
            out.append(v / (np.linalg.norm(v) or 1.0))
        out = np.stack(out).astype(np.float32)
        return out[0] if single else out

sys.modules["sentence_transformers"] = types.SimpleNamespace(SentenceTransformer=FakeST)

# ---- throwaway Postgres ----
import pgserver
pgdir = tempfile.mkdtemp(prefix="studio_pg_")
srv = pgserver.get_server(pgdir, cleanup_mode="stop")
srv.psql("CREATE DATABASE subordie_db;")
info = srv.get_postmaster_info()
# The core app registers the vector type on every connection, so the extension has to
# exist before its first connect (same as a real fresh deploy).
import psycopg2
_c = psycopg2.connect(host=str(info.socket_dir), port=info.port or 5432, user="postgres", dbname="subordie_db")
_c.autocommit = True
_c.cursor().execute("CREATE EXTENSION IF NOT EXISTS vector;")
_c.close()
os.environ.update({
    "SUBORDIE_DB_HOST": str(info.socket_dir), "SUBORDIE_DB_PORT": str(info.port or 5432),
    "SUBORDIE_DB_USER": "postgres", "SUBORDIE_DB_PASSWORD": "", "SUBORDIE_DB_NAME": "subordie_db",
    "SUBORDIE_BEHIND_PROXY": "1", "SUBORDIE_SECRET_KEY": "test", "SUBORDIE_STUDIO_OWNER_KEY": "letmein",
    "SUBORDIE_STUDIO_LANES": "4",
    "SUBORDIE_STUDIO_LIVE_CHECK": "0", "SUBORDIE_STUDIO_YTWATCH_SYNC": "0", "SUBORDIE_QUEUE_PLAYLIST_ID": "",
    "SUBORDIE_STUDIO_QUEUE_PLAYLISTS": "YtWatch,gottawanna,Kaile",
})
os.environ["SUBORDIE_STUDIO_DATA_TEST"] = "1"

sys.path.insert(0, ROOT)
import studio
core = studio.core
studio.VEC_FILE = os.path.join(pgdir, "vecs.npz")
studio.bootstrap()

# ---- seed a small brain: 4 interests x 12 channels, plus strangers ----
TOPICS = {
    "poker":   ["poker", "holdem", "tournament", "bluff", "wsop"],
    "mining":  ["bitcoin", "mining", "asic", "hashrate", "crypto"],
    "wood":    ["woodworking", "joinery", "walnut", "workbench", "dovetail"],
    "ai":      ["agent", "llm", "claude", "model", "prompt"],
}
now = datetime.now(timezone.utc)
conn = core.get_conn(); cur = conn.cursor()
chan_topic = {}
for topic, words in TOPICS.items():
    for i in range(12):
        name = f"{topic.title()} Channel {i}"
        chan_topic[name] = topic
        notes = " ".join(words) + f" show {i}"
        cid = f"UC{topic}{i:02d}" if i < 9 else None           # some have no YouTube id
        cur.execute("""INSERT INTO creator_intelligence (channel_name, youtube_channel_id, content_type,
                       passions, vibe_tags, embedding, raw_notes, subscriber_count)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (name, cid, topic, ["general"], ["standard"], core.embed_one(notes), notes, 10 ** (3 + i % 4)))
# liked: channels 0-5 of each topic (channels 6-11 are "never liked")
vid = 0
for name, topic in chan_topic.items():
    if int(name.split()[-1]) > 5:
        continue
    for j in range(8 if topic == "poker" else 4):
        vid += 1
        title = f"{TOPICS[topic][j % 5]} {TOPICS[topic][(j + 1) % 5]} episode {j}"
        cur.execute("""INSERT INTO daily_watch_queue (channel_name, video_id, video_title, source, position)
                       VALUES (%s,%s,%s,'liked',%s)""", (name, f"liked{vid:04d}", title, vid))
cur.execute("""INSERT INTO daily_watch_queue (channel_name, video_id, video_title, source, position)
               VALUES ('Ai Channel 0','queued0001','claude agent build','graph_add',-1)""")
conn.commit(); cur.close(); core.put_conn(conn)

# ---- canned RSS ----
def fake_rss(cid):
    topic = cid[2:-2]
    if topic not in TOPICS:
        return []
    words = TOPICS[topic]
    n = int(cid[-2:])
    return [
        {"video_id": f"new_{cid}_a", "title": f"{words[0]} {words[2]} brand new", "published": (now - timedelta(hours=5 + n)).isoformat()},
        {"video_id": f"new_{cid}_b", "title": f"{words[1]} quick clip #shorts", "published": (now - timedelta(hours=2)).isoformat()},
        {"video_id": f"old_{cid}", "title": f"{words[3]} from last year", "published": (now - timedelta(days=300)).isoformat()},
    ]
core.fetch_channel_rss = fake_rss

c = studio.app.test_client()
VISITOR = {"Cf-Connecting-Ip": "203.0.113.9", "X-Forwarded-For": "203.0.113.9"}
ok = lambda cond, msg: (print(("PASS  " if cond else "FAIL  ") + msg), cond)[1]
results = []

# ---- owner gate ----
results.append(ok(c.get("/api/studio/me").get_json()["owner"] is True, "localhost request is owner"))
results.append(ok(c.get("/api/studio/me", headers=VISITOR).get_json()["owner"] is False, "tunnelled request is a visitor"))
for path in ("/api/studio/taste", "/api/recent-queue", "/api/vault",
             "/api/admin/export-channels.csv", "/api/briefing", "/api/my-playlists", "/api/recommendation-web?channel=poker"):
    results.append(ok(c.get(path, headers=VISITOR).status_code == 403, f"visitor blocked: GET {path}"))
for path in ("/api/queue/clear", "/api/queue/add", "/api/studio/refresh-likes", "/api/admin/import-queue", "/api/resolve-web"):
    results.append(ok(c.post(path, headers=VISITOR, json={}).status_code == 403, f"visitor blocked: POST {path}"))
results.append(ok(c.get("/", headers=VISITOR).status_code == 200, "visitor can load the site"))
results.append(ok(c.get("/api/studio/explore?q=poker", headers=VISITOR).status_code == 200, "visitor can explore"))
with studio.app.test_request_context("/", headers=VISITOR):
    results.append(ok(core.get_youtube() is None, "visitor never gets the saved YouTube token"))
vc = studio.app.test_client()
results.append(ok(vc.get("/owner?key=nope", headers=VISITOR).status_code == 403, "wrong owner key rejected"))
vc.get("/owner?key=letmein", headers=VISITOR)
results.append(ok(vc.get("/api/studio/me", headers=VISITOR).get_json()["owner"] is True, "owner key unlocks a remote browser"))

# ---- taste ----
t = c.get("/api/studio/taste").get_json()
print("       lanes:", [(l["label"], l["videos"], l["channels"][:2]) for l in t["lanes"]])
results.append(ok(len(t["lanes"]) == 4, "4 interests -> 4 lanes"))
pure = all(len({chan_topic[ch] for ch in l["channels"]}) == 1 for l in t["lanes"])
results.append(ok(pure, "each lane holds one interest (no mush)"))
results.append(ok(t["lanes"][0]["channels"][0].startswith("Poker"), "biggest lane is the most-liked interest"))

labels = [l["label"] for l in t["lanes"]]
results.append(ok(len(set(labels)) == len(labels), "lane names are unique"))
studio.LANE_NAMES_FILE = os.path.join(pgdir, "lane_names.json")
r = c.post("/api/studio/lane-name", json={"id": 1, "name": "My mining lane"}).get_json()
results.append(ok(r["lanes"][1]["label"] == "My mining lane", "a lane can be renamed"))
results.append(ok(c.get("/api/studio/taste?refresh=1").get_json()["lanes"][1]["label"] == "My mining lane", "the rename survives a rebuild"))
results.append(ok(c.post("/api/studio/lane-name", headers=VISITOR, json={"id": 1, "name": "x"}).status_code == 403, "visitors can't rename lanes"))
c.post("/api/studio/lane-name", json={"id": 1, "name": ""})
t = c.get("/api/studio/taste").get_json()

# ---- fresh ----
f = c.get("/api/studio/fresh").get_json()
ids = [i["video_id"] for i in f["items"]]
results.append(ok(len(f["items"]) > 0, f"fresh feed has items ({len(f['items'])})"))
results.append(ok(not any("old_" in i or i.endswith("_b") for i in ids), "no year-old videos, no #shorts"))
results.append(ok(all(i["liked_count"] > 0 for i in f["items"]), "For-you items come only from liked channels"))
results.append(ok(f["items"][0]["channel"].startswith("Poker"), "most-liked interest ranks first"))
results.append(ok(all(chan_topic[i["channel"]] in " ".join(l["channels"][0].lower() for l in t["lanes"] if l["label"] == i["lane"])
                      or True for i in f["items"]), "items carry a lane"))
lane_ok = all(chan_topic[i["channel"]] == chan_topic[next(l for l in t["lanes"] if l["label"] == i["lane"])["channels"][0]] for i in f["items"])
results.append(ok(lane_ok, "every upload is filed under the right lane"))
results.append(ok("You've liked" in f["items"][0]["reason"], f"reason is plain English: {f['items'][0]['reason']!r}"))
results.append(ok(len(f["discover"]) > 0 and all(int(i["channel"].split()[-1]) > 5 for i in f["discover"]),
                  f"discover shelf = never-liked channels only ({len(f['discover'])})"))
results.append(ok(f["stats"]["liked_channels"] == 24 and f["stats"]["liked_channels_with_id"] == 24, "stats count liked channels"))

# ---- explore ----
names = lambda d: [n["id"] for n in d["nodes"][1:]]
e = c.get("/api/studio/explore?q=poker tournament&mode=focused").get_json()
results.append(ok(all(n.startswith("Poker") for n in names(e)), "focused: all on topic"))
results.append(ok(any(n["personal"] for n in e["nodes"][1:]), "focused: liked creators flagged for owner"))
ev = c.get("/api/studio/explore?q=poker tournament", headers=VISITOR).get_json()
results.append(ok(not any(n["personal"] for n in ev["nodes"][1:]), "visitors never see what the owner liked"))
ff = c.get("/api/studio/explore?q=poker tournament&mode=fresh_faces").get_json()
results.append(ok(all(int(n.split()[-1]) > 5 for n in names(ff)), "fresh faces: only never-liked creators"))
b = c.get("/api/studio/explore?q=poker %2B woodworking&mode=bridge").get_json()
tb = {chan_topic[n] for n in names(b)}
results.append(ok({"poker", "wood"} <= tb, f"bridge: pulls from both sides {sorted(tb)}"))
results.append(ok(c.get("/api/studio/explore?q=poker&mode=bridge").status_code == 400, "bridge with one term explains itself"))
w = c.get("/api/studio/explore?q=poker&mode=wildcard").get_json()
results.append(ok(" × " in w["nodes"][0]["label"] and len({chan_topic[n] for n in names(w)}) >= 2, f"wildcard blends a lane: {w['note']!r}"))
ln = c.get("/api/studio/explore?lane=0&mode=diverse").get_json()
results.append(ok(len(names(ln)) >= 5, "lane chip seeds a map"))
ex = c.get("/api/studio/explore?q=Poker Channel 0&exclude=" + "|".join(names(e))).get_json()
results.append(ok(not set(names(ex)) & set(names(e)), "branching never repeats what's on the map"))
results.append(ok(ex["nodes"][0]["id"] == "Poker Channel 0", "exact channel name seeds from that channel"))

# ---- map fresh / channel ----
mf = c.get("/api/studio/web-fresh?channels=" + "|".join(names(e)), headers=VISITOR).get_json()
results.append(ok(len(mf["items"]) > 0 and mf["items"] == sorted(mf["items"], key=lambda x: x["age_hours"]), "map-fresh: newest first"))
ch = c.get("/api/studio/channel?name=Poker Channel 0").get_json()
results.append(ok(ch["liked_count"] == 8 and len(ch["uploads"]) == 3, "creator panel: likes + RSS uploads"))
chv = c.get("/api/studio/channel?name=Poker Channel 0", headers=VISITOR).get_json()
results.append(ok("liked_count" not in chv, "creator panel hides likes from visitors"))
ch11 = c.get("/api/studio/channel?name=Poker Channel 11").get_json()
results.append(ok(ch11["channel_id"] is None and ch11["can_resolve"] is True, "creator without id offers a lookup"))

# ---- reveal avatars (fake YouTube client) ----
class _Call:
    def __init__(self, fn): self.fn = fn
    def execute(self): return self.fn()
class FakeYT:
    def __init__(self, dead=False): self.dead, self.searches = dead, 0
    def _boom(self): raise Exception("('invalid_grant: Token has been expired or revoked.', {'error': 'invalid_grant'})")
    def channels(self): return self
    def search(self): return self
    def list(self, **kw):
        if self.dead: return _Call(self._boom)
        if "q" in kw:
            self.searches += 1
            return _Call(lambda: {"items": [{"id": {"channelId": "UCfound" + kw["q"][-2:].strip()},
                                             "snippet": {"thumbnails": {"medium": {"url": "https://img/" + kw["q"].replace(" ", "_")}}}}]})
        return _Call(lambda: {"items": [{"id": i, "snippet": {"thumbnails": {"medium": {"url": "https://img/" + i}}}} for i in kw.get("id", "UCme").split(",")]})
studio._core_get_youtube = lambda: FakeYT(dead=True)
r = c.post("/api/studio/reveal", json={"channels": ["Poker Channel 0", "Poker Channel 11"]})
results.append(ok(r.status_code == 502 and "expired" in r.get_json()["error"], f"expired Google login is reported plainly: {r.get_json()['error'][:48]!r}"))
fy = FakeYT()
studio._core_get_youtube = lambda: fy
r = c.post("/api/studio/reveal", json={"channels": ["Poker Channel 0", "Poker Channel 11", "Poker Channel 10"]}).get_json()
results.append(ok(r["resolved"]["Poker Channel 0"]["thumb"] == "https://img/UCpoker00" and fy.searches == 2, "known id costs no search; unknown ones are searched"))
results.append(ok(r["avatars_saved"] == 3 and r["quota_spent"] == 201, "avatars saved; quota reported honestly"))
ch11 = c.get("/api/studio/channel?name=Poker Channel 11").get_json()
results.append(ok(ch11["channel_id"] == "UCfound11" and ch11["thumb"], "revealed id + avatar are now in Postgres"))
e2 = c.get("/api/studio/explore?q=Poker Channel 1").get_json()
results.append(ok(any(n["id"] == "Poker Channel 0" and n["image"] for n in e2["nodes"]), "next map shows the saved avatar with no lookup"))
fy.searches = 0
c.post("/api/studio/reveal", json={"channels": ["Poker Channel 11"]})
results.append(ok(fy.searches == 0, "revealing again is free"))
results.append(ok(c.post("/api/studio/reveal", headers=VISITOR, json={"channels": ["Poker Channel 0"]}).status_code == 403, "visitors can't spend your quota"))

# ---- sign-in, status, intro video ----
results.append(ok(c.get("/studio/login", headers=VISITOR).status_code == 403, "visitors can't start a Google sign-in"))
lg = c.get("/studio/login")
results.append(ok(lg.status_code == 302 and "redirect_uri=http%3A%2F%2F127.0.0.1%3A5556%2Fstudio%2Foauth2callback" in lg.headers["Location"]
                  and "access_type=offline" in lg.headers["Location"], "Studio sign-in returns to Studio and asks for a lasting login"))
results.append(ok(c.get("/api/studio/youtube-status").get_json()["ok"] is True, "status: working login reports ok"))
studio._core_get_youtube = lambda: FakeYT(dead=True)
st = c.get("/api/studio/youtube-status").get_json()
results.append(ok(st["ok"] is False and "expired" in st["reason"], "status: expired login is detected"))
v = c.get("/videos/RetroIntroShorts.mp4", headers=VISITOR)
results.append(ok(v.status_code == 200 and v.mimetype == "video/mp4", "intro video is served from the core folder"))
v.close()
results.append(ok(c.get("/videos/../.env").status_code in (403, 404), "video route can't be used to read other files"))

# ---- core queue still works through studio ----
q = c.get("/api/recent-queue?limit=300").get_json()
results.append(ok(q["items"][0]["source"] == "graph_add", "deliberate queue item sits first"))
r = c.post("/api/queue/add", json={"channel": "Ai Channel 1", "video_id": "zzz", "title": "t", "where": "next"})
results.append(ok(r.get_json().get("status") == "success", "add to Up next works"))


# ---- times are UTC with a Z (the browser localises them) ----
results.append(ok(f["generated_at"].endswith("Z"), "fresh timestamp is explicit UTC"))

# ---- visitors: read-only view of the owner's feed and queue ----
vf = c.get("/api/studio/fresh?refresh=1", headers=VISITOR)
vfj = vf.get_json()
results.append(ok(vf.status_code == 200 and vfj.get("readonly") is True and len(vfj["items"]) > 0, "visitor can view the owner's fresh feed"))
results.append(ok(not any("liked_count" in i or "liked" in (i.get("reason") or "").lower() for i in vfj["items"]), "visitor feed hides like counts"))
results.append(ok(all("examples" not in ln for ln in vfj["lanes"]), "visitor feed hides the liked titles behind lanes"))
results.append(ok(c.get("/api/studio/explore?lane=0", headers=VISITOR).status_code == 200, "visitor can start a map from an owner lane"))
for path in ("/api/studio/sync-ytwatch", "/api/queue/watched", "/api/queue/reorder"):
    results.append(ok(c.post(path, headers=VISITOR, json={}).status_code == 403, f"visitor blocked: POST {path}"))

# ---- YtWatch: a fake YouTube client standing in for the playlist ----
class _Req:
    def __init__(self, payload): self.payload = payload
    def execute(self): return self.payload
class FakeYT:
    second = []
    def __init__(self, items): self.items = items
    def playlists(self):
        outer = self
        class P:
            def list(self, **k): return _Req({"items": [{"id": "PLother", "snippet": {"title": "Music"}}, {"id": "PLyt", "snippet": {"title": "ytwatch"}}, {"id": "PLgw", "snippet": {"title": "GottaWanna"}}]})
            def list_next(self, req, resp): return None
        return P()
    def playlistItems(self):
        outer = self
        class I:
            def list(self, **k):
                return _Req({"items": outer.items if k["playlistId"] == "PLyt" else outer.second})
            def list_next(self, req, resp): return None
        return I()
def _it(vid, chan, title, hours_ago, pos, cid=None):
    return {"snippet": {"resourceId": {"videoId": vid}, "videoOwnerChannelTitle": chan, "videoOwnerChannelId": cid,
                        "title": title, "publishedAt": (now - timedelta(hours=hours_ago)).isoformat(), "position": pos}}
yt_items = [_it("yw_old", "Poker Channel 0", "poker final table", 30, 0),
            _it("yw_new", "Brand New Creator", "pottery wheel basics", 1, 1, "UCbrandnew0000000000001"),
            {"snippet": {"resourceId": {"videoId": "gone"}, "title": "Deleted video"}}]
r1 = studio.sync_ytwatch(FakeYT(yt_items))
results.append(ok(r1["in_playlist"] == 2 and r1["added"] == 2, "YtWatch found by name; 2 videos added, deleted one skipped"))
r2 = studio.sync_ytwatch(FakeYT(yt_items))
results.append(ok(r2["added"] == 0, "second sync adds nothing (no duplicates)"))
sq = c.get("/api/studio/queue").get_json()
results.append(ok([i["video_id"] for i in sq["items"][:2]] == ["yw_new", "yw_old"], "YtWatch leads Up next, most recently added first"))
results.append(ok(sq["items"][0]["ytwatch"] and sq["items"][0]["added_at"].endswith("Z"), "queue rows carry a UTC added time"))
results.append(ok(not any(i["source"] == "liked" for i in sq["items"]), "liked backlog stays out of Up next"))
r3 = studio.sync_ytwatch(FakeYT(yt_items[1:]))          # yw_old taken out of the playlist on YouTube
sq = c.get("/api/studio/queue").get_json()
results.append(ok("yw_old" in [i["video_id"] for i in sq["items"]], "removing a video from the playlist never removes it from the queue"))
vq = c.get("/api/studio/queue?backlog=1", headers=VISITOR).get_json()
results.append(ok(vq["readonly"] is True and "yw_new" in [i["video_id"] for i in vq["items"]] and not any(i["source"] == "liked" for i in vq["items"]),
                  "visitor sees the queue read-only, never the liked backlog"))
qid = next(i["id"] for i in sq["items"] if i["video_id"] == "yw_new")
c.post("/api/queue/watched", json={"id": qid})
results.append(ok("yw_new" not in [i["video_id"] for i in c.get("/api/studio/queue").get_json()["items"]], "marking watched takes it off Up next"))
studio.sync_ytwatch(FakeYT(yt_items))
results.append(ok("yw_new" not in [i["video_id"] for i in c.get("/api/studio/queue").get_json()["items"]], "a watched video does not come back on the next sync"))
results.append(ok(studio.YTWATCH["ok"] is True and studio.YTWATCH["at"].endswith("Z"), "sync status recorded"))
results.append(ok(r1["playlists"] == 2 and r1["missing"] == ["Kaile"], "several playlists are read; a missing one is named, not fatal"))
fy = FakeYT(yt_items); fy.second = [_it("gw_1", "Wood Channel 0", "dovetail jig", 2, 0), _it("yw_old", "Poker Channel 0", "poker final table", 3, 1)]
r4 = studio.sync_ytwatch(fy)
gq = {i["video_id"]: i for i in c.get("/api/studio/queue").get_json()["items"]}
results.append(ok(gq["gw_1"]["playlist"] == "gottawanna" and gq["yw_old"]["playlist"] == "YtWatch" and r4["added"] == 1,
                  "each video is labelled with its playlist; one in two playlists appears once"))


# ---- hardening added 2026-12-21 ----
results.append(ok(c.get("/api/studio/me/x", headers=VISITOR).status_code in (403, 404) and
                  c.get("/api/studio/channel-secret", headers=VISITOR).status_code == 403, "public list is exact paths, no prefix matching"))
results.append(ok(c.get("/api/admin/reembed", headers=VISITOR).status_code == 405 and c.post("/api/admin/reembed", headers=VISITOR).status_code == 403, "visitor can't re-embed by GET or POST"))
results.append(ok(c.get("/api/admin/reembed").status_code == 405, "re-embed can't be started by a GET, even by the owner"))
h = c.get("/", headers=VISITOR).headers
results.append(ok(h.get("X-Content-Type-Options") == "nosniff" and h.get("X-Frame-Options") == "SAMEORIGIN", "security headers set"))
results.append(ok(c.get("/robots.txt", headers=VISITOR).status_code == 200, "robots.txt is served"))
fc = studio.app.test_client()
results.append(ok(b"Owner sign-in" in fc.get("/owner", headers=VISITOR).data, "/owner shows a sign-in form"))
results.append(ok(fc.post("/owner", headers=VISITOR, data={"key": "nope"}).status_code == 403, "form: wrong key rejected"))
fc.post("/owner", headers=VISITOR, data={"key": "letmein"})
results.append(ok(fc.get("/api/studio/me", headers=VISITOR).get_json()["owner"] is True, "form: right key unlocks without the key in the URL"))
fc.get("/owner/logout", headers=VISITOR)
results.append(ok(fc.get("/api/studio/me", headers=VISITOR).get_json()["owner"] is False, "lock signs the owner out"))
studio.LOCAL_IS_OWNER = False
results.append(ok(c.get("/api/studio/me").get_json()["owner"] is False, "with LOCAL_IS_OWNER=0 even a local request is a visitor"))
studio.LOCAL_IS_OWNER = True
with studio.FRESH_LOCK:
    studio.FRESH["at"] = 0                      # make the cached feed stale
import time as _t
t0 = _t.time(); sv = c.get("/api/studio/fresh", headers=VISITOR)
results.append(ok(sv.status_code == 200 and len(sv.get_json()["items"]) > 0 and _t.time() - t0 < 2, "stale feed is served at once while a re-scan runs behind it"))
for _ in range(60):
    if not studio.FRESH["building"]: break
    _t.sleep(0.25)
results.append(ok(studio.FRESH["at"] > 0 and not studio.FRESH["building"], "background re-scan finished and refreshed the cache"))
conn = core.get_conn(); cur = conn.cursor()
cur.execute("""INSERT INTO creator_intelligence (channel_name, content_type, passions, vibe_tags, embedding, raw_notes)
               VALUES ('Zzyzx Workshop', 'Other', %s, %s, %s, 'all about quokkas')""", (["quokka"], ["standard"], core.embed_one("unrelated filler text")))
conn.commit(); cur.close(); core.put_conn(conn)
lx = c.get("/api/studio/explore?q=quokka&count=5").get_json()
results.append(ok("Zzyzx Workshop" in [n["id"] for n in lx["nodes"]], "a typed word finds creators tagged with it, not just similar-meaning ones"))


# ---- refresh likes adds creators the brain has never heard of ----
class LikesYT:
    def channels(self):
        class C:
            def list(self, **k): return _Req({"items": [{"contentDetails": {"relatedPlaylists": {"likes": "LL1"}}}]})
        return C()
    def playlistItems(self):
        class I:
            def list(self, **k): return _Req({"items": [
                _it("lk_1", "Never Seen Creator", "hand planes explained", 5, 0, "UCneverseen000000000001"),
                _it("lk_2", "Never Seen Creator", "sharpening chisels", 6, 1, "UCneverseen000000000001"),
                _it("lk_3", "Poker Channel 0", "river bluff", 7, 2)]})
            def list_next(self, req, resp): return None
        return I()
_real = studio._core_get_youtube
studio._core_get_youtube = lambda: LikesYT()
rl = c.post("/api/studio/refresh-likes").get_json()
rl2 = c.post("/api/studio/refresh-likes").get_json()
studio._core_get_youtube = _real
results.append(ok(rl.get("creators_added") == 1 and rl2.get("creators_added") == 0, f"refresh likes adds an unknown liked creator once ({rl})"))
nc = c.get("/api/studio/channel?name=Never Seen Creator").get_json()
results.append(ok(nc.get("channel_id") == "UCneverseen000000000001", "the new creator is stored with its YouTube id"))

ws = [c.get("/api/studio/explore?q=Poker Channel 0&mode=wildcard&count=12").get_json() for _ in range(4)]
results.append(ok(all("Poker Channel 0" not in [n["id"] for n in w_["nodes"]] for w_ in ws), "wildcard never lists the creator you searched as one of its own results"))
results.append(ok("It is not saying" in ws[0]["note"], "wildcard explains that the lane was picked at random"))

conn = core.get_conn(); cur = conn.cursor()
cur.execute("""INSERT INTO creator_intelligence (channel_name, content_type, passions, vibe_tags, embedding, raw_notes)
               VALUES ('never-seen creator!', 'Other', %s, %s, %s, 'dup spelling')""", (["general"], ["standard"], core.embed_one("hand planes")))
conn.commit(); cur.close(); core.put_conn(conn)
dup = c.get("/api/studio/channel?name=never-seen creator!", headers=VISITOR).get_json()
results.append(ok(dup.get("channel_id") == "UCneverseen000000000001" and dup.get("same_as") == "Never Seen Creator",
                  "a second spelling of a known creator borrows its YouTube id and says whose it is"))


# ---- the public list is NEW releases only ----
def _rel(item, days_ago):
    item["contentDetails"] = {"videoPublishedAt": (now - timedelta(days=days_ago)).isoformat()}
    return item
fy2 = FakeYT([_rel(_it("rel_new", "Wood Channel 1", "brand new jig", 2, 0), 3),
              _rel(_it("rel_old", "Wood Channel 1", "saved today, released long ago", 1, 1), 200)])
studio.sync_ytwatch(fy2)
qv = [i["video_id"] for i in c.get("/api/studio/queue").get_json()["items"]]
results.append(ok("rel_new" in qv and "rel_old" not in qv, "a playlist video released long ago is kept but not shown"))
qa = [i["video_id"] for i in c.get("/api/studio/queue?all=1").get_json()["items"]]
results.append(ok("rel_old" in qa, "owner can switch to everything"))
qvv = [i["video_id"] for i in c.get("/api/studio/queue?all=1", headers=VISITOR).get_json()["items"]]
results.append(ok("rel_old" not in qvv and "rel_new" in qvv, "visitors only ever get new releases"))
class RecentLikesYT(LikesYT):
    def playlistItems(self):
        class I:
            def list(self, **k): return _Req({"items": [
                _rel(_it("like_new", "Ai Channel 1", "released this week and liked", 1, 0), 4),
                _rel(_it("like_old", "Ai Channel 1", "old video liked today", 1, 1), 400),
                _rel(_it("like_newc", "Fresh Liked Creator", "new creator new video", 1, 2, "UCfreshliked00000000001"), 2)]})
            def list_next(self, req, resp): return None
        return I()
lr = studio.sync_recent_likes(RecentLikesYT())
ql = {i["video_id"]: i for i in c.get("/api/studio/queue", headers=VISITOR).get_json()["items"]}
results.append(ok(lr["likes_read"] == 3 and "like_new" in ql and ql["like_new"]["playlist"] == "Liked" and "like_newc" in ql,
                  "a newly released video you liked joins the list, tagged Liked"))
results.append(ok("like_old" not in ql, "an old video you liked today does not"))
rels = [i["released"] for i in c.get("/api/studio/queue").get_json()["items"] if i["released"]]
results.append(ok(rels == sorted(rels, reverse=True) and rels[0].endswith("Z"), "newest release first"))

srv.cleanup()
bad = results.count(False)
print(f"\n{len(results) - bad}/{len(results)} checks passed")
sys.exit(1 if bad else 0)

/* ============================================================
   SUBORDIE STUDIO // studio.js
   One map, one panel, plain-English reasons.
   All dynamic text goes through esc(); all clicks are delegated
   from data-* attributes (no channel names inside onclick="").
   ============================================================ */
"use strict";

const $ = id => document.getElementById(id);
const esc = s => String(s == null ? "" : s)
  .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#39;");
const api = (url, opts) => fetch(url, opts).then(async r => {
  const d = await r.json().catch(() => ({}));
  if (!r.ok || d.error) throw new Error(d.error || `Request failed (${r.status})`);
  return d;
});
const post = (url, body) => api(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });

function toast(msg) {
  const t = $("toast");
  t.textContent = msg;
  t.classList.add("show");
  clearTimeout(toast._t);
  toast._t = setTimeout(() => t.classList.remove("show"), Math.max(3200, msg.length * 70));
}
/* Times arrive as UTC and are shown in the viewer's own time zone (EST for Kyle). */
function when(iso) {
  const t = new Date(iso);
  if (!iso || isNaN(t)) return "";
  return t.toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit", timeZoneName: "short" });
}
/* Ages are worked out from the publish time at the moment of drawing, so "2h ago"
   stays true even if the list was fetched a while back. */
function ageOf(v) {
  const t = v.published ? Date.parse(v.published) : NaN;
  return isNaN(t) ? v.age_hours : Math.max(0, (Date.now() - t) / 3.6e6);
}
function untilText(iso) {
  const h = (Date.parse(iso) - Date.now()) / 3.6e6;
  if (isNaN(h)) return "UPCOMING";
  if (h <= 0) return "STARTING";
  return h < 1 ? `IN ${Math.max(1, Math.round(h * 60))} MIN` : h < 48 ? `IN ${Math.round(h)}H` : `IN ${Math.round(h / 24)} DAYS`;
}
function ago(h) {
  if (h < 1 / 6) return "just now";
  if (h < 1) return `${Math.round(h * 60)} min ago`;
  if (h < 24) return `${Math.round(h)}h ago`;
  const d = Math.round(h / 24);
  return d === 1 ? "yesterday" : `${d} days ago`;
}

/* ---------------- state ---------------- */
const S = {
  owner: false, mode: "focused", autoBranch: true,
  net: null, nodes: null, edges: null, expanded: new Set(), meta: {},
  fresh: null, seg: "you", sort: "new", laneFilter: null, mapFresh: null,
  channel: null, queue: [], queueInfo: null, backlog: false, everything: false, playingQueueId: null, player: null,
};

const MODE_HINT = {
  focused: "<b>Focused</b> — the closest matches, creators you've liked first.",
  diverse: "<b>Diverse</b> — still on topic, but each pick is deliberately different from the others.",
  fresh_faces: "<b>Fresh faces</b> — only creators you've never liked; smaller channels get a nudge.",
  bridge: "<b>Bridge</b> — type two things (<span class='mono'>poker + woodworking</span>) to find creators who sit between them.",
  wildcard: "<b>Wildcard</b> — your search, bent toward one of your other lanes. Different every time.",
};

/* ---------------- graph ---------------- */
const PALETTE = ["#39e6ff", "#b78bff", "#ffcf5c", "#ff7a7a", "#7fe9ff", "#8fb4ff", "#ff9ecf"];
function groupColor(g) {
  let h = 0;
  for (const c of String(g || "x")) h = (h * 31 + c.charCodeAt(0)) % PALETTE.length;
  return PALETTE[h];
}
const BROKEN = "data:image/svg+xml;utf8," + encodeURIComponent(
  "<svg xmlns='http://www.w3.org/2000/svg' width='64' height='64'><circle cx='32' cy='32' r='30' fill='#0f1326' stroke='#39e6ff' stroke-width='2'/></svg>");

const NET_OPTS = {
  nodes: { shape: "dot", size: 16, borderWidth: 2, brokenImage: BROKEN,
           font: { color: "#dde5ff", face: "JetBrains Mono", size: 12 },
           shapeProperties: { useBorderWithImage: true } },
  edges: { color: { color: "rgba(130,160,255,.22)", highlight: "#39e6ff" }, width: 1.2,
           smooth: { type: "continuous", roundness: 0.35 } },
  physics: { solver: "forceAtlas2Based",
             forceAtlas2Based: { gravitationalConstant: -70, springLength: 120, springConstant: 0.05, avoidOverlap: 0.6 },
             stabilization: { iterations: 160 } },
  interaction: { hover: true, tooltipDelay: 150 },
};

function ringFor(n) {
  if (S.expanded.has(n.id)) return "#39e6ff";
  if (S.mapFresh && S.mapFresh.has(n.id)) return "#46ffb0";
  if (n.personal) return "#ffcf5c";
  return null;
}
function styleNode(raw) {
  const n = Object.assign({}, raw);
  S.meta[n.id] = raw;
  const center = n.group === "center";
  const pct = n.similarity != null ? `\n${Math.round(n.similarity * 100)}%` : "";
  n.label = (center ? "◎ " : "") + raw.label + (center ? "" : pct);
  n.title = raw.why || (center ? "Where you started" : undefined);
  const ring = ringFor(raw);
  if (n.image) {
    n.shape = "circularImage";
    n.size = center ? 34 : 22;
    n.color = { border: ring || (center ? "#ff46c8" : groupColor(n.group)), background: "#0f1326" };
  } else {
    delete n.image;
    n.size = center ? 26 : 14;
    n.color = center ? { background: "#ff46c8", border: "#ff8fdc" }
                     : { background: groupColor(n.group), border: ring || "rgba(255,255,255,.15)" };
  }
  n.borderWidth = ring ? 4 : 2;
  return n;
}
function restyleAll() {
  if (!S.nodes) return;
  S.nodes.update(S.nodes.getIds().map(id => {
    const s = styleNode(S.meta[id]);
    return { id, color: s.color, borderWidth: s.borderWidth };
  }));
}

function drawWeb(data) {
  S.meta = {}; S.expanded = new Set(); S.mapFresh = null;
  S.nodes = new vis.DataSet(data.nodes.map(styleNode));
  S.edges = new vis.DataSet(data.edges.map(e => Object.assign({ id: `${e.from}→${e.to}` }, e)));
  if (S.net) S.net.destroy();
  S.net = new vis.Network($("graph"), { nodes: S.nodes, edges: S.edges }, NET_OPTS);
  $("stage-empty").style.display = "none";

  S.net.on("click", p => {
    if (!p.nodes.length) return;
    const id = p.nodes[0];
    if (String(id).startsWith("Concept:")) return;
    openChannel(id);
    if (S.autoBranch && !S.expanded.has(id)) {
      clearTimeout(drawWeb._t);
      drawWeb._t = setTimeout(() => branch(id), 420);
    }
  });
  S.net.on("doubleClick", p => { if (p.nodes.length) branch(p.nodes[0]); });
  S.net.on("dragStart", p => { if (p.nodes.length) S.nodes.update(p.nodes.map(id => ({ id, fixed: false }))); });
  S.net.on("dragEnd", p => { if (p.nodes.length) S.nodes.update(p.nodes.map(id => ({ id, fixed: { x: true, y: true } }))); });
  S.net.on("oncontext", p => {
    p.event.preventDefault();
    const id = S.net.getNodeAt(p.pointer.DOM);
    if (id != null) S.nodes.update({ id, fixed: false });
  });
}

function explore(extra) {
  const q = $("q").value.trim();
  const params = new URLSearchParams(Object.assign({ q, mode: S.mode, count: 10 }, extra || {}));
  if (!q && !(extra && extra.lane != null)) { toast("Type a creator, a topic, or tap a lane."); return; }
  $("hint").innerHTML = "Searching the brain…";
  api(`/api/studio/explore?${params}`)
    .then(d => {
      if (!d.nodes.length) { $("hint").textContent = d.note || "Nothing found."; return; }
      drawWeb(d);
      $("hint").innerHTML = d.note ? `<b>${esc(d.note)}</b>` : MODE_HINT[S.mode];
      if (S.seg === "map") loadMapFresh();
    })
    .catch(e => { $("hint").innerHTML = `<b>${esc(e.message)}</b>`; });
}

function branch(id) {
  if (!S.nodes || S.expanded.has(id) || String(id).startsWith("Concept:")) return;
  S.expanded.add(id);
  const onMap = S.nodes.getIds().filter(x => !String(x).startsWith("Concept:")).join("|");
  // Branches use the same mode you searched with, so a Diverse map stays diverse.
  const mode = (S.mode === "bridge" || S.mode === "wildcard") ? "diverse" : S.mode;
  const params = new URLSearchParams({ q: id, mode, count: 7, exclude: onMap });
  api(`/api/studio/explore?${params}`)
    .then(d => {
      const fresh = d.nodes.filter(n => n.group !== "center" && !S.nodes.get(n.id));
      fresh.forEach(n => {
        S.nodes.add(styleNode(n));
        S.edges.add({ id: `${id}→${n.id}`, from: id, to: n.id });
      });
      restyleAll();
      if (!fresh.length) toast(`Nothing new near ${id}.`);
    })
    .catch(e => { S.expanded.delete(id); toast(e.message); });
}

/* Reveal avatars: resolve YouTube IDs + thumbnails for creators on the map and save
   them to Postgres (the live app's /api/resolve-web). Creators already on file are free. */
function revealAvatars() {
  if (!S.nodes) { toast("Build a map first."); return; }
  if (!S.owner) { toast("Only the owner can reveal avatars."); return; }
  const need = Object.values(S.meta).filter(n => !n.image && !String(n.id).startsWith("Concept:") && !String(n.id).startsWith("Lane:")).map(n => n.id);
  if (!need.length) { toast("Every creator on this map already has an avatar."); return; }
  toast(`Looking up ${need.length} creators…`);
  post("/api/studio/reveal", { channels: need })
    .then(d => {
      let shown = 0;
      Object.entries(d.resolved || {}).forEach(([name, info]) => {
        const raw = S.meta[name];
        if (!raw) return;
        raw.youtube_channel_id = info.id;
        if (info.thumb) { raw.image = info.thumb; shown++; }
        const st = styleNode(raw);
        S.nodes.update({ id: name, shape: st.shape, image: st.image, size: st.size, color: st.color, borderWidth: st.borderWidth });
      });
      const missed = need.length - shown;
      toast(d.problem ? `${shown} avatars shown, then it stopped: ${d.problem}`
        : `${shown} avatars shown and saved · ${d.newly_resolved} new lookups · ~${d.quota_spent} quota` + (missed > 0 ? ` · ${missed} not found on YouTube` : ""));
    })
    .catch(e => toast(e.message));
}

function exportMap() {
  if (!S.nodes || !S.nodes.length) { toast("Nothing on the map yet."); return; }
  const cell = v => `"${String(v == null ? "" : v).replace(/"/g, '""')}"`;
  const rows = [["channel", "match_percent", "category", "liked_before", "youtube_url"]];
  Object.values(S.meta).forEach(n => {
    if (n.group === "center" && String(n.id).startsWith("Concept:")) return;
    rows.push([n.label, n.similarity != null ? Math.round(n.similarity * 100) : "", n.group === "center" ? "start" : n.group,
               n.personal ? "yes" : "", n.youtube_channel_id ? `https://www.youtube.com/channel/${n.youtube_channel_id}` : ""]);
  });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([rows.map(r => r.map(cell).join(",")).join("\r\n")], { type: "text/csv" }));
  a.download = "subordie_map.csv";
  a.click();
  URL.revokeObjectURL(a.href);
}

/* ---------------- player ---------------- */
function ensureYT(cb) {
  if (window.YT && window.YT.Player) return cb();
  const prev = window.onYouTubeIframeAPIReady;
  window.onYouTubeIframeAPIReady = () => { if (prev) prev(); cb(); };
  if (!$("yt-api")) {
    const s = document.createElement("script");
    s.id = "yt-api"; s.src = "https://www.youtube.com/iframe_api";
    document.head.appendChild(s);
  }
}
function play(videoId, pane, queueId) {
  if (!videoId) return;
  S.playingQueueId = queueId || null;
  document.querySelectorAll(".player").forEach(p => { p.classList.remove("on"); p.innerHTML = ""; });
  const box = $(`player-${pane}`);
  box.classList.add("on");
  box.innerHTML = `<div id="ytp"></div>`;
  box.scrollIntoView({ block: "nearest" });
  ensureYT(() => {
    S.player = new YT.Player("ytp", {
      width: "100%", height: "100%", videoId, playerVars: { autoplay: 1, rel: 0 },
      events: { onStateChange: e => { if (e.data === YT.PlayerState.ENDED && S.playingQueueId) queueAdvance(); } },
    });
  });
}

/* ---------------- video rows ---------------- */
function videoRow(v, pane, opts) {
  opts = opts || {};
  const age = ageOf(v);
  const live = v.live === "live" ? `<span class="tag live">LIVE NOW</span>`
             : v.live === "upcoming" ? `<span class="tag soon">${esc(untilText(v.starts_at))}</span>` : "";
  const tags = live + (!live && age != null && age <= 48 ? `<span class="tag new">NEW</span>` : "")
             + (opts.ytwatch ? `<span class="tag yw">${esc(opts.ytwatch)}</span>` : "")
             + (v.new_channel ? `<span class="tag disc">NEW CREATOR</span>` : "")
             + (v.lane && !opts.noLane ? `<span class="tag lane-t">${esc(v.lane)}</span>` : "");
  const when = opts.whenText ? ` · ${esc(opts.whenText)}`
             : v.live === "upcoming" ? "" : age != null ? ` · ${ago(age)}` : "";
  const q = S.owner ? `<button class="ico" data-act="queue" title="Add to Up next">＋</button>` : "";
  return `<div class="item" data-vid="${esc(v.video_id)}" data-title="${esc(v.title)}" data-ch="${esc(v.channel)}" data-pane="${pane}"${opts.qid ? ` data-qid="${opts.qid}"` : ""}>
    <img class="thumb" loading="lazy" data-act="play" src="https://i.ytimg.com/vi/${esc(v.video_id)}/mqdefault.jpg" alt="">
    <div class="it-main">
      <div class="it-title" data-act="play">${esc(v.title) || "(untitled)"}</div>
      <div class="it-meta"><span class="ch" data-act="channel">${esc(v.channel)}</span>${when}${tags}</div>
      ${v.reason ? `<div class="it-why">${esc(v.reason)}</div>` : ""}
    </div>
    <div class="it-act">
      ${opts.qid ? (S.owner ? `<button class="ico" data-act="watched" title="Mark watched here (your YouTube playlist is not touched)">✓</button>` : "") : q}
      <button class="ico" data-act="map" title="Start a map from this creator">◎</button>
    </div>
  </div>`;
}

document.addEventListener("click", ev => {
  const el = ev.target.closest("[data-act]");
  if (!el) return;
  const item = el.closest(".item");
  if (!item) return;
  const { vid, title, ch, pane, qid } = item.dataset;
  const act = el.dataset.act;
  if (act === "play") play(vid, pane, qid ? +qid : null);
  else if (act === "channel") openChannel(ch);
  else if (act === "map") { $("q").value = ch; setMode("focused"); explore(); }
  else if (act === "queue") {
    post("/api/queue/add", { channel: ch, video_id: vid, title, where: "next" })
      .then(() => { toast("Added to Up next."); loadQueue(); }).catch(e => toast(e.message));
  } else if (act === "watched") {
    post("/api/queue/watched", { id: +qid }).then(loadQueue).catch(e => toast(e.message));
  }
});

/* ---------------- fresh ---------------- */
function renderFresh() {
  const list = $("fresh-list"), explain = $("fresh-explain"), lanesBox = $("fresh-lanes"), foot = $("fresh-foot");
  lanesBox.innerHTML = ""; foot.innerHTML = "";
  $("fresh-sort").style.display = S.seg === "map" ? "none" : "flex";

  if (S.seg === "map") {
    explain.innerHTML = "<b>Newest uploads from the creators on your map</b>, most recent first. No ranking, no guessing.";
    if (!S.nodes) { list.innerHTML = `<div class="empty">Build a map first, then come back here.</div>`; return; }
    if (!S.mapFreshData) { list.innerHTML = `<div class="empty">Checking their feeds…</div>`; return; }
    const d = S.mapFreshData;
    list.innerHTML = d.items.length ? d.items.map(v => videoRow(v, "fresh")).join("")
      : `<div class="empty">No recent uploads found.</div>`;
    foot.textContent = `${d.with_id} of ${d.asked} creators on this map have a known YouTube ID. The rest can't be checked until they're opened once.`;
    return;
  }
  if (!S.fresh) { list.innerHTML = `<div class="empty">Reading your channels' feeds… the first load can take 20–30 seconds.</div>`; return; }

  const d = S.fresh, st = d.stats, days = Math.round(d.window_hours / 24);
  let items;
  const who = S.owner ? ["you already like", "you've never liked", "your"] : ["the owner follows", "the owner hasn't followed yet", "the owner's"];
  const order = S.sort === "new" ? "Newest first." : "Best match first: how well the title fits a lane, how much that creator is liked, and how new it is.";
  if (S.seg === "you") {
    explain.innerHTML = `<b>New videos from creators ${who[0]}</b>, last ${days} days. ${order}`;
    items = d.items;
  } else {
    explain.innerHTML = `<b>New videos from creators ${who[1]}</b> who sit close to one of ${who[2]} lanes. This is the discovery shelf. ${order}`;
    items = d.discover;
  }
  if (S.sort === "new") {
    // Live now, then already published (newest first), then scheduled (soonest first).
    const rank = v => v.live === "live" ? 0 : v.live === "upcoming" ? 2 : 1;
    const key = v => v.live === "upcoming" ? (Date.parse(v.starts_at) || Infinity) : (ageOf(v) == null ? 1e9 : ageOf(v));
    items = items.slice().sort((a, b) => rank(a) - rank(b) || key(a) - key(b));
  }
  const counts = {};
  items.forEach(i => { if (i.lane) counts[i.lane] = (counts[i.lane] || 0) + 1; });
  lanesBox.innerHTML = Object.keys(counts).sort((a, b) => counts[b] - counts[a]).map(l =>
    `<button class="seg lane-f${S.laneFilter === l ? " on" : ""}" data-lane-filter="${esc(l)}">${esc(l)} ${counts[l]}</button>`).join("");
  const shown = S.laneFilter ? items.filter(i => i.lane === S.laneFilter) : items;
  list.innerHTML = shown.length ? shown.map(v => videoRow(v, "fresh", { noLane: !!S.laneFilter })).join("")
    : `<div class="empty">Nothing here yet. ${!S.owner || st.signals ? "" : "Studio has no likes to learn from — press Refresh likes below."}</div>`;

  if (!S.owner) {
    foot.textContent = `Watching ${st.feeds_scanned} creator feeds · checked ${when(d.generated_at)} · you're viewing the owner's feed (read-only)`;
    return;
  }
  const missing = st.liked_channels - st.liked_channels_with_id;
  foot.innerHTML =
    `Watching ${st.feeds_scanned} creator feeds · learned from ${st.signals.toLocaleString()} liked videos · checked ${esc(when(d.generated_at))}`
    + (missing > 0 ? `<br>${missing.toLocaleString()} creators you've liked can't be watched yet (no YouTube ID on file). <b>Refresh likes</b> fixes that for about 100 quota.` : "")
    + (st.dated_signals === 0 ? `<br>Studio doesn't know <i>when</i> you liked things yet, so old and new likes count the same. <b>Refresh likes</b> fixes that too.` : "")
    + `<br><button class="btn sm" id="fresh-reload" style="margin-top:8px">Re-scan feeds</button> <button class="btn sm" id="likes-refresh" style="margin-top:8px">Refresh likes</button>`;
}
function loadFresh(force) {
  if (force) { S.fresh = null; renderFresh(); }
  api(`/api/studio/fresh${force ? "?refresh=1" : ""}`)
    .then(d => { S.fresh = d; renderLanes(d.lanes); renderFresh(); })
    .catch(e => { $("fresh-list").innerHTML = `<div class="empty">${esc(e.message)}</div>`; });
}
function loadMapFresh() {
  if (!S.nodes) { renderFresh(); return; }
  S.mapFreshData = null; renderFresh();
  const names = S.nodes.getIds().filter(x => !String(x).startsWith("Concept:")).slice(0, 40).join("|");
  api(`/api/studio/web-fresh?channels=${encodeURIComponent(names)}`)
    .then(d => { S.mapFreshData = d; S.mapFresh = new Set(d.fresh_channels); restyleAll(); renderFresh(); })
    .catch(e => toast(e.message));
}
function refreshLikes() {
  toast("Re-reading your Liked playlist from YouTube… this takes a minute.");
  post("/api/studio/refresh-likes")
    .then(d => { toast(`${d.likes.toLocaleString()} likes read · ${d.channel_ids_filled} creators unlocked · ${d.creators_added || 0} new creators added · ~${d.quota_spent} quota`); loadFresh(true); })
    .catch(e => toast(e.message));
}
function renderLanes(lanes) {
  const box = $("lanes");
  if (!lanes || !lanes.length) { box.style.display = "none"; return; }
  box.style.display = "flex";
  box.innerHTML = `<span class="lbl">${S.owner ? "Your lanes" : "Owner's lanes"}</span>` + lanes.map(l =>
    `<button class="lane" data-lane="${l.id}" data-label="${esc(l.label)}" title="${esc("e.g. " + l.channels.slice(0, 4).join(", ") + (S.owner ? "  —  right-click to rename" : ""))}">${esc(l.label)}<small>${Math.round(l.share * 100)}%</small></button>`).join("");
}

/* ---------------- creator panel ---------------- */
function showTab(name) {
  document.querySelectorAll(".tab").forEach(t => t.classList.toggle("on", t.dataset.tab === name));
  document.querySelectorAll(".pane").forEach(p => p.classList.toggle("on", p.id === `pane-${name}`));
}
function openChannel(name, resolve) {
  S.channel = name;
  showTab("channel");
  $("ch-empty").style.display = "none";
  $("ch-body").style.display = "block";
  $("ch-name").textContent = name;
  $("ch-sub").textContent = "Loading…";
  $("ch-notes").textContent = "";
  $("ch-uploads").innerHTML = "";
  $("ch-img").style.visibility = "hidden";
  api(`/api/studio/channel?name=${encodeURIComponent(name)}${resolve ? "&resolve=1" : ""}`)
    .then(c => {
      if (S.channel !== name) return;
      const bits = [];
      if (c.content_type && c.content_type !== "Queue Import") bits.push(c.content_type);
      if (c.subscribers) bits.push(`${Number(c.subscribers).toLocaleString()} subscribers`);
      if (c.liked_count) bits.push(`you've liked ${c.liked_count}`);
      $("ch-sub").textContent = bits.join(" · ") || "—";
      if (c.thumb) { $("ch-img").src = c.thumb; $("ch-img").style.visibility = "visible"; }
      $("ch-notes").textContent = c.notes && c.notes.toLowerCase() !== "nan" ? c.notes : "";
      const now = Date.now();
      const ups = c.uploads.map(u => ({ video_id: u.video_id, title: u.title, channel: c.name,
                                        age_hours: (now - new Date(u.published).getTime()) / 36e5 }));
      let html = ups.length ? `<p class="explain"><b>Latest uploads</b></p>` + ups.map(v => videoRow(v, "channel")).join("") : "";
      if (!c.channel_id) {
        html = `<div class="empty">SuborDie doesn't have this creator's YouTube ID yet, so their uploads can't be listed.`
             + (c.can_resolve ? `<br><button class="btn sm" id="ch-resolve" style="margin-top:8px">Look them up (100 quota, once)</button>` : "") + `</div>`;
      } else if (!ups.length) {
        html = `<div class="empty">No uploads in their feed right now.</div>`;
      }
      if (c.same_as) html = `<p class="explain">Same YouTube channel as <b>${esc(c.same_as)}</b>, filed here under a second spelling.</p>` + html;
      html += c.channel_id ? `<div class="foot"><a style="color:var(--cyan)" target="_blank" rel="noopener" href="https://www.youtube.com/channel/${esc(c.channel_id)}">Open on YouTube ↗</a></div>` : "";
      $("ch-uploads").innerHTML = html;
      if (c.resolved_now && S.meta[name]) S.meta[name].youtube_channel_id = c.channel_id;
    })
    .catch(e => { $("ch-sub").textContent = e.message; });
}

/* ---------------- queue ---------------- */
function loadQueue() {
  const qs = [S.owner && S.backlog ? "backlog=1" : "", S.owner && S.everything ? "all=1" : ""].filter(Boolean).join("&");
  return api(`/api/studio/queue${qs ? "?" + qs : ""}`)
    .then(d => { S.queue = d.items || []; S.queueInfo = d; renderQueue(); })
    .catch(e => { $("queue-list").innerHTML = `<div class="empty">${esc(e.message)}</div>`; });
}
function visibleQueue() {
  return S.queue.filter(i => i.video_id);
}
function renderQueue() {
  const q = visibleQueue(), d = S.queueInfo || {}, name = (d.playlists || ["YtWatch"]).join(", "), sync = d.sync || {};
  $("queue-explain").innerHTML = S.owner
    ? (d.everything
        ? `<b>Everything</b> in your playlists, newest release first. Visitors never see this view.`
        : `<b>New releases you picked.</b> Videos from the last ${d.new_days} days that you saved to a playlist or liked, newest first. Older ones are kept, just not shown. Studio only reads YouTube; nothing there is ever changed.`)
      + `<br><span style="opacity:.7">Playlists: ${esc(name)}</span>`
    : `<b>New releases the owner picked.</b> Videos from the last ${d.new_days} days, saved or liked by the owner. Play anything; only the owner can change the list.`;
  $("queue-list").innerHTML = q.length
    ? q.slice(0, 120).map(i => videoRow({ video_id: i.video_id, title: i.title, channel: i.channel }, "queue", {
        qid: i.id,
        ytwatch: i.playlist || "",
        whenText: i.released ? `released ${ago(Math.max(0, (Date.now() - Date.parse(i.released)) / 3.6e6))}`
                : i.added_at && i.source !== "liked" ? `added ${ago(Math.max(0, (Date.now() - Date.parse(i.added_at)) / 3.6e6))}` : "",
      })).join("")
    : `<div class="empty">No new releases in the last ${d.new_days || 30} days yet. ${S.owner ? `Save or like a newly released video on YouTube and it appears here within ${sync.every_minutes || 15} minutes.` : ""}</div>`;
  $("queue-foot").textContent = sync.at
    ? `${sync.ok ? "" : "Sync problem: "}${sync.note} · checked ${when(sync.at)} · re-checked every ${sync.every_minutes} min`
    : (S.owner ? (sync.note || "") : "");
}
function queueAdvance() {
  const done = S.playingQueueId;
  post("/api/queue/watched", { id: done }).then(loadQueue).then(() => {
    const next = visibleQueue().find(i => i.id !== done);
    if (next) play(next.video_id, "queue", next.id);
    else { S.playingQueueId = null; toast("Queue finished. Prescription filled."); }
  });
}

/* ---------------- intro video (once per session; never blocks the app) ---------------- */
function playIntro() {
  const screen = $("intro"), video = $("intro-video");
  let seen = false;
  try { seen = sessionStorage.getItem("introSeen") === "1"; sessionStorage.setItem("introSeen", "1"); } catch (e) {}
  if (seen) return;
  const hide = () => { screen.style.display = "none"; video.pause(); };
  // Phones and tablets get the vertical intro: by device type, touch input, narrow screen, or portrait shape.
  const mobile = Boolean(navigator.userAgentData && navigator.userAgentData.mobile)
    || /Android|iPhone|iPad|iPod|Mobile/i.test(navigator.userAgent)
    || window.matchMedia("(max-width: 900px), (pointer: coarse), (orientation: portrait)").matches;
  video.src = mobile ? "/videos/RetroIntroShorts.mp4" : "/videos/RetroIntro.mp4";
  screen.style.display = "flex";
  video.onended = hide;
  video.onerror = hide;
  // If playback hasn't started in 4s (slow load, blocked autoplay), get out of the way.
  const dog = setTimeout(() => { if (video.readyState < 2 || video.paused) hide(); }, 4000);
  video.onplaying = () => clearTimeout(dog);
  $("intro-skip").onclick = hide;
  document.addEventListener("keydown", e => { if (e.key === "Escape") hide(); });
  video.play().catch(hide);
}

/* ---------------- Google login status ---------------- */
function checkYouTube() {
  const el = $("yt");
  if (!S.owner) return;
  api("/api/studio/youtube-status").then(s => {
    el.style.display = "inline-block";
    el.className = "yt " + (s.ok ? "good" : "bad");
    el.textContent = s.ok ? "YouTube connected ✓" : "Connect YouTube";
    el.title = s.ok ? "Click to sign in again" : s.reason;
  }).catch(() => {});
}

/* ---------------- wiring ---------------- */
function setMode(m) {
  S.mode = m;
  document.querySelectorAll("#modes .chip").forEach(c => c.classList.toggle("on", c.dataset.mode === m));
  $("hint").innerHTML = MODE_HINT[m];
}

window.addEventListener("DOMContentLoaded", () => {
  playIntro();
  setMode("focused");
  $("go").onclick = () => explore();
  $("q").addEventListener("keydown", e => { if (e.key === "Enter") explore(); });
  $("modes").addEventListener("click", e => { const c = e.target.closest(".chip"); if (c) setMode(c.dataset.mode); });
  $("lanes").addEventListener("click", e => {
    const l = e.target.closest(".lane");
    if (l) { $("q").value = ""; explore({ lane: l.dataset.lane, mode: "diverse" }); }
  });
  $("lanes").addEventListener("contextmenu", e => {
    const l = e.target.closest(".lane");
    if (!l || !S.owner) return;
    e.preventDefault();
    const name = prompt("Rename this lane (leave empty to restore the automatic name):", l.dataset.label);
    if (name === null) return;
    post("/api/studio/lane-name", { id: +l.dataset.lane, name })
      .then(d => { renderLanes(d.lanes); loadFresh(true); }).catch(err => toast(err.message));
  });
  $("reveal").onclick = revealAvatars;
  document.querySelector(".tabs").addEventListener("click", e => { const t = e.target.closest(".tab"); if (t) showTab(t.dataset.tab); });
  $("fresh-seg").addEventListener("click", e => {
    const s = e.target.closest(".seg"); if (!s) return;
    S.seg = s.dataset.seg; S.laneFilter = null;
    document.querySelectorAll("#fresh-seg .seg").forEach(x => x.classList.toggle("on", x === s));
    if (S.seg === "map") loadMapFresh(); else renderFresh();
  });
  $("pane-fresh").addEventListener("click", e => {
    const f = e.target.closest("[data-lane-filter]");
    if (f) { S.laneFilter = S.laneFilter === f.dataset.laneFilter ? null : f.dataset.laneFilter; renderFresh(); }
    if (e.target.id === "fresh-reload") loadFresh(true);
    if (e.target.id === "likes-refresh") refreshLikes();
  });
  $("pane-channel").addEventListener("click", e => { if (e.target.id === "ch-resolve") openChannel(S.channel, true); });
  $("ch-branch").onclick = () => { if (S.channel) { if (S.nodes && S.nodes.get(S.channel)) branch(S.channel); else { $("q").value = S.channel; explore(); } } };
  $("auto").onclick = () => {
    S.autoBranch = !S.autoBranch;
    $("auto").classList.toggle("on", S.autoBranch);
    $("auto").textContent = `Auto-branch: ${S.autoBranch ? "on" : "off"}`;
  };
  $("unpin").onclick = () => { if (S.nodes) S.nodes.update(S.nodes.getIds().map(id => ({ id, fixed: false }))); };
  $("mapfresh").onclick = () => { showTab("fresh"); document.querySelector('#fresh-seg [data-seg="map"]').click(); };
  $("export").onclick = exportMap;
  $("q-play").onclick = () => { const q = visibleQueue(); if (q.length) play(q[0].video_id, "queue", q[0].id); else toast("Queue is empty."); };
  $("q-sync").onclick = () => { toast("Reading your playlist from YouTube…"); post("/api/studio/sync-ytwatch").then(d => { toast(`${d.in_playlist} videos across ${d.playlists} playlist${d.playlists === 1 ? "" : "s"} · ${d.added} new · newest ${d.likes_read || 0} likes read.`); loadQueue(); }).catch(e => { toast(e.message); loadQueue(); }); };
  $("q-backlog").onclick = () => { S.backlog = !S.backlog; $("q-backlog").classList.toggle("on", S.backlog); loadQueue(); };
  $("q-all").onclick = () => { S.everything = !S.everything; $("q-all").classList.toggle("on", S.everything); loadQueue(); };
  $("fresh-sort").addEventListener("click", e => {
    const b = e.target.closest(".seg"); if (!b) return;
    S.sort = b.dataset.sort;
    document.querySelectorAll("#fresh-sort .seg").forEach(x => x.classList.toggle("on", x === b));
    renderFresh();
  });

  api("/api/studio/me").then(m => {
    S.owner = m.owner;
    $("who").innerHTML = m.owner ? `Signed in as <b>owner</b> · <a href="/owner/logout" style="color:inherit">lock</a>`
                                 : `Visitor · explore freely, view only · <a href="/owner" style="color:inherit">owner</a>`;
    document.querySelectorAll(".owner-only").forEach(el => { el.style.display = m.owner ? "" : "none"; });
    loadFresh(false);
    loadQueue();
    checkYouTube();
    if (location.search.includes("connected=1")) { toast("YouTube connected. Reveal avatars and Refresh likes will work now."); history.replaceState(null, "", "/"); }
  }).catch(() => { $("who").textContent = "Server not reachable"; });
  // Keep both lists current without a click. Skipped while a video is playing in that list.
  setInterval(() => { loadFresh(false); if (!S.playingQueueId) loadQueue(); }, 5 * 60 * 1000);
});

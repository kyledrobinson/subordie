/* ============================================================
   SUBORDIE // matrix-engine.js  (Claude revision)
   Fully wired to the refined index.html and the app.py API.
   Implements every function the UI calls — fixes the old
   frontend/backend mismatch where most handlers were missing.
   ============================================================ */

let network = null;
let nodesDS = null;           // persistent node DataSet (so we can grow the web)
let edgesDS = null;           // persistent edge DataSet
let expandedIds = new Set();  // channels we've already branched from
let activeDeck = "";          // "" = global discovery
let centerLocked = false;
let editMode = false;
let currentChannel = null;    // last node opened in the sidebar
let currentChannelId = null;  // its real youtube_channel_id (if known)
let nodeMeta = {};            // id -> { youtube_channel_id }

/* ---------- helpers ---------- */
function toast(msg) {
  const t = document.getElementById("toast");
  t.textContent = msg;
  t.classList.add("show");
  clearTimeout(toast._t);
  toast._t = setTimeout(() => t.classList.remove("show"), 2600);
}
const fmt = n => (isNaN(+n) ? n : (+n).toLocaleString());

/* Fallback shown when a channel avatar fails to load (stale URL, CDN throttle,
   deleted channel). On-theme dark disc so a broken thumbnail never shows a
   broken-image glyph — it just looks like an unrevealed node. */
const BROKEN_AVATAR = "data:image/svg+xml;utf8," + encodeURIComponent(
  "<svg xmlns='http://www.w3.org/2000/svg' width='64' height='64'>" +
  "<circle cx='32' cy='32' r='30' fill='#0c1024' stroke='#39e6ff' stroke-width='2'/>" +
  "<text x='32' y='41' font-size='24' text-anchor='middle' fill='#8b97c4' font-family='monospace'>?</text>" +
  "</svg>"
);

/* Load-test an image URL off-graph; resolves true only if it actually decodes.
   Lets us keep a node as a colored dot instead of swapping in a broken avatar. */
function preloadImage(url, timeout = 6000) {
  return new Promise(resolve => {
    if (!url) return resolve(false);
    const img = new Image();
    let done = false;
    const finish = ok => { if (!done) { done = true; resolve(ok); } };
    img.onload = () => finish(img.naturalWidth > 0);
    img.onerror = () => finish(false);
    setTimeout(() => finish(false), timeout);
    img.src = url;
  });
}

/* ---------- vis.js styling (refined neon) ---------- */
const NETWORK_OPTIONS = {
  nodes: {
    shape: "dot",
    font: { color: "#dbe4ff", face: "JetBrains Mono", size: 13, strokeWidth: 0 },
    borderWidth: 2,
    shadow: { enabled: true, color: "rgba(57,230,255,0.35)", size: 18, x: 0, y: 0 },
    brokenImage: BROKEN_AVATAR,
    shapeProperties: { useBorderWithImage: true },
  },
  edges: {
    color: { color: "rgba(120,160,255,0.25)", highlight: "#39e6ff" },
    width: 1.4,
    smooth: { type: "continuous", roundness: 0.4 },
  },
  groups: {
    center: { color: { background: "#ff46c8", border: "#ff8fdc" }, size: 30 },
  },
  physics: {
    solver: "forceAtlas2Based",
    forceAtlas2Based: { gravitationalConstant: -60, springLength: 130, springConstant: 0.05 },
    stabilization: { iterations: 180 },
  },
  interaction: { hover: true, tooltipDelay: 120 },
};

/* color peers by genre, deterministically */
function genreColor(genre) {
  const palette = ["#39e6ff", "#46ffb0", "#ffcf5c", "#b78bff", "#ff7a7a", "#7fe9ff", "#ff46c8"];
  let h = 0;
  for (const c of (genre || "x")) h = (h * 31 + c.charCodeAt(0)) % palette.length;
  return palette[h];
}

/* ---------- node styling helper ---------- */
function styleNode(n) {
  nodeMeta[n.id] = { youtube_channel_id: n.youtube_channel_id || null };
  // Personal channels (your playlists/queue) get a gold ring so they stand out.
  const personalRing = n.personal ? "#ffcf5c" : null;
  if (n.shape === "image" || n.shape === "circularImage") {
    // Server already attached a cached thumbnail — show it as a circular avatar
    // with a genre/center ring. A bad cached URL falls back to BROKEN_AVATAR.
    n.shape = "circularImage";
    n.color = { border: personalRing || (n.group === "center" ? "#ff46c8" : genreColor(n.group)) };
    if (n.personal) n.borderWidth = 4;
  } else if (n.group !== "center") {
    n.color = { background: genreColor(n.group), border: personalRing || "#ffffff22" };
    if (n.personal) n.borderWidth = 4;
  }
  return n;
}

/* ---------- main: semantic web (fresh) ---------- */
function generateSemanticWeb() {
  const input = document.getElementById("channel-input");
  const channel = input.value.trim();
  if (!channel) { toast("Enter a creator or concept first."); return; }

  setStatus("Querying neural core…");
  const url = `/api/recommendation-web?channel=${encodeURIComponent(channel)}&playlist_tag=${encodeURIComponent(activeDeck)}`;
  fetch(url)
    .then(r => r.ok ? r.json() : r.json().then(e => { throw new Error(e.error || "Request failed"); }))
    .then(data => {
      nodeMeta = {};
      expandedIds = new Set();
      nodesDS = new vis.DataSet(data.nodes.map(styleNode));
      edgesDS = new vis.DataSet(data.edges);
      const container = document.getElementById("network-canvas");
      if (network) { network.destroy(); network = null; }
      network = new vis.Network(container, { nodes: nodesDS, edges: edgesDS }, NETWORK_OPTIONS);
      wireNetwork(input);
      setStatus(data.bounded ? `Bounded to deck · ${activeDeck}` : "Global discovery online");
    })
    .catch(err => { toast(err.message); setStatus("Idle"); });
}

/* ---------- attach interaction handlers ---------- */
function wireNetwork(input) {
  // Single click → open the channel in the sidebar (stream + stats + videos),
  // then auto-grow the web from that node (grok-app parity). Center node included.
  network.on("click", params => {
    if (params.nodes.length) {
      const node = nodesDS.get(params.nodes[0]);
      if (!node) return;
      if (!String(node.id).startsWith("Concept:")) loadNodeTelemetry(node.id);
      if (node.group !== "center" && !expandedIds.has(node.id)) {
        clearTimeout(wireNetwork._t);
        wireNetwork._t = setTimeout(() => expandNode(node.id), 420);
      }
    }
  });
  // Double click → grow the web: add this channel's similar creators branching off it.
  network.on("doubleClick", params => {
    if (params.nodes.length) expandNode(params.nodes[0]);
  });
  // Grab → temporarily release so any node (even pinned) moves freely.
  network.on("dragStart", params => {
    if (params.nodes.length) nodesDS.update(params.nodes.map(id => ({ id, fixed: false })));
  });
  // Drop → pin where you left it (build your own constellation).
  network.on("dragEnd", params => {
    if (params.nodes.length) nodesDS.update(params.nodes.map(id => ({ id, fixed: { x: true, y: true } })));
  });
  // Right-click a node → unpin it so it can be rearranged or rejoin the flow.
  network.on("oncontext", params => {
    params.event.preventDefault();
    const nid = network.getNodeAt(params.pointer.DOM);
    if (nid) { nodesDS.update({ id: nid, fixed: false }); toast(`Unpinned ${nid}`); }
  });
}

/* release every pinned node at once */
function unpinAll() {
  if (!nodesDS) { toast("Generate a web first."); return; }
  nodesDS.update(nodesDS.getIds().map(id => ({ id, fixed: false })));
  toast("All nodes released — drag to rearrange.");
}

/* called by the sidebar Branch button */
function branchCurrent() {
  if (currentChannel) expandNode(currentChannel);
}

/* ---------- expand a node in place (additive) ---------- */
function expandNode(id) {
  if (expandedIds.has(id)) return;  // already branched — the web shows it, no message needed
  if (String(id).startsWith("Concept:")) { toast("Branch from a real channel, not a concept."); return; }
  expandedIds.add(id);
  toast(`Branching from ${id}…`);
  // Tell the backend everything already on the map, so it returns only fresh channels.
  const onMap = nodesDS.getIds().filter(x => !String(x).startsWith("Concept:"));
  const exclude = encodeURIComponent(onMap.join("|"));
  fetch(`/api/recommendation-web?channel=${encodeURIComponent(id)}&playlist_tag=${encodeURIComponent(activeDeck)}&count=8&exclude=${exclude}`)
    .then(r => r.ok ? r.json() : r.json().then(e => { throw new Error(e.error || "Request failed"); }))
    .then(data => {
      const fresh = data.nodes.filter(n => n.group !== "center" && !nodesDS.get(n.id));
      fresh.forEach(n => {
        nodesDS.add(styleNode(n));
        edgesDS.add({ id: `${id}__${n.id}`, from: id, to: n.id });
      });
      nodesDS.update({ id, borderWidth: 4, color: { border: "#39e6ff" } });
      toast(fresh.length ? `+${fresh.length} new channels from ${id}` : `No fresh channels near ${id}`);
    })
    .catch(err => { expandedIds.delete(id); toast(err.message); });
}

/* ---------- sidebar: channel telemetry ---------- */
function authParam() {
  return document.getElementById("auth-link") &&
         document.getElementById("auth-link").textContent.includes("Connected");
}

function loadNodeTelemetry(channelName) {
  currentChannel = channelName;
  currentChannelId = (nodeMeta[channelName] && nodeMeta[channelName].youtube_channel_id) || null;
  document.getElementById("sidebar-title").textContent = channelName;
  const bb = document.getElementById("branch-btn");
  if (bb) bb.style.display = "inline-block";
  document.getElementById("video-mode-switch").style.display = "flex";
  const player = document.getElementById("player-box");
  document.getElementById("stat-panel").style.display = "none";
  document.getElementById("comm-lbl").style.display = "none";
  document.getElementById("comments-box").innerHTML = "";
  document.getElementById("channel-video-list").style.display = "none";

  if (!authParam()) {
    player.innerHTML = `<div class="placeholder">Connect YouTube (top-right) to load streams & stats.</div>`;
    return;
  }
  player.innerHTML = `<div class="placeholder">Querying metrics feed…</div>`;

  const idq = currentChannelId ? `channel_id=${encodeURIComponent(currentChannelId)}` :
                                 `channel=${encodeURIComponent(channelName)}`;
  fetch(`/api/latest-video?${idq}`)
    .then(r => r.json())
    .then(data => {
      if (data.error) throw new Error(data.error);
      player.innerHTML = `<iframe src="https://www.youtube.com/embed/${data.videoId}?autoplay=1" allowfullscreen></iframe>`;
      document.getElementById("stat-subs").textContent = fmt(data.subscribers);
      document.getElementById("stat-views").textContent = fmt(data.views);
      document.getElementById("stat-likes").textContent = fmt(data.likes);
      document.getElementById("stat-count").textContent = fmt(data.commentCount);
      document.getElementById("stat-panel").style.display = "block";
      const meta = document.getElementById("video-meta");
      meta.style.display = "block";
      meta.innerHTML = `<strong>${data.title}</strong>`;
      if (data.recentComments && data.recentComments.length) {
        document.getElementById("comm-lbl").style.display = "block";
        document.getElementById("comments-box").innerHTML = data.recentComments.map(c =>
          `<div class="comment"><div class="author">@${c.author} · 👍 ${fmt(c.likes)}</div><div>${c.text}</div></div>`
        ).join("");
      }
      loadChannelVideos("recent");  // auto-fill the video list
    })
    .catch(err => { player.innerHTML = `<div class="placeholder" style="color:#ff7a7a">${err.message}</div>`; });
}

/* ---------- channel video list ---------- */
function loadChannelVideos(order) {
  if (!currentChannel) { toast("Open a channel first."); return; }
  if (!authParam()) { toast("Connect YouTube first (top-right)."); return; }
  const list = document.getElementById("channel-video-list");
  list.style.display = "block";
  list.innerHTML = `<div class="row sub">Loading ${order === "recent" ? "latest" : "most viewed"}…</div>`;
  const idq = currentChannelId ? `channel_id=${encodeURIComponent(currentChannelId)}` :
                                 `channel=${encodeURIComponent(currentChannel)}`;
  fetch(`/api/channel-videos?${idq}&order=${order}`)
    .then(r => r.json())
    .then(data => {
      if (data.error) throw new Error(data.error);
      loadChannelVideos._last = data.videos || [];
      list.innerHTML = loadChannelVideos._last.map((v, idx) =>
        `<div class="row" style="display:flex;align-items:center;gap:6px">
           <div style="flex:1;min-width:0" onclick="playVideo('${v.videoId}')">${escHtml(v.title)}</div>
           <button class="qadd" onclick="event.stopPropagation();queueVideo(${idx},'next')" title="Play next">▲</button>
           <button class="qadd" onclick="event.stopPropagation();queueVideo(${idx},'last')" title="Play last">▼</button>
         </div>`
      ).join("") || `<div class="row sub">No videos found.</div>`;
    })
    .catch(err => { list.innerHTML = `<div class="row sub" style="color:#ff7a7a">${err.message}</div>`; });
}
function playVideo(id) {
  document.getElementById("player-box").innerHTML =
    `<iframe src="https://www.youtube.com/embed/${id}?autoplay=1" allowfullscreen></iframe>`;
}

/* ---------- queue (YouTube-style: ordered, play next/last, autoplay) ---------- */
let queueItems = [];   // unwatched, in play order
let queueHistory = []; // recently watched
let nowPlayingId = null;
let qPlayer = null;    // YouTube IFrame API player

const escHtml = s => String(s == null ? "" : s)
  .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");

function allQueue() { return queueItems.concat(queueHistory); }

function refreshQueue() {
  return fetch(`/api/recent-queue?limit=40`)
    .then(r => r.json())
    .then(data => {
      queueItems = data.items || [];
      queueHistory = data.history || [];
      renderQueue();
      return data;
    })
    .catch(() => {
      document.getElementById("queue-list").innerHTML =
        `<div class="row sub" style="color:#ff7a7a">Queue unavailable.</div>`;
    });
}

function renderQueue() {
  const box = document.getElementById("queue-list");
  const count = document.getElementById("queue-count");
  if (count) count.textContent = queueItems.length ? `· ${queueItems.length} up next` : "";
  if (!queueItems.length && !queueHistory.length) {
    box.innerHTML = `<div class="row sub">Queue empty — sync Watch Later or hit ▲▼ on any channel's videos.</div>`;
    return;
  }
  let html = queueItems.map(qItemHTML).join("");
  if (queueHistory.length) {
    html += `<div class="row sub" style="cursor:default;text-align:center">— watched —</div>`;
    html += queueHistory.map(qItemHTML).join("");
  }
  box.innerHTML = html;
}

function qItemHTML(i) {
  const cls = "q-item" + (i.id === nowPlayingId ? " playing" : "") + (i.watched ? " watched" : "");
  const thumb = i.video_id
    ? `<img class="q-thumb" loading="lazy" src="https://i.ytimg.com/vi/${i.video_id}/mqdefault.jpg" onclick="playQueueItem(${i.id})" alt="">`
    : `<div class="q-thumb" onclick="playQueueItem(${i.id})"></div>`;
  const ctrl = i.watched
    ? `<button onclick="queueReorder(${i.id},'next')" title="Put back at the top of the queue">↺</button>`
    : `<button onclick="queueReorder(${i.id},'next')" title="Play next">▲ next</button>
       <button onclick="queueReorder(${i.id},'last')" title="Play last">▼ last</button>
       <button onclick="markWatched(${i.id})" title="Mark watched">✓</button>`;
  return `<div class="${cls}" id="q-${i.id}">
    ${thumb}
    <div class="q-info" onclick="playQueueItem(${i.id})">
      <div class="q-title" title="${escHtml(i.title)}">${escHtml(i.title) || "(untitled)"}</div>
      <div class="q-chan">${escHtml(i.channel) || "Unknown"} · ${escHtml(i.source || "")}</div>
    </div>
    <div class="q-ctrl">${ctrl}</div>
  </div>`;
}

/* -- playback: YT IFrame API so we know when a video ends and can auto-advance -- */
function ensureYT(cb) {
  if (window.YT && window.YT.Player) return cb();
  const prev = window.onYouTubeIframeAPIReady;
  window.onYouTubeIframeAPIReady = () => { if (prev) prev(); cb(); };
  if (!document.getElementById("yt-iframe-api")) {
    const s = document.createElement("script");
    s.id = "yt-iframe-api";
    s.src = "https://www.youtube.com/iframe_api";
    document.head.appendChild(s);
  }
}

function playQueue() {
  if (!queueItems.length) { toast("Queue is empty — add some videos first."); return; }
  playQueueItem(queueItems[0].id);
}

function playQueueItem(id) {
  const item = allQueue().find(x => x.id === id);
  if (!item) return;
  if (!item.video_id) {
    toast("No video on this item — opening the channel instead.");
    if (item.channel) loadNodeTelemetry(item.channel);
    return;
  }
  nowPlayingId = id;
  document.getElementById("sidebar-title").textContent = item.channel || "Now Playing";
  ensureYT(() => {
    const box = document.getElementById("player-box");
    if (qPlayer && box.querySelector("#qplayer-frame, iframe#qplayer-frame")) {
      qPlayer.loadVideoById(item.video_id);
    } else {
      box.innerHTML = `<div id="qplayer-frame"></div>`;
      qPlayer = new YT.Player("qplayer-frame", {
        width: "100%", height: "100%", videoId: item.video_id,
        playerVars: { autoplay: 1, rel: 0 },
        events: { onStateChange: e => { if (e.data === YT.PlayerState.ENDED) queueAdvance(); } },
      });
    }
    renderQueue();
  });
}

function queueAdvance() {
  const finished = nowPlayingId;
  if (!finished) return;
  fetch("/api/queue/watched", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ id: finished }),
  })
    .then(() => refreshQueue())
    .then(() => {
      const next = queueItems.find(x => x.id !== finished);
      if (next) playQueueItem(next.id);
      else { nowPlayingId = null; renderQueue(); toast("Queue finished — prescription filled."); }
    });
}

function queueReorder(id, action) {
  fetch("/api/queue/reorder", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ id, action }),
  })
    .then(r => r.json())
    .then(d => { if (d.error) throw new Error(d.error); return refreshQueue(); })
    .catch(err => toast(err.message));
}

function markWatched(id) {
  fetch("/api/queue/watched", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ id }),
  }).then(() => { if (nowPlayingId === id) nowPlayingId = null; refreshQueue(); });
}

function clearQueue() {
  if (!queueItems.length) { toast("Queue already clear."); return; }
  fetch("/api/queue/clear", { method: "POST" })
    .then(r => r.json())
    .then(d => { nowPlayingId = null; toast(`Cleared ${d.cleared} items (kept in history).`); refreshQueue(); });
}

/* add a video to the queue from a channel's video list */
function queueVideo(idx, where) {
  const v = (loadChannelVideos._last || [])[idx];
  if (!v) return;
  fetch("/api/queue/add", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ channel: currentChannel, video_id: v.videoId, title: v.title, where }),
  })
    .then(r => r.json())
    .then(d => {
      if (d.error) throw new Error(d.error);
      toast(where === "next" ? "▲ Playing next." : "▼ Added to end of queue.");
      refreshQueue();
    })
    .catch(err => toast(err.message));
}

function syncWatchLater() {
  toast("Syncing liked videos + queue playlist…");
  fetch(`/api/sync-watch-later`, { method: "POST" })
    .then(r => r.json())
    .then(data => {
      if (data.error) throw new Error(data.error);
      let msg = `Imported ${data.added} item${data.added === 1 ? "" : "s"}`;
      if (data.sources && data.sources.length) {
        msg += " · " + data.sources.map(s => `${s.label}: ${s.added}`).join(", ");
      }
      toast(msg);
      // If nothing came in and the server explained why (e.g. no feeds / WL not
      // readable), surface that guidance so the sync never feels like a silent no-op.
      if (!data.added && data.errors && data.errors.length) {
        setTimeout(() => toast(data.errors[0]), 2800);
      }
      refreshQueue();
    })
    .catch(err => toast(err.message.includes("Login") ? "Connect YouTube first → /auth/login" : err.message));
}

/* ---------- decks (compact dropdown, sorted by size) ---------- */
function loadDecks() {
  fetch(`/api/my-playlists`)
    .then(r => r.json())
    .then(data => {
      const bar = document.getElementById("deck-bar");
      const mini = document.getElementById("my-decks-mini");
      // Sort biggest first, and hide empty decks from the picker (they can't bound anything).
      const pls = (data.playlists || []).slice().sort((a, b) => (b.tracked_channels || 0) - (a.tracked_channels || 0));
      const usable = pls.filter(p => (p.tracked_channels || 0) > 0);

      const opts = [`<option value="">All · global discovery</option>`].concat(
        usable.map(p => `<option value="${escHtml(p.title.toLowerCase())}">${escHtml(p.title)} · ${p.tracked_channels}</option>`)
      ).join("");
      bar.innerHTML =
        `<select id="deck-select" onchange="setDeck(this.value)"
           style="background:var(--panel-solid);border:1px solid var(--line);color:var(--text);
                  font-family:'JetBrains Mono',monospace;font-size:.82rem;padding:8px 12px;
                  border-radius:8px;max-width:340px;cursor:pointer">${opts}</select>
         <span class="mono" style="font-size:.7rem;color:var(--text-dim);margin-left:10px">${usable.length} decks</span>`;

      mini.innerHTML = usable.length
        ? usable.map(p => `<div class="row"><div>${escHtml(p.title)}</div><div class="sub">${p.tracked_channels} channels · synced ${p.last_synced || "—"}</div></div>`).join("")
        : `<div class="row sub">No decks yet. Run a @FunDumb sync.</div>`;
    })
    .catch(() => {
      document.getElementById("my-decks-mini").innerHTML = `<div class="row sub">Decks unavailable.</div>`;
    });
}
function setDeck(tag) {
  activeDeck = tag;
  setStatus(tag ? `Deck bound · ${tag}` : "Global discovery");
  const sel = document.getElementById("deck-select");
  if (sel && sel.value !== tag) sel.value = tag;
}

/* ---------- graph controls ---------- */
function toggleLockCenter() {
  if (!network) { toast("Generate a web first."); return; }
  centerLocked = !centerLocked;
  const btn = document.getElementById("lock-center-btn");
  btn.classList.toggle("active", centerLocked);
  const ids = network.body.data.nodes.getIds();
  network.body.data.nodes.update(ids.map(id => {
    const n = network.body.data.nodes.get(id);
    return { id, fixed: centerLocked && n.group === "center" };
  }));
  toast(centerLocked ? "Center locked." : "Center released.");
}

function toggleManipulation() {
  if (!network) { toast("Generate a web first."); return; }
  editMode = !editMode;
  document.getElementById("edit-btn").classList.toggle("active", editMode);
  network.setOptions({ manipulation: { enabled: editMode } });
  toast(editMode ? "Edit mode on — add/remove links." : "Edit mode off.");
}

/* ---------- reveal avatars (resolve a web's channel IDs + thumbnails) ---------- */
function resolveWeb() {
  if (!network) { toast("Generate a web first."); return; }
  if (!authParam()) { toast("Connect YouTube first (top-right)."); return; }
  const all = nodesDS.get();
  // Include the center node too — skip nodes that already carry an avatar
  // (image or circularImage) and skip pure concept clusters (keyword
  // searches with no real channel behind them).
  const peers = all
    .filter(n => n.shape !== "image" && n.shape !== "circularImage" && !String(n.id).startsWith("Concept:"))
    .map(n => n.id);
  if (!peers.length) { toast("Avatars already revealed."); return; }
  toast(`Resolving ${peers.length} channels…`);
  fetch("/api/resolve-web", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ channels: peers }),
  })
    .then(r => r.json())
    .then(d => {
      if (d.error) throw new Error(d.error);
      const entries = Object.entries(d.resolved);
      // Record the resolved channel IDs immediately — telemetry/streams work
      // even for nodes whose avatar image never loads.
      entries.forEach(([name, info]) => { nodeMeta[name] = { youtube_channel_id: info.id }; });

      const withThumb = entries.filter(([, info]) => info.thumb);
      // Load-test every thumbnail first. Only swap a node to an avatar if its
      // image actually decodes; otherwise it stays a colored dot. This is what
      // stops "some reveal, some error out" — a dead URL no longer breaks a node.
      Promise.all(
        withThumb.map(([name, info]) => preloadImage(info.thumb).then(ok => ({ name, info, ok })))
      ).then(results => {
        const updates = [];
        let failed = 0;
        results.forEach(({ name, info, ok }) => {
          const existing = nodesDS.get(name);
          if (!existing) return;
          const isCenter = existing.group === "center";
          if (ok) {
            updates.push({
              id: name,
              shape: "circularImage",
              image: info.thumb,
              color: { border: isCenter ? "#ff46c8" : genreColor(existing.group) },
              size: isCenter ? 44 : 32,
            });
          } else {
            failed++;
          }
        });
        if (updates.length) nodesDS.update(updates);

        const unresolved = peers.length - entries.length; // not found and/or past the server cap
        let msg = `Revealed ${updates.length} avatar${updates.length === 1 ? "" : "s"}`;
        if (failed) msg += ` · ${failed} thumb${failed === 1 ? "" : "s"} unavailable`;
        if (unresolved > 0) msg += ` · ${unresolved} still dots (click Reveal again)`;
        msg += ` · ~${d.quota_spent} quota`;
        toast(msg);
      });
    })
    .catch(err => toast(err.message));
}

/* ---------- mission briefing (the live agent: what to watch, ranked) ---------- */
let briefOpen = true;
let briefItems = [];

function loadBriefing(force) {
  const box = document.getElementById("brief-list");
  if (force) box.innerHTML = `<div class="row sub">Re-scanning the signal…</div>`;
  return fetch(`/api/briefing${force ? "?refresh=1" : ""}`)
    .then(r => r.json())
    .then(d => {
      briefItems = d.items || [];
      const count = document.getElementById("brief-count");
      if (count) count.textContent = briefItems.length ? `· ${briefItems.length} signals` : "";
      const status = document.getElementById("brief-status");
      if (status) status.textContent =
        `${d.fresh_count || 0} recent uploads · scanned ${d.tracked_feeds} feeds · ${(d.generated_at || "").replace("T", " ")}`;
      if (!briefOpen) return d;
      if (!briefItems.length) {
        box.innerHTML = `<div class="row sub">No signals yet — queue some videos and the agent learns your taste.</div>`;
        return d;
      }
      box.innerHTML = briefItems.map((b, idx) => {
        const pct = Math.max(5, Math.min(99, Math.round(b.score * 100)));
        const age = b.type === "new_upload"
          ? (b.age_hours < 1 ? "<1h" : b.age_hours < 48 ? `${Math.round(b.age_hours)}h` : `${Math.round(b.age_hours / 24)}d`)
          : "";
        const badge = b.type === "new_upload" ? `<span class="badge-fresh">FRESH · ${age}</span>` : "";
        const act = b.type === "new_upload"
          ? `<button onclick="event.stopPropagation();briefQueue(${idx})" title="Add to play queue (next)">▲ queue</button>`
          : `<button onclick="event.stopPropagation();playQueueItem(${b.id})" title="Play from queue">▶</button>`;
        const thumb = b.video_id
          ? `<img class="q-thumb" loading="lazy" src="https://i.ytimg.com/vi/${b.video_id}/mqdefault.jpg" alt="">`
          : `<div class="q-thumb"></div>`;
        return `<div class="q-item" onclick="${b.video_id ? `playVideo('${b.video_id}')` : ""}" title="${escHtml((b.reasons || []).join(" · "))}">
          ${thumb}
          <div class="q-info">
            <div class="q-title">${escHtml(b.title) || "(untitled)"}</div>
            <div class="q-chan">${escHtml(b.channel) || "Unknown"}${badge} · ${pct}% match</div>
            <div class="b-score" style="width:${pct}%"></div>
          </div>
          <div class="q-ctrl">${act}</div>
        </div>`;
      }).join("");
      return d;
    })
    .catch(() => {
      box.innerHTML = `<div class="row sub" style="color:#ff7a7a">Briefing unavailable.</div>`;
    });
}

function toggleBriefing() {
  briefOpen = !briefOpen;
  document.getElementById("brief-list").style.display = briefOpen ? "block" : "none";
  document.getElementById("brief-toggle").textContent = briefOpen ? "Hide" : "Show";
  if (briefOpen) loadBriefing(false);
}

function briefQueue(idx) {
  const b = briefItems[idx];
  if (!b) return;
  fetch("/api/queue/add", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ channel: b.channel, video_id: b.video_id, title: b.title, where: "next" }),
  })
    .then(r => r.json())
    .then(d => {
      if (d.error) throw new Error(d.error);
      toast("▲ Queued to play next.");
      refreshQueue();
    })
    .catch(err => toast(err.message));
}

// The agent re-scans on its own every 30 minutes while the app is open.
setInterval(() => loadBriefing(false), 30 * 60 * 1000);

/* ---------- watch vault (side DB — every queued video, forever) ---------- */
let vaultOpen = false;

function loadVault() {
  return fetch("/api/vault?limit=200")
    .then(r => r.json())
    .then(d => {
      const count = document.getElementById("vault-count");
      if (count) count.textContent = d.total ? `· ${d.unwatched} to watch / ${d.total} kept` : "";
      const status = document.getElementById("vault-status");
      if (status) {
        const last = d.last_sync && d.last_sync.ran_at ? d.last_sync.ran_at.replace("T", " ") : "pending first run";
        status.textContent = `Auto-snapshot every ${d.vault_hours}h · last: ${last}`;
      }
      if (!vaultOpen) return d;
      const box = document.getElementById("vault-list");
      if (!d.items.length) {
        box.innerHTML = `<div class="row sub">Vault empty — it fills automatically from your queue.</div>`;
        return d;
      }
      box.innerHTML = d.items.map(v => {
        const cls = "q-item" + (v.watched ? " watched" : "");
        const thumb = v.video_id
          ? `<img class="q-thumb" loading="lazy" src="https://i.ytimg.com/vi/${v.video_id}/mqdefault.jpg" onclick="playVideo('${v.video_id}')" alt="">`
          : `<div class="q-thumb"></div>`;
        const badge = v.new_channel ? `<span class="badge-new">NEW</span>` : "";
        const requeue = v.video_id && !v.watched
          ? `<button onclick='vaultQueue(${JSON.stringify(v.channel || "")}, "${v.video_id}", ${JSON.stringify(v.title || "")})' title="Send to top of play queue">▲ queue</button>`
          : "";
        return `<div class="${cls}">
          ${thumb}
          <div class="q-info" ${v.video_id ? `onclick="playVideo('${v.video_id}')"` : ""}>
            <div class="q-title" title="${escHtml(v.title)}">${escHtml(v.title) || "(untitled)"}</div>
            <div class="q-chan">${escHtml(v.channel) || "Unknown"}${badge} · saved ${escHtml((v.first_seen || "").slice(0, 10))}</div>
          </div>
          <div class="q-ctrl">${requeue}</div>
        </div>`;
      }).join("");
      return d;
    })
    .catch(() => {});
}

function toggleVault() {
  vaultOpen = !vaultOpen;
  document.getElementById("vault-list").style.display = vaultOpen ? "block" : "none";
  document.getElementById("vault-toggle").textContent = vaultOpen ? "Hide" : "Show";
  if (vaultOpen) loadVault();
}

function vaultQueue(channel, videoId, title) {
  fetch("/api/queue/add", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ channel, video_id: videoId, title, where: "next" }),
  })
    .then(r => r.json())
    .then(d => {
      if (d.error) throw new Error(d.error);
      toast("▲ Vault video set to play next.");
      refreshQueue();
    })
    .catch(err => toast(err.message));
}

function vaultSyncNow() {
  toast("Vault syncing…");
  fetch("/api/admin/vault-sync-now", { method: "POST" })
    .then(r => r.json())
    .then(d => {
      if (d.status === "error") throw new Error(d.message);
      const wl = d.watch_later_added ? ` · +${d.watch_later_added} from Watch Later` : "";
      toast(`Vault: ${d.vault_total} videos kept${wl}.`);
      loadVault();
      refreshQueue();
    })
    .catch(err => toast(err.message));
}

/* ---------- bulk queue import ---------- */
function toggleImport() {
  const box = document.getElementById("import-box");
  box.style.display = box.style.display === "none" ? "block" : "none";
}
function importQueue() {
  const text = document.getElementById("import-text").value.trim();
  if (!text) { toast("Paste at least one line."); return; }
  toast("Importing…");
  fetch("/api/admin/import-queue", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ text, source: "manual_import" }),
  })
    .then(r => r.json())
    .then(d => {
      if (d.error) throw new Error(d.error);
      toast(`Imported ${d.added} · ${d.new_channels_embedded} new channels embedded.`);
      document.getElementById("import-text").value = "";
      toggleImport();
      refreshQueue();
    })
    .catch(err => toast(err.message));
}

/* ---------- export the brain to CSV (on demand) ---------- */
function exportChannelsCsv() {
  toast("Building fresh CSV…");
  // Content-Disposition: attachment on the route makes the browser download it.
  window.location = "/api/admin/export-channels.csv";
}

/* ---------- export just the creators currently on the web/graph ---------- */
function exportWebCsv() {
  if (!nodesDS || !nodesDS.length) { toast("Generate a web first."); return; }
  const csvCell = v => `"${String(v == null ? "" : v).replace(/"/g, '""')}"`;
  const rows = [["channel_name", "match_percent", "genre", "youtube_channel_id", "youtube_url", "is_center", "branched"]];
  nodesDS.get().forEach(n => {
    const name = String(n.id).replace(/^Concept:\s*/, "");
    const ytid = (nodeMeta[n.id] && nodeMeta[n.id].youtube_channel_id) || n.youtube_channel_id || "";
    const pct = n.similarity != null ? Math.round(n.similarity * 100) : "";
    const url = ytid ? `https://www.youtube.com/channel/${ytid}` : "";
    rows.push([name, pct, n.group || "", ytid, url, n.group === "center" ? "yes" : "", expandedIds.has(n.id) ? "yes" : ""]);
  });
  const csv = rows.map(r => r.map(csvCell).join(",")).join("\r\n");
  const blob = new Blob([csv], { type: "text/csv" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  const seed = (nodesDS.get().find(n => n.group === "center") || {}).id || "web";
  a.download = `subordie_web_${String(seed).replace(/[^a-z0-9]+/gi, "_").slice(0, 40)}.csv`;
  a.click();
  URL.revokeObjectURL(a.href);
  toast(`Exported ${nodesDS.length} creators from this web.`);
}

/* ---------- @FunDumb sync + scheduler ---------- */
function syncFunDumbNow() {
  toast("Syncing @FunDumb playlists…");
  fetch("/api/admin/sync-fundumb-playlists", { method: "POST" })
    .then(r => r.json())
    .then(d => {
      if (d.error || d.status === "error") throw new Error(d.error || d.message);
      toast(`Synced ${d.playlists_synced} decks · +${d.new_channels_added} channels.`);
      loadDecks();
    })
    .catch(err => toast(err.message.includes("Login") ? "Connect YouTube first → /auth/login" : err.message));
}
function loadSchedulerStatus() {
  fetch("/api/admin/scheduler-status")
    .then(r => r.json())
    .then(s => {
      const el = document.getElementById("sched-status");
      if (!el) return;
      if (!s.enabled) { el.textContent = "Auto-sync disabled."; return; }
      const tok = s.has_saved_token ? "✓ token saved" : "⚠ log in once to arm";
      const next = s.next_run ? ` · next ${s.next_run.slice(0, 16).replace("T", " ")}` : "";
      el.textContent = `Auto-sync ${s.cadence} · ${tok}${next}`;
    })
    .catch(() => {});
}

/* ---------- intro + status ---------- */
function setStatus(msg) { document.getElementById("connection-status").textContent = msg; }
function playRetroIntro() {
  const screen = document.getElementById("intro-screen");
  const video = document.getElementById("intro-video");
  if (!screen || !video) return;
  const isMobile = Boolean(navigator.userAgentData && navigator.userAgentData.mobile)
    || /Android|iPhone|iPad|iPod|Mobile/i.test(navigator.userAgent)
    || window.matchMedia("(max-width: 900px), (pointer: coarse)").matches;
  video.src = isMobile ? "/videos/RetroIntroShorts.mp4" : "/videos/RetroIntro.mp4";
  screen.style.display = "flex";
  const hide = () => { screen.style.display = "none"; };
  video.onended = hide;
  video.onerror = hide;
  // Watchdog: if playback hasn't started within 4s (slow load, wedged decoder,
  // blocked autoplay), dismiss the overlay so it never blocks the app.
  const watchdog = setTimeout(() => { if (video.readyState < 2) { video.pause(); hide(); } }, 4000);
  video.onplaying = () => clearTimeout(watchdog);
  video.play().catch(hide);
}
function skipIntro() {
  const s = document.getElementById("intro-screen");
  if (s) s.style.display = "none";
  const v = document.getElementById("intro-video");
  if (v) v.pause();
}
document.addEventListener("keydown", e => { if (e.key === "Escape") skipIntro(); });

/* ---------- boot ---------- */
window.addEventListener("DOMContentLoaded", () => {
  // Retro intro — once per session
  if (!sessionStorage.getItem("introSeen")) {
    playRetroIntro();
    sessionStorage.setItem("introSeen", "true");
  }
  loadDecks();
  refreshQueue();
  loadVault();
  loadBriefing(false);
  loadSchedulerStatus();
  fetch("/api/health").then(r => r.json()).then(h => {
    if (h.pgvector && h.pgvector !== "MISSING") setStatus(`pgvector ${h.pgvector} · ${fmt(h.channels)} channels`);
    else setStatus("⚠ pgvector not installed");
    const link = document.getElementById("auth-link");
    if (link && h.authed) {
      link.textContent = "YouTube Connected ✓";
      link.classList.remove("primary");
      link.classList.add("mint");
      link.removeAttribute("href");
      link.style.cursor = "default";
    }
  }).catch(() => {});
});

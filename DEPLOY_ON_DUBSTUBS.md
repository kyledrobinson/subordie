# SuborDie — Deploy on "DubStubs" → subordie.com

The host is decided: **DubStubs**, your spare always-on rig. This is the canonical deploy
runbook. (It supersedes the generic `DEPLOY_FROM_DESKTOP.md`.)

> The only prescription is more subscription.

---

## Why DubStubs is the right box

| Spec | DubStubs | Verdict |
|---|---|---|
| RAM | **16 GB** (≈10 GB free) | Model (~2 GB) + Postgres + web server fit with room to spare |
| CPU | **Ryzen 3 1200**, 4-core, **x86-64** | Real desktop CPU; not ARM → all Python/PyTorch wheels just install |
| GPU | **GTX 1080 Ti, 11 GB, CUDA** | Embedding seed runs on GPU in seconds; huge headroom |
| Role | spare, already on, SSH-able | Perfect always-on server — frees your main machine |
| Docker | **Docker Desktop already installed** | pgvector is two commands, no compiling, no WSL2 saga |

Everything runs on this one box: Postgres+pgvector (Docker), the app (`serve.py`), and the
tunnel (`cloudflared`). The Nebra miner is retired — 2 GB ARM, not worth repurposing.

GPU note: the 1080 Ti is ideal here; a 3080/3080 Ti later would be overkill for MiniLM (the
model is small), so don't wait on a card swap. CPU-only also works — GPU just makes the
one-time seed faster.

---

## Phase 1 — Postgres + pgvector via Docker (the blocker, gone in 2 commands)

SSH into DubStubs. Make sure **Docker Desktop is running** (tray icon green), then:

```powershell
docker run -d --name subordie-pg --restart unless-stopped `
  -e POSTGRES_PASSWORD=pick_a_strong_password `
  -e POSTGRES_DB=subordie_db `
  -v subordie_pgdata:/var/lib/postgresql/data `
  -p 127.0.0.1:5432:5432 `
  pgvector/pgvector:pg16

docker exec subordie-pg psql -U postgres -d subordie_db -c "CREATE EXTENSION vector;"
docker exec subordie-pg psql -U postgres -d subordie_db -c "SELECT extversion FROM pg_extension WHERE extname='vector';"
```

That last line prints a version (e.g. `0.8.0`) — **that's the long-standing pgvector blocker
solved.** Notes:
- `--restart unless-stopped` → the DB comes back automatically after a reboot.
- `-v subordie_pgdata:...` → data persists in a named volume, survives container recreation.
- `-p 127.0.0.1:5432:5432` → DB is reachable **only from DubStubs itself**, never the LAN/internet.

> Backtick `` ` `` is PowerShell's line-continuation. If you paste into `cmd.exe` instead, put it
> all on one line or use `^` for continuation.

---

## Phase 2 — Python env, GPU, seed, and the production server

In the `subordie-app_Claude` folder on DubStubs:

1. **Create `.env`** (copy `.env.example`) and fill in:
   ```
   SUBORDIE_SECRET_KEY=<run: python -c "import os;print(os.urandom(32).hex())">
   SUBORDIE_DB_HOST=localhost
   SUBORDIE_DB_NAME=subordie_db
   SUBORDIE_DB_USER=postgres
   SUBORDIE_DB_PASSWORD=pick_a_strong_password
   SUBORDIE_DB_PORT=5432
   SUBORDIE_APP_PORT=5555
   SUBORDIE_DEBUG=0
   ```
   (Leave `SUBORDIE_BEHIND_PROXY=0` for now — we flip it in Phase 3.)

2. **(Optional, for the 1080 Ti) install the CUDA build of PyTorch first.** A plain
   `pip install` often pulls the CPU-only torch; this gets GPU acceleration:
   ```powershell
   python -m venv venv
   .\venv\Scripts\Activate.ps1
   pip install torch --index-url https://download.pytorch.org/whl/cu121
   python -c "import torch; print('CUDA:', torch.cuda.is_available())"   # want: CUDA: True
   ```
   `sentence-transformers` auto-uses the GPU when `torch.cuda.is_available()` is True. If you
   skip this, everything still works on CPU — just a slower seed.

3. **Install the rest and seed the database** (first run builds the schema + embeds ~3,771
   channels — seconds on the GPU, a few minutes on CPU):
   ```powershell
   pip install -r requirements.txt
   python app.py
   ```
   Then open `http://127.0.0.1:5555/api/health`. You want:
   ```json
   { "app": "ok", "db": "ok", "pgvector": "0.8.0", "channels": 3771 }
   ```
   pgvector version + non-zero channels = core works. Ctrl+C to stop.

4. **Tune the index** (one time, after the seed):
   ```powershell
   docker exec -i subordie-pg psql -U postgres -d subordie_db < config\pgvector_tuning.sql
   ```

5. **Switch to the production server.** From now on start with **`serve.py`** (waitress), not
   `app.py`:
   ```powershell
   python serve.py
   ```
   Re-check `/api/health`. This is what the tunnel will front.

---

## Phase 3 — Put it on the web at subordie.com (Cloudflare Tunnel, on DubStubs)

No port-forwarding, no static IP, free HTTPS — the tunnel makes an outbound connection.

1. **Move the domain's DNS to Cloudflare (free).** Domain stays *registered* at Namecheap; only
   nameservers change.
   - Free Cloudflare account → **Add a site** → `subordie.com` → Free plan.
   - Cloudflare gives two nameservers. In **Namecheap → Domain List → Manage → Nameservers**,
     switch to **Custom DNS** and paste Cloudflare's two. (Propagation: minutes–hours.)

2. **Install `cloudflared` on DubStubs**, then:
   ```powershell
   cloudflared tunnel login                       # browser → authorize subordie.com
   cloudflared tunnel create subordie
   cloudflared tunnel route dns subordie subordie.com
   cloudflared tunnel route dns subordie www.subordie.com
   ```

3. **Config** at `C:\Users\<you>\.cloudflared\config.yml`:
   ```yaml
   tunnel: subordie
   credentials-file: C:\Users\<you>\.cloudflared\<TUNNEL-ID>.json
   ingress:
     - hostname: subordie.com
       service: http://127.0.0.1:5555
     - hostname: www.subordie.com
       service: http://127.0.0.1:5555
     - service: http_status:404
   ```

4. **Tell the app it's behind a proxy** — in `.env`:
   ```
   SUBORDIE_BEHIND_PROXY=1
   ```
   This activates `ProxyFix` (OAuth redirects build as `https://subordie.com/oauth2callback`)
   and auto-disables insecure-OAuth since you now have real HTTPS.

5. **Run both** (two terminals now; services in Phase 5):
   ```powershell
   python serve.py
   cloudflared tunnel run subordie
   ```
   Visit **https://subordie.com**. Search, branching, and cached avatars work with **no login**
   (login only adds your personal Watch Later / decks / live stats).

---

## Phase 4 — YouTube OAuth for the live domain

1. **Google Cloud Console → Credentials → OAuth client → Authorized redirect URIs**, add:
   `https://subordie.com/oauth2callback`
2. **OAuth consent screen → Authorized domains:** add `subordie.com`.
3. **Publishing status:**
   - *You + friends:* leave in **Testing**, add people under **Test users** (up to 100). No review.
   - *Public logins:* submit for **verification** (the `youtube.readonly` scope is sensitive) —
     needs `privacy.html` live + a demo video, takes days–weeks. Only when you truly want it;
     the site already works publicly without login.

---

## Phase 5 — Keep it running on DubStubs (survives reboots)

- **Postgres:** already handled — `--restart unless-stopped` brings the container back. Set
  Docker Desktop to **launch on login** (Settings → General → Start Docker Desktop when you log in).
- **The tunnel:** install as a Windows service so it's always up:
  ```powershell
  cloudflared service install
  ```
- **The app (`serve.py`):** wrap with **NSSM** (`nssm install SuborDie` → point at
  `venv\Scripts\python.exe` + `serve.py`, set the working dir) so it auto-starts and restarts on
  crash. (Task Scheduler "At log on" also works, NSSM is sturdier.)
- Because DubStubs stays on, subordie.com stays up 24/7 without touching your main machine.

---

## Phase 6 — Before you call it live

- [ ] `config/client_secret.json`, `config/token.json`, `.env` exist on DubStubs and are **gitignored** (they are).
- [ ] Fresh `SUBORDIE_SECRET_KEY` + a strong DB password (not the placeholders).
- [ ] `SUBORDIE_DEBUG=0` and `SUBORDIE_BEHIND_PROXY=1` in the live `.env`.
- [ ] Postgres bound to `127.0.0.1` only (the `-p 127.0.0.1:5432:5432` above) — never LAN/internet.
- [ ] Started the app with **`serve.py`**, not `app.py`.
- [ ] Nightly backup: `docker exec subordie-pg pg_dump -U postgres subordie_db > backup.sql` on a schedule.
- [ ] Test from your **phone on cellular** (not home wifi) to prove the tunnel really works.
- [ ] YouTube quota is 10k units/day per Google project, shared across visitors who trigger avatar
      resolves — if public traffic burns it, gate "Reveal Avatars" behind login.

---

## Quick recap (all on DubStubs)

```powershell
# 1. database (Docker) — the blocker, gone
docker run -d --name subordie-pg --restart unless-stopped -e POSTGRES_PASSWORD=... -e POSTGRES_DB=subordie_db -v subordie_pgdata:/var/lib/postgresql/data -p 127.0.0.1:5432:5432 pgvector/pgvector:pg16
docker exec subordie-pg psql -U postgres -d subordie_db -c "CREATE EXTENSION vector;"

# 2. app — seed then serve
pip install torch --index-url https://download.pytorch.org/whl/cu121   # optional, for the 1080 Ti
pip install -r requirements.txt
python app.py        # first run: schema + embed CSV; check /api/health
python serve.py      # production server (waitress)

# 3. go live
cloudflared tunnel run subordie     # subordie.com → 127.0.0.1:5555
```

When you've run Phase 1 and `/api/health` shows pgvector + a channel count, ping me and we'll do
the tunnel together.

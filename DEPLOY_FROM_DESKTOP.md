# SuborDie — Self-Host From Your Desktop → subordie.com

> ⚠️ **SUPERSEDED.** The host is now decided: **DubStubs** (the spare 16 GB Ryzen rig with
> Docker already installed). Use **`DEPLOY_ON_DUBSTUBS.md`** — it's the current, targeted
> runbook (Docker route for pgvector, 1080 Ti GPU notes). This file is kept only as a
> generic reference for the WSL2 route or a future VPS move.

---

This is the runbook for the path you picked: **run SuborDie on your own machine and put it
on the web at subordie.com** — no monthly VPS bill. It also answers the two questions you
raised (the Nebra miner, and "PostgreSQL through Namecheap") honestly, because both have
blockers that change the plan.

> The only prescription is more subscription.

---

## First, two straight answers

### "Can I run this on the Nebra Rock Pi miner?"
**Not as the app host — it's too small.** The Nebra Indoor (Rock Pi version) is a Rockchip
RK3399 with **2 GB of RAM**. SuborDie loads a sentence-transformers model that wants roughly
**1.5–2 GB of RAM on its own**, *plus* Postgres, *plus* the web server. On a 2 GB ARM box that
means constant swapping or out-of-memory crashes, and PyTorch on ARM is fiddly to install.

What the Pi *is* good for: being the always-on, low-power box that runs the **Cloudflare Tunnel
daemon** (Phase 3) so subordie.com stays reachable even when your desktop sleeps — the tunnel
just forwards traffic, it needs almost no RAM. But the **brain (app + model) should live on
your desktop**, which has the memory for it.

### "PostgreSQL through Namecheap?"
**Namecheap can't be your database here — and the reason is specific.** Namecheap's higher
shared plans (Stellar Plus and up) *do* offer PostgreSQL databases. But shared hosting gives
you no superuser, so you **cannot run `CREATE EXTENSION vector`** — you can't install pgvector.
And pgvector *is* SuborDie; without it there's no semantic search. So "Postgres through
Namecheap shared" is a dead end for this app, even though plain Postgres is technically offered.

Your two real database options:

| Option | What it is | Verdict |
|---|---|---|
| **Postgres + pgvector inside WSL2, on your desktop** | Local, free, runs next to the app | ✅ Recommended — keeps everything yours, and WSL2 dodges the Windows compile nightmare that's been blocking you |
| **Neon.tech free tier** | Managed cloud Postgres, pgvector built in | ✅ Good fallback if you ever want the DB off your machine; ~15 min setup |
| Namecheap shared Postgres | Plain Postgres, no extensions | ❌ No pgvector — won't work |
| Namecheap VPS | A Linux box you rent + admin yourself | ⚠️ Works, but that's just self-hosting on rented hardware — and it's the older `HOSTING_GAMEPLAN.md` plan, not this one |

**This guide uses the recommended option: Postgres + pgvector in WSL2 on your desktop.**

---

## The architecture (your path)

```
   subordie.com  ──HTTPS──►  Cloudflare  ──encrypted tunnel──►  your desktop
                                                                    │
                                                  cloudflared (tunnel daemon)
                                                                    │  127.0.0.1:5555
                                                          serve.py  (waitress + Flask app
                                                                     + embedding model
                                                                     + @FunDumb scheduler)
                                                                    │  localhost:5432
                                                          PostgreSQL 16 + pgvector
                                                                     (inside WSL2 Ubuntu)
```

- **No port-forwarding, no static IP needed.** Cloudflare Tunnel makes an *outbound* connection,
  so it works behind a home router and even CGNAT. Free, with automatic HTTPS.
- **Everything runs on your desktop.** The Pi is optional (it can host `cloudflared` instead).

---

## Phase 1 — Unblock pgvector (WSL2 route) — *do this first*

This is the step that's been stuck. WSL2 makes it painless: pgvector installs from a package,
**no Visual Studio, no `nmake`, no compiling.**

1. **Install WSL2** (PowerShell as Administrator), then reboot:
   ```powershell
   wsl --install
   ```
   This installs Ubuntu by default. Set a username/password when it first launches.

2. **Inside Ubuntu (WSL2)**, install Postgres 16 + pgvector from the official PGDG repo:
   ```bash
   sudo apt update
   sudo apt install -y curl ca-certificates gnupg lsb-release
   sudo install -d /usr/share/postgresql-common/pgdg
   sudo curl -o /usr/share/postgresql-common/pgdg/apt.postgresql.org.asc \
     https://www.postgresql.org/media/keys/ACCC4CF8.asc
   echo "deb [signed-by=/usr/share/postgresql-common/pgdg/apt.postgresql.org.asc] \
     https://apt.postgresql.org/pub/repos/apt $(lsb_release -cs)-pgdg main" \
     | sudo tee /etc/apt/sources.list.d/pgdg.list
   sudo apt update
   sudo apt install -y postgresql-16 postgresql-16-pgvector
   sudo service postgresql start
   ```

3. **Create the database, user, and the extension:**
   ```bash
   sudo -u postgres psql -c "CREATE DATABASE subordie_db;"
   sudo -u postgres psql -c "CREATE USER subordie WITH PASSWORD 'pick_a_strong_password';"
   sudo -u postgres psql -c "GRANT ALL PRIVILEGES ON DATABASE subordie_db TO subordie;"
   sudo -u postgres psql -d subordie_db -c "GRANT ALL ON SCHEMA public TO subordie;"
   sudo -u postgres psql -d subordie_db -c "CREATE EXTENSION vector;"
   sudo -u postgres psql -d subordie_db -c "SELECT extversion FROM pg_extension WHERE extname='vector';"
   ```
   That last line should print a version (e.g. `0.8.0`). **That's the blocker gone.**

4. **Let your Windows app reach it.** WSL2 forwards `localhost`, so Windows apps can connect to
   WSL2's Postgres at `localhost:5432` with no extra config in most setups. Allow the user to log
   in with a password by ensuring this line exists in `pg_hba.conf` (path:
   `/etc/postgresql/16/main/pg_hba.conf`), then restart:
   ```bash
   # should contain a line like:  host all all 127.0.0.1/32 scram-sha-256
   sudo service postgresql restart
   ```

> **Alternative if you prefer Docker:** with Docker Desktop (WSL2 backend) installed, you can skip
> the apt steps and run `docker run -d --name subordie-pg -e POSTGRES_PASSWORD=... -p 5432:5432 pgvector/pgvector:pg16`,
> then `CREATE EXTENSION vector;`. Either route gives the same result.

---

## Phase 2 — Run the app and confirm it's healthy (still local)

In the `subordie-app_Claude` folder on Windows:

1. **Create `.env`** (copy from `.env.example`) and fill in:
   ```
   SUBORDIE_SECRET_KEY=<run: python -c "import os;print(os.urandom(32).hex())">
   SUBORDIE_DB_HOST=localhost
   SUBORDIE_DB_NAME=subordie_db
   SUBORDIE_DB_USER=subordie
   SUBORDIE_DB_PASSWORD=pick_a_strong_password
   SUBORDIE_DB_PORT=5432
   SUBORDIE_APP_PORT=5555
   SUBORDIE_DEBUG=0
   ```
   (Leave the `SUBORDIE_BEHIND_PROXY` line at `0` for now — we flip it in Phase 3.)

2. **Install dependencies and seed the database** (first run builds the schema + embeds the
   ~3,771 channels — this is the slow one, a few minutes):
   ```powershell
   pip install -r requirements.txt
   python app.py
   ```
   Watch for `Seeded N creator vectors`, then open `http://127.0.0.1:5555/api/health`. You want:
   ```json
   { "app": "ok", "db": "ok", "pgvector": "0.8.0", "channels": 3771 }
   ```
   If `pgvector` shows a version and `channels` is non-zero, the core works. Ctrl+C to stop.

3. **Tune the index** (one time, after the seed). From WSL2:
   ```bash
   psql "postgresql://subordie:pick_a_strong_password@localhost/subordie_db" -f config/pgvector_tuning.sql
   ```

4. **Switch to the production server.** From now on, start the app with **`serve.py`** (waitress),
   not `app.py`. waitress is the real WSGI server and runs on Windows (gunicorn doesn't):
   ```powershell
   python serve.py
   ```
   Confirm `http://127.0.0.1:5555/api/health` still looks good. This is what the tunnel will front.

---

## Phase 3 — Put it on the web at subordie.com (Cloudflare Tunnel)

This is how a home-hosted app gets a real domain with HTTPS and no port-forwarding.

1. **Move the domain's DNS to Cloudflare (free).** The domain stays *registered* at Namecheap;
   you only change its nameservers.
   - Make a free Cloudflare account → **Add a site** → `subordie.com` → Free plan.
   - Cloudflare gives you two nameservers. In **Namecheap → Domain List → Manage → Nameservers**,
     switch to **Custom DNS** and paste Cloudflare's two nameservers. (Propagation: minutes–hours.)

2. **Install the tunnel daemon** (`cloudflared`) on the box that will stay on — your desktop, or
   the Nebra Pi if you'd rather. Download the installer from Cloudflare, then:
   ```powershell
   cloudflared tunnel login                      # opens browser, authorize subordie.com
   cloudflared tunnel create subordie
   cloudflared tunnel route dns subordie subordie.com
   cloudflared tunnel route dns subordie www.subordie.com
   ```

3. **Create the tunnel config** (`%USERPROFILE%\.cloudflared\config.yml`):
   ```yaml
   tunnel: subordie
   credentials-file: C:\Users\Kyle\.cloudflared\<TUNNEL-ID>.json
   ingress:
     - hostname: subordie.com
       service: http://127.0.0.1:5555
     - hostname: www.subordie.com
       service: http://127.0.0.1:5555
     - service: http_status:404
   ```

4. **Tell the app it's behind a proxy** — flip these in `.env`:
   ```
   SUBORDIE_BEHIND_PROXY=1
   ```
   This activates `ProxyFix` so the app builds OAuth redirect URLs as
   `https://subordie.com/oauth2callback` (not `http://127.0.0.1`), and it auto-disables the
   insecure-OAuth flag because you now have real HTTPS.

5. **Run both** (two terminals, or install as services in Phase 5):
   ```powershell
   python serve.py
   cloudflared tunnel run subordie
   ```
   Visit **https://subordie.com** — the semantic web should load. Search, branching, and cached
   avatars all work with **no login** (login only adds your personal Watch Later / decks).

---

## Phase 4 — YouTube OAuth for the live domain

Login (Watch Later, your decks, live stats) needs Google to trust subordie.com:

1. **Google Cloud Console → Credentials → your OAuth client → Authorized redirect URIs**, add:
   `https://subordie.com/oauth2callback`
2. **OAuth consent screen → Authorized domains:** add `subordie.com`.
3. **Publishing status:**
   - *Just you + friends:* leave it in **Testing** and add each person under **Test users**
     (up to 100). No Google review. Simplest.
   - *Anyone can log in:* submit for **verification** (the `youtube.readonly` scope is
     "sensitive"). Takes days–weeks and needs your `privacy.html` live + a demo video. Only do
     this when you truly want public logins — the site already works publicly without it.

---

## Phase 5 — Keep it running (survives reboots)

So you don't have to babysit two terminals:

- **The app (`serve.py`):** wrap it as a Windows service with **NSSM** (`nssm install SuborDie`
  → point it at your Python + `serve.py`, set the working dir, set it to auto-start). Or use
  **Task Scheduler** → "At log on / At startup" → run `python serve.py`.
- **The tunnel:** `cloudflared` installs as a Windows service directly:
  ```powershell
  cloudflared service install
  ```
- **Postgres in WSL2:** WSL doesn't auto-start services by default. Either enable systemd in
  `/etc/wsl.conf` (`[boot] systemd=true`) so `postgresql` starts, or add
  `sudo service postgresql start` to a startup task. (Docker Desktop set to launch on boot also
  covers this if you took the Docker route.)

---

## Phase 6 — Before you call it live

- [ ] `config/client_secret.json`, `config/token.json`, and `.env` exist locally and are **gitignored** (they already are).
- [ ] Fresh `SUBORDIE_SECRET_KEY` and a strong DB password — not the examples above.
- [ ] `SUBORDIE_DEBUG=0` and `SUBORDIE_BEHIND_PROXY=1` in the production `.env`.
- [ ] Postgres only listens on localhost (default) — never expose 5432 to the internet.
- [ ] You started the app with **`serve.py`**, not `app.py`.
- [ ] Nightly `pg_dump` backup (from WSL2 cron) so the embedded brain is recoverable.
- [ ] Test from your **phone on cellular** (not your home wifi) to prove the tunnel really works.
- [ ] Mind the YouTube quota: it's 10k units/day per Google project, shared across everyone who
      triggers avatar resolves. If public traffic burns it, gate "Reveal Avatars" behind login.

---

## Quick command recap

```powershell
# one-time: WSL2 + Postgres + pgvector  (Phase 1)
wsl --install
# ...apt install postgres + pgvector, CREATE EXTENSION vector;  (inside Ubuntu)

# seed + verify  (Phase 2)
pip install -r requirements.txt
python app.py            # first run: builds schema, embeds CSV; check /api/health
# then switch to:
python serve.py          # production server (waitress)

# go live  (Phase 3)
cloudflared tunnel run subordie     # subordie.com → 127.0.0.1:5555
```

---

## If you outgrow the desktop later

The desktop path is perfect for launch and for "you + friends." If SuborDie takes off and you
want it always-on without your machine, the cleanest upgrade is to lift the **exact same app +
`serve.py`** onto a small Linux VPS (the older `HOSTING_GAMEPLAN.md` walks that, swapping
waitress for gunicorn), and/or move just the database to **Neon**. Nothing in the app has to
change — that's why the config is all environment variables.

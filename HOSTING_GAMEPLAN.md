# SuborDie — Hosting Gameplan (subordie.com)

Goal: take SuborDie from "runs on my Windows machine" to **live at https://subordie.com**.

## The one big realization

SuborDie is **not a static website.** It's a Python server that:
- runs continuously (Flask + the weekly scheduler),
- needs **PostgreSQL with the pgvector extension**,
- loads a ~90 MB embedding model into ~1.5–2 GB of RAM.

That rules out Namecheap **shared / cPanel hosting** (no pgvector, no long-running process,
limited RAM). You need a **VPS** — a small Linux server you control. Good news: your domain
stays at Namecheap. You just point it at the server's IP. The VPS can be Namecheap's own, or
any provider (DigitalOcean, Hetzner, Linode) — the domain doesn't care.

---

## Cost snapshot (verify at purchase — prices move)

| Piece | Option | ~Cost |
|---|---|---|
| Domain | subordie.com (you own it) | already yours |
| Server | Namecheap **Quasar** VPS — 4 CPU / 4 GB / 120 GB SSD | ~$11.88/mo |
| (cheaper) | Namecheap **Pulsar** VPS — 2 CPU / 2 GB / 40 GB | ~$6.88/mo (tight RAM) |
| HTTPS cert | Let's Encrypt (Certbot) | free |
| **Total** | | **~$7–12/mo** |

Get **4 GB RAM** if you can — the embedding model + Postgres + web server on 2 GB is cramped
and may need a swap file. Namecheap VPS is **unmanaged** (you run the Linux yourself); that's
fine and this doc walks it. If you'd rather not touch Linux, a managed VPS adds ~$10/mo, or a
PaaS like Render/Railway can work but the model's RAM often exceeds their cheap tiers.

---

## Phase 0 — Decide

- **Provider:** Namecheap VPS (keeps billing in one place) or DigitalOcean/Hetzner (nicer dashboards). Either works.
- **OS:** Ubuntu 22.04 LTS (everything below assumes this).
- **Audience:** just you + friends to start → you can stay in Google "Testing" mode and skip
  the lengthy OAuth verification (see Phase 5).

---

## Phase 1 — Provision the server

1. Buy the VPS. Choose **Ubuntu 22.04 LTS**. You'll get an **IP address** and a root password.
2. SSH in from PowerShell: `ssh root@YOUR_SERVER_IP`
3. First-run hardening:
   ```bash
   apt update && apt upgrade -y
   adduser kyle && usermod -aG sudo kyle      # a non-root user
   ufw allow OpenSSH && ufw allow 80 && ufw allow 443 && ufw enable
   ```
4. (If 2 GB RAM) add a swap file so the model load can't OOM:
   ```bash
   fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
   echo '/swapfile none swap sw 0 0' >> /etc/fstab
   ```

---

## Phase 2 — Point subordie.com at the server

In **Namecheap → Domain List → Manage → Advanced DNS → Host Records**, set two A records to
your VPS IP:

| Type | Host | Value | TTL |
|---|---|---|---|
| A Record | `@` | `YOUR_SERVER_IP` | Automatic |
| A Record | `www` | `YOUR_SERVER_IP` | Automatic |

(Make sure the domain uses **Namecheap BasicDNS**, not Custom DNS.) Propagation is usually
minutes, up to 24 h. Test with `ping subordie.com` — it should answer from your IP.

---

## Phase 3 — Install the stack on the server

```bash
sudo apt install -y python3 python3-venv python3-pip git nginx \
  postgresql postgresql-contrib postgresql-server-dev-all build-essential

# --- pgvector (compiles in seconds on Linux, unlike Windows) ---
git clone https://github.com/pgvector/pgvector.git
cd pgvector && make && sudo make install && cd ..

# --- database ---
sudo -u postgres psql -c "CREATE DATABASE subordie_db;"
sudo -u postgres psql -c "CREATE USER subordie WITH PASSWORD 'a_strong_password';"
sudo -u postgres psql -c "GRANT ALL PRIVILEGES ON DATABASE subordie_db TO subordie;"
sudo -u postgres psql -d subordie_db -c "CREATE EXTENSION vector;"
```

Get the app onto the server (git is cleanest; or `scp` the folder):
```bash
cd /home/kyle && git clone <your-repo> subordie || mkdir subordie   # then scp files in
cd subordie/subordie-app_Claude
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt gunicorn
```

Create `.env` on the server (NOT copied from Windows — new secrets):
```
SUBORDIE_SECRET_KEY=<run: python -c "import os;print(os.urandom(32).hex())">
SUBORDIE_DB_HOST=localhost
SUBORDIE_DB_NAME=subordie_db
SUBORDIE_DB_USER=subordie
SUBORDIE_DB_PASSWORD=a_strong_password
SUBORDIE_APP_PORT=5555
SUBORDIE_DEBUG=0
```

First run to build schema + seed (then Ctrl+C):
```bash
python app.py            # creates tables, embeds the CSV
psql -d subordie_db -f config/pgvector_tuning.sql   # tune the index
```

---

## Phase 4 — Run it like production (gunicorn + nginx + HTTPS)

**Gunicorn** replaces the Flask dev server. Run **1 worker** so the weekly scheduler fires once.
Create `/etc/systemd/system/subordie.service`:
```ini
[Unit]
Description=SuborDie
After=network.target postgresql.service

[Service]
User=kyle
WorkingDirectory=/home/kyle/subordie/subordie-app_Claude
Environment="PATH=/home/kyle/subordie/subordie-app_Claude/venv/bin"
ExecStart=/home/kyle/subordie/subordie-app_Claude/venv/bin/gunicorn \
  --workers 1 --bind 127.0.0.1:5555 --timeout 120 app:app
Restart=always

[Install]
WantedBy=multi-user.target
```
```bash
sudo systemctl enable --now subordie
```

> Note: gunicorn imports `app:app` and does NOT run the `__main__` block, so add a tiny
> startup hook (or a one-time `flask`/CLI call) that runs `init_db_pool/init_vector_db/
> load_semantic_pipeline/start_scheduler` on import. I'll wire this when you're ready —
> it's a 10-line change so the model + scheduler load under gunicorn.

**Nginx** reverse-proxies the domain to gunicorn. `/etc/nginx/sites-available/subordie`:
```nginx
server {
    server_name subordie.com www.subordie.com;
    location / { proxy_pass http://127.0.0.1:5555; proxy_set_header Host $host; proxy_set_header X-Forwarded-For $remote_addr; }
}
```
```bash
sudo ln -s /etc/nginx/sites-available/subordie /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
```

**HTTPS** with Certbot (free, auto-renews):
```bash
sudo apt install -y certbot python3-certbot-nginx
sudo certbot --nginx -d subordie.com -d www.subordie.com
```
Now https://subordie.com serves the app. Remove `OAUTHLIB_INSECURE_TRANSPORT` — you have real SSL.

---

## Phase 5 — YouTube OAuth for the live domain

1. **Google Cloud Console → Credentials → your OAuth client → Authorized redirect URIs**, add:
   `https://subordie.com/oauth2callback`
2. **OAuth consent screen → Authorized domains:** add `subordie.com`.
3. **Publishing status:**
   - *Just you + friends:* leave it in **Testing**, add each person under **Test users**
     (up to 100). No Google review needed. Simplest path.
   - *Public site, anyone logs in:* you must submit for **verification** (the `youtube.readonly`
     scope is "sensitive"). This takes days–weeks and needs a privacy policy page (you already
     have `privacy.html`) + a demo video. Do this only when you actually want public logins.

> Reality check: most of SuborDie's value (the semantic web) works **without anyone logging
> in** — search, branching, and cached avatars are all public. Login only adds personal
> features (Watch Later, your decks, live stats). So you can launch publicly now and keep
> auth in Testing for just yourself.

---

## Phase 6 — Before you call it live

- [ ] `config/client_secret.json` and `.env` exist on the server, are **gitignored**, never committed.
- [ ] Strong DB password + a fresh `SUBORDIE_SECRET_KEY`.
- [ ] `ufw` firewall on; only 22/80/443 open; Postgres bound to localhost only.
- [ ] Auto backups: Namecheap VPS backups on, plus a nightly `pg_dump` cron.
- [ ] Local avatar caching (download thumbnails to `public/avatars/` so your server isn't
      hot-linking Google's CDN for every visitor) — recommended before real traffic.
- [ ] `fail2ban` for SSH; disable root SSH login.
- [ ] Test on phone + a friend's network (not just your LAN).

---

## Phase 7 — Ongoing

- Deploy updates: `git pull` (or scp) → `sudo systemctl restart subordie`.
- Watch logs: `journalctl -u subordie -f`.
- The weekly @FunDumb auto-sync runs on the server now — the brain grows even when your laptop is off.
- Mind YouTube quota: it's per Google project (10k/day), shared across all visitors who trigger
  resolves. If the public hammers it, gate `Reveal Avatars` behind login or pre-resolve offline.

---

## Suggested order

1. Buy VPS (Phase 1) + point DNS (Phase 2) — do these first, DNS propagates while you work.
2. Install stack + app (Phase 3).
3. The 10-line gunicorn startup hook (ping me).
4. gunicorn + nginx + HTTPS (Phase 4).
5. OAuth redirect for the live domain (Phase 5).
6. Harden + avatar caching (Phase 6), then announce.

When you've got the VPS IP and SSH access, I'll write the gunicorn startup hook and the local
avatar-caching step, and walk each command with you live.

# -*- coding: utf-8 -*-
"""
SUBORDIE // serve.py  — production entry point
----------------------------------------------
Run this instead of `python app.py` when hosting for real (on the web).

Why this file exists:
  - `app.py`'s __main__ block uses Flask's built-in dev server. That server is
    single-threaded, not hardened, and prints a "do not use in production" warning.
  - A real WSGI server (waitress) imports `app` as a module, so the __main__ block
    never runs — meaning the DB pool, embedding model, CSV seed, and the @FunDumb
    scheduler would never initialise. serve.py calls bootstrap() explicitly to fix that.

Why waitress (not gunicorn):
  - gunicorn is Unix-only (it forks; no Windows support). Since SuborDie is being
    self-hosted from a Windows desktop, waitress is the correct production WSGI server.
    It's pure-Python, runs on Windows + Linux, and is plenty fast behind a reverse proxy.

ONE process on purpose:
  - The @FunDumb auto-sync + queue-vault scheduler lives inside the app as background
    threads. Run a SINGLE waitress process (threads are fine) so those jobs fire exactly
    once. Do NOT run multiple worker processes here, or the scheduler would double-fire.

Usage:
    # set production env first (see .env.example): SUBORDIE_BEHIND_PROXY=1, SUBORDIE_DEBUG=0
    python serve.py
"""
import os

from waitress import serve

from app import app, bootstrap

if __name__ == "__main__":
    # Warm everything up (schema, model, seed, scheduler) before accepting traffic.
    bootstrap()

    host = os.getenv("SUBORDIE_BIND_HOST", "127.0.0.1")  # keep on localhost; proxy/tunnel fronts it
    port = int(os.getenv("SUBORDIE_APP_PORT", "5555"))
    threads = int(os.getenv("SUBORDIE_WAITRESS_THREADS", "8"))

    print(f"[SUBORDIE] waitress serving on http://{host}:{port}  (threads={threads})")
    print("[SUBORDIE] front this with Cloudflare Tunnel or nginx+HTTPS; do not expose the raw port.")
    serve_kwargs = {}
    if os.getenv("SUBORDIE_BEHIND_PROXY", "0") == "1":
        serve_kwargs.update(
            trusted_proxy="*",
            trusted_proxy_count=1,
            trusted_proxy_headers={
                "x-forwarded-for",
                "x-forwarded-host",
                "x-forwarded-proto",
                "x-forwarded-port",
            },
        )

    serve(app, host=host, port=port, threads=threads, **serve_kwargs)

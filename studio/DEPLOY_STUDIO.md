# Putting Studio on subordie.com (DubStubs)

Written 2026-11-30 from the August hosting notes (`HOSTING_README.txt`,
`HOSTING_CHECKLIST.txt`). **Check step 0 first**: those notes may be out of date.

Studio takes over the same local port (5556) the current site uses, so the Cloudflare
tunnel needs no change. The current container is stopped, not deleted, so going back
takes one command.

## 0. Confirm what is really running (Administrator PowerShell on DubStubs)

    docker ps -a
    docker inspect subordie-app --format "{{json .Mounts}} {{json .HostConfig.PortBindings}}"
    Get-Service cloudflared
    curl.exe -s http://127.0.0.1:5556/api/health

Expected: containers `subordie-app` and `subordie-pg`, port 127.0.0.1:5556, service Running.
If anything differs, stop and adjust the commands below to match.

## 1. Back up

    Copy-Item E:\subordie-deploy E:\subordie-deploy_backup_2026-11-30 -Recurse
    docker exec subordie-pg pg_dump -U postgres -Fc subordie_deploy_db -f /tmp/pre_studio.dump
    docker cp subordie-pg:/tmp/pre_studio.dump E:\subordie-deploy_backup_2026-11-30\pre_studio.dump

## 2. Copy Studio in

Copy `G:\SuborDie\subordie-studio` to `E:\subordie-deploy\studio`
(skip `__pycache__`, `_backup_*`, `tests`). `app.py` and the rest of the deploy folder stay as they are.

## 3. Add to `E:\subordie-deploy\.env`

    SUBORDIE_STUDIO_PORT=5556
    SUBORDIE_STUDIO_SCHEDULER=1
    SUBORDIE_LOCAL_IS_OWNER=0
    SUBORDIE_STUDIO_OWNER_KEY=<long random string - this is your owner password>
    SUBORDIE_STUDIO_OAUTH_REDIRECT=https://subordie.com/studio/oauth2callback

`SUBORDIE_SECRET_KEY` must already be set (otherwise the owner unlock is forgotten on restart).
The OAuth line only matters when you press Connect YouTube; that address must also be added
under Authorized redirect URIs for the OAuth client in Google Cloud.

## 4. Build

    docker build -f E:\subordie-deploy\studio\Dockerfile -t subordie-studio:local E:\subordie-deploy

## 5. Swap (about a minute of downtime while the model loads)

    docker stop subordie-app
    docker run -d --name subordie-studio --restart unless-stopped --env-file E:\subordie-deploy\.env -e SUBORDIE_DB_HOST=host.docker.internal -e SUBORDIE_BIND_HOST=0.0.0.0 -p 127.0.0.1:5556:5556 --mount type=bind,source=E:\subordie-deploy\studio\public,target=/app/studio/public,readonly --mount type=bind,source=E:\subordie-deploy\config,target=/app/config -v subordie-studio-data:/app/studio/data -v subordie-hf-cache:/root/.cache/huggingface subordie-studio:local
    docker update --restart no subordie-app
    docker logs -f subordie-studio

`config` is mounted so a refreshed Google login survives a rebuild. `subordie-studio-data`
keeps the title vectors and your lane names.

## 6. Check

- http://127.0.0.1:5556/api/health and https://subordie.com/api/health : app ok, db ok.
- https://subordie.com in a private window: says "Visitor", map works, Queue has no edit buttons.
- https://subordie.com/owner : type the owner key in the form; the site then says "Signed in as owner".
- Fresh -> Refresh likes (once; the production database has never had it run).
- Queue footer shows "N videos in YtWatch · checked <your local time>".

## Go back

    docker stop subordie-studio
    docker update --restart unless-stopped subordie-app
    docker start subordie-app

## Later updates

- Only `studio\public` changed: copy the files, bump `studio.js?v=` in `index.html`. No rebuild.
- `studio.py` / `taste.py` changed: copy, repeat step 4, then
  `docker stop subordie-studio; docker rm subordie-studio` and the `docker run` line from step 5.

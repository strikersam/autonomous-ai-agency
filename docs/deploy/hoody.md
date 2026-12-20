# Self-hosting on a Hoody Linux server

Moves the Render web service and worker (`render.yaml`) onto one Linux box with
persistent disk. Files: `deploy/hoody/`.

## 0. Before the server exists (your machine)

Use **one** key. The `0rlh` key is already downloaded; the `ogt3` key is only
needed if Hoody asked for a freshly generated one.

```bash
mkdir -p ~/.ssh
mv -n ~/Downloads/hoody-autonomous-ai-agency-0rlh ~/.ssh/ && chmod 600 ~/.ssh/hoody-autonomous-ai-agency-0rlh
```

The private key never leaves your machine. Do not paste it into chat, the repo,
or an env var.

## 1. When the server is allocated

1. Copy `deploy/hoody/ssh_config.example` into `~/.ssh/config`, set `HostName`.
2. First login is whatever user Hoody gives (often `root`):
   ```bash
   scp -i ~/.ssh/hoody-autonomous-ai-agency-0rlh deploy/hoody/bootstrap.sh root@<SERVER_IP>:/root/
   ssh -i ~/.ssh/hoody-autonomous-ai-agency-0rlh root@<SERVER_IP> \
     "bash /root/bootstrap.sh '$(cat ~/.ssh/hoody-autonomous-ai-agency-0rlh.pub)'"
   ```
3. **Keep that root session open** and, in a second terminal, confirm `ssh hoody`
   works. The script disables root and password login.

## 2. Deploy

```bash
ssh hoody
git clone https://github.com/strikersam/autonomous-ai-agency.git /opt/agency/app
cd /opt/agency/app
cp deploy/hoody/.env.example deploy/hoody/.env && nano deploy/hoody/.env   # copy values from Render
docker compose -f deploy/hoody/docker-compose.yml --env-file deploy/hoody/.env up -d --build
docker compose -f deploy/hoody/docker-compose.yml ps
curl -fsS localhost/api/health
```

The repo is public, so the clone needs no credentials.

## 3. Data

- `MONGO_URL` unset → local `mongo` container, data on the `mongo_data` volume.
- `MONGO_URL` set → keeps MongoDB Atlas; no data move needed.
- Moving Atlas → local: `mongodump --uri "$ATLAS_URL" --archive=dump.archive`, copy it over, then
  `docker exec -i agency-mongo mongorestore --archive < dump.archive`.

## 4. Cut-over

Point DNS at the server, set `DOMAIN` in `.env` (Caddy issues TLS), restart
`caddy`, check `/api/health`, then suspend the Render services.

## Updating

```bash
cd /opt/agency/app && git pull
docker compose -f deploy/hoody/docker-compose.yml --env-file deploy/hoody/.env up -d --build
docker image prune -f      # stops old images filling the disk
```

## Agent sandboxes on this server (replaces E2B, Daytona, Freestyle, Instabox)

The backend can run every agent sandbox as a Docker container on this box, over SSH.
Use a **separate** key pair for the backend, not your personal key:

```bash
ssh-keygen -t ed25519 -N '' -f ~/.ssh/hoody-sandbox -C agency-sandbox
ssh-copy-id -i ~/.ssh/hoody-sandbox.pub hoody     # adds it for the agency user
ssh-keyscan -t ed25519 <SERVER_IP>                # the host key line to pin
```

On the backend (Altare → Environment), set:

| Variable | Value |
|----------|-------|
| `E2B_ENABLED` | `true` (turns sandboxing on) |
| `HOODY_SSH_HOST` | `agency@<SERVER_IP>` |
| `HOODY_SSH_KEY` | contents of `~/.ssh/hoody-sandbox` (secret) |
| `HOODY_SSH_HOST_KEY` | the `ssh-ed25519 AAAA…` part of the `ssh-keyscan` line |

`hoody` then leads the sandbox chain. To use it alone, set `SANDBOX_PROVIDER=hoody`
(Settings → Platform controls) or remove the other providers' keys. The first sandbox
pulls `python:3.12-bookworm` (about 1 GB). Each sandbox is capped at 2 GB RAM, 1 CPU and
512 processes, is removed when the task ends, and any container older than 2 hours is
swept on the next open, so leaked sandboxes cannot fill the 20 GB disk. Prune old images
now and then with `docker image prune -f`. Previews of changed pages are not served from
this box; UI evidence falls back to no screenshot.

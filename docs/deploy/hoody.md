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

`ssh-keyscan` does not authenticate what it returns. Before pinning the line, check its
fingerprint against one taken on the server itself (Hoody web console, or an SSH session
you already trust):

```bash
ssh-keyscan -t ed25519 <SERVER_IP> | ssh-keygen -lf -     # on your machine
sudo ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub      # on the server
```

Pin it only if the two `SHA256:` fingerprints match.

**This key is root-equivalent on the box.** The `agency` user is in the `docker` group,
and Docker access is root access: whoever holds the key can reach every container and
volume here, including the backend, worker and MongoDB if they run on this box. Container
limits and host-key pinning do not narrow that. Keep the key only in the backend's secret
store, never reuse it, and revoke it by deleting its line from
`/home/agency/.ssh/authorized_keys`. If that blast radius is too wide, give sandboxes their
own Hoody server and point `HOODY_SSH_HOST` at it.

Set these on the backend. On Altare, use Environment. If the backend runs on this box
with the Compose file above, put them in `deploy/hoody/.env` and recreate both services
(`docker compose -f deploy/hoody/docker-compose.yml --env-file deploy/hoody/.env up -d
--force-recreate backend worker`).

| Variable | Value |
|----------|-------|
| `E2B_ENABLED` | `true` (turns sandboxing on) |
| `HOODY_SSH_HOST` | `agency@<SERVER_IP>` |
| `HOODY_SSH_KEY` | contents of `~/.ssh/hoody-sandbox` (secret) |
| `HOODY_SSH_HOST_KEY` | the `ssh-ed25519 AAAA…` part of the `ssh-keyscan` line |

`hoody` then leads the sandbox chain. To use it alone, set `SANDBOX_PROVIDER=hoody`
(Settings → Platform controls) or remove the other providers' keys. The first sandbox
pulls `python:3.12-bookworm` (about 1 GB). A custom `HOODY_SANDBOX_IMAGE` needs `sh`,
`bash`, `sleep`, `mkdir`, `mv`, `date`, `dirname`, `cat` and a GNU `timeout` that takes `-k` (BusyBox
`timeout` does not kill the whole command), and must run as root.

Each sandbox gets 1 CPU, 512 processes and `HOODY_SANDBOX_MEMORY_MB` of memory (1024 by
default), and at most `HOODY_MAX_SANDBOXES` (2) run at once. Both are in Settings → Platform
controls → Governance and apply to the next sandbox. Keep their product below the server's
free memory (`free -m`): the defaults suit a 3 GB server. When every slot is busy a task
waits up to 2 minutes, then tries the next provider, and with no other provider tries again a
minute later.

Agents never move to the backend's own server (`TASKS_ONLY_IN_SANDBOX`, on by default). When a
sandbox cannot open, stops answering or fills the disk, it is removed, the task waits, and the
next sandbox goes on from the last finished step. The Doctor row "Task sandbox" shows whether
this is in force.

A sandbox is removed when its task ends. If the backend restarts mid-task, the sandbox
removes itself about `E2B_TIMEOUT_SEC` (660) seconds after the last tool call and frees its slot. **Disk is
not capped**: one sandbox can fill the 20 GB disk while it runs, and that disk is shared with
anything else on the box. With under 2 GB free, an open first removes stopped sandboxes and
unused image layers, and refuses to start if that is not enough; it touches nothing else.
Watch free space (`df -h /`), and list or remove leftovers by hand:

```bash
docker ps -a --filter label=agency.sandbox
docker rm -f $(docker ps -aq --filter label=agency.sandbox)   # removes all sandboxes
docker image prune -f
```

Previews of changed pages are not served from this box; UI evidence falls back to no
screenshot.

## Only the task worker (the dashboard stays on Altare)

Altare replaces the backend with every merge. With the worker here, tasks go on meanwhile. Both use
the same MongoDB Atlas database; nothing is opened to the internet on this server.

```bash
git clone https://github.com/strikersam/autonomous-ai-agency.git /opt/agency/app
cd /opt/agency/app
cp deploy/hoody/worker.env.example deploy/hoody/worker.env && chmod 600 deploy/hoody/worker.env
nano deploy/hoody/worker.env                 # the same values as on Altare, DB_NAME only if it is set there
GIT_COMMIT=$(git rev-parse HEAD) docker compose -f deploy/hoody/worker.yml build   # does not start it
```

If MongoDB Atlas limits the addresses that may connect, add this server's outgoing address there.

Pick a moment when no schedule is due: a job whose time passes before the worker runs is skipped, not
caught up. Run a missed one by hand.

A value saved in Settings → Platform controls wins over the variable and is read only at startup, so
first change or reset "Run background services in the web process" there. Then set
`RUN_BACKGROUND_IN_WEB=false` on Altare, wait until its log says `background services skipped`, and
start the worker:

```bash
deploy/hoody/update-worker.sh                # starts the worker
docker logs agency-worker 2>&1 | grep "worker is running"   # after half a minute; if missing, read the whole log
cp deploy/hoody/agency-worker-update.* /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now agency-worker-update.timer
```

Keep this order. While both run, the lease in the database keeps one task from running twice, but
schedules and one-time jobs fire in both. To go back, first stop the worker for good:

```bash
systemctl disable --now agency-worker-update.timer     # only stopping it would start the worker again after a reboot
systemctl stop agency-worker-update.service            # an update that is still running
docker compose -f deploy/hoody/worker.yml stop         # waits up to 70 minutes for running tasks
```

Then reset a saved value in Platform controls (with a saved `false`, nothing would run the tasks), set the
variable to `true` on Altare, and wait until its log says `Task dispatcher started in background`.

Where the provider answers SSH outside the server (no `sshd` in `ss -ltnp`), the worker cannot reach
its own server, so the `hoody` sandbox times out after 20 seconds and the next provider takes over.
Keep another provider's key in `worker.env` and that provider in `SANDBOX_PROVIDER` (`auto`, or a list
such as `daytona,freestyle`, which also saves the 20 seconds). With `SANDBOX_PROVIDER=hoody` the other
key is ignored and tasks would wait (`TASKS_ONLY_IN_SANDBOX`, on by default).

After a change in `worker.env`, restart it with
`GIT_COMMIT=$(git rev-parse HEAD) docker compose -f deploy/hoody/worker.yml up -d --force-recreate`; the timer only reacts to commits.

Once a night, at 01:15 UTC, the timer brings the worker to the newest commit on `master`. The old worker
starts no new task and finishes the running ones (65 minutes at most; one run may take 60), then the new
one starts. Merges during the day do not touch it. For an urgent fix, start the update by hand:

```bash
systemctl start --no-block agency-worker-update.service
journalctl -fu agency-worker-update.service              # ends with "worker now runs <commit>"
```

`systemctl stop agency-worker-update.timer` pauses the updates until the next reboot. After a change in
`agency-worker-update.*`, copy the files to `/etc/systemd/system/` again and run
`systemctl daemon-reload && systemctl restart agency-worker-update.timer`. The worker holds the same secrets as the backend, and the sandbox key in them opens this
server as root: keep `worker.env` readable by root only.

# Two-machine farm (your PCs only)

Shared **inbox / outbox** on this NAS copy of DVForge. Each PC runs its own DVForge on localhost and a worker that only claims jobs it can actually build.

```
You drop a job  →  farm/inbox/*.json
Mac worker      →  macos-*-dmg
Windows worker  →  windows-*-exe / .msi
Finished files  →  farm/outbox/<job-id>/
```

No public website. No stranger builders. DVForge stays on `127.0.0.1`.

## 1. Same folder on both PCs

This tree is already on the Synology share. Mount it on Windows too, e.g.

`\\192.168.1.114\downloads\MusicLover\RustDesk\Buildwithconfig\test\dvforge`

Both workers must see the same `farm\` directory.

## 2. Mac mini

Terminal A:

```bash
cd /Volumes/downloads/MusicLover/RustDesk/Buildwithconfig/test/dvforge
python3 app.py --no-browser
```

Terminal B:

```bash
python3 farm/worker.py
```

## 3. Windows PC

Keep DVForge’s **toolchains on the PC** (`run.bat` as usual). Scripts can live in `C:\DVForge\farm`. The **inbox** must still be the NAS folder (same as the Mac), or jobs submitted from the Mac never show up.

```bat
cd C:\DVForge
run.bat
```

Other window — copy `windows-worker.bat` from the NAS `farm\` into `C:\DVForge\farm\` and double-click it, or:

```bat
set DVFORGE_URL=http://127.0.0.1:8765
set DVFORGE_FARM=\\192.168.1.114\downloads\MusicLover\RustDesk\Buildwithconfig\test\dvforge\farm
python C:\DVForge\farm\worker.py
```

The first log line must say `farm=\\192.168.1.114\...` not `farm=C:\DVForge\farm`.

## 3b. Linux PC

Same idea: DVForge on localhost, worker watching the **NAS** `farm` folder.

Mount the share (NFS or CIFS), e.g.:

```bash
sudo mkdir -p /mnt/downloads
sudo mount -t nfs 192.168.1.114:/volume1/downloads /mnt/downloads
# or: mount -t cifs //192.168.1.114/downloads /mnt/downloads -o username=...
```

Terminal A — start DVForge from your Linux clone (`~/DVForge` or the NAS tree):

```bash
cd ~/DVForge   # or /mnt/downloads/MusicLover/RustDesk/Buildwithconfig/test/dvforge
./run.sh
# or: python3 app.py --no-browser
```

Terminal B:

```bash
export DVFORGE_URL=http://127.0.0.1:8765
export DVFORGE_FARM=/mnt/downloads/MusicLover/RustDesk/Buildwithconfig/test/dvforge/farm
python3 /mnt/downloads/MusicLover/RustDesk/Buildwithconfig/test/dvforge/farm/worker.py
```

Or copy `farm/linux-worker.sh` and edit `DVFORGE_FARM` inside it, then `bash linux-worker.sh`.

The first log line must be:

`claiming linux-*, android-*`

Linux takes `.deb` / `.rpm` / `.AppImage` and Android APKs. It will **not** take Mac or Windows jobs.

## 3c. Easiest worker setup (no NAS mount)

Workers can talk to `https://api.nas86.eu` over HTTP instead of a shared folder. Open **https://api.nas86.eu/join**, pick the OS, paste the token, copy the command.

Pass the URL and token as flags (works in PowerShell, cmd, and bash). Do **not** use `set VAR=` / `%VAR%` in PowerShell — those stay literal.

Windows (PowerShell):

```powershell
cd C:\DVForge\farm
python worker.py --with-app --queue "https://api.nas86.eu" --token "pick-a-secret"
```

macOS (this Mac also hosts the farm API — one command):

```bash
cd /Users/venimk/DVForge/farm
python3 worker.py --with-app --with-queue --queue "https://api.nas86.eu" --token "<32+-char-token>"
```

Linux:

```bash
cd /path/to/DVForge/farm
python3 worker.py --with-app --queue "https://api.nas86.eu" --token "<32+-char-token>"
```

`--with-app` starts `python3 app.py --no-browser` if `127.0.0.1:8765` is not already up. `--with-queue` starts `queue.py` on `:8766` if the farm API is down (Mac host only). Ctrl+C stops the worker and the DVForge it started; **the farm API is deliberately left running** so other PCs keep claiming — it is not tied to any one worker's lifetime.

The worker refuses to start a second time under the same name on the same machine (checked via a local PID lock keyed on `DVFORGE_WORKER` / the hostname). Two workers sharing a name would both keep pinging `/claim`, hiding real outages from the queue's offline detection and `--notification-webhook` alerts below. If you see "Another worker named '...' is already running", find and stop the old process, or set `DVFORGE_WORKER=<unique-name>` to intentionally run a second one.

Copy the latest `farm/worker.py` onto that machine if it is an older clone. Restart `queue.py` so `/claim` exists. Bump nginx `client_max_body_size` to `80m` (see `farm/nginx-api.nas86.eu.conf`) so `.dmg` uploads succeed.

**Stopping everything cleanly:** `--with-app` / `--with-queue` deliberately leave `app.py` (:8765) and `queue.py` (:8766) running after Ctrl+C, so other machines keep claiming. When you actually want them gone — e.g. before a clean `--notification-webhook` test, or to free the ports for a restart — use:

```bash
./farm/stop-farm.sh            # stop worker.py, :8765 and :8766 (graceful, force after 5s)
./farm/stop-farm.sh 8766       # stop only the queue
./farm/stop-farm.sh --workers  # stop only worker.py
./farm/stop-farm.sh --force    # kill -9 immediately, no grace period
```

```bat
farm\stop-farm.bat             REM Windows: same, via netstat + taskkill / Stop-Process
```

Both also delete stale `farm/.worker-*.lock` files — but only those whose PID is already gone, so a port-only stop never unlocks a worker that is still claiming.

### 3d. Worker offline alerts (`--notification-webhook`)

Each worker can register a webhook URL at startup so the queue notifies you when it drops offline or recovers. The queue runs a background monitor that watches every worker's `last_seen` timestamp against the 5-minute online window (`ONLINE_SEC = 300`); when a worker with a registered webhook crosses that threshold, an alert is POSTed to its webhook, and a recovery ping is sent when it checks back in. The 5-minute window tolerates brief network blips and worker restarts without firing false alarms.

Pass the webhook on the worker command line (or via the `DVFORGE_WORKER_WEBHOOK` env var):

```bash
python3 farm/worker.py --with-app \
  --queue "https://api.nas86.eu" --token "<32+-char-token>" \
  --notification-webhook "https://discord.com/api/webhooks/..."
```

The alert payload includes `content` (a human-readable message, rendered by Discord/Slack) plus structured fields (`event`, `worker`, `os`, `busy`, `current_job`, `last_seen_sec`, `at`) that other receivers can parse. Example offline alert:

```json
{
  "content": "DVForge worker OFFLINE: mac-mini (last seen 301s ago, was busy, job: 20260909-120530-ab12cd34)",
  "event": "worker_offline",
  "worker": "mac-mini",
  "os": "Darwin",
  "busy": true,
  "current_job": "20260909-120530-ab12cd34",
  "last_seen_sec": 301,
  "at": "2026-09-09T12:06:16"
}
```

Notes:
- The webhook registration lives in memory on the queue and is re-sent on every `/claim` and `/progress` ping, so a `queue.py` restart self-heals within one poll interval.
- Webhook POSTs are fire-and-forget with a 10s timeout; a bad URL is logged to stderr and never blocks the monitor or the request handlers.
- Registration is gated by the queue's existing token auth — untrusted callers can't register arbitrary webhook URLs on an exposed queue.

### 3e. Worker version compatibility

Each RustDesk release pins its own vcpkg commit (`VERSION_PROFILES` in `builder/orchestrator.py`). The build UI presents these as a dropdown — pick 1.5.1 (latest), 1.5.0, 1.4.9 or master, and the orchestrator checks out the matching vcpkg version at build time. Release tags newer than the static table (≥ 1.4.9) are discovered live from the GitHub releases API and appear in the same dropdown, so a new upstream release needs no code change.

When a worker starts, it queries its local DVForge app (`/api/versions`) for the list of versions it can build, and includes that list in every `/claim` ping. The queue stores it and **skips workers that don't support the job's version** — so a worker running an older DVForge clone won't claim a 1.5.1 job, fail the build, and waste a queue slot. Workers that don't report versions (older `worker.py` or app not running) are treated as compatible with all jobs, so this is fully backward-compatible.

`/stats` shows each worker's `versions` array so you can see at a glance which workers need a `git pull`.

## 4. Submit jobs (from either PC)

No config file yet? Open **`/config`** on the queue (e.g.
`https://api.nas86.eu/config`) — it is the same Config form as local DVForge,
running entirely in your browser:

- **Load** an existing `RustDesk.json` (or start from a blank form).
- Edit server/key/password, permissions, theme, advanced keys, and branding.
- Icon, logo and signing files are embedded in the JSON as base64 blobs, so a
  remote worker can recreate them.
- **Save JSON** downloads a new `RustDesk.json` to your computer. Nothing is
  uploaded until you submit the job.

The page never stores your config on the queue; the preview endpoint only
computes `custom_.txt` from the values already in your browser.

```bash
# Mac job — only the Mac worker will take it
python3 farm/submit.py --targets macos-arm64-dmg

# Windows job — only the Windows worker will take it
python farm\submit.py --targets windows-x86_64-exe

# Plan only (no compile)
python3 farm/submit.py --targets macos-arm64-dmg --dry-run
```

`--once` on the worker processes a single matching job and exits (good for a first test).

## 5. Collect

`farm/outbox/<job-id>/` has the installer plus `status.json` (`ok`, worker name, seconds).  
Failures go to `farm/failed/`.

One job = one OS. Don’t put `macos-arm64-dmg` and `windows-x86_64-exe` in the same JSON.

## 6. Curl a JSON file onto the inbox

Workers still have no HTTP port. Run **queue.py** on the Mac (it can write the NAS `inbox/`):

```bash
export DVFORGE_FARM_TOKEN=pick-a-secret
python3 farm/queue.py --host 0.0.0.0 --port 8766
```

Someone on the LAN:

```bash
curl -sS -X POST \
  'http://MAC_LAN_IP:8766/job?targets=windows-x86_64-exe&version=1.4.9' \
  -H 'Authorization: Bearer pick-a-secret' \
  -H 'Content-Type: application/json' \
  --data-binary @RustDesk.json
```

macOS job: `?targets=macos-arm64-dmg`. List jobs: `curl -H 'Authorization: Bearer pick-a-secret' http://MAC_LAN_IP:8766/jobs`

Do not put port 8766 on the public internet without nginx HTTPS + a token. DVForge itself stays on `127.0.0.1:8765`.

## 7. nginx: `api.nas86.eu` (queue) vs `creator.nas86.eu` (DVForge UI)

Publish **only the queue**. Workers keep talking to local DVForge.

On the Mac mini (not the NAS):

```bash
cd /Users/venimk/DVForge
export DVFORGE_FARM_TOKEN=<32+-char-token>   # keep the real secret out of git
python3 farm/queue.py --host 0.0.0.0 --port 8766
```

nginx on the NAS only reverse-proxies `https://api.nas86.eu` → `http://192.168.1.100:8766`. If you skip nginx, workers use `--queue "http://192.168.1.100:8766"`.

Install `farm/nginx-api.nas86.eu.conf` into nginx and add a DNS A record for `api.nas86.eu`.

**Anyone:** open `https://api.nas86.eu/` — build a config at `/config`, then pick
Windows / Mac / Android, upload that JSON, wait, download.

Save the config in DVForge (or on the queue's `/config` page) first. That embeds icon, logo, and signing **files** (`iconbase64`, `logobase64`, `signMacP12Base64`, …) in the JSON so a remote worker can recreate `workspace/branding/` and `workspace/signing/`. Apple **Developer ID** / Keychain identities are not files — they must already exist on the Mac worker. Passwords still travel in the JSON.

Workers need the updated `builder/config_gen.py` (restart DVForge there) so `POST /api/config` unpacks those blobs.

Workers are rated from job results. A new machine starts at 50%. Higher-rated idle workers of the same OS get unassigned jobs first. A worker with **zero successes after 2+ jobs**, or **5 failures in a row**, is skipped until you reset it:

```bash
curl -sS -X POST https://api.nas86.eu/worker/reset \
  -H 'Authorization: Bearer pick-a-secret' \
  -H 'Content-Type: application/json' \
  -d '{"name":"DESKTOP-MVN28Q7"}'
```

Pin a machine (skips rating; useful after a fix):

```bash
curl -sS -X POST \
  'https://api.nas86.eu/job?targets=windows-x86_64-exe&assign=DESKTOP-MVN28Q7' \
  -H 'Authorization: Bearer pick-a-secret' \
  -H 'Content-Type: application/json' \
  --data-binary @RustDesk.json
```

The submit form has a Worker dropdown (default: first available). Reset buttons are on `https://api.nas86.eu/status`.

Live stats (no job ids, no configs):

```bash
curl -sS https://api.nas86.eu/health
curl -sS https://api.nas86.eu/stats
```

Browser: `https://api.nas86.eu/status` — which workers are online, queue depth, recent builds. Workers appear after they POST `/claim` (within ~5s). Restart `queue.py` after updating it.

Curl still works:

```bash
curl -sS -X POST \
  'https://api.nas86.eu/job?targets=windows-x86_64-exe&version=1.4.9' \
  -H 'Authorization: Bearer pick-a-secret' \
  -H 'Content-Type: application/json' \
  --data-binary @RustDesk.json
```

If `creator.nas86.eu` already proxies DVForge `:8765`, anyone who can open that site can also `POST /api/build/start`. Prefer blocking `/api/build/` on that vhost (snippet in the nginx file) and letting `api.nas86.eu` be the only public job entry.
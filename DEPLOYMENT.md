# Deployment

## Local Docker (dev)

```bash
cp .env.example .env          # token + allowed user IDs + API_TOKEN
docker compose up -d --build
docker compose logs -f music-bot
```

- Builds from `./Dockerfile` (SpotiFLAC 5.0.6 + Node.js + pydoll lib, no
  Chromium).
- `.:/app` bind-mount: edit code and `docker compose restart` to apply.
- Music + SpotiFLAC config live in the mounted volumes
  (`~/Music`, `~/.spotiflac`) — downloads survive container rebuilds.
- Downloads go through SpotiFLAC's JS extensions, which need Node.js (baked
  into the image) and a signed `zarz-v2` session. Sessions live in
  `~/.spotiflac/signed_sessions/`; the bot refreshes them every 30 minutes.
  The gateway caps a session at **~24h**, so a browser machine must create a
  new one before the cap. `scripts/session_keeper.py` does that automatically
  every 15 minutes (see below). The bot itself never runs a browser.
- `config.json` `commandsFolder` (e.g. `esplor02_Music`) targets the Telegram file
  commands (`/mkplaylist`, `/fixmetadata`, `/synclyrics`, `/rmplaylist`) at that library.
- One container: `music-bot` runs the Telegram bot and, with `RUN_API=1`
  (set by compose), the HTTP API on port `8099` in a daemon thread. The
  standalone `python api.py` service remains supported.
- The API refuses to start without `API_TOKEN`. Put it behind LAN/Tailscale;
  never publish the port to the internet.
- Spotify search credentials are optional and managed from Telegram:
  `/spotify client <id> <secret>` or `/spotify token <token>`. The bot writes
  `~/.spotiflac/spotify.json`; both services mount `~/.spotiflac`, and the API
  re-reads the file on the next search (no restart). Without it, search uses
  SpotiFLAC's anonymous token.

## TrueNAS

```bash
docker-compose -f docker-compose.truenas.yml up -d
```

- Uses a **pinned** ghcr tag (default `:1.2.16`; override with
  `SPOTY_LOOP_TAG`), not `latest`.
- Volumes point at `/mnt/<pool>/navidrome/Music` (shared with Navidrome) and
  `/mnt/<pool>/VM/spotiflac` (SpotiFLAC config/credentials/extensions/sessions).
  The reference deployment uses pool `TB2`; the compose file defaults to it
  via `TRUENAS_POOL`.
- The TrueNAS app runs the container as `PUID=568` (`apps`) and `PGID=950`
  (`truenas_admin`), while the keeper connects over SSH as `truenas_admin`.
  `signed_sessions/` must therefore stay `0770 apps:truenas_admin`; the bot's
  `spotiflac_patch` now preserves that after SpotiFLAC's usual `0700` chmod.
  Keeper-copied session files are written `0660` so the container can read
  them; existing container-written files stay `0600` and the keeper only
  replaces them atomically through the group-writable directory.  If the
  directory is recreated with the wrong mode, fix it with TrueNAS's root API:
  `midclt call filesystem.setperm '{"path":"/mnt/TB2/VM/spotiflac/signed_sessions","mode":"770"}'`.
- After the first deploy, seed the sessions once (from a machine with a
  browser) and copy them to `/mnt/pool/VM/spotiflac/signed_sessions/`. The
  worker refreshes them every 30 minutes, but the gateway still hard-caps a
  session at ~24h. Install the workstation timer below so a new session is
  created before the cap; without it downloads stop after ~24h.

### Automatic session renewal (browser-host timer)

The bot has no browser, so a machine with Chromium must mint the new session.
`scripts/session_keeper.py` checks the NAS status every 15 minutes and re-seeds when a
required session (`qobuz-web`, `deezer`, `tidal-web`, `amazon`)
is expired, within 1h of expiry, at the gateway's 24h cap, or proactively every
3h.  The service timeout is 900s because the keeper may run four Turnstile
challenges in one pass.  The proactive seed matters: the gateway can demand a
fresh browser verification for downloads hours before the cap (observed after
~8h), and a failed verification clears the session and writes an
`.auth-backoff` pause.  The keeper also clears that pause after copying a new
session.  It writes the new session in a temporary directory, swaps it in
atomically, then copies it to the NAS atomically; a failed challenge leaves the
old session working.  The timer checks every 15 minutes; failed remote backoff
commands use `find` so the zsh shell on TrueNAS does not raise glob errors.
When the worker's 30-minute refresh confirms healthy sessions, queued items
deferred for gateway verification are released immediately.

On the workstation (repo checkout, `.venv`, `chrome-taste`/Chromium on PATH):

```bash
mkdir -p ~/.config/systemd/user
cp scripts/systemd/spoty-loop-sessions.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now spoty-loop-sessions.timer
systemctl --user list-timers spoty-loop-sessions.timer
```

Check `~/.spotiflac/session_keeper.log` for the decisions and copies. The
timer needs the workstation to be on at least once every ~24h; `Persistent=true`
runs a missed check on the next boot. `loginctl enable-linger "$USER"` keeps
the user timer running while you are not logged in.

For a one-off renewal:

```bash
.venv/bin/python scripts/seed_sessions.py --data-dir ~/.spotiflac \
  --extensions qobuz-web,deezer,tidal-web,amazon \
  --force --non-interactive
```

The old session stays valid until the new one is exchanged; the script only
replaces the file after a successful challenge.

On Hyprland the seeder forces Chromium through XWayland and installs a runtime
window rule that moves its `spoty-sessions` class to `special:spoty`; the
browser does not appear on the normal workspaces. If one provider's Turnstile
fails, the keeper still copies the providers that succeeded and retries only
the failed one on the next run; a partial seed whose failed provider still has
a valid session (>1h left) is logged as benign and does not raise an alert.

### First 5.x migration (one time)

The 5.x providers are JS extensions, so the volume needs both the current
extensions and a valid session:

```bash
# on the workstation, with the repo venv and a browser
.venv/bin/python scripts/seed_sessions.py --data-dir ~/.spotiflac

# copy the extension code + the active session files to the NAS
# (the session files are 0600; use sudo/root on both sides)
# required extensions: qobuz-web, deezer, tidal-web, amazon
sudo rsync -a ~/.spotiflac/extensions/ root@truenas:/mnt/TB2/VM/spotiflac/extensions/
sudo scp ~/.spotiflac/signed_sessions/zarz-v2-*.json \
  root@truenas:/mnt/TB2/VM/spotiflac/signed_sessions/
```

Only the active `zarz-v2-*.json` files matter; orphaned/expired ones are
harmless.  If the NAS IP is rejected by the gateway (unlikely: the refresh is
HMAC-signed with the session secret, not IP-bound), run the seed script against
a temporary container with Chromium on the NAS network — never add Chromium to
the bot image itself.

The bot pins the installed extensions (`sync_extensions=False`) because the
session file is keyed by the manifest's `appVersion`.  To update a provider,
copy a newer `extensions/` directory and re-seed if that `appVersion` changed;
do not rely on a runtime extension update.

After that, `session_refresh.py` keeps the sessions alive until the 24h cap,
the workstation timer renews them, and a plain
`docker compose -f docker-compose.truenas.yml pull && up -d` is enough for
later image builds.

Session checks and their errors are kept in
`~/.spotiflac/session_status.jsonl` (last check also in `session_status.json`);
the bot/worker log is `~/.spotiflac/spoty_loop.log`.  They are on the volume,
survive container updates and contain no session secrets.
- One container with `RUN_API=1`: the API runs in a daemon thread inside the
  bot process, so it shares the same `queue.db` and mounts. The standalone
  `python api.py` service remains supported if you prefer two processes.
- **TrueNAS `ix-app` single-container:** keep one container and simply add
  `RUN_API=1` to its environment. The app already uses host networking and a
  portal on `8099`, so no port mapping or second app is needed.
- If the app has a memory limit, leave headroom for the search subprocess
  (SpotiFLAC); 512 MB is safer than 256 MB.

## CI/CD

GitHub Actions on `main`:
- `pytest` (host or container) on push
- build + push an immutable `:sha-<commit>` tag on every merge to `main`
- build + push semver tags (`1.2.16`, `1.2`) and move `latest` only when a
  `v*.*.*` Git tag is pushed

Release:

```bash
git tag v1.2.16
git push origin v1.2.16
# docker-compose.truenas.yml already defaults to :1.2.16
```

The parent is stdlib-only, so the CI test job does not need the full SpotiFLAC
install for parent tests; subprocess tests need SpotiFLAC (installed via the
Dockerfile).

## Measuring idle RSS

```bash
docker compose up -d --build
sleep 30                                   # let the bot settle
docker stats --no-stream music-bot         # MEM USAGE
```

Current measurement (Python 3.14.10 base): **~36MiB** in the single container
with `RUN_API=1`, and ~40MiB on the host for the same code. The parent code is
unchanged stdlib-only; the SpotiFLAC 5.x deps live in the download subprocess
and are not resident at idle. The old ~89MiB single-process bot is still the
reference ceiling.

### Always-on keeper on cachyos.netbird.cloud

The reference keeper now runs on the always-on CachyOS host instead of the
desktop.  It is entirely user-space (no root):

```bash
# on cachyos, once
python3 -m venv ~/spoty-keeper/venv
~/spoty-keeper/venv/bin/pip install SpotiFLAC==5.0.6 pydoll-python==3.0.1 playwright
~/spoty-keeper/venv/bin/playwright install chromium
# copy scripts/seed_sessions.py, scripts/session_keeper.py and
# ~/.spotiflac/extensions from the repo/desktop
```

The systemd user units are installed under `~/.config/systemd/user/` with
`CHROME_PATH` pointing at Playwright's Chromium; the timer runs every 15 minutes and
`Persistent=true` catches a missed run after a reboot.  `loginctl
enable-linger espo` keeps it active without a login.  The keeper reads the NAS
`session_status.json`; it only starts a browser when a session is expired,
within 1h of expiry, or at the 24h cap.

The browser is real Chromium (Cloudflare rejects headless) but runs through
XWayland on the `special:spoty` Hyprland workspace, so it never appears on the
normal workspaces.  If the host may boot without a graphical login, install
`xorg-server-xvfb` and run the keeper under `xvfb-run -a` instead; that removes
the dependency on Hyprland entirely.

A separate one-shot Docker keeper (Chromium + Xvfb, sharing the SpotiFLAC
volume) was tested: the gateway's Turnstile fails in-container, even with the
window kept visible.  Docker alone cannot mint a session with the current
solver; the keeper must run on a real desktop compositor.  The reference host
is cachyos; keep the bot image Chromium-free.

### Notifications

The bot sends final results, real failures, Spotify rate-limit pauses and
session problems.  Routine requeues and gateway verification pauses are
deliberately silent.  `send_message` retries transient failures and then
stores the message in `~/.spotiflac/notifications.db`; `bot.py` retries the
outbox every 30s, so a Telegram connection reset or restart does not lose the
final result.  The cachyos keeper publishes `keeper_status.json` on the same
volume; a failed renewal counts only when the provider's existing session is
missing, expired, capped, or within 1h of expiry.  The bot sends a Telegram
alert after two consecutive such failures, but also re-checks
`session_status.json` and stays silent while every required session is still
active with more than 1h left.

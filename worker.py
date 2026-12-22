"""Background queue processor: spawns download_job.py subprocesses.

The parent never imports SpotiFLAC — each job runs in its own short-lived
subprocess whose RSS is reclaimed on exit. The worker streams the job's
JSON-lines (progress/failure/result), applies the stall watchdog via
`proc.kill()`, and updates the queue + notifies the user.
"""

import asyncio
import json
import logging
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from config import (
    DEFAULT_SERVICES,
    JOB_SCRIPT,
    MAX_PARALLEL_JOBS,
    MAX_QUEUE_RETRIES,
    MAX_TRACK_RETRIES,
    MAX_DOWNLOAD_TIMEOUT,
    MAX_QUEUE_AGE,
    STALL_TIMEOUT,
    RETRY_BACKOFF_BASE,
    MAX_RETRY_BACKOFF,
    SPOTIFY_BLOCKED_ERROR,
    SPOTIFY_BLOCK_PAUSE,
    SESSION_REFRESH_INTERVAL,
    SESSION_REFRESH_SCRIPT,
    WORKER_IDLE_POLL_MAX,
    data_dir,
    esc,
    file_log_path,
)
from queue_manager import QueueManager
from library import user_cfg, user_folder_name


def item_age(item: dict, now: datetime | None = None) -> float:
    """Age in seconds since `created_at`; 0 if the timestamp is unparseable."""
    if now is None:
        now = datetime.now(timezone.utc)
    try:
        created = datetime.fromisoformat(item["created_at"])
        return (now - created).total_seconds()
    except (ValueError, TypeError, KeyError):
        return 0


def is_expired(item: dict, now: datetime | None = None) -> bool:
    """True when an item is past the queue age or retry limit."""
    return item_age(item, now) > MAX_QUEUE_AGE or item.get("retries", 0) >= MAX_QUEUE_RETRIES


def backoff_delay(retries: int, floor: int = 0) -> int:
    """Exponential backoff in seconds, capped at MAX_RETRY_BACKOFF."""
    return max(floor, min(MAX_RETRY_BACKOFF, RETRY_BACKOFF_BASE * (2 ** retries)))


# Errors that will not change on retry: the track is not in any configured
# provider, or the input itself is invalid. Retrying these 15 times just
# floods the queue and Telegram.
_PERMANENT_ERROR_MARKERS = (
    "no matching track",
    "track not found",
    "no results found",
    "not available",
    "unavailable",
    "not a playlist",
    "invalid spotify",
)

# A single provider can report a permanent-looking reason (e.g. Amazon
# "not available") while another provider only failed because the signed
# session was paused. The combined error must stay retryable in that case.
_TRANSIENT_ERROR_MARKERS = (
    "verification paused",
    "auth_failed",
    "unauthorized",
    "forbidden",
    "rate limit",
    "429",
    "timeout",
    "timed out",
    "connection",
    "temporary",
    "try again",
    "502",
    "503",
    "504",
)


def is_permanent_failure(error: str | None) -> bool:
    """True when retrying the same track cannot plausibly succeed."""
    if not error:
        return False
    text = str(error).lower()
    if any(marker in text for marker in _TRANSIENT_ERROR_MARKERS):
        return False
    return any(marker in text for marker in _PERMANENT_ERROR_MARKERS)


def verification_pause_seconds(error: str | None) -> int | None:
    """The gateway's requested wait, if this is a verification pause.

    SpotiFLAC reports e.g. ``verification paused after a failed attempt —
    next try in 2 h 15 min``.  Retrying before that (as the worker used to do)
    only extends the pause and eventually makes the track look permanently
    failed.
    """
    if not error or "verification paused" not in str(error).lower():
        return None
    best = 0
    for segment in re.findall(
        r"next try in\s+([^;]+)", str(error), flags=re.IGNORECASE
    ):
        total = 0
        for value, unit in re.findall(
            r"(\d+)\s*(h|hour|m|min|s|sec)", segment, flags=re.IGNORECASE
        ):
            amount = int(value)
            unit = unit.lower()
            if unit.startswith("h"):
                total += amount * 3600
            elif unit.startswith("m"):
                total += amount * 60
            else:
                total += amount
        best = max(best, total)
    return best or 3600


def _parse_session_time(value) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _sessions_at_risk(status: dict, now: datetime | None = None) -> bool:
    """True when a required session is missing, expired, capped or <1h left."""
    required = [str(item) for item in (status.get("required") or [])]
    if not required:
        return True
    results = {
        str(item.get("name")): item
        for item in (status.get("results") or [])
        if isinstance(item, dict)
    }
    if now is None:
        now = datetime.now(timezone.utc)
    for name in required:
        item = results.get(name)
        if not item or item.get("state") != "active" or item.get("capped"):
            return True
        expires = _parse_session_time(item.get("expires_at"))
        if expires is None:
            return True
        refresh = _parse_session_time(item.get("refresh_after"))
        if refresh is not None and (refresh - expires).total_seconds() >= -60:
            return True
        if (expires - now).total_seconds() <= 3600:
            return True
    return False


def keeper_alert(status: dict, session_status: dict | None = None) -> str | None:
    """Telegram alert when the keeper has failed twice and a session is at risk."""
    try:
        failures = int(status.get("consecutive_failures") or 0)
    except (TypeError, ValueError):
        return None
    if failures < 2:
        return None
    if session_status is not None and not _sessions_at_risk(session_status):
        return None
    providers = [str(item) for item in (status.get("providers") or [])]
    error = str(status.get("last_error") or "")[:300]
    lines = [
        "⚠️ <b>Session keeper is failing</b>",
        f"  Renewal failed {failures} times in a row"
        + (": <code>" + esc(", ".join(providers)) + "</code>" if providers else ""),
    ]
    if error:
        lines.append("  " + esc(error))
    lines.append(
        "  Downloads may stop when the current session expires; check "
        "<code>session_keeper.log</code> on cachyos."
    )
    return "\n".join(lines)


def _session_summary(raw: bytes) -> dict:
    """The last JSON object session_refresh.py printed on stdout."""
    for line in reversed((raw or b"").decode("utf-8", errors="replace").splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            return json.loads(line)
        except ValueError:
            continue
    return {}


def session_alert(summary: dict) -> str | None:
    """Turn a session_refresh.py summary into an actionable Telegram message.

    Distinguishes a missing extension from an expired session and from a
    transient refresh error; None means the required sessions are healthy.
    """
    failed = [str(item) for item in (summary.get("required_failed") or [])]
    if not failed:
        return None
    results = {
        str(item.get("name")): item
        for item in (summary.get("results") or [])
        if isinstance(item, dict)
    }
    missing = [
        name for name in failed
        if results.get(name, {}).get("state") == "not-installed"
    ]
    expired = [
        name for name in failed
        if results.get(name, {}).get("state") in ("expired", "no-session")
    ]
    other = [name for name in failed if name not in missing and name not in expired]

    lines = ["⚠️ <b>Download sessions need attention</b>"]
    if missing:
        lines.append(
            "  Missing extension: "
            + ", ".join(f"<code>{esc(name)}</code>" for name in missing)
        )
        lines.append("  Copy <code>~/.spotiflac/extensions/</code> to the server volume.")
    if expired:
        lines.append(
            "  Expired session: "
            + ", ".join(f"<code>{esc(name)}</code>" for name in expired)
        )
        lines.append(
            "  The gateway's 24h cap was reached. The session keeper should "
            "renew it automatically; if it does not, check "
            "<code>session_keeper.log</code> on the workstation."
        )
    if other:
        lines.append(
            "  Refresh error: "
            + ", ".join(f"<code>{esc(name)}</code>" for name in other)
        )
        lines.append("  Check <code>spoty_loop.log</code>.")
    return "\n".join(lines)


@dataclass(frozen=True)
class FailureDecision:
    """Outcome for a failed item: action + detail (error, count, or delay)."""

    action: str  # "fail" | "done" | "requeue"
    detail: object = None


def decide_failure(item: dict, result: dict, gave_up_titles: set[str], *, now: datetime | None = None) -> FailureDecision:
    """Pure decision logic for failed downloads (works on a DownloadResult dict
    from the subprocess's `result` event). Checks, in order:
    1. age > MAX_QUEUE_AGE            -> fail ("Timed out in queue")
    2. retries >= MAX_QUEUE_RETRIES    -> fail ("Max retries exceeded")
    3. no still-trying failures        -> done with partial result (gave-up count)
    4. otherwise                       -> requeue with exponential backoff delay
    """
    if now is None:
        now = datetime.now(timezone.utc)

    if is_expired(item, now):
        reason = "Timed out in queue (>24h)" if item_age(item, now) > MAX_QUEUE_AGE else "Max retries exceeded"
        return FailureDecision("fail", reason)

    still_trying = [
        title for _tid, title, _err in result.get("failed_tracks", [])
        if title not in gave_up_titles
    ]
    if not still_trying:
        return FailureDecision("done", len(gave_up_titles))

    return FailureDecision("requeue", backoff_delay(item.get("retries", 0)))


def _result_summary(result: dict) -> str:
    parts = []
    if result.get("ok"):
        parts.append(f"✅ {result['ok']} ok")
    if result.get("skipped"):
        parts.append(f"⏭ {result['skipped']} skipped")
    if result.get("failed"):
        parts.append(f"❌ {result['failed']} failed")
    providers = result.get("providers") or {}
    if providers:
        prov = " · ".join(f"{k} {v}" for k, v in sorted(providers.items()))
        parts.append(f"🧪 {prov}")
    return " | ".join(parts)


def _done_message(display: str, result: dict, given_up: int) -> str:
    parts = [_result_summary(result)]
    if given_up:
        parts.append(f"❌ {given_up} given up")
    msg = f"✅ <b>{esc(display)}</b>\n  {' | '.join(parts)}"
    titles: list[str] = []
    for _track_id, title, _error in result.get("failed_tracks", []):
        if title and title not in titles:
            titles.append(title)
    if titles:
        msg += "\n  " + "\n  ".join(f"❌ {esc(t)}" for t in titles[:3])
        if len(titles) > 3:
            msg += f"\n  … +{len(titles) - 3} other failed"
    elif given_up:
        # Not every give-up is the retry limit: a permanent provider failure
        # gives up on the first attempt, so do not claim a specific count.
        msg += "\n  🧊 Tracks gave up"
    return msg


async def stream_job(
    spec: dict,
    *,
    logger: logging.Logger,
    on_event,
    stall_timeout: float,
    deadline: float | None = None,
) -> tuple[dict | None, str | None]:
    """Spawn download_job.py, write `spec` to its stdin, stream its JSON-lines.

    Every event except `result` is passed to `on_event(event)`. The child is
    always killed and reaped on exit (stall, deadline, cancellation, a broken
    stdin, or an `on_event` exception). `result` is the final protocol line,
    so there is nothing left to wait for; killing it reclaims its RSS.

    Returns (result, reason): reason is None iff a result event arrived;
    otherwise 'stall', 'timeout', or 'crash' (exit without a result).
    """
    # Command results can be large (one `details` line per file); the default
    # 64 KiB StreamReader limit raises LimitOverrunError on a big library.
    # 64 MiB comfortably covers tens of thousands of tracks.
    proc = await asyncio.create_subprocess_exec(
        sys.executable, JOB_SCRIPT,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        limit=64 * 1024 * 1024,
    )
    # Keep the tail of stderr so an import/startup crash is diagnosable; the
    # old DEVNULL hid the traceback and produced an endless silent requeue.
    stderr_tail = bytearray()
    stderr_limit = 8192

    async def _drain_stderr() -> None:
        try:
            while True:
                chunk = await proc.stderr.read(4096)
                if not chunk:
                    break
                stderr_tail.extend(chunk)
                if len(stderr_tail) > stderr_limit:
                    del stderr_tail[:-stderr_limit]
        except (asyncio.CancelledError, Exception):
            pass

    stderr_task = asyncio.create_task(_drain_stderr())
    result = None
    reason = None
    last_event = time.monotonic()
    try:
        try:
            proc.stdin.write((json.dumps(spec) + "\n").encode())
            await proc.stdin.drain()
            proc.stdin.close()
        except OSError:
            # The child died before reading its spec (e.g. import error).
            reason = "crash"

        while result is None and reason is None:
            remaining = max(0.0, deadline - time.monotonic()) if deadline is not None else stall_timeout
            wait = min(stall_timeout, remaining)
            if wait <= 0:
                reason = "timeout"
                break
            try:
                line = await asyncio.wait_for(proc.stdout.readline(), timeout=wait)
            except asyncio.TimeoutError:
                reason = "stall" if time.monotonic() - last_event >= stall_timeout else "timeout"
                break
            except ValueError as exc:
                # StreamReader raises LimitOverrunError (a ValueError) when a
                # single protocol line exceeds the configured limit.
                logger.error("Job emitted an over-long protocol line: %s", exc)
                reason = "crash"
                break
            if not line:
                break  # EOF
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                logger.warning("Bad line from job subprocess: %r", line[:200])
                continue
            last_event = time.monotonic()
            if event.get("event") == "result":
                result = event.get("result") or {}
            else:
                await on_event(event)
    finally:
        # Every exit path must kill and reap the child: a result is the final
        # protocol line, and on_event() failures (DB/Telegram) used to leave
        # the subprocess running with no reader.
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except asyncio.TimeoutError:
            logger.warning("Job subprocess still alive 5s after SIGKILL")
        try:
            await asyncio.wait_for(stderr_task, timeout=2)
        except asyncio.TimeoutError:
            stderr_task.cancel()
        except asyncio.CancelledError:
            pass

    if result is None and reason is None:
        reason = "crash"
    if result is None and reason == "crash":
        detail = stderr_tail.decode("utf-8", errors="replace").strip()
        logger.warning(
            "Job subprocess exited without a result (rc=%s): %s",
            proc.returncode,
            detail[-2000:] if detail else "(no stderr)",
        )
    return result, reason


class Worker:
    def __init__(
        self,
        queue: QueueManager,
        notify,
        chat_id: int,
        cfg: dict,
        logger: logging.Logger,
        wake_event: asyncio.Event,
        max_parallel: int = MAX_PARALLEL_JOBS,
    ):
        self._queue = queue
        self._notify = notify
        self._chat_id = chat_id
        self._cfg = cfg
        self._logger = logger
        self._wake_event = wake_event
        self._poll = 5
        self._sem = asyncio.Semaphore(max_parallel)
        self._max_parallel = max_parallel
        self._shutdown = False
        self._tasks: set[asyncio.Task] = set()
        self._paused_until = 0.0  # monotonic; set when Spotify blocks us
        self._session_warned = False
        self._cap_warned = False
        self._keeper_warned = False

    async def run(self):
        self._logger.info("Worker started (max_parallel=%d)", self._max_parallel)
        self._tasks.add(asyncio.create_task(self._session_keeper()))
        while not self._shutdown:
            paused = self._paused_until - time.monotonic()
            if paused > 0:
                await self._sleep_or_wake(paused)
                continue
            slot = False
            try:
                await self._sem.acquire()
                slot = True
                item = await asyncio.to_thread(self._queue.dequeue)
                if item:
                    self._poll = 5
                    asyncio.create_task(self._run_with_sem(item))
                    slot = False
                else:
                    next_retry = await asyncio.to_thread(self._queue.get_next_retry_at)
                    if next_retry:
                        remaining = (next_retry - datetime.now(timezone.utc)).total_seconds()
                        self._poll = max(5, min(WORKER_IDLE_POLL_MAX, remaining))
                    else:
                        self._poll = min(WORKER_IDLE_POLL_MAX, self._poll * 2)
            except Exception as e:
                self._logger.error("Worker error: %s", e)
                self._poll = min(WORKER_IDLE_POLL_MAX, self._poll * 2)
            finally:
                if slot:
                    self._sem.release()

            await self._sleep_or_wake(self._poll)

    async def _sleep_or_wake(self, timeout: float) -> None:
        try:
            await asyncio.wait_for(self._wake_event.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            pass
        else:
            self._wake_event.clear()

    def _pause_for_spotify_block(self) -> None:
        """Stop dequeuing for SPOTIFY_BLOCK_PAUSE: retrying while Spotify
        rate-limits our IP only extends the block."""
        self._paused_until = time.monotonic() + SPOTIFY_BLOCK_PAUSE
        self._logger.warning(
            "Spotify blocked us (406/429) — pausing queue for %ds", SPOTIFY_BLOCK_PAUSE,
        )

    async def _run_with_sem(self, item: dict):
        task = asyncio.current_task()
        self._tasks.add(task)
        try:
            await self._process(item)
        finally:
            self._tasks.discard(task)
            self._sem.release()
            self._wake_event.set()

    async def shutdown(self):
        if self._shutdown:
            return
        self._shutdown = True
        self._wake_event.set()
        for t in list(self._tasks):
            t.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _item_cfg(self, item: dict) -> dict:
        """Per-item cfg: a library profile or the user's folder, plus quality.

        A `profile` (the Navidrome username sent by Laila) selects its own
        `{profile}_Music` folder and wins over the Telegram user folder. An
        item `quality` wins over the user's stored quality. Legacy items keep
        the existing base-cfg fallback.
        """
        cfg = self._cfg
        profile = str(item.get("profile") or "").strip()
        quality = str(item.get("quality") or "").strip()
        uid = item.get("user")
        if profile:
            cfg = user_cfg(self._cfg, user_folder_name(profile))
        elif uid:
            row = await asyncio.to_thread(self._queue.get_user, uid)
            if row:
                cfg = user_cfg(self._cfg, row["folder"])
                if not quality:
                    quality = row.get("quality") or ""
        if quality:
            cfg = {**cfg, "quality": quality}
        return cfg

    @staticmethod
    def _item_chat(item: dict) -> int | None:
        return item.get("user") or None

    async def _safe_notify(self, text: str, chat: int | None) -> None:
        """Notify the item's owner (or default chat). A failed send must never
        affect the item's DB status or crash the worker — log and move on."""
        try:
            await self._notify(text, chat or self._chat_id)
        except Exception as e:
            self._logger.warning("Failed to send notification: %s", e)

    async def _session_keeper(self) -> None:
        """Keep the SpotiFLAC signed sessions alive while the bot is idle.

        Sessions last ~5h and are refreshed 2h before expiry. The download
        path refreshes them too, but only when a download happens; this task
        covers long idle periods. It runs in a subprocess so the parent never
        imports SpotiFLAC, and it never opens a browser.
        """
        while not self._shutdown:
            await self._refresh_sessions()
            await self._check_keeper_status()
            await asyncio.sleep(SESSION_REFRESH_INTERVAL)

    async def _check_keeper_status(self) -> None:
        """Relay the browser keeper's consecutive failures to Telegram."""
        path = data_dir() / "keeper_status.json"
        try:
            status = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self._keeper_warned = False
            return
        session_status = None
        try:
            loaded = json.loads(
                (data_dir() / "session_status.json").read_text(encoding="utf-8")
            )
            if isinstance(loaded, dict):
                session_status = loaded
        except (OSError, ValueError):
            pass
        alert = keeper_alert(status, session_status)
        if not alert:
            self._keeper_warned = False
            return
        if self._keeper_warned:
            return
        self._keeper_warned = True
        self._logger.warning("Session keeper failing: %s", status)
        await self._safe_notify(alert, self._chat_id)

    def _session_extension_names(self) -> tuple[str, str]:
        """Map the configured services to extension ids + the required ones."""
        aliases = {
            "qobuz": "qobuz-web",
            "tidal": "tidal-web",
        }
        names: list[str] = []
        for service in self._cfg.get("services") or DEFAULT_SERVICES:
            raw = str(service).lower().removeprefix("ext:")
            name = aliases.get(raw, raw)
            if name and name not in names:
                names.append(name)
        # Every configured provider is part of the fallback chain, so all of
        # their signed sessions must be active (the keeper renews them too).
        return ",".join(names), ",".join(names)

    async def _refresh_sessions(self) -> None:
        extensions, required = self._session_extension_names()
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                SESSION_REFRESH_SCRIPT,
                "--extensions", extensions,
                "--required", required,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except Exception as exc:  # noqa: BLE001 - keeper must never crash the worker
            self._logger.warning("Could not start session refresh: %s", exc)
            return

        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=120)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            self._logger.warning("Session refresh timed out")
            return
        except asyncio.CancelledError:
            proc.kill()
            await proc.wait()
            raise

        summary = _session_summary(out)
        if proc.returncode == 0:
            capped = [
                str(item.get("name"))
                for item in (summary.get("results") or [])
                if isinstance(item, dict) and item.get("capped")
            ]
            if capped:
                if not self._cap_warned:
                    self._cap_warned = True
                    self._logger.warning(
                        "Sessions at the gateway 24h cap (session keeper should "
                        "re-seed): %s",
                        ", ".join(capped),
                    )
            else:
                self._cap_warned = False
            if self._session_warned:
                self._logger.info("Signed sessions are healthy again")
            self._session_warned = False
            released = await asyncio.to_thread(self._queue.release_deferred)
            if released:
                self._logger.info(
                    "Released %d item(s) deferred for session verification",
                    released,
                )
                self._wake_event.set()
            return

        detail = (err or out or b"").decode("utf-8", errors="replace").strip()
        self._logger.warning(
            "Session refresh failed (rc=%s): %s", proc.returncode, detail[-800:]
        )
        if not self._session_warned:
            self._session_warned = True
            alert = session_alert(summary) or (
                "⚠️ <b>Signed-session refresh failed</b>\n"
                "  Check <code>spoty_loop.log</code>."
            )
            await self._safe_notify(alert, self._chat_id)

    async def _process(self, item: dict):
        self._logger.info("Processing #%d: %s", item["id"], item["query"])
        chat = self._item_chat(item)
        try:
            cfg = await self._item_cfg(item)
            skip_titles = await asyncio.to_thread(
                self._queue.get_give_up_titles, item["id"], MAX_TRACK_RETRIES,
            )
            if skip_titles:
                self._logger.info(
                    "#%d: skipping %d given-up tracks",
                    item["id"], len(skip_titles),
                )

            outcome = await self._run_job(item, skip_titles, cfg, chat)
            if outcome is None:
                return  # timed out / stalled — handled by _run_job
            result, display = outcome
            if result.get("failed") == 0:
                await self._mark_done_and_notify(
                    item,
                    display,
                    result,
                    len(result.get("gave_up_tracks", [])),
                    chat,
                )
            else:
                await self._handle_failure(item, display, result, chat)

        except Exception as e:
            self._logger.exception("Failed #%d: %s", item["id"], e)
            await asyncio.to_thread(self._queue.mark_failed, item["id"], str(e))
            await self._safe_notify(
                f"❌ <b>Failed #{item['id']}</b>\n  <code>{esc(item['query'])}</code>\n  Internal error — check logs",
                chat,
            )

    async def _run_job(self, item: dict, skip_titles: set[str], cfg: dict, chat: int | None):
        """Run one download via stream_job (shared IPC loop) and translate its
        events into queue updates.

        Returns (result_dict, display) or None when killed/crashed. A killed
        child's RSS is reclaimed — no leaked straggler threads by construction."""
        display = item["query"]
        verification_pause = 0

        async def on_event(event: dict):
            nonlocal display, verification_pause
            kind = event.get("event")
            if kind == "progress":
                status = f"{event.get('done', 0)}/{event.get('total', 0)} · Now: {event.get('title', '')}"
                if event.get("provider"):
                    status += f" · via {event['provider']}"
                await asyncio.to_thread(self._queue.set_progress, item["id"], status)
            elif kind == "failure":
                error = event.get("error")
                pause = verification_pause_seconds(error)
                if pause is not None:
                    # Not a track failure: the gateway paused the whole
                    # provider until a browser verification.  Do not feed the
                    # give-up counter; let _handle_failure defer the item.
                    verification_pause = max(verification_pause, pause)
                    self._logger.warning(
                        "#%d: gateway verification pause: %s",
                        item["id"], error,
                    )
                    return
                await asyncio.to_thread(
                    self._queue.log_failed_track,
                    item["id"],
                    event.get("title", ""),
                    error,
                    event.get("track_id"),
                    is_permanent_failure(error),
                )
            elif kind == "resolved":
                display = event.get("display") or display

        spec = {
            "id": item["id"],
            "type": item["input_type"],
            "cfg": cfg,
            "skip_titles": sorted(skip_titles),
            "want_m3u8": item["input_type"] == "link",
            "log_path": file_log_path(self._logger),
        }
        if item["input_type"] == "search":
            spec["query"] = item["query"]
        else:
            spec["url"] = item["query"]

        result, reason = await stream_job(
            spec,
            logger=self._logger,
            on_event=on_event,
            stall_timeout=cfg.get("stall_timeout", STALL_TIMEOUT),
            deadline=time.monotonic() + cfg.get("max_download_timeout", MAX_DOWNLOAD_TIMEOUT),
        )
        if verification_pause and isinstance(result, dict):
            result["verification_pause"] = verification_pause

        if reason in ("stall", "timeout"):
            return await self._kill_timeout(item, display, chat, reason)
        if reason == "crash":
            # A crash is transient (OOM/SIGKILL): retry it like any other
            # failure instead of marking it permanently failed.  The old code
            # said "will retry" but never requeued.
            decision = decide_failure(
                item,
                {"failed_tracks": [(item.get("id"), display, "crash")]},
                set(),
            )
            if decision.action == "requeue":
                delay = decision.detail
                await asyncio.to_thread(self._queue.requeue, item["id"], delay)
                when = f"retry in {delay}s" if delay > 0 else "retrying now"
                self._logger.info(
                    "#%d: subprocess crashed; re-queued (retry %d/%d, %s)",
                    item["id"], item.get("retries", 0) + 1,
                    MAX_QUEUE_RETRIES, when,
                )
                await self._safe_notify(
                    f"🔄 <b>{esc(display)}</b>\n  💥 Download subprocess crashed — {when}",
                    chat,
                )
            else:
                await asyncio.to_thread(
                    self._queue.mark_failed, item["id"], "subprocess crashed",
                )
                await self._safe_notify(
                    f"❌ <b>{esc(display)}</b>\n  💥 Download subprocess crashed — gave up",
                    chat,
                )
            return None
        return result, display

    async def _kill_timeout(self, item: dict, display: str, chat: int | None, reason: str):
        self._logger.warning("#%d: %s — killing subprocess", item["id"], reason)
        detail = "stalled (no progress for a long time)" if reason == "stall" else "download timed out"
        await asyncio.to_thread(self._queue.mark_failed, item["id"], detail)
        await self._safe_notify(
            f"❌ <b>{esc(display)}</b>\n  ⏰ {detail} — failed, next item in queue",
            chat,
        )
        return None

    async def _mark_done_and_notify(self, item: dict, display: str, result: dict, given_up: int, chat: int | None):
        await asyncio.to_thread(
            self._queue.mark_done,
            item["id"],
            result.get("ok", 0),
            result.get("skipped", 0),
            given_up,
        )
        await self._safe_notify(_done_message(display, result, given_up), chat)

    async def _handle_failure(self, item: dict, display: str, result: dict, chat: int | None):
        pause = int(result.get("verification_pause") or 0)
        if pause:
            # Wait for the gateway's pause (capped so the keeper's next seed
            # can clear it), without consuming a queue/track retry.  Do not
            # notify: this is routine session maintenance, not a user error.
            delay = max(60, min(pause, 3600))
            await asyncio.to_thread(self._queue.defer, item["id"], delay)
            self._logger.info(
                "#%d: deferred for %ds pending session verification",
                item["id"], delay,
            )
            return

        gave_up = await asyncio.to_thread(
            self._queue.get_give_up_titles, item["id"], MAX_TRACK_RETRIES,
        )
        decision = decide_failure(item, result, gave_up)
        retries = item.get("retries", 0)
        blocked = any(
            len(t) > 2 and t[2] == SPOTIFY_BLOCKED_ERROR
            for t in result.get("failed_tracks", [])
        )
        if blocked:
            self._pause_for_spotify_block()

        if decision.action == "fail":
            await asyncio.to_thread(self._queue.mark_failed, item["id"], decision.detail)
            if decision.detail.startswith("Timed out"):
                msg = f"❌ <b>{esc(display)}</b>\n  ⏰ In queue over 24h — gave up"
            else:
                msg = f"❌ <b>{esc(display)}</b>\n  ❌ Failed after {MAX_QUEUE_RETRIES} retries"
            details = []
            for _track_id, title, error in result.get("failed_tracks", [])[:3]:
                details.append(
                    f"  ❌ {esc(title)}: {esc(str(error)[:160])}"
                )
            if details:
                msg += "\n" + "\n".join(details)
            await self._safe_notify(msg, chat)
            return

        if decision.action == "done":
            await self._mark_done_and_notify(item, display, result, decision.detail, chat)
            return

        delay = max(decision.detail, SPOTIFY_BLOCK_PAUSE) if blocked else decision.detail
        await asyncio.to_thread(self._queue.requeue, item["id"], delay)
        when = f"retry in {delay}s" if delay > 0 else "retrying now"
        self._logger.info(
            "#%d: re-queued (retry %d/%d, %s)",
            item["id"], retries + 1, MAX_QUEUE_RETRIES, when,
        )
        if blocked:
            # Rate limits are actionable; routine requeues are not.
            msg = (
                f"🛑 <b>{esc(display)}</b>\n  {_result_summary(result)}\n"
                f"  Spotify is rate-limiting us — queue paused for "
                f"{SPOTIFY_BLOCK_PAUSE // 60} min"
            )
            await self._safe_notify(msg, chat)
#!/usr/bin/env python3
"""Renew the signed sessions before the gateway's 24h cap and copy them to NAS.

Run this on a browser host (the reference is cachyos.netbird.cloud, with
Playwright Chromium), not in the bot container.  The bot only refreshes; it
cannot create a session without a browser.  This keeper checks the bot's persisted `session_status.json` and
re-seeds when a required session is expired, near expiry, at the gateway's cap
(`refresh_after == expires_at`), when the gateway has paused verification, or
proactively every 3h.  The gateway can demand a fresh browser verification for
downloads as little as ~3.5h after a seed, well before the 24h cap; the
proactive seed keeps the bot ahead of it.  The new files are swapped in atomically, copied to the NAS with the same
atomic write, and the gateway's auth-backoff file is cleared.

Install the systemd user timer from `scripts/systemd/` (see DEPLOYMENT.md).
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SEED = ROOT / "scripts" / "seed_sessions.py"
DATA = Path.home() / ".spotiflac"
LOG = DATA / "session_keeper.log"
LOCK = DATA / "session_keeper.lock"
STATE = DATA / "keeper_state.json"
DEFAULT_NAS = "truenas"
DEFAULT_DEST = "/mnt/TB2/VM/spotiflac/signed_sessions"
REQUIRED = ("qobuz-web", "deezer", "tidal-web", "amazon")
NEAR_EXPIRY_S = 3600
CAP_TOLERANCE_S = 60
# The gateway can demand a fresh browser verification for downloads long
# before the session's 24h cap (observed after ~3.5h on 2026-12-20).  Re-seed
# proactively so the bot never reaches that state.
PROACTIVE_SEED_S = 3 * 3600
BACKOFF_DIR = "/mnt/TB2/VM/spotiflac/signed_sessions"
BACKOFF_NAME = ".zarz-v2-*.auth-backoff.json"


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(message: str) -> None:
    line = f"{_stamp()} {message}"
    print(line, flush=True)
    try:
        DATA.mkdir(parents=True, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass


def _parse(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _read_nas_status(nas: str) -> dict:
    result = subprocess.run(
        ["ssh", nas, "cat /mnt/TB2/VM/spotiflac/session_status.json"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"cannot read NAS session status: {result.stderr.strip()[:300]}"
        )
    return json.loads(result.stdout)


def _last_seed_time() -> datetime | None:
    """mtime of the newest local gateway session file (when we last seeded)."""
    from SpotiFLAC.core.signed_session_status import list_signed_sessions

    rows = list_signed_sessions(
        directory=DATA / "signed_sessions",
        ext_dir=DATA / "extensions",
    )
    times: list[float] = []
    for row in rows:
        if row.get("kind") != "gateway":
            continue
        if not set(row.get("extensions") or []) & set(REQUIRED):
            continue
        path = DATA / "signed_sessions" / f"{row['key']}.json"
        try:
            times.append(path.stat().st_mtime)
        except OSError:
            pass
    if not times:
        return None
    return datetime.fromtimestamp(max(times), timezone.utc)


def _nas_backoff_remaining(nas: str) -> float:
    """Seconds left on the gateway's authentication pause, or 0."""
    # Pass one shell command string: OpenSSH joins argv with spaces, so
    # ["ssh", nas, "sh", "-c", script] would run `sh -c for` and silently fail.
    # `find` avoids remote-shell globs (truenas uses zsh, which errors when a
    # glob matches nothing).
    command = (
        f"find {BACKOFF_DIR} -maxdepth 1 -type f -name '{BACKOFF_NAME}' "
        "-exec cat {} \\; -exec echo \\;"
    )
    result = subprocess.run(
        ["ssh", nas, command],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if result.returncode != 0:
        return 0.0
    now = datetime.now(timezone.utc).timestamp()
    remaining = 0.0
    for line in result.stdout.splitlines():
        try:
            data = json.loads(line)
            remaining = max(remaining, float(data.get("not_before") or 0) - now)
        except (ValueError, TypeError):
            continue
    return max(0.0, remaining)


def _clear_backoff(nas: str) -> None:
    result = subprocess.run(
        [
            "ssh",
            nas,
            f"find {BACKOFF_DIR} -maxdepth 1 -type f -name '{BACKOFF_NAME}' -delete",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if result.returncode != 0:
        log(f"could not clear gateway auth backoff: {result.stderr.strip()[:300]}")


def _read_state() -> dict:
    try:
        data = json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_state(state: dict) -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, STATE)


def _record_failure(providers: list[str], error: str) -> dict:
    state = _read_state()
    failures = int(state.get("consecutive_failures") or 0) + 1
    state = {
        "consecutive_failures": failures,
        "providers": sorted({str(item) for item in providers}),
        "last_error": str(error)[:500],
        "at": datetime.now(timezone.utc).isoformat(),
    }
    _write_state(state)
    return state


def _record_success() -> dict:
    state = {
        "consecutive_failures": 0,
        "providers": [],
        "last_error": "",
        "at": datetime.now(timezone.utc).isoformat(),
    }
    _write_state(state)
    return state


def _publish_status(nas: str, dest: str, state: dict) -> None:
    """Write keeper_status.json on the NAS for the bot's Telegram alert."""
    target = str(Path(dest).parent / "keeper_status.json")
    payload = json.dumps(state, indent=2)
    try:
        result = subprocess.run(
            [
                "ssh", nas,
                f"cat > {target}.tmp && chmod 644 {target}.tmp && "
                f"mv {target}.tmp {target}",
            ],
            input=payload,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if result.returncode != 0:
            log(
                "could not publish keeper_status.json: "
                + (result.stderr or "").strip()[:300]
            )
    except Exception as exc:  # noqa: BLE001 - alert publication is best effort
        log(f"could not publish keeper_status.json: {exc}")


def _reseed_names(status: dict) -> tuple[list[str], list[str]]:
    now = datetime.now(timezone.utc)
    results = {
        str(item.get("name")): item
        for item in (status.get("results") or [])
        if isinstance(item, dict)
    }
    names: list[str] = []
    reasons: list[str] = []
    for name in REQUIRED:
        item = results.get(name)
        reason = ""
        if not item or item.get("state") != "active":
            reason = f"{name}: {item.get('state') if item else 'missing'}"
        elif item.get("capped"):
            reason = f"{name}: 24h cap"
        else:
            expires = _parse(item.get("expires_at"))
            refresh = _parse(item.get("refresh_after"))
            if expires is None:
                reason = f"{name}: no expiry"
            elif refresh is not None and refresh >= expires - timedelta(
                seconds=CAP_TOLERANCE_S
            ):
                reason = f"{name}: 24h cap"
            elif (expires - now).total_seconds() <= NEAR_EXPIRY_S:
                reason = f"{name}: expires in <1h"
        if reason:
            names.append(name)
            reasons.append(reason)
    return names, reasons


def _needs_reseed(status: dict) -> tuple[bool, list[str]]:
    names, reasons = _reseed_names(status)
    return bool(names), reasons


def _failed_at_risk(status: dict, failed: list[str]) -> list[str]:
    """Failed providers whose *existing* session is missing/expired/near expiry.

    A partial proactive seed can fail Turnstile for a provider that still has
    hours left on its current session.  That is a benign retry, not a keeper
    failure worth alerting on; only a provider that is actually at risk (no
    active session, 24h cap, or <=1h left) counts as a consecutive failure.
    """
    if not failed:
        return []
    now = datetime.now(timezone.utc)
    results = {
        str(item.get("name")): item
        for item in (status.get("results") or [])
        if isinstance(item, dict)
    }
    at_risk: list[str] = []
    for name in failed:
        item = results.get(name)
        if not item or item.get("state") != "active" or item.get("capped"):
            at_risk.append(name)
            continue
        expires = _parse(item.get("expires_at"))
        refresh = _parse(item.get("refresh_after"))
        if expires is None:
            at_risk.append(name)
        elif refresh is not None and refresh >= expires - timedelta(
            seconds=CAP_TOLERANCE_S
        ):
            at_risk.append(name)
        elif (expires - now).total_seconds() <= NEAR_EXPIRY_S:
            at_risk.append(name)
    return sorted(at_risk)


def _active_files(names: set[str] | None = None) -> list[Path]:
    from SpotiFLAC.core.signed_session_status import list_signed_sessions

    rows = list_signed_sessions(
        directory=DATA / "signed_sessions",
        ext_dir=DATA / "extensions",
    )
    wanted = set(REQUIRED) if names is None else set(names)
    files: list[Path] = []
    for row in rows:
        if row.get("kind") != "gateway":
            continue
        if not set(row.get("extensions") or []) & wanted:
            continue
        if row.get("state") not in ("active", "refresh_due"):
            continue
        path = DATA / "signed_sessions" / f"{row['key']}.json"
        if path.is_file():
            files.append(path)
    return files


def _seed(extensions: str) -> set[str]:
    env = os.environ.copy()
    env["PATH"] = str(Path.home() / ".local" / "bin") + os.pathsep + env.get("PATH", "")
    if not env.get("CHROME_PATH"):
        chrome = Path.home() / ".local" / "bin" / "chrome-taste"
        if chrome.exists():
            env["CHROME_PATH"] = str(chrome)
    cmd = [
        sys.executable,
        str(SEED),
        "--data-dir",
        str(DATA),
        "--extensions",
        extensions,
        "--force",
        "--non-interactive",
    ]
    log("seeding: " + " ".join(cmd[1:]))
    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=900,
        env=env,
        check=False,
    )
    seeded: set[str] = set()
    for line in (result.stdout + result.stderr).splitlines():
        log("  " + line)
        match = re.match(r"\s*(OK|FAIL)\s+([^:]+):", line)
        if match and match.group(1) == "OK":
            seeded.add(match.group(2).strip())
    if result.returncode != 0:
        if not seeded:
            raise RuntimeError(f"seed_sessions.py exited {result.returncode}")
        log(
            "partial seed; copying the successful providers: "
            + ", ".join(sorted(seeded))
        )
    elif not seeded:
        # The summary parser failed; the script exited 0, so trust its input.
        seeded = {
            item.strip()
            for item in extensions.split(",")
            if item.strip()
        }
    return seeded


def _copy(nas: str, dest: str, names: set[str]) -> None:
    files = _active_files(names)
    if not files:
        raise RuntimeError("no active gateway session files to copy")
    for path in files:
        target = f"{dest}/{path.name}"
        # 0660 lets the unprivileged bot container (same group) read and
        # write the file.  The directory is 0770 for both owners; session
        # files stay non-world-readable.
        cmd = [
            "ssh",
            nas,
            f"cat > {target}.tmp && chmod 660 {target}.tmp && mv {target}.tmp {target}",
        ]
        result = subprocess.run(
            cmd,
            input=path.read_bytes(),
            capture_output=True,
            timeout=60,
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"copy {path.name} failed: {result.stderr.decode(errors='replace')[:300]}"
            )
        log(f"copied {path.name} -> {nas}:{target}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--nas", default=DEFAULT_NAS)
    parser.add_argument("--dest", default=DEFAULT_DEST)
    parser.add_argument(
        "--extensions",
        default=",".join(REQUIRED),
        help="extensions to re-seed when needed",
    )
    parser.add_argument(
        "--status-only",
        action="store_true",
        help="only report whether a re-seed is needed",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="re-seed and copy even when the NAS reports healthy",
    )
    args = parser.parse_args()

    DATA.mkdir(parents=True, exist_ok=True)
    lock_handle = open(LOCK, "a+", encoding="utf-8")
    try:
        fcntl.flock(lock_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("another keeper run is in progress; skipping")
        return 0

    try:
        status = _read_nas_status(args.nas)
    except Exception as exc:  # noqa: BLE001 - log and let the next timer retry
        log(f"ERROR {type(exc).__name__}: {exc}")
        return 1

    checked = status.get("checked_at", "?")
    names, reasons = _reseed_names(status)
    backoff = _nas_backoff_remaining(args.nas)
    last = _last_seed_time()
    proactive = last is None or (
        datetime.now(timezone.utc) - last
    ).total_seconds() >= PROACTIVE_SEED_S
    if backoff > 0:
        for name in REQUIRED:
            if name not in names:
                names.append(name)
        reasons.append(f"gateway verification paused ({int(backoff)}s)")
    if proactive:
        for name in REQUIRED:
            if name not in names:
                names.append(name)
        reasons.append(
            "proactive seed"
            + (f" (last {last.isoformat()})" if last else " (no local session)")
        )
    need = bool(names)
    log(f"NAS check {checked}: {'re-seed needed' if need else 'healthy'}"
        + (f" ({'; '.join(reasons)})" if reasons else ""))
    if not need and not args.force:
        state = _read_state()
        try:
            failures = int(state.get("consecutive_failures") or 0)
        except (TypeError, ValueError):
            failures = 0
        if failures:
            state = _record_success()
            _publish_status(args.nas, args.dest, state)
            log("cleared stale keeper failure state: required sessions are healthy")
        return 0
    if args.status_only:
        return 0

    if args.force:
        to_seed = [
            item.strip()
            for item in args.extensions.split(",")
            if item.strip()
        ]
    else:
        to_seed = names
    if not to_seed:
        return 0

    try:
        seeded = _seed(",".join(to_seed))
    except Exception as exc:  # noqa: BLE001 - systemd logs the failure
        error = f"{type(exc).__name__}: {exc}"
        at_risk = _failed_at_risk(status, to_seed)
        if at_risk:
            state = _record_failure(at_risk, error)
        else:
            state = _record_success()
        _publish_status(args.nas, args.dest, state)
        log(f"ERROR {type(exc).__name__}: {exc}")
        return 1

    failed = sorted(set(to_seed) - set(seeded))
    urgent = _failed_at_risk(status, failed)
    if urgent:
        state = _record_failure(urgent, "seed incomplete")
    else:
        state = _record_success()

    try:
        _copy(args.nas, args.dest, seeded)
        _clear_backoff(args.nas)
    except Exception as exc:  # noqa: BLE001 - systemd logs the failure
        if not failed:
            error = f"copy failed: {exc}"
            at_risk = _failed_at_risk(status, to_seed)
            if at_risk:
                state = _record_failure(at_risk, error)
            else:
                state = _record_success()
        _publish_status(args.nas, args.dest, state)
        log(f"ERROR {type(exc).__name__}: {exc}")
        return 1

    _publish_status(args.nas, args.dest, state)
    log("cleared the gateway auth backoff (if any)")
    if failed:
        if urgent:
            log("partial seed; failed providers: " + ", ".join(failed))
        else:
            log(
                "partial seed; failed providers still active (>1h): "
                + ", ".join(failed)
            )
    log("done")
    return 0


if __name__ == "__main__":
    sys.exit(main())

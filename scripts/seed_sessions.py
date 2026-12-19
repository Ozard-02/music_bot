#!/usr/bin/env python3
"""Create SpotiFLAC signed sessions (browser machine only).

SpotiFLAC 5.x downloads through JS extensions that need a `zarz-v2` signed
session.  The bot itself has no Chromium, so sessions are created here on a
machine with a browser (or with `chrome-taste`/Chromium on PATH) and then
copied to the server:

    python scripts/seed_sessions.py --data-dir ~/.spotiflac
    scp ~/.spotiflac/signed_sessions/zarz-v2-*.json \
        truenas:/mnt/pool/VM/spotiflac/signed_sessions/

The gateway caps a session at ~24h, so `scripts/session_keeper.py` runs this
on the workstation before the cap and copies the new files to the server.

Options:
  --extensions qobuz-web,deezer,tidal-web,amazon
                                         which extensions to seed
  --manual                               paste a grant instead of using the
                                         local browser (useful on headless hosts)
  --force                                re-verify even if a session is active
  --expiring-within HOURS                re-verify only when the active session
                                         expires within HOURS
  --non-interactive                      fail instead of prompting for a grant

With --force/--expiring-within the new session is obtained in a temporary
directory using the live `install_id`, then swapped in atomically.  The old
session keeps working until the new one is ready; a failed challenge leaves it
untouched.
"""

from __future__ import annotations

import argparse
import asyncio
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_EXTENSIONS = "qobuz-web,deezer,tidal-web,amazon"


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _parse_time(value) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _remaining_hours(client) -> float | None:
    expires = _parse_time(getattr(client, "expires_at", None))
    if expires is None:
        return None
    return (expires - datetime.now(timezone.utc)).total_seconds() / 3600


def _keep_solver_off_desktop() -> None:
    """Hide the solver's real Chromium window on Hyprland.

    SpotiFLAC deliberately runs a non-headless browser (Cloudflare challenges
    headless ones) and tries to park it off-screen.  Hyprland clamps the
    window onto the leftmost monitor, so it flashes on the user's desktop.
    A runtime window rule sends the unique ``spoty-sessions`` class to the
    ``special:spoty`` workspace, which is not visible from the normal
    workspaces.  Nothing is written to the Hyprland config.
    """
    if os.environ.get("TS_DEBUG_VISIBLE", "").strip() == "1":
        return
    # systemd user services and plain ssh shells do not always carry the
    # Hyprland variables; discover the live socket instead.
    if not os.environ.get("XDG_RUNTIME_DIR"):
        os.environ["XDG_RUNTIME_DIR"] = f"/run/user/{os.getuid()}"
    if not os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
        sockets = sorted(
            glob.glob(f"/run/user/{os.getuid()}/hypr/*/.socket.sock")
        )
        if sockets:
            os.environ["HYPRLAND_INSTANCE_SIGNATURE"] = Path(sockets[0]).parent.name
    if not os.environ.get("DISPLAY") and os.path.exists("/tmp/.X11-unix/X0"):
        os.environ["DISPLAY"] = ":0"
    if not os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
        return
    if not shutil.which("hyprctl"):
        return
    rule = (
        'hl.window_rule({ name = "spoty-sessions", '
        'match = { class = "^spoty-sessions$" }, '
        'workspace = "special:spoty" })'
    )
    try:
        subprocess.run(
            ["hyprctl", "eval", rule],
            capture_output=True,
            timeout=10,
            check=False,
        )
    except Exception as exc:  # noqa: BLE001 - cosmetic, keep seeding
        print(f"could not install the Hyprland window rule: {exc}", file=sys.stderr)
        return
    try:
        from SpotiFLAC.core import solver
    except Exception as exc:  # noqa: BLE001 - cosmetic, keep seeding
        print(f"could not import the browser solver: {exc}", file=sys.stderr)
        return
    if getattr(solver, "_spoty_loop_hidden_window", False):
        return
    original = solver.build_chromium_options

    def _options(*, hidden: bool = True):
        options, profile = original(hidden=hidden)
        options.add_argument("--class=spoty-sessions")
        if os.environ.get("DISPLAY"):
            # XWayland honours --class and gives Hyprland a stable WM_CLASS.
            options.add_argument("--ozone-platform=x11")
        return options, profile

    solver.build_chromium_options = _options
    solver._spoty_loop_hidden_window = True


async def _manual_grant(client, non_interactive: bool) -> None:
    """Browser-independent fallback: open the challenge, paste the grant."""
    if non_interactive:
        raise RuntimeError("manual grant disabled in non-interactive mode")

    boot = await client.bootstrap()
    if boot is True:
        return  # session obtained directly
    if not client.pending_challenge_id:
        raise RuntimeError(f"bootstrap did not provide a challenge (got {boot!r})")
    challenge_url = client._build_challenge_url_with_callback(
        client.pending_challenge_id,
        "http://127.0.0.1:1/callback",
    )
    print(
        "\nOpen this URL, solve the Turnstile, then copy the `grant` value from\n"
        "DevTools → Network → the `verify` request → Preview (valid ~60s):\n\n"
        f"{challenge_url}\n",
        file=sys.stderr,
    )
    grant = input("Paste grant: ").strip()
    if not grant:
        raise RuntimeError("no grant provided")
    await client.exchange_grant(grant)


async def _authenticate(client, manual: bool, non_interactive: bool) -> None:
    _keep_solver_off_desktop()
    if manual:
        await _manual_grant(client, non_interactive)
        return
    try:
        await client.authenticate_with_turnstile(timeout=90)
    except Exception as exc:
        if non_interactive:
            raise RuntimeError(f"automatic Turnstile failed: {exc}") from exc
        print(
            f"automatic Turnstile failed ({exc}); retrying with manual grant",
            file=sys.stderr,
        )
        await _manual_grant(client, non_interactive)


async def _seed_into_temp(
    name: str,
    config: dict,
    root: Path,
    client,
    manual: bool,
    non_interactive: bool,
) -> tuple[str, bool, str]:
    """Re-verify in a temp dir, then swap the new session into place.

    The gateway issues a challenge when the temp client has the live
    `install_id` but no credentials.  The live file is not touched until the
    exchange has succeeded, so a failed challenge cannot break downloads.
    """
    live_path = client._path
    probe = None
    tmp_dir = Path(tempfile.mkdtemp(prefix=".seed-", dir=live_path.parent))
    try:
        from SpotiFLAC.core.signed_session_mobile import client_from_manifest

        probe = client_from_manifest(config, data_dir=str(tmp_dir))
        probe._path.write_text(
            json.dumps({"install_id": client.install_id}), encoding="utf-8"
        )
        os.chmod(probe._path, 0o600)
        probe._load()

        await _authenticate(probe, manual, non_interactive)
        if not probe.authenticated:
            return name, False, "authentication finished but no session is active"

        new_bytes = probe._path.read_bytes()
        fd, tmp_name = tempfile.mkstemp(
            dir=live_path.parent, prefix=f".{live_path.name}.", suffix=".tmp"
        )
        try:
            os.chmod(tmp_name, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(new_bytes)
            os.replace(tmp_name, live_path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

        client._load()
        return name, True, f"active until {client.expires_at}"
    finally:
        if probe is not None:
            try:
                await probe.aclose()
            except Exception:
                pass
        shutil.rmtree(tmp_dir, ignore_errors=True)


async def _seed_one(
    name: str,
    root: Path,
    manual: bool,
    force: bool,
    expiring_within: float | None,
    non_interactive: bool,
) -> tuple[str, bool, str]:
    manifest_path = root / "extensions" / name / "manifest.json"
    if not manifest_path.exists():
        return name, False, "extension not installed"
    config = _load(manifest_path).get("signedSession")
    if not config:
        return name, False, "manifest has no signedSession"

    from SpotiFLAC.core.signed_session_mobile import client_from_manifest

    client = client_from_manifest(config, data_dir=str(root / "signed_sessions"))
    try:
        if client.authenticated:
            remaining = _remaining_hours(client)
            due = force or (
                expiring_within is not None
                and (remaining is None or remaining <= expiring_within)
            )
            if not due:
                return name, True, f"already active until {client.expires_at}"
            return await _seed_into_temp(
                name, config, root, client, manual, non_interactive
            )

        await _authenticate(client, manual, non_interactive)
        if not client.authenticated:
            return name, False, "authentication finished but no session is active"
        return name, True, f"active until {client.expires_at}"
    except Exception as exc:  # noqa: BLE001 - report per extension
        return name, False, f"{type(exc).__name__}: {exc}"
    finally:
        try:
            await client.aclose()
        except Exception:
            pass


async def main_async(args) -> int:
    root = Path(args.data_dir).expanduser()
    names = [item.strip() for item in args.extensions.split(",") if item.strip()]
    results = []
    for name in names:
        print(f"Seeding {name}…", file=sys.stderr)
        results.append(
            await _seed_one(
                name,
                root,
                args.manual,
                args.force,
                args.expiring_within,
                args.non_interactive,
            )
        )

    print()
    failed = 0
    for name, ok, detail in results:
        print(f"  {'OK ' if ok else 'FAIL'}  {name}: {detail}")
        if not ok:
            failed += 1
    if failed:
        print(
            f"\n{failed} session(s) failed. The bot can still use the others.\n"
            "Sessions live in: " + str(root / "signed_sessions"),
            file=sys.stderr,
        )
        return 1
    print(f"\nSessions written to: {root / 'signed_sessions'}")
    print("Copy the zarz-v2-*.json files to the server's volume.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", default="~/.spotiflac")
    parser.add_argument("--extensions", default=DEFAULT_EXTENSIONS)
    parser.add_argument("--manual", action="store_true")
    parser.add_argument(
        "--force",
        action="store_true",
        help="re-verify even when a session is active",
    )
    parser.add_argument(
        "--expiring-within",
        type=float,
        metavar="HOURS",
        help="re-verify only when the active session expires within HOURS",
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="fail instead of prompting for a manual grant",
    )
    args = parser.parse_args()
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    sys.exit(main())

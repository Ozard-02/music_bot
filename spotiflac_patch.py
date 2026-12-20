"""Neutralize SpotiFLAC's noisy/leaky internals (monkey-patches).

SpotiFLAC 5.x removed the native provider implementations: every download now
goes through a JavaScript extension.  The old provider-specific patches
(Qobuz lock, community session, provider timeouts, fuzzy-match guards) no
longer have a target and were deleted.

What remains is the subset that still matters for a headless bot:

* skip the GitHub "latest version" call at import time;
* silence console/tqdm output and interactive prompts;
* no-op MusicBrainz tags (Navidrome album grouping gets unstable IDs);
* keep the shared ProgressManager out of the way of our own event loops;
* serialize SignedSessionClient refreshes across processes.

Importing this module applies everything once.  `download_job.py` imports it
before importing downloader/SpotiFLAC for exactly that side effect.
"""

from __future__ import annotations

import builtins
import logging
import os
import sys

_CONSOLE_PRINTS = (
    "print_source_banner",
    "print_api_failure",
    "print_quality_fallback",
    "print_track_header",
    "print_summary",
    "print_official_source",
)

logger = logging.getLogger("spoty_loop.patch")


def _skip_github_version_check() -> None:
    """Stop SpotiFLAC from calling the GitHub API on every import.

    ``core/signed_session_desktop.py`` runs ``APP_VERSION = fetch_latest_version()``
    at import time: a blocking request to api.github.com in every download
    subprocess.  APP_VERSION only feeds the legacy community-session signature,
    which this bot does not use (the JS extensions use zarz-v2 sessions).
    """

    if "SpotiFLAC.core.signed_session_desktop" in sys.modules:
        return
    try:
        import requests
    except ImportError:  # pragma: no cover - SpotiFLAC always ships requests
        return

    class _NoRelease:
        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict:
            return {}

    real_get = requests.get

    def _get(url, *a, **kw):
        if str(url).startswith("https://api.github.com/"):
            return _NoRelease()
        return real_get(url, *a, **kw)

    requests.get = _get
    try:
        import SpotiFLAC.core.signed_session_desktop  # noqa: F401
    finally:
        requests.get = real_get


def install_console_silencing() -> None:
    """Permanently no-op SpotiFLAC's console output and interactive prompts.

    SpotiFLAC call sites use module-level copies (``from .core.console import
    print_summary``), so patching the console module alone is not enough; the
    sweep below updates every already-imported SpotiFLAC module too.
    ``builtins.input`` is stubbed because the bot runs without a TTY and a
    stray prompt would block the download subprocess forever.
    """
    try:
        import SpotiFLAC.core.console as _console
        import SpotiFLAC.core.progress as _progress
    except ImportError:
        return

    for _name in _CONSOLE_PRINTS:
        setattr(_console, _name, lambda *a, **kw: None)
    _progress.safe_tqdm_write = lambda *a, **kw: None
    builtins.input = lambda *a, **kw: ""

    _sources = {_name: _console for _name in _CONSOLE_PRINTS}
    _sources["safe_tqdm_write"] = _progress
    for _mod_name, _mod in list(sys.modules.items()):
        if not _mod_name.startswith("SpotiFLAC"):
            continue
        for _name, _src in _sources.items():
            if hasattr(_mod, _name):
                setattr(_mod, _name, getattr(_src, _name))


def _patch_musicbrainz() -> None:
    """No-op SpotiFLAC's MusicBrainz lookup at download time.

    The IDs are often inconsistent between tracks of the same album, which
    makes Navidrome split a release.  ``/fixmetadata`` already strips them, so
    fresh downloads should not re-introduce them.  Enrichment providers
    (deezer/apple/soundcloud) still supply genre/label/bpm/UPC.
    """
    try:
        from SpotiFLAC.core import musicbrainz as mb
    except ImportError:
        return
    if getattr(mb, "_spoty_loop_mb_patched", False):
        return
    mb._spoty_loop_mb_patched = True

    def _noop_tags(*a, **kw) -> dict:
        return {}

    import concurrent.futures

    _done = concurrent.futures.Future()
    _done.set_result(None)

    def _noop_init(self, isrc: str) -> None:
        self.isrc = isrc
        self.future = _done

    async def _noop_async(*a, **kw) -> dict:
        return {}

    mb.mb_result_to_tags = _noop_tags
    mb.AsyncMBFetch.__init__ = _noop_init
    mb.fetch_mb_metadata_async = _noop_async

    # Import-copy gotcha: modules do `from ...musicbrainz import ...`.
    for _mod_name, _mod in list(sys.modules.items()):
        if not _mod_name.startswith("SpotiFLAC"):
            continue
        for _name in ("mb_result_to_tags", "fetch_mb_metadata_async"):
            if hasattr(_mod, _name):
                setattr(_mod, _name, getattr(mb, _name))


def disable_progress_manager() -> None:
    """Neutralize SpotiFLAC's ProgressManager + console interception.

    The bot runs each download in its own subprocess/event loop; the shared
    class-level tqdm state is pointless there.  The console interception also
    strips every root StreamHandler (including ours) and adds a handler that
    is never removed, so log lines pile up job after job.
    """
    try:
        from SpotiFLAC.core import progress
        from SpotiFLAC.core.progress import ProgressManager
        import SpotiFLAC.downloader as sf_downloader
    except ImportError:
        return

    ProgressManager._event_queue = None
    ProgressManager._worker_task = None
    ProgressManager._bars = {}
    ProgressManager._slot_map = {}
    ProgressManager._master_bar = None
    ProgressManager.enqueue_progress = lambda *a, **kw: None
    ProgressManager.start_worker = lambda *a, **kw: None
    ProgressManager.initialize_master_bar = lambda *a, **kw: None

    for _mod in (progress, sf_downloader):
        _mod.install_console_interception = lambda *a, **kw: None
        _mod.uninstall_console_interception = lambda *a, **kw: None


def _patch_session_lock() -> None:
    """Serialize SignedSessionClient._refresh across processes.

    The gateway rotates the session secret on refresh.  The keeper
    (session_refresh.py) and every download subprocess create their own
    SignedSessionClient; without a cross-process lock two refreshes race, the
    loser gets 401, and the shared session file can be left stale.  The wrapper
    re-reads the file after taking the lock and skips if another process has
    already extended the expiry.
    """
    try:
        from SpotiFLAC.core import signed_session_mobile as ssm
        import fcntl
    except ImportError:
        return

    cls = getattr(ssm, "SignedSessionClient", None)
    if cls is None or getattr(cls, "_spoty_loop_session_lock", False):
        return
    cls._spoty_loop_session_lock = True

    import asyncio
    import json
    import os
    from datetime import datetime, timedelta, timezone

    def _lock_path(client):
        return client._path.with_name(client._path.name + ".refresh.lock")

    def _acquire(path):
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except Exception:
            os.close(fd)
            raise
        return fd

    def _release(fd):
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def _parse(value):
        if not value:
            return None
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)

    def _final(client) -> bool:
        # refresh_after == expires_at is the gateway's last expiry (24h cap).
        # Refreshing then returns the same expiry, and eventually 401 clears
        # the credentials before the real expiry.
        expires_at = _parse(getattr(client, "expires_at", None))
        refresh_at = _parse(getattr(client, "refresh_after", None))
        if not expires_at or not refresh_at:
            return False
        return refresh_at >= expires_at - timedelta(seconds=60)

    def _due(client) -> bool:
        now = datetime.now(timezone.utc)
        if _final(client):
            return False
        expires_at = _parse(getattr(client, "expires_at", None))
        if expires_at and (expires_at - now).total_seconds() <= 7200:
            return True
        refresh_at = _parse(getattr(client, "refresh_after", None))
        if refresh_at:
            return now >= refresh_at
        return False

    def _reload(client) -> None:
        try:
            data = json.loads(client._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        for field in (
            "install_id",
            "session_id",
            "session_secret",
            "expires_at",
            "refresh_after",
            "capabilities",
        ):
            if field in data:
                setattr(client, field, data[field])

    original = cls._refresh

    async def _refresh_locked(self, *args, **kwargs):
        fd = await asyncio.to_thread(_acquire, _lock_path(self))
        try:
            _reload(self)
            forced = bool(getattr(self, "_spoty_loop_force_refresh", False))
            if not forced and not _due(self):
                return
            return await original(self, *args, **kwargs)
        finally:
            await asyncio.to_thread(_release, fd)

    cls._refresh = _refresh_locked


def _patch_session_dir_mode() -> None:
    """Keep group access to signed_sessions for the out-of-container keeper.

    SpotiFLAC chmods the session directory to 0700 on every
    SignedSessionClient construction.  That is fine when the bot runs as
    root, but the container now runs as the unprivileged ``apps`` user and
    the keeper connects as ``truenas_admin``: both share group 950, and the
    keeper must be able to replace session files in this directory.  Keep
    the directory at 0770 (no world access; session files themselves stay
    0600/0660) after SpotiFLAC's chmod.  Without this every session refresh
    locks the keeper out again.
    """
    try:
        from SpotiFLAC.core import signed_session_mobile as ssm
    except ImportError:
        return

    cls = getattr(ssm, "SignedSessionClient", None)
    if cls is None or getattr(cls, "_spoty_loop_shared_dir", False):
        return
    cls._spoty_loop_shared_dir = True
    original_init = cls.__init__

    def _init_shared_dir(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        try:
            os.chmod(self.data_dir, 0o770)
        except OSError:
            logger.debug(
                "could not relax signed session dir mode for %s",
                self.data_dir,
                exc_info=True,
            )

    cls.__init__ = _init_shared_dir


def reset_progress_manager() -> None:
    """Detach ProgressManager's class-level state before a new event loop."""
    try:
        from SpotiFLAC.core.progress import ProgressManager
    except ImportError:
        return
    ProgressManager._event_queue = None
    ProgressManager._worker_task = None


_skip_github_version_check()
install_console_silencing()
_patch_musicbrainz()
disable_progress_manager()
_patch_session_lock()
_patch_session_dir_mode()

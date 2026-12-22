"""Tests for worker.py — Worker._process (subprocess-based)."""

import asyncio
import time
from datetime import datetime, timezone, timedelta
from unittest.mock import AsyncMock, patch

import pytest

from config import MAX_QUEUE_RETRIES, MAX_TRACK_RETRIES, RETRY_BACKOFF_BASE, SPOTIFY_BLOCK_PAUSE
from worker import (
    Worker,
    decide_failure,
    is_permanent_failure,
    keeper_alert,
    session_alert,
    verification_pause_seconds,
)


class TestPermanentFailure:
    @pytest.mark.parametrize("error", [
        "No matching track on Deezer (ISRC lookup and text search both failed).",
        "Track not found (ISRC: X, Title: Y)",
        "No results found for 'Artist - Song'",
        "Stream not available",
        "Not a playlist URL: ...",
        "All providers failed — qobuz: Track not found; deezer: no matching track",
    ])
    def test_permanent_markers(self, error):
        assert is_permanent_failure(error)

    @pytest.mark.parametrize("error", [
        None,
        "",
        "metadata_error",
        "Download timed out after 100s",
        "Connection reset by peer",
        "no_file_after_download",
        "All providers failed after 4 attempt(s) — ext:qobuz-web: verification paused after a failed attempt — next try in 5 min; ext:amazon: Track not available: not_found_on_amazon",
    ])
    def test_transient_or_unknown(self, error):
        assert not is_permanent_failure(error)


class TestVerificationPause:
    def test_minutes(self):
        error = (
            "All providers failed — ext:qobuz-web: verification paused after "
            "a failed attempt — next try in 4 min; ext:deezer: same"
        )
        assert verification_pause_seconds(error) == 240

    def test_hours_and_minutes_takes_the_max(self):
        error = (
            "All providers failed — ext:qobuz-web: verification paused after "
            "a failed attempt — next try in 2 h 15 min; ext:deezer: "
            "verification paused — next try in 2 h 14 min"
        )
        assert verification_pause_seconds(error) == 2 * 3600 + 15 * 60

    def test_not_a_pause(self):
        assert verification_pause_seconds("Connection reset by peer") is None
        assert verification_pause_seconds(None) is None

    def test_pause_without_time_defaults_to_hour(self):
        error = "verification paused after a failed attempt"
        assert verification_pause_seconds(error) == 3600


class TestDecideFailure:
    """Pure decision logic for failed items — no DB, no bot."""

    def _item(self, retries=0, created=None):
        return {
            "id": 1,
            "retries": retries,
            "created_at": created or datetime.now(timezone.utc).isoformat(),
        }

    def _result(self, failed_tracks):
        return {"failed": len(failed_tracks), "failed_tracks": failed_tracks}

    def test_older_than_24h_fails_timeout(self):
        old = datetime.now(timezone.utc) - timedelta(hours=25)
        d = decide_failure(self._item(created=old.isoformat()), self._result([]), set())
        assert d.action == "fail"
        assert "24h" in d.detail

    def test_max_retries_fails(self):
        d = decide_failure(self._item(retries=MAX_QUEUE_RETRIES), self._result([("id1", "A", "err")]), set())
        assert d.action == "fail"
        assert d.detail == "Max retries exceeded"

    def test_all_failures_given_up_marks_done(self):
        d = decide_failure(self._item(), self._result([("id1", "Broken", "err")]), {"Broken"})
        assert d.action == "done"
        assert d.detail == 1

    def test_mix_of_given_up_and_fresh_requeues(self):
        d = decide_failure(
            self._item(),
            self._result([("id1", "Broken", "err"), ("id2", "Fresh", "err")]),
            {"Broken"},
        )
        assert d.action == "requeue"
        assert d.detail == RETRY_BACKOFF_BASE

    def test_requeue_backoff_doubles_with_retries(self):
        d = decide_failure(self._item(retries=2), self._result([("id1", "A", "err")]), set())
        assert d.detail == RETRY_BACKOFF_BASE * 4

    def test_bad_created_at_treated_as_fresh(self):
        d = decide_failure(self._item(created="not-a-date"), self._result([("id1", "A", "err")]), set())
        assert d.action == "requeue"


@pytest.fixture
def bot():
    return AsyncMock()


@pytest.fixture
def worker(queue_manager, bot, config, logger):
    return Worker(queue_manager, bot, 12345, config, logger, asyncio.Event())


def _ok_result(**kw):
    base = {"ok": 0, "skipped": 0, "failed": 0, "failed_tracks": [], "gave_up_tracks": [], "total": 0, "providers": {}}
    base.update(kw)
    return base


class TestWorkerProcess:
    """Tests Worker._process with mocked _run_job (subprocess boundary)."""

    @pytest.mark.asyncio
    async def test_success_marks_done(self, worker, bot):
        qm = worker._queue
        qm.enqueue_unique("link", "https://open.spotify.com/track/abc")
        item = qm.dequeue()

        with patch("worker.Worker._run_job", return_value=(_ok_result(ok=5, skipped=2, total=7), "display")):
            await worker._process(item)

        s = qm.get_status()
        assert s["done"] == 1
        assert s["running"] == 0
        h = qm.get_history(1)
        assert h[0]["result_ok"] == 5
        assert h[0]["result_skipped"] == 2
        assert h[0]["result_failed"] == 0

        bot.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_timeout_marks_failed_not_requeued(self, worker, bot):
        qm = worker._queue
        qm.enqueue_unique("link", "https://open.spotify.com/track/abc")
        item = qm.dequeue()

        async def slow_job(self, item, skip, cfg, chat):
            await asyncio.to_thread(qm.mark_failed, item["id"], "download timed out")
            await worker._safe_notify(
                f"❌ <b>X</b>\n  ⏰ download timed out — failed, next item in queue",
                chat,
            )
            await asyncio.sleep(0.01)
            return None

        with patch("worker.Worker._run_job", new=slow_job):
            await worker._process(item)

        s = qm.get_status()
        assert s["failed"] == 1
        assert s["queued"] == 0

        bot.assert_awaited()
        msg = bot.call_args[0][0]
        assert "timed out" in msg

    @pytest.mark.asyncio
    async def test_crash_requeues_instead_of_failing(self, worker, bot):
        qm = worker._queue
        qm.enqueue_unique("link", "https://open.spotify.com/track/abc")
        item = qm.dequeue()

        async def crash_job(spec, *, logger, on_event, stall_timeout, deadline=None):
            return None, "crash"

        with patch("worker.stream_job", new=crash_job):
            assert await worker._run_job(item, set(), {}, 12345) is None

        row = qm.get_item(item["id"])
        assert row["status"] == "queued"
        assert row["retries"] == 1
        bot.assert_awaited()
        assert "retry" in bot.call_args.args[0].lower()

    @pytest.mark.asyncio
    async def test_success_sends_correct_message(self, worker, bot):
        qm = worker._queue
        qm.enqueue_unique("link", "https://open.spotify.com/track/abc")
        item = qm.dequeue()

        with patch("worker.Worker._run_job", return_value=(_ok_result(ok=3, total=3), "Album X")):
            await worker._process(item)

        msg = bot.call_args[0][0]
        assert "3 ok" in msg
        assert "Album X" in msg

    @pytest.mark.asyncio
    async def test_failure_requeues_within_limits(self, worker, bot):
        qm = worker._queue
        qm.enqueue_unique("link", "https://open.spotify.com/track/abc")
        item = qm.dequeue()

        with patch("worker.Worker._run_job", return_value=(_ok_result(
            failed=3,
            failed_tracks=[
                ("id1", "Broken Song", "Qobuz 500"),
                ("id2", "Another Fail", "Tidal 410"),
                ("id3", "Last One", "Deezer 404"),
            ],
            total=3,
        ), "Album X")):
            await worker._process(item)

        s = qm.get_status()
        assert s["queued"] == 1
        assert s["running"] == 0
        item_from_db = qm.get_item(item["id"])
        assert item_from_db["retries"] == 1
        assert item_from_db["retry_at"] is not None

        bot.assert_not_awaited()  # routine requeues are deliberately silent

    @pytest.mark.asyncio
    async def test_track_gives_up_after_max_attempts(self, worker, bot):
        qm = worker._queue
        qm.enqueue_unique("link", "https://open.spotify.com/track/abc")
        item = qm.dequeue()

        for _ in range(MAX_TRACK_RETRIES):
            qm.log_failed_track(item["id"], "Broken Song", "Qobuz 500")

        with patch("worker.Worker._run_job", return_value=(_ok_result(
            failed=1,
            failed_tracks=[("id1", "Broken Song", "Qobuz 500")],
            total=1,
        ), "Album X")):
            await worker._process(item)

        s = qm.get_status()
        assert s["done"] == 1
        assert s["queued"] == 0

        msg = bot.call_args[0][0]
        assert "given up" in msg.lower()

    @pytest.mark.asyncio
    async def test_requeues_when_other_tracks_still_trying(self, worker, bot):
        qm = worker._queue
        qm.enqueue_unique("link", "https://open.spotify.com/track/abc")
        item = qm.dequeue()

        for _ in range(MAX_TRACK_RETRIES):
            qm.log_failed_track(item["id"], "Broken Song", "Qobuz 500")

        with patch("worker.Worker._run_job", return_value=(_ok_result(
            failed=2,
            failed_tracks=[
                ("id1", "Broken Song", "Qobuz 500"),
                ("id2", "Fresh Fail", "Deezer 404"),
            ],
            total=2,
        ), "Album X")):
            await worker._process(item)

        s = qm.get_status()
        assert s["queued"] == 1
        bot.assert_not_awaited()  # routine requeues are deliberately silent

    @pytest.mark.asyncio
    async def test_max_retries_permanent_fail(self, worker, bot):
        qm = worker._queue
        qm.enqueue_unique("link", "https://open.spotify.com/track/abc")
        for _ in range(MAX_QUEUE_RETRIES):
            item = qm.dequeue()
            qm.requeue(item["id"])
        item = qm.dequeue()

        with patch("worker.Worker._run_job", return_value=(_ok_result(failed=3, total=3), "Album X")):
            await worker._process(item)

        s = qm.get_status()
        assert s["failed"] == 1
        assert s["queued"] == 0

        msg = bot.call_args[0][0]
        assert "Failed" in msg or "retries" in msg

    @pytest.mark.asyncio
    async def test_exception_during_download_fails_item(self, worker, bot):
        qm = worker._queue
        qm.enqueue_unique("link", "https://open.spotify.com/track/abc")
        item = qm.dequeue()

        with patch("worker.Worker._run_job", side_effect=RuntimeError("Connection failed")):
            await worker._process(item)

        s = qm.get_status()
        assert s["failed"] == 1
        assert s["running"] == 0

        msg = bot.call_args[0][0]
        assert "Failed" in msg

    @pytest.mark.asyncio
    async def test_overnight_timeout_gives_up(self, worker, bot):
        qm = worker._queue
        qm.enqueue_unique("link", "https://open.spotify.com/track/abc")
        item = qm.dequeue()
        old = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
        item["created_at"] = old

        with patch("worker.Worker._run_job", return_value=(_ok_result(failed=3, total=3), "Album X")):
            await worker._process(item)

        s = qm.get_status()
        assert s["failed"] == 1
        assert s["queued"] == 0

        msg = bot.call_args[0][0]
        assert "24h" in msg or "gave up" in msg.lower()


class TestSpotifyBlockPause:
    """A Spotify 406/429 pauses the whole queue instead of retrying per item."""

    @pytest.mark.asyncio
    async def test_blocked_failure_pauses_queue_and_delays_retry(self, worker, bot):
        qm = worker._queue
        qm.enqueue_unique("link", "https://open.spotify.com/track/abc")
        item = qm.dequeue()

        with patch("worker.Worker._run_job", return_value=(_ok_result(
            failed=1,
            failed_tracks=[("", "https://open.spotify.com/track/abc", "spotify_blocked")],
            total=1,
        ), "X")):
            await worker._process(item)

        assert worker._paused_until > time.monotonic() + SPOTIFY_BLOCK_PAUSE - 5
        row = qm.get_item(item["id"])
        assert row["status"] == "queued"
        retry_at = datetime.fromisoformat(row["retry_at"])
        assert (retry_at - datetime.now(timezone.utc)).total_seconds() > SPOTIFY_BLOCK_PAUSE - 5
        assert "rate-limiting" in bot.call_args[0][0]

    @pytest.mark.asyncio
    async def test_ordinary_failure_does_not_pause(self, worker, bot):
        qm = worker._queue
        qm.enqueue_unique("link", "https://open.spotify.com/track/abc")
        item = qm.dequeue()

        with patch("worker.Worker._run_job", return_value=(_ok_result(
            failed=1, failed_tracks=[("id1", "A", "metadata_error")], total=1,
        ), "X")):
            await worker._process(item)

        assert worker._paused_until == 0.0

    @pytest.mark.asyncio
    async def test_paused_worker_does_not_dequeue(self, worker):
        qm = worker._queue
        qm.enqueue_unique("link", "https://open.spotify.com/track/abc")
        worker._paused_until = time.monotonic() + 60

        task = asyncio.create_task(worker.run())
        await asyncio.sleep(0.05)
        worker._wake_event.set()  # a new /add must not break the pause
        await asyncio.sleep(0.05)
        await worker.shutdown()
        await task

        assert qm.get_status()["queued"] == 1


class TestNotificationSafety:
    """Notifications must never affect the item's DB status, and remote
    content (display names) must be HTML-escaped before sending."""

    TRACK = "https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT"

    @pytest.mark.asyncio
    async def test_display_with_special_chars_is_escaped(self, worker, bot):
        qm = worker._queue
        qm.enqueue_unique("link", self.TRACK)
        item = qm.dequeue()

        with patch("worker.Worker._run_job", return_value=(_ok_result(ok=3, total=3), "Guns N' Roses & Friends")):
            await worker._process(item)

        msg = bot.call_args[0][0]
        assert "Guns N' Roses &amp; Friends" in msg
        assert "Roses & Friends" not in msg
        assert bot.call_args[0][0]
        s = qm.get_status()
        assert s["done"] == 1
        assert s["failed"] == 0

    @pytest.mark.asyncio
    async def test_send_failure_does_not_flip_done_to_failed(self, worker, bot):
        qm = worker._queue
        qm.enqueue_unique("link", self.TRACK)
        item = qm.dequeue()
        bot.side_effect = RuntimeError("Telegram parse error")

        with patch("worker.Worker._run_job", return_value=(_ok_result(ok=3, total=3), "X")):
            await worker._process(item)  # must not raise

        s = qm.get_status()
        assert s["done"] == 1
        assert s["failed"] == 0

    @pytest.mark.asyncio
    async def test_send_failure_does_not_crash_requeue_path(self, worker, bot):
        qm = worker._queue
        qm.enqueue_unique("link", self.TRACK)
        item = qm.dequeue()
        bot.side_effect = RuntimeError("Telegram network error")

        with patch("worker.Worker._run_job", return_value=(_ok_result(
            failed=2,
            failed_tracks=[("id1", "Broken", "Qobuz 500"), ("id2", "Another", "Tidal 410")],
            total=2,
        ), "X")):
            await worker._process(item)

        s = qm.get_status()
        assert s["queued"] == 1  # requeued, not failed
        assert s["failed"] == 0


class TestWorkerPerUser:
    """Items carry the queueing user; the worker must use that user's folder
    and quality and notify the user who queued it."""

    @pytest.mark.asyncio
    async def test_user_item_uses_user_folder_quality_and_chat(self, worker, bot, tmp_path):
        worker._cfg["output_dir"] = str(tmp_path)
        qm = worker._queue
        qm.upsert_user(777, "guest", "guest_Music", "LOW")
        qm.enqueue_unique("link", "https://open.spotify.com/track/abc", user=777)
        item = qm.dequeue()

        captured = {}

        async def fake_job(self, item, skip, cfg, chat):
            captured["cfg"] = cfg
            return _ok_result(ok=1, total=1), "X"

        with patch("worker.Worker._run_job", new=fake_job):
            await worker._process(item)

        assert captured["cfg"]["output_dir"] == str(tmp_path / "guest_Music")
        assert captured["cfg"]["quality"] == "LOW"
        bot.assert_awaited_once()
        assert bot.call_args[0][1] == 777

    @pytest.mark.asyncio
    async def test_legacy_item_uses_base_cfg_and_default_chat(self, worker, bot, tmp_path):
        worker._cfg["output_dir"] = str(tmp_path)
        qm = worker._queue
        qm.enqueue_unique("link", "https://open.spotify.com/track/abc")
        item = qm.dequeue()

        captured = {}

        async def fake_job(self, item, skip, cfg, chat):
            captured["cfg"] = cfg
            return _ok_result(ok=1, total=1), "X"

        with patch("worker.Worker._run_job", new=fake_job):
            await worker._process(item)

        assert captured["cfg"]["output_dir"] == str(tmp_path)
        bot.assert_awaited_once()
        assert bot.call_args[0][1] == 12345

    @pytest.mark.asyncio
    async def test_profile_item_uses_profile_folder_and_item_quality(
        self, worker, bot, tmp_path
    ):
        worker._cfg["output_dir"] = str(tmp_path)
        qm = worker._queue
        qm.upsert_user(777, "guest", "guest_Music", "LOW")
        qm.enqueue_unique(
            "link",
            "https://www.deezer.com/track/abc",
            user=777,
            profile="alice",
            quality="HI_RES_LOSSLESS",
        )
        item = qm.dequeue()

        captured = {}

        async def fake_job(self, item, skip, cfg, chat):
            captured["cfg"] = cfg
            return _ok_result(ok=1, total=1), "X"

        with patch("worker.Worker._run_job", new=fake_job):
            await worker._process(item)

        # The profile folder wins over the Telegram user folder; the item
        # quality wins over the user's stored quality.
        assert captured["cfg"]["output_dir"] == str(tmp_path / "alice_Music")
        assert captured["cfg"]["quality"] == "HI_RES_LOSSLESS"
        bot.assert_awaited_once()
        assert bot.call_args[0][1] == 777

    @pytest.mark.asyncio
    async def test_profile_item_without_user_uses_profile_and_item_quality(
        self, worker, bot, tmp_path
    ):
        worker._cfg["output_dir"] = str(tmp_path)
        qm = worker._queue
        qm.enqueue_unique(
            "link",
            "https://www.deezer.com/track/abc",
            profile="bob",
            quality="HIGH",
        )
        item = qm.dequeue()

        captured = {}

        async def fake_job(self, item, skip, cfg, chat):
            captured["cfg"] = cfg
            return _ok_result(ok=1, total=1), "X"

        with patch("worker.Worker._run_job", new=fake_job):
            await worker._process(item)

        assert captured["cfg"]["output_dir"] == str(tmp_path / "bob_Music")
        assert captured["cfg"]["quality"] == "HIGH"

    @pytest.mark.asyncio
    async def test_item_quality_without_profile_or_user_keeps_base_folder(
        self, worker, bot, tmp_path
    ):
        worker._cfg["output_dir"] = str(tmp_path)
        qm = worker._queue
        qm.enqueue_unique("link", "https://www.deezer.com/track/abc", quality="LOW")
        item = qm.dequeue()

        captured = {}

        async def fake_job(self, item, skip, cfg, chat):
            captured["cfg"] = cfg
            return _ok_result(ok=1, total=1), "X"

        with patch("worker.Worker._run_job", new=fake_job):
            await worker._process(item)

        assert captured["cfg"]["output_dir"] == str(tmp_path)
        assert captured["cfg"]["quality"] == "LOW"

class TestSessionKeeper:
    """The keeper maps configured services to extension ids; no browser."""

    def test_maps_configured_services(self, worker):
        assert worker._session_extension_names() == (
            "qobuz-web,deezer,amazon",
            "qobuz-web,deezer,amazon",
        )

    def test_falls_back_when_services_empty(self, worker):
        worker._cfg = {**worker._cfg, "services": []}
        assert worker._session_extension_names() == (
            "qobuz-web,deezer,tidal-web,amazon",
            "qobuz-web,deezer,tidal-web,amazon",
        )

    def test_strips_ext_prefix_and_tidal_alias(self, worker):
        worker._cfg = {**worker._cfg, "services": ["ext:tidal", "deezer"]}
        assert worker._session_extension_names() == (
            "tidal-web,deezer",
            "tidal-web,deezer",
        )

    @pytest.mark.asyncio
    async def test_successful_refresh_releases_deferred_items(self, worker, monkeypatch):
        class FakeProc:
            returncode = 0

            async def communicate(self):
                return b'{"results": []}', b""

        async def fake_exec(*args, **kwargs):
            return FakeProc()

        calls = []
        monkeypatch.setattr("asyncio.create_subprocess_exec", fake_exec)
        monkeypatch.setattr(
            worker._queue,
            "release_deferred",
            lambda: calls.append(1) or 2,
        )

        await worker._refresh_sessions()

        assert calls == [1]

    def test_maps_full_lossless_alias(self, worker):
        worker._cfg = {
            **worker._cfg,
            "services": ["qobuz", "deezer", "tidal", "amazon"],
        }
        assert worker._session_extension_names() == (
            "qobuz-web,deezer,tidal-web,amazon",
            "qobuz-web,deezer,tidal-web,amazon",
        )


class TestKeeperAlert:
    def _sessions(self, *, expires_in=timedelta(hours=3), state="active"):
        now = datetime.now(timezone.utc)
        return {
            "required": ["deezer", "amazon"],
            "results": [
                {
                    "name": name,
                    "state": state,
                    "expires_at": (now + expires_in).isoformat(),
                    "refresh_after": (now + expires_in - timedelta(hours=2)).isoformat(),
                }
                for name in ("deezer", "amazon")
            ],
        }

    def test_one_failure_is_silent(self):
        assert keeper_alert({"consecutive_failures": 1}) is None

    def test_two_failures_alert(self):
        msg = keeper_alert({
            "consecutive_failures": 2,
            "providers": ["deezer"],
            "last_error": "Turnstile token not obtained",
        })
        assert "Session keeper is failing" in msg
        assert "deezer" in msg
        assert "Turnstile" in msg

    def test_recovered_is_silent(self):
        assert keeper_alert({"consecutive_failures": 0}) is None

    def test_healthy_sessions_suppress_partial_seed_alert(self):
        status = {"consecutive_failures": 2, "providers": ["amazon"]}
        assert keeper_alert(status, self._sessions()) is None

    def test_near_expiry_still_alerts(self):
        status = {"consecutive_failures": 2, "providers": ["amazon"]}
        msg = keeper_alert(status, self._sessions(expires_in=timedelta(minutes=30)))
        assert "Session keeper is failing" in msg

    def test_expired_or_missing_session_alerts(self):
        status = {"consecutive_failures": 2, "providers": ["amazon"]}
        assert keeper_alert(status, self._sessions(state="expired")) is not None
        assert keeper_alert(status, {"required": ["amazon"], "results": []}) is not None

    def test_capped_session_alerts(self):
        status = {"consecutive_failures": 2, "providers": ["amazon"]}
        sessions = self._sessions()
        sessions["results"][0]["refresh_after"] = sessions["results"][0]["expires_at"]
        assert keeper_alert(status, sessions) is not None


class TestSessionAlert:
    """The keeper's message must tell the user what to fix."""

    def test_healthy_returns_none(self):
        assert session_alert({"required_failed": [], "results": []}) is None

    def test_missing_extension(self):
        msg = session_alert({
            "required_failed": ["deezer"],
            "results": [{"name": "deezer", "state": "not-installed"}],
        })
        assert "Missing extension" in msg
        assert "extensions/" in msg

    def test_expired_session(self):
        msg = session_alert({
            "required_failed": ["qobuz-web"],
            "results": [{"name": "qobuz-web", "state": "expired"}],
        })
        assert "Expired session" in msg
        assert "session_keeper" in msg

    def test_refresh_error(self):
        msg = session_alert({
            "required_failed": ["deezer"],
            "results": [{"name": "deezer", "state": "error", "error": "timeout"}],
        })
        assert "Refresh error" in msg
        assert "spoty_loop.log" in msg

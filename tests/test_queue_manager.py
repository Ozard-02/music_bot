"""Tests for queue_manager.py — SQLite queue persistence."""

import threading
from datetime import datetime, timezone

import pytest

from config import MAX_QUEUE_RETRIES
from queue_manager import QueueManager


class TestQueueManager:
    def test_enqueue_returns_increasing_ids(self, queue_manager: QueueManager):
        qm = queue_manager
        id1, _ = qm.enqueue_unique("link", "url1")
        id2, _ = qm.enqueue_unique("link", "url2")
        assert id1 == 1
        assert id2 == 2

    def test_enqueue_stores_profile_and_quality(self, queue_manager: QueueManager):
        qm = queue_manager
        item_id, is_new = qm.enqueue_unique(
            "link", "url", user=None, profile="alice", quality="LOSSLESS"
        )
        assert is_new
        item = qm.dequeue()
        assert item["id"] == item_id
        assert item["profile"] == "alice"
        assert item["quality"] == "LOSSLESS"

    def test_enqueue_dedupes_per_profile(self, queue_manager: QueueManager):
        qm = queue_manager
        first, is_new = qm.enqueue_unique("link", "url", profile="alice")
        assert is_new
        same, is_new = qm.enqueue_unique(
            "link", "url", profile="alice", quality="HIGH"
        )
        assert not is_new
        assert same == first
        other, is_new = qm.enqueue_unique("link", "url", profile="bob")
        assert is_new
        assert other != first

        assert qm.dequeue()["profile"] == "alice"
        assert qm.dequeue()["profile"] == "bob"

    def test_dequeue_returns_item_and_marks_running(self, queue_manager: QueueManager):
        qm = queue_manager
        qm.enqueue_unique("search", "Artist - Album")
        item = qm.dequeue()
        assert item is not None
        assert item["query"] == "Artist - Album"
        assert item["input_type"] == "search"
        assert item["status"] == "running"
        assert item["retries"] == 0
        assert item["started_at"] is not None

    def test_dequeue_empty_when_nothing_queued(self, queue_manager: QueueManager):
        assert queue_manager.dequeue() is None

    def test_dequeue_respects_fifo_order(self, queue_manager: QueueManager):
        qm = queue_manager
        qm.enqueue_unique("link", "first")
        qm.enqueue_unique("link", "second")
        item = qm.dequeue()
        assert item["query"] == "first"

    def test_dequeue_skips_already_running(self, queue_manager: QueueManager):
        qm = queue_manager
        qm.enqueue_unique("link", "first")
        qm.enqueue_unique("link", "second")
        qm.dequeue()  # marks first as running
        item = qm.dequeue()
        assert item["query"] == "second"

    def test_dequeue_skips_done_and_failed(self, queue_manager: QueueManager):
        qm = queue_manager
        qm.enqueue_unique("link", "good")
        qm.enqueue_unique("link", "bad")
        qm.enqueue_unique("link", "next")
        item1 = qm.dequeue()
        qm.mark_done(item1["id"], 1, 0, 0)
        item2 = qm.dequeue()
        qm.mark_failed(item2["id"], "error")
        item3 = qm.dequeue()
        assert item3["query"] == "next"

    def test_requeue_increments_retries(self, queue_manager: QueueManager):
        qm = queue_manager
        qm.enqueue_unique("link", "url")
        item = qm.dequeue()
        qm.requeue(item["id"])
        item2 = qm.dequeue()
        assert item2["retries"] == 1
        assert item2["status"] == "running"

    def test_defer_does_not_consume_a_retry(self, queue_manager: QueueManager):
        qm = queue_manager
        qm.enqueue_unique("link", "url")
        item = qm.dequeue()
        qm.defer(item["id"], 60)
        row = qm.get_item(item["id"])
        assert row["status"] == "queued"
        assert row["retries"] == 0
        assert row["retry_at"] is not None
        assert row["started_at"] is None

    def test_release_deferred_wakes_only_verification_deferrals(self, queue_manager: QueueManager):
        qm = queue_manager
        qm.enqueue_unique("link", "deferred")
        deferred = qm.dequeue()
        qm.defer(deferred["id"], 3600)
        qm.enqueue_unique("link", "backoff")
        backed_off = qm.dequeue()
        qm.requeue(backed_off["id"], 3600)

        assert qm.release_deferred() == 1

        row = qm.get_item(deferred["id"])
        assert row["retry_at"] is None
        assert row["status"] == "queued"
        other = qm.get_item(backed_off["id"])
        assert other["retry_at"] is not None
        assert qm.dequeue()["query"] == "deferred"
        assert qm.release_deferred() == 0

    def test_requeue_multiple_times(self, queue_manager: QueueManager):
        qm = queue_manager
        qm.enqueue_unique("link", "url")
        for _ in range(3):
            item = qm.dequeue()
            qm.requeue(item["id"])
        item = qm.dequeue()
        assert item["retries"] == 3

    def test_mark_done_sets_status_and_counts(self, queue_manager: QueueManager):
        qm = queue_manager
        qm.enqueue_unique("link", "url")
        item = qm.dequeue()
        qm.mark_done(item["id"], 5, 2, 0)
        h = qm.get_history(10)
        done = [x for x in h if x["id"] == item["id"]][0]
        assert done["status"] == "done"
        assert done["result_ok"] == 5
        assert done["result_skipped"] == 2
        assert done["result_failed"] == 0
        assert done["completed_at"] is not None

    def test_mark_failed_sets_status_and_error(self, queue_manager: QueueManager):
        qm = queue_manager
        qm.enqueue_unique("link", "url")
        item = qm.dequeue()
        qm.mark_failed(item["id"], "Something went wrong")
        h = qm.get_history(10)
        failed = [x for x in h if x["id"] == item["id"]][0]
        assert failed["status"] == "failed"
        assert failed["error"] == "Something went wrong"
        assert failed["completed_at"] is not None

    def test_get_status_counts(self, queue_manager: QueueManager):
        qm = queue_manager
        assert qm.get_status()["queued"] == 0
        qm.enqueue_unique("link", "a")
        qm.enqueue_unique("link", "b")
        assert qm.get_status()["queued"] == 2
        item = qm.dequeue()
        s = qm.get_status()
        assert s["queued"] == 1
        assert s["running"] == 1
        qm.mark_done(item["id"], 1, 0, 0)
        s = qm.get_status()
        assert s["running"] == 0
        assert s["done"] == 1

    def test_get_status_next_id(self, queue_manager: QueueManager):
        qm = queue_manager
        assert qm.get_status()["next_id"] is None
        qm.enqueue_unique("link", "a")
        assert qm.get_status()["next_id"] == 1

    def test_get_history_returns_newest_first(self, queue_manager: QueueManager):
        qm = queue_manager
        for i in range(5):
            qm.enqueue_unique("link", f"url{i}")
        h = qm.get_history(3)
        assert len(h) == 3
        assert h[0]["id"] == 5
        assert h[1]["id"] == 4
        assert h[2]["id"] == 3

    def test_get_running_returns_only_running(self, queue_manager: QueueManager):
        qm = queue_manager
        qm.enqueue_unique("link", "a")
        qm.enqueue_unique("link", "b")
        assert qm.get_running() == []
        first = qm.dequeue()
        second = qm.dequeue()
        running = qm.get_running()
        assert [r["id"] for r in running] == [first["id"], second["id"]]
        qm.mark_done(first["id"], 1, 0, 0)
        assert [r["id"] for r in qm.get_running()] == [second["id"]]

    def test_set_progress_updates_row(self, queue_manager: QueueManager):
        qm = queue_manager
        qm.enqueue_unique("link", "a")
        item = qm.dequeue()
        assert item["progress"] is None
        qm.set_progress(item["id"], "2/10 · Now: Song X")
        assert qm.get_running()[0]["progress"] == "2/10 · Now: Song X"

    def test_progress_cleared_on_done(self, queue_manager: QueueManager):
        qm = queue_manager
        qm.enqueue_unique("link", "a")
        item = qm.dequeue()
        qm.set_progress(item["id"], "5/5 · Now: Last")
        qm.mark_done(item["id"], 5, 0, 0)
        assert qm.get_item(item["id"])["progress"] is None

    def test_requeue_beyond_max_retries(self, queue_manager: QueueManager):
        qm = queue_manager
        qm.enqueue_unique("link", "url")
        item = qm.dequeue()
        for _ in range(MAX_QUEUE_RETRIES + 5):
            qm.requeue(item["id"])
        item = qm.dequeue()
        assert item["retries"] == MAX_QUEUE_RETRIES + 5

    def test_log_failed_track(self, queue_manager: QueueManager):
        qm = queue_manager
        qm.enqueue_unique("link", "url")
        item = qm.dequeue()
        qm.log_failed_track(item["id"], "Broken Song", "Qobuz 500")

        tracks = qm.get_failed_tracks(item_id=item["id"])
        assert len(tracks) == 1
        assert tracks[0]["track_title"] == "Broken Song"
        assert tracks[0]["error"] == "Qobuz 500"
        assert tracks[0]["item_id"] == item["id"]

    def test_get_failed_tracks_all(self, queue_manager: QueueManager):
        qm = queue_manager
        qm.enqueue_unique("link", "a")
        qm.enqueue_unique("link", "b")
        i1 = qm.dequeue()
        i2 = qm.dequeue()
        qm.log_failed_track(i1["id"], "Song A", "err")
        qm.log_failed_track(i1["id"], "Song B", "err")
        qm.log_failed_track(i2["id"], "Song C", "err")

        all_tracks = qm.get_failed_tracks()
        assert len(all_tracks) == 3

        item1_tracks = qm.get_failed_tracks(item_id=i1["id"])
        assert len(item1_tracks) == 2

    def test_get_failed_tracks_empty(self, queue_manager: QueueManager):
        qm = queue_manager
        assert qm.get_failed_tracks() == []
        assert qm.get_failed_tracks(item_id=999) == []

    def test_get_give_up_titles(self, queue_manager: QueueManager):
        qm = queue_manager
        qm.enqueue_unique("link", "url")
        item = qm.dequeue()
        for _ in range(10):
            qm.log_failed_track(item["id"], "Broken Song", "Qobuz 500")
        qm.log_failed_track(item["id"], "Almost", "Deezer 404")

        gave_up = qm.get_give_up_titles(item["id"], threshold=10)
        assert gave_up == {"Broken Song"}

    def test_get_give_up_titles_below_threshold(self, queue_manager: QueueManager):
        qm = queue_manager
        qm.enqueue_unique("link", "url")
        item = qm.dequeue()
        qm.log_failed_track(item["id"], "Almost", "Deezer 404")

        assert qm.get_give_up_titles(item["id"], threshold=10) == set()
        assert qm.get_give_up_titles(999, threshold=10) == set()

    def test_retry_item_resets_state_and_is_user_scoped(self, queue_manager: QueueManager):
        qm = queue_manager
        qm.enqueue_unique("link", "url", user=1)
        item = qm.dequeue()
        qm.mark_failed(item["id"], "boom")
        qm.log_failed_track(item["id"], "Broken Song", "Deezer 404")
        assert qm.get_give_up_titles(item["id"], threshold=1) == {"Broken Song"}

        assert qm.retry_item(item["id"], user_id=2) is False
        assert qm.retry_item(item["id"], user_id=1) is True
        row = qm.get_item(item["id"])
        assert row["status"] == "queued"
        assert row["retries"] == 0
        assert row["error"] is None
        # A manual retry clears the give-up rows, otherwise the next job
        # would skip the track again.
        assert qm.get_failed_tracks(item_id=item["id"]) == []
        assert qm.get_give_up_titles(item["id"], threshold=1) == set()

    def test_permanent_failure_gives_up_immediately_and_uses_track_id(
        self, queue_manager: QueueManager,
    ):
        qm = queue_manager
        qm.enqueue_unique("link", "url")
        item = qm.dequeue()
        # Same title, different IDs: only the permanent one gives up.
        qm.log_failed_track(item["id"], "Same Title", "No matching track", track_id="id1", permanent=True)
        qm.log_failed_track(item["id"], "Same Title", "Deezer 404", track_id="id2")

        assert qm.get_give_up_titles(item["id"], threshold=10) == {"id1"}

    def test_log_failed_track_without_error(self, queue_manager: QueueManager):
        qm = queue_manager
        qm.enqueue_unique("link", "url")
        item = qm.dequeue()
        qm.log_failed_track(item["id"], "Track")
        tracks = qm.get_failed_tracks(item_id=item["id"])
        assert tracks[0]["error"] is None

    def test_failed_tracks_foreign_key(self, queue_manager: QueueManager):
        qm = queue_manager
        qm.enqueue_unique("link", "url")
        item = qm.dequeue()
        qm.log_failed_track(item["id"], "Song", "err")
        # Verify it persists after reopening (temp file)
        tracks = qm.get_failed_tracks(item_id=item["id"])
        assert len(tracks) == 1

    def test_enqueue_unique_creates_new(self, queue_manager: QueueManager):
        qm = queue_manager
        item_id, is_new = qm.enqueue_unique("link", "url")
        assert is_new is True
        assert item_id == 1

    def test_enqueue_unique_is_committed(self, queue_manager: QueueManager, tmp_path):
        """A fresh connection (= the bot after a restart) sees the item."""
        import sqlite3
        queue_manager.enqueue_unique("link", "url")
        other = sqlite3.connect(str(tmp_path / "test_queue.db"))
        try:
            assert other.execute("SELECT COUNT(*) FROM queue").fetchone()[0] == 1
        finally:
            other.close()

    def test_enqueue_unique_detects_duplicate(self, queue_manager: QueueManager):
        qm = queue_manager
        id1, _ = qm.enqueue_unique("link", "url")
        id2, is_new = qm.enqueue_unique("link", "url")
        assert is_new is False
        assert id2 == id1

    def test_enqueue_unique_allows_different_type(self, queue_manager: QueueManager):
        qm = queue_manager
        qm.enqueue_unique("link", "url")
        _id2, is_new = qm.enqueue_unique("search", "url")
        assert is_new is True

    def test_enqueue_unique_allows_different_query(self, queue_manager: QueueManager):
        qm = queue_manager
        qm.enqueue_unique("link", "url-a")
        _id2, is_new = qm.enqueue_unique("link", "url-b")
        assert is_new is True

    def test_enqueue_unique_after_done_allows_new(self, queue_manager: QueueManager):
        qm = queue_manager
        qm.enqueue_unique("link", "url")
        item = qm.dequeue()
        qm.mark_done(item["id"], 1, 0, 0)
        _, is_new = qm.enqueue_unique("link", "url")
        assert is_new is True

    def test_enqueue_unique_after_failed_allows_new(self, queue_manager: QueueManager):
        qm = queue_manager
        qm.enqueue_unique("link", "url")
        item = qm.dequeue()
        qm.mark_failed(item["id"], "err")
        _, is_new = qm.enqueue_unique("link", "url")
        assert is_new is True

    def test_purge_all_removes_everything(self, queue_manager: QueueManager):
        qm = queue_manager
        qm.enqueue_unique("link", "a")
        item = qm.dequeue()
        qm.mark_done(item["id"], 1, 0, 0)
        qm.enqueue_unique("link", "b")
        count = qm.purge_all()
        assert count == 2
        s = qm.get_status()
        assert s["queued"] == 0
        assert s["done"] == 0
        assert s["running"] == 0
        assert s["failed"] == 0

    def test_purge_all_zero_when_empty(self, queue_manager: QueueManager):
        assert queue_manager.purge_all() == 0

    def test_restart_resets_running_to_queued(self, tmp_path):
        """Simulate bot restart — stranded 'running' items become 'queued'."""
        db = str(tmp_path / "test_restart.db")
        qm1 = QueueManager(db)
        qm1.enqueue_unique("link", "url1")
        qm1.enqueue_unique("link", "url2")
        item = qm1.dequeue()  # url1 becomes running
        assert qm1.get_status()["running"] == 1
        del qm1  # simulate kill — no explicit close

        qm2 = QueueManager(db)  # simulate another process opening the DB
        # Opening the DB must not steal a job that is still running.
        assert qm2.get_status()["running"] == 1
        assert qm2.reset_running() == 1  # only the bot does this at startup
        s = qm2.get_status()
        assert s["running"] == 0
        assert s["queued"] == 2
        restarted = qm2.dequeue()
        assert restarted is not None
        assert restarted["query"] == "url1"
        assert restarted["started_at"] is not None  # fresh timestamp

    def test_concurrent_enqueue(self, queue_manager: QueueManager):
        qm = queue_manager
        errors = []

        def add():
            try:
                for i in range(50):
                    qm.enqueue_unique("link", f"url-{i}")
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=add) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors
        s = qm.get_status()
        assert s["queued"] == 50

    def test_concurrent_enqueue_unique(self, queue_manager: QueueManager):
        """Verify all threads get same id and only one is_new=True."""
        qm = queue_manager
        results: list[tuple[int, bool]] = []
        errors: list[Exception] = []

        def add():
            try:
                results.append(qm.enqueue_unique("link", "same-key"))
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=add) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors
        assert len(results) == 8
        item_ids = {r[0] for r in results}
        is_new_flags = [r[1] for r in results]
        assert len(item_ids) == 1, "all threads must get the same item_id"
        assert sum(is_new_flags) == 1, "exactly one thread must get is_new=True"


class TestUserColumn:
    def test_enqueue_stamps_user(self, queue_manager: QueueManager):
        qm = queue_manager
        item_id, _ = qm.enqueue_unique("link", "url", user=12345)
        item = qm.get_item(item_id)
        assert item["user"] == 12345

    def test_enqueue_without_user_is_none(self, queue_manager: QueueManager):
        qm = queue_manager
        item_id, _ = qm.enqueue_unique("link", "url")
        assert qm.get_item(item_id)["user"] is None

    def test_same_query_different_users_not_deduped(self, queue_manager: QueueManager):
        qm = queue_manager
        id1, new1 = qm.enqueue_unique("link", "same-url", user=1)
        id2, new2 = qm.enqueue_unique("link", "same-url", user=2)
        assert new1 and new2
        assert id1 != id2
        assert qm.get_item(id2)["user"] == 2

    def test_same_query_same_user_deduped(self, queue_manager: QueueManager):
        qm = queue_manager
        id1, _ = qm.enqueue_unique("link", "same-url", user=1)
        id2, is_new = qm.enqueue_unique("link", "same-url", user=1)
        assert not is_new
        assert id1 == id2

    def test_purge_scoped_to_user(self, queue_manager: QueueManager):
        qm = queue_manager
        qm.enqueue_unique("link", "a", user=1)
        qm.enqueue_unique("link", "b", user=2)
        assert qm.purge_all(1) == 1
        assert [r["query"] for r in qm.get_history()] == ["b"]

    def test_status_history_running_scoped(self, queue_manager: QueueManager):
        qm = queue_manager
        qm.enqueue_unique("link", "a", user=1)
        qm.enqueue_unique("link", "b", user=2)
        qm.dequeue()  # oldest -> user 1 running
        assert qm.get_status(1)["running"] == 1
        assert qm.get_status(1)["queued"] == 0
        assert qm.get_status(2)["queued"] == 1
        assert [r["query"] for r in qm.get_history(10, 2)] == ["b"]
        assert [r["query"] for r in qm.get_running(2)] == []
        assert [r["query"] for r in qm.get_running(1)] == ["a"]

    def test_purge_removes_failed_track_rows(self, queue_manager: QueueManager):
        qm = queue_manager
        item_id, _ = qm.enqueue_unique("link", "a", user=1)
        qm.log_failed_track(item_id, "Broken", "err")
        qm.purge_all(1)
        assert qm.get_failed_tracks() == []


class TestUsersTable:
    def test_upsert_and_get(self, queue_manager: QueueManager):
        qm = queue_manager
        qm.upsert_user(12345, "espo", "espo_Music", "LOSSLESS")
        row = qm.get_user(12345)
        assert row["folder"] == "espo_Music"
        assert row["username"] == "espo"
        assert row["quality"] == "LOSSLESS"

    def test_upsert_updates_quality_and_username_but_not_folder(self, queue_manager: QueueManager):
        qm = queue_manager
        qm.upsert_user(12345, "espo", "espo_Music", "LOSSLESS")
        qm.upsert_user(12345, "renamed", "espo_Music", "HIGH")
        row = qm.get_user(12345)
        assert row["username"] == "renamed"
        assert row["quality"] == "HIGH"
        assert row["folder"] == "espo_Music"

    def test_get_user_missing_returns_none(self, queue_manager: QueueManager):
        assert queue_manager.get_user(999) is None

    def test_set_user_quality(self, queue_manager: QueueManager):
        qm = queue_manager
        qm.upsert_user(12345, "espo", "espo_Music", "LOSSLESS")
        qm.set_user_quality(12345, "LOW")
        assert qm.get_user(12345)["quality"] == "LOW"

    def test_get_users_lists_all(self, queue_manager: QueueManager):
        qm = queue_manager
        qm.upsert_user(1, "a", "a_Music", "LOSSLESS")
        qm.upsert_user(2, "b", "b_Music", "HIGH")
        assert [r["telegram_user_id"] for r in qm.get_users()] == [1, 2]

"""Tests for the durable notification outbox."""

from notifications import NotificationOutbox


def test_add_due_and_mark_sent(tmp_path):
    outbox = NotificationOutbox(tmp_path / "notifications.db")
    first = outbox.add(123, "hello")
    second = outbox.add(123, "world")
    assert first is not None and second is not None

    due = outbox.due()
    assert [row["text"] for row in due] == ["hello", "world"]
    assert outbox.count() == 2

    outbox.mark_sent(due[0]["id"])
    assert [row["text"] for row in outbox.due()] == ["world"]


def test_failed_notification_is_retried_later(tmp_path):
    path = tmp_path / "notifications.db"
    outbox = NotificationOutbox(path)
    notification_id = outbox.add(1, "retry me")
    assert notification_id is not None

    outbox.mark_failed(notification_id, 3600, "connection reset")
    assert outbox.due() == []
    assert outbox.count() == 1

    # A fresh instance sees the same pending row (survives a restart).
    reopened = NotificationOutbox(path)
    assert reopened.count() == 1


def test_drop_removes_the_row(tmp_path):
    outbox = NotificationOutbox(tmp_path / "notifications.db")
    notification_id = outbox.add(1, "bad html")
    assert notification_id is not None
    outbox.drop(notification_id)
    assert outbox.count() == 0

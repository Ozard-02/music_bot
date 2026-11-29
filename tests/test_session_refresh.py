"""Focused tests for the session refresh due-window logic."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from session_refresh import _refresh_due


def _client(*, expires_in: timedelta | None, refresh_in: timedelta | None):
    now = datetime.now(timezone.utc)
    return SimpleNamespace(
        expires_at=(now + expires_in).isoformat() if expires_in is not None else "",
        refresh_after=(now + refresh_in).isoformat() if refresh_in is not None else "",
    )


def test_due_when_refresh_after_equals_expiry_inside_lead():
    # The gateway has returned refresh_after == expires_at; the local margin
    # must still renew with time to spare.
    client = _client(expires_in=timedelta(minutes=30), refresh_in=timedelta(minutes=30))
    assert _refresh_due(client) is True


def test_due_one_hour_before_expiry():
    client = _client(expires_in=timedelta(hours=1), refresh_in=timedelta(hours=1))
    assert _refresh_due(client) is True


def test_not_due_three_hours_before_expiry():
    client = _client(expires_in=timedelta(hours=3), refresh_in=timedelta(hours=3))
    assert _refresh_due(client) is False


def test_due_when_refresh_after_already_passed():
    client = _client(expires_in=timedelta(hours=4), refresh_in=timedelta(minutes=-5))
    assert _refresh_due(client) is True


def test_not_due_without_timestamps():
    assert _refresh_due(_client(expires_in=None, refresh_in=None)) is False

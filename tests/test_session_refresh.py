"""Focused tests for the session refresh due-window logic."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from session_refresh import _refresh_due, _refresh_is_final


def _client(*, expires_in: timedelta | None, refresh_in: timedelta | None):
    now = datetime.now(timezone.utc)
    return SimpleNamespace(
        expires_at=(now + expires_in).isoformat() if expires_in is not None else "",
        refresh_after=(now + refresh_in).isoformat() if refresh_in is not None else "",
    )


def test_final_when_refresh_after_equals_expiry():
    client = _client(expires_in=timedelta(minutes=30), refresh_in=timedelta(minutes=30))
    assert _refresh_is_final(client) is True


def test_final_when_refresh_after_is_after_expiry():
    client = _client(expires_in=timedelta(minutes=30), refresh_in=timedelta(minutes=31))
    assert _refresh_is_final(client) is True


def test_not_final_with_normal_two_hour_lead():
    client = _client(expires_in=timedelta(hours=4), refresh_in=timedelta(hours=2))
    assert _refresh_is_final(client) is False


def test_not_due_at_the_24h_cap_even_inside_the_lead():
    # The gateway has returned refresh_after == expires_at: this is the last
    # expiry.  Refreshing again gets 401 and clears a still-valid session.
    client = _client(expires_in=timedelta(minutes=30), refresh_in=timedelta(minutes=30))
    assert _refresh_due(client) is False


def test_due_one_hour_before_expiry_with_passed_refresh():
    client = _client(expires_in=timedelta(hours=1), refresh_in=timedelta(minutes=-5))
    assert _refresh_due(client) is True


def test_not_due_three_hours_before_expiry():
    client = _client(expires_in=timedelta(hours=3), refresh_in=timedelta(hours=1))
    assert _refresh_due(client) is False


def test_due_when_refresh_after_already_passed():
    client = _client(expires_in=timedelta(hours=4), refresh_in=timedelta(minutes=-5))
    assert _refresh_due(client) is True


def test_not_due_without_timestamps():
    assert _refresh_due(_client(expires_in=None, refresh_in=None)) is False
    assert _refresh_is_final(_client(expires_in=None, refresh_in=None)) is False

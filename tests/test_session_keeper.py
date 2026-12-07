"""The workstation keeper must recognise the gateway's 24h cap."""

from datetime import datetime, timedelta, timezone

from scripts.session_keeper import _needs_reseed


def _status(*, expires_in: timedelta, refresh_in: timedelta | None, state="active"):
    now = datetime.now(timezone.utc)
    expires = (now + expires_in).isoformat()
    refresh = (now + refresh_in).isoformat() if refresh_in is not None else None
    return {
        "results": [
            {
                "name": "deezer",
                "state": state,
                "expires_at": expires,
                "refresh_after": refresh,
            },
            {
                "name": "qobuz-web",
                "state": state,
                "expires_at": expires,
                "refresh_after": refresh,
            },
        ]
    }


def test_healthy_normal_session_needs_no_reseed():
    need, reasons = _needs_reseed(
        _status(expires_in=timedelta(hours=4), refresh_in=timedelta(hours=2))
    )
    assert need is False
    assert reasons == []


def test_refresh_after_equal_expiry_is_the_cap():
    need, reasons = _needs_reseed(
        _status(expires_in=timedelta(hours=4), refresh_in=timedelta(hours=4))
    )
    assert need is True
    assert any("24h cap" in reason for reason in reasons)


def test_expired_needs_reseed():
    need, reasons = _needs_reseed(
        _status(expires_in=timedelta(minutes=-5), refresh_in=None, state="expired")
    )
    assert need is True
    assert any("expired" in reason for reason in reasons)


def test_near_expiry_needs_reseed():
    need, reasons = _needs_reseed(
        _status(expires_in=timedelta(minutes=30), refresh_in=timedelta(hours=-2))
    )
    assert need is True
    assert any("<1h" in reason for reason in reasons)


def test_failure_state_and_recovery(tmp_path, monkeypatch):
    import scripts.session_keeper as keeper

    monkeypatch.setattr(keeper, "DATA", tmp_path)
    monkeypatch.setattr(keeper, "STATE", tmp_path / "keeper_state.json")

    first = keeper._record_failure(["deezer"], "turnstile failed")
    assert first["consecutive_failures"] == 1
    second = keeper._record_failure(["deezer", "qobuz-web"], "turnstile failed")
    assert second["consecutive_failures"] == 2
    assert second["providers"] == ["deezer", "qobuz-web"]

    recovered = keeper._record_success()
    assert recovered["consecutive_failures"] == 0
    assert recovered["providers"] == []

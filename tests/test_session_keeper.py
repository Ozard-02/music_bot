"""The workstation keeper must recognise the gateway's 24h cap."""

from datetime import datetime, timedelta, timezone

from scripts.session_keeper import _needs_reseed


def _status(*, expires_in: timedelta, refresh_in: timedelta | None, state="active"):
    from scripts.session_keeper import REQUIRED

    now = datetime.now(timezone.utc)
    expires = (now + expires_in).isoformat()
    refresh = (now + refresh_in).isoformat() if refresh_in is not None else None
    return {
        "results": [
            {
                "name": name,
                "state": state,
                "expires_at": expires,
                "refresh_after": refresh,
            }
            for name in REQUIRED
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


def test_copy_writes_group_readable_session_files(tmp_path, monkeypatch):
    import scripts.session_keeper as keeper

    source = tmp_path / "zarz-v2-57befc3493a9748e.json"
    source.write_text("{}", encoding="utf-8")
    calls = []

    def fake_active_files(names=None):
        assert names == {"deezer"}
        return [source]

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))

        class Result:
            returncode = 0
            stderr = b""

        return Result()

    monkeypatch.setattr(keeper, "_active_files", fake_active_files)
    monkeypatch.setattr(keeper.subprocess, "run", fake_run)
    monkeypatch.setattr(keeper, "log", lambda message: None)

    keeper._copy("truenas", "/mnt/TB2/VM/spotiflac/signed_sessions", {"deezer"})

    command = calls[0][0][-1]
    assert "chmod 660" in command
    assert command.endswith(".json.tmp /mnt/TB2/VM/spotiflac/signed_sessions/zarz-v2-57befc3493a9748e.json")


def test_backoff_remaining_parses_remote_output(monkeypatch):
    import scripts.session_keeper as keeper

    future = datetime.now(timezone.utc).timestamp() + 600
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)

        class Result:
            returncode = 0
            stdout = '{"failures": 2, "not_before": ' + str(future) + "}\n"
            stderr = ""

        return Result()

    monkeypatch.setattr(keeper.subprocess, "run", fake_run)

    remaining = keeper._nas_backoff_remaining("truenas")

    assert 550 <= remaining <= 601
    # OpenSSH joins argv with spaces: the remote loop must be one argument,
    # not ["ssh", nas, "sh", "-c", ...].
    assert calls[0][:2] == ["ssh", "truenas"]
    assert len(calls[0]) == 3
    assert calls[0][2].startswith("find ")
    assert calls[0][2].endswith("-exec echo \\;")


def test_clear_backoff_uses_single_remote_command(monkeypatch):
    import scripts.session_keeper as keeper

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)

        class Result:
            returncode = 0
            stdout = ""
            stderr = ""

        return Result()

    monkeypatch.setattr(keeper.subprocess, "run", fake_run)

    keeper._clear_backoff("truenas")

    assert len(calls[0]) == 3
    assert calls[0][2].startswith("find ")
    assert calls[0][2].endswith("-delete")
    assert ".zarz-v2-*.auth-backoff.json" in calls[0][2]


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

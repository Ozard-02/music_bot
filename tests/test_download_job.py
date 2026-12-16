"""Tests for download_job.py — the subprocess side of the JSON-lines protocol."""

import io
import json
import logging

import pytest

import download_job
from downloader import DownloadResult


def test_main_without_log_path_lets_setup_logger_choose(monkeypatch, capsys):
    """A missing log_path must fall back to the mounted data dir, not /app.

    setup_logger(None) resolves SPOTIFLAC_DATA_DIR/spoty_loop.log; passing a
    relative/fallback path like /app/spoty_loop.log crashes an unprivileged
    container before logging is configured.
    """
    seen = []
    logger = logging.getLogger("test.download_job")

    def fake_setup_logger(path=None):
        seen.append(path)
        return logger

    async def fake_job(spec, log):
        return DownloadResult()

    monkeypatch.setattr(download_job, "setup_logger", fake_setup_logger)
    monkeypatch.setattr(download_job, "_job", fake_job)
    monkeypatch.setattr(
        download_job.sys,
        "stdin",
        io.StringIO(json.dumps({"type": "link", "url": "x"}) + "\n"),
    )

    assert download_job.main() == 0
    assert seen == [None]


@pytest.mark.asyncio
async def test_progress_events_reach_stdout(monkeypatch, capsys):
    """Each per-track progress callback must emit a protocol line.

    The parent's /status display and its stall watchdog both live on these
    lines: a job that never emits progress looks hung after stall_timeout.
    """
    async def fake_run_url(url, cfg, logger, skip_titles, progress_cb, failure_cb):
        progress_cb(1, 2, "First", "qobuz")
        progress_cb(2, 2, "Second", "deezer")
        return DownloadResult()

    monkeypatch.setattr(download_job, "run_url", fake_run_url)
    await download_job._job(
        {"type": "link", "url": "https://open.spotify.com/album/x", "cfg": {}},
        logging.getLogger("test"),
    )
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    progress = [e for e in events if e["event"] == "progress"]
    assert [(e["done"], e["total"], e["title"]) for e in progress] == [
        (1, 2, "First"), (2, 2, "Second"),
    ]


@pytest.mark.asyncio
async def test_deezer_link_routes_to_run_deezer(monkeypatch):
    calls: list[str] = []

    async def fake_run_deezer(url, cfg, logger, skip_titles, progress_cb, failure_cb):
        calls.append("deezer")
        return DownloadResult(ok=1, total=1)

    async def fake_run_url(url, cfg, logger, skip_titles, progress_cb, failure_cb):
        calls.append("spotify")
        return DownloadResult(ok=1, total=1)

    monkeypatch.setattr(download_job, "run_deezer", fake_run_deezer)
    monkeypatch.setattr(download_job, "run_url", fake_run_url)

    result = await download_job._job(
        {
            "type": "link",
            "url": "https://www.deezer.com/track/3135553",
            "cfg": {},
        },
        logging.getLogger("test"),
    )
    assert result.ok == 1
    assert calls == ["deezer"]

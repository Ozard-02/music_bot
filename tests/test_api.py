"""Tests for the HTTP API used by Laila (no network, no SpotiFLAC)."""

from __future__ import annotations

import json
import logging
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

from api import (
    ApiApp,
    CoverCache,
    SearchError,
    SearchRunner,
    SpotifyAuth,
    allowed_cover_url,
    canonical_deezer_url,
    canonical_spotify_url,
    create_server,
    make_search_provider,
    start_api_thread,
)
from library import QUALITY_CHOICES
from queue_manager import QueueManager
from spotify_credentials import set_access_token, set_client_credentials

TOKEN = "test-token"
ORIGIN = "http://localhost:8081"


class Client:
    _DEFAULT = object()

    def __init__(self, base: str, token: str = TOKEN):
        self.base = base
        self.token = token

    def request(self, method: str, path: str, body=None, token: str | None = None, headers=None, raw_body=None):
        data = None
        request_headers = dict(headers or {})
        if raw_body is not None:
            data = raw_body
            request_headers.setdefault("Content-Length", str(len(raw_body)))
        elif body is not None:
            data = json.dumps(body).encode()
            request_headers.setdefault("Content-Type", "application/json")
        if token is not None:
            request_headers["Authorization"] = f"Bearer {token}"
        request = urllib.request.Request(
            self.base + path,
            data=data,
            headers=request_headers,
            method=method,
        )
        try:
            response = urllib.request.urlopen(request, timeout=5)
            return response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read()

    def json(self, method: str, path: str, body=None, token=_DEFAULT, headers=None):
        auth = self.token if token is self._DEFAULT else token
        status, response_headers, raw = self.request(method, path, body, auth, headers)
        payload = json.loads(raw.decode()) if raw else None
        return status, response_headers, payload


@pytest.fixture
def api(tmp_path: Path):
    search_calls: list[tuple[str, int]] = []
    cover_calls: list[str] = []

    def fake_search(query: str, limit: int) -> dict:
        search_calls.append((query, limit))
        return {
            "tracks": [
                {
                    "id": "track-1",
                    "title": "One More Time",
                    "artists": "Daft Punk",
                    "album": "Discovery",
                    "durationMs": 320357,
                    "url": "https://open.spotify.com/track/track-1",
                    "cover": "https://i.scdn.co/image/abc123",
                    "explicit": False,
                },
                {
                    "id": "track-2",
                    "title": "Bad cover",
                    "artists": "Someone",
                    "album": "Elsewhere",
                    "durationMs": 1000,
                    "url": "https://open.spotify.com/track/track-2",
                    "cover": "https://evil.example/image.jpg",
                    "explicit": False,
                },
            ],
            "albums": [
                {
                    "id": "album-1",
                    "name": "Discovery",
                    "artists": "Daft Punk",
                    "releaseDate": "2001-03-12",
                    "url": "https://open.spotify.com/album/album-1",
                    "cover": "https://mosaic.scdn.co/640/abc",
                }
            ],
            "playlists": [
                {
                    "id": "playlist-1",
                    "name": "French Touch",
                    "owner": "espo",
                    "url": "https://open.spotify.com/playlist/playlist-1",
                    "cover": "https://pickasso.spotifycdn.com/image/abc/en",
                }
            ],
        }

    def fake_cover(url: str):
        cover_calls.append(url)
        return b"fake-image", "image/png"

    app = ApiApp(
        token=TOKEN,
        queue=QueueManager(str(tmp_path / "queue.db")),
        search=SearchRunner(fake_search, ttl=60),
        covers=CoverCache(fetcher=fake_cover),
        cors_origins=(ORIGIN,),
        queue_user=None,
        version="test",
    )
    server = create_server("127.0.0.1", 0, app)
    # The default 0.5s poll interval makes every teardown wait up to half a
    # second. These tests are synchronous and local, so poll much faster.
    thread = threading.Thread(
        target=lambda: server.serve_forever(poll_interval=0.05),
        daemon=True,
    )
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield {
            "client": Client(base),
            "app": app,
            "queue": app.queue,
            "search_calls": search_calls,
            "cover_calls": cover_calls,
        }
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------


def test_health_requires_token(api):
    client = api["client"]
    status, _, body = client.json("GET", "/api/health", token=None)
    assert status == 401
    assert body["error"] == "unauthorized"


def test_health_rejects_wrong_token(api):
    status, _, body = api["client"].json("GET", "/api/health", token="wrong")
    assert status == 401
    assert body["message"] == "Invalid bearer token"


def test_health_ok(api):
    status, _, body = api["client"].json("GET", "/api/health")
    assert status == 200
    assert body == {
        "ok": True,
        "service": "spoty_loop",
        "version": "test",
        "queue": {"profiles": True, "qualities": QUALITY_CHOICES},
    }


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------


def test_search_requires_token(api):
    status, _, _ = api["client"].json("GET", "/api/search?q=daft", token=None)
    assert status == 401


def test_search_shape_and_cover_proxy(api):
    status, headers, body = api["client"].json(
        "GET",
        "/api/search?" + urllib.parse.urlencode({"q": "one more time", "limit": 2}),
    )
    assert status == 200
    assert headers["Server-Timing"].startswith("search;dur=")
    assert body["query"] == "one more time"
    assert [track["id"] for track in body["tracks"]] == ["track-1", "track-2"]
    assert body["tracks"][0]["coverUrl"].startswith("/api/cover?u=")
    assert body["tracks"][1]["coverUrl"] is None
    assert "cover" not in body["tracks"][0]
    assert body["albums"][0]["coverUrl"].startswith("/api/cover?u=")
    assert body["playlists"][0]["coverUrl"].startswith("/api/cover?u=")
    assert api["search_calls"] == [("one more time", 2)]


def test_search_limit_is_clamped(api):
    api["client"].json("GET", "/api/search?q=x&limit=999")
    api["client"].json("GET", "/api/search?q=y&limit=0")
    assert api["search_calls"][0] == ("x", 50)
    assert api["search_calls"][1] == ("y", 1)


def test_search_cache_hits_do_not_rerun(api):
    api["client"].json("GET", "/api/search?" + urllib.parse.urlencode({"q": "Daft Punk"}))
    api["client"].json("GET", "/api/search?" + urllib.parse.urlencode({"q": "daft punk"}))
    api["client"].json("GET", "/api/search?" + urllib.parse.urlencode({"q": "Beyonce"}))
    api["client"].json("GET", "/api/search?" + urllib.parse.urlencode({"q": "Beyoncé"}))
    assert len(api["search_calls"]) == 2


def test_search_cache_normalizes_accents_and_whitespace():
    calls: list[tuple[str, int]] = []

    def runner(query: str, limit: int) -> dict:
        calls.append((query, limit))
        return {"tracks": [], "albums": [], "playlists": []}

    search = SearchRunner(runner, ttl=60)
    search.search("  Beyoncé   Knowles ", 3)
    search.search("beyonce knowles", 3)
    search.search("BEYONCE   KNOWLES", 3)
    assert calls == [("  Beyoncé   Knowles ", 3)]


def test_search_empty_query(api):
    status, _, body = api["client"].json("GET", "/api/search?q=%20")
    assert status == 400
    assert body["error"] == "invalid_request"


def test_search_spotify_blocked(api):
    def blocked(query, limit):
        raise SearchError("spotify_blocked", 503, "Spotify is rate-limiting")

    api["app"].search = SearchRunner(blocked)
    status, headers, body = api["client"].json("GET", "/api/search?q=x")
    assert status == 503
    assert headers["Retry-After"] == "1800"
    assert body["error"] == "spotify_blocked"


def test_artist_route_returns_discography(api, monkeypatch):
    import api as api_module

    def fake_artist(artist_id: str, limit: int, timeout: int) -> dict:
        assert (artist_id, limit, timeout) == ("27", 5, 15)
        return {
            "artist": {"id": "27", "name": "Daft Punk", "nbAlbum": 1, "nbFan": 2},
            "albums": [
                {
                    "id": "302127",
                    "name": "Discovery",
                    "artists": "Daft Punk",
                    "releaseDate": "2001-03-12",
                    "nbTracks": 14,
                }
            ],
        }

    monkeypatch.setattr(api_module, "deezer_artist_detail", fake_artist)
    status, _, body = api["client"].json("GET", "/api/artist/27?limit=5")
    assert status == 200
    assert body["artist"]["name"] == "Daft Punk"
    assert body["albums"][0]["id"] == "302127"
    assert body["albums"][0]["nbTracks"] == 14


def test_album_route_returns_ordered_tracks(api, monkeypatch):
    import api as api_module

    def fake_album(album_id: str, limit: int, timeout: int) -> dict:
        assert (album_id, limit, timeout) == ("302127", 500, 15)
        return {
            "album": {"id": "302127", "name": "Discovery", "artists": "Daft Punk"},
            "tracks": [
                {
                    "id": "1",
                    "title": "One More Time",
                    "artists": "Daft Punk",
                    "album": "Discovery",
                    "trackPosition": 1,
                    "diskNumber": 1,
                    "durationMs": 320000,
                    "url": "https://www.deezer.com/track/1",
                },
                {
                    "id": "2",
                    "title": "Aerodynamic",
                    "artists": "Daft Punk",
                    "album": "Discovery",
                    "trackPosition": 2,
                    "diskNumber": 1,
                    "durationMs": 200000,
                    "url": "https://www.deezer.com/track/2",
                },
            ],
        }

    monkeypatch.setattr(api_module, "deezer_album_detail", fake_album)
    status, _, body = api["client"].json("GET", "/api/album/302127")
    assert status == 200
    assert [track["id"] for track in body["tracks"]] == ["1", "2"]


# ---------------------------------------------------------------------------
# Queue
# ---------------------------------------------------------------------------


def test_enqueue_canonicalizes_and_dedupes(api):
    payload = {
        "urls": [
            "https://open.spotify.com/track/0DiWol3AO6WpXZgp0goxAV?si=abc",
            "https://open.spotify.com/track/0DiWol3AO6WpXZgp0goxAV",
        ]
    }
    status, _, body = api["client"].json("POST", "/api/queue", payload)
    assert status == 200
    assert body["queued"] == 1
    assert body["duplicates"] == 1
    assert body["invalid"] == 0
    assert body["items"][0]["url"] == "https://open.spotify.com/track/0DiWol3AO6WpXZgp0goxAV"
    item = api["queue"].get_item(body["items"][0]["id"])
    assert item["query"] == "https://open.spotify.com/track/0DiWol3AO6WpXZgp0goxAV"

    status, _, body = api["client"].json(
        "POST",
        "/api/queue",
        {"urls": ["https://open.spotify.com/track/0DiWol3AO6WpXZgp0goxAV"]},
    )
    assert status == 200
    assert body["queued"] == 0
    assert body["duplicates"] == 1


def test_enqueue_accepts_and_dedupes_deezer_links(api):
    payload = {
        "urls": [
            "https://www.deezer.com/it/track/3135553?utm_source=x",
            "https://deezer.com/track/3135553",
        ]
    }
    status, _, body = api["client"].json("POST", "/api/queue", payload)
    assert status == 200
    assert body["queued"] == 1
    assert body["duplicates"] == 1
    assert body["invalid"] == 0
    assert body["items"][0]["url"] == "https://www.deezer.com/track/3135553"
    item = api["queue"].get_item(body["items"][0]["id"])
    assert item["query"] == "https://www.deezer.com/track/3135553"


def test_enqueue_rejects_invalid_links(api):
    payload = {
        "urls": [
            "not a link",
            "https://open.spotify.com/artist/0DiWol3AO6WpXZgp0goxAV",
            "spotify:track:0DiWol3AO6WpXZgp0goxAV",
        ]
    }
    status, _, body = api["client"].json("POST", "/api/queue", payload)
    assert status == 200
    assert body["queued"] == 1
    assert body["invalid"] == 2


def test_enqueue_requires_non_empty_list(api):
    status, _, body = api["client"].json("POST", "/api/queue", {"urls": []})
    assert status == 400
    assert body["error"] == "invalid_request"


def test_enqueue_rejects_too_many(api):
    urls = [f"spotify:track:{'a' * 22}" for _ in range(101)]
    status, _, body = api["client"].json("POST", "/api/queue", {"urls": urls})
    assert status == 400
    assert "at most" in body["message"]


def test_enqueue_uses_configured_user(api):
    api["app"].queue_user = 12345
    status, _, body = api["client"].json(
        "POST",
        "/api/queue",
        {"urls": ["spotify:track:0DiWol3AO6WpXZgp0goxAV"]},
    )
    assert status == 200
    item = api["queue"].get_item(body["items"][0]["id"])
    assert item["user"] == 12345
    assert item["profile"] is None
    assert item["quality"] is None


def test_enqueue_stores_profile_and_quality(api):
    status, _, body = api["client"].json(
        "POST",
        "/api/queue",
        {
            "urls": ["https://www.deezer.com/track/3135553"],
            "profile": " espo ",
            "quality": "hi_res_lossless",
        },
    )
    assert status == 200
    assert body["queued"] == 1
    item = api["queue"].get_item(body["items"][0]["id"])
    assert item["profile"] == "espo"
    assert item["quality"] == "HI_RES_LOSSLESS"
    assert body["items"][0]["profile"] == "espo"
    assert body["items"][0]["quality"] == "HI_RES_LOSSLESS"


def test_enqueue_dedupes_per_profile(api):
    url = "https://www.deezer.com/track/3135553"

    def queue(profile: str):
        status, _, body = api["client"].json(
            "POST", "/api/queue", {"urls": [url], "profile": profile}
        )
        assert status == 200
        return body

    alice = queue("alice")
    alice_again = queue("alice")
    bob = queue("bob")

    assert alice["queued"] == 1
    assert alice_again["queued"] == 0
    assert alice_again["duplicates"] == 1
    assert bob["queued"] == 1
    assert bob["items"][0]["id"] != alice["items"][0]["id"]


def test_enqueue_rejects_invalid_profile(api):
    for profile in ["a/b", "a\\b", "..", "x" * 101, 123, "line\nbreak"]:
        status, _, body = api["client"].json(
            "POST",
            "/api/queue",
            {"urls": ["https://www.deezer.com/track/3135553"], "profile": profile},
        )
        assert status == 400
        assert body["error"] == "invalid_profile"


def test_enqueue_rejects_invalid_quality(api):
    status, _, body = api["client"].json(
        "POST",
        "/api/queue",
        {"urls": ["https://www.deezer.com/track/3135553"], "quality": "FLAC"},
    )
    assert status == 400
    assert body["error"] == "invalid_quality"
    assert "LOSSLESS" in body["message"]


def test_enqueue_empty_body(api):
    status, _, raw = api["client"].request(
        "POST", "/api/queue", raw_body=b"", token=TOKEN
    )
    assert status == 400
    assert json.loads(raw)["error"] == "invalid_request"


def test_enqueue_invalid_json(api):
    status, _, raw = api["client"].request(
        "POST",
        "/api/queue",
        headers={"Content-Type": "application/json"},
        raw_body=b"{",
        token=TOKEN,
    )
    assert status == 400
    assert json.loads(raw)["error"] == "invalid_request"


# ---------------------------------------------------------------------------
# Covers and CORS
# ---------------------------------------------------------------------------


def test_cover_proxy(api):
    target = "https://i.scdn.co/image/abc123"
    status, headers, body = api["client"].request(
        "GET", "/api/cover?" + urllib.parse.urlencode({"u": target})
    )
    assert status == 200
    assert headers["Content-Type"] == "image/png"
    assert body == b"fake-image"
    assert api["cover_calls"] == [target]


def test_cover_proxy_allows_deezer_host(api):
    target = "https://cdn-images.dzcdn.net/images/cover/abc/1000x1000.jpg"
    status, _, body = api["client"].request(
        "GET", "/api/cover?" + urllib.parse.urlencode({"u": target})
    )
    assert status == 200
    assert body == b"fake-image"
    assert api["cover_calls"] == [target]


def test_cover_rejects_non_spotify_host(api):
    status, _, _ = api["client"].request(
        "GET",
        "/api/cover?"
        + urllib.parse.urlencode({"u": "https://evil.example/image/abc"}),
        token=None,
    )
    assert status == 404


def test_cover_allows_only_https(api):
    status, _, _ = api["client"].request(
        "GET",
        "/api/cover?" + urllib.parse.urlencode({"u": "http://i.scdn.co/image/abc"}),
        token=None,
    )
    assert status == 404


def test_cors_preflight_allowed(api):
    status, headers, _ = api["client"].request(
        "OPTIONS",
        "/api/search",
        headers={"Origin": ORIGIN, "Access-Control-Request-Method": "GET"},
    )
    assert status == 204
    assert headers["Access-Control-Allow-Origin"] == ORIGIN
    assert "Authorization" in headers["Access-Control-Allow-Headers"]
    assert headers["Access-Control-Max-Age"] == "86400"


def test_cors_unknown_origin_gets_no_header(api):
    status, headers, _ = api["client"].request(
        "OPTIONS",
        "/api/search",
        headers={"Origin": "https://evil.example"},
    )
    assert status == 204
    assert "Access-Control-Allow-Origin" not in headers


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value,expected",
    [
        ("https://open.spotify.com/track/0DiWol3AO6WpXZgp0goxAV?si=x", "https://open.spotify.com/track/0DiWol3AO6WpXZgp0goxAV"),
        ("spotify:album:0DiWol3AO6WpXZgp0goxAV", "https://open.spotify.com/album/0DiWol3AO6WpXZgp0goxAV"),
        ("https://open.spotify.com/artist/0DiWol3AO6WpXZgp0goxAV", None),
        ("https://open.spotify.com/track/short", None),
        ("not a link", None),
    ],
)
def test_canonical_spotify_url(value, expected):
    assert canonical_spotify_url(value) == expected


@pytest.mark.parametrize(
    "value,expected",
    [
        (
            "https://www.deezer.com/track/3135553",
            "https://www.deezer.com/track/3135553",
        ),
        (
            "https://deezer.com/it/album/302127?utm_source=x",
            "https://www.deezer.com/album/302127",
        ),
        (
            "http://www.deezer.com/playlist/908622995",
            "https://www.deezer.com/playlist/908622995",
        ),
        ("https://www.deezer.com/artist/27", None),
        ("https://www.deezer.com/track/not-a-number", None),
        ("not a link", None),
    ],
)
def test_canonical_deezer_url(value, expected):
    assert canonical_deezer_url(value) == expected


@pytest.mark.parametrize(
    "url,allowed",
    [
        ("https://i.scdn.co/image/abc123", True),
        ("https://mosaic.scdn.co/640/abc", True),
        ("https://pickasso.spotifycdn.com/image/abc/en", True),
        ("https://image-cdn-ak.spotifycdn.com/image/abc", True),
        (
            "https://cdn-images.dzcdn.net/images/cover/abc/1000x1000-000000-80-0-0.jpg",
            True,
        ),
        ("http://i.scdn.co/image/abc", False),
        ("https://evil.example/image/abc", False),
        ("https://i.scdn.co.evil.example/image/abc", False),
        ("https://user:pass@i.scdn.co/image/abc", False),
        ("https://i.scdn.co:8443/image/abc", False),
        ("https://i.scdn.co/../etc/passwd", False),
    ],
)
def test_allowed_cover_url(url, allowed):
    assert allowed_cover_url(url) is allowed


# ---------------------------------------------------------------------------
# Spotify auth (Telegram-managed file + env fallback)
# ---------------------------------------------------------------------------


@pytest.fixture
def spotify_env(monkeypatch, tmp_path):
    path = tmp_path / "spotify.json"
    for key in (
        "SPOTIFY_ACCESS_TOKEN",
        "SPOTIFY_CLIENT_ID",
        "SPOTIFY_CLIENT_SECRET",
        "SPOTIFY_MARKET",
    ):
        monkeypatch.delenv(key, raising=False)
    return path


def test_spotify_auth_anonymous(spotify_env):
    auth = SpotifyAuth(credentials_path=spotify_env)
    assert auth.mode == "anonymous"
    assert auth.source == "none"
    assert auth.search_spec() == ("anonymous", "")


def test_spotify_auth_block_token(spotify_env):
    set_access_token(spotify_env, "BQ" + "x" * 40)
    auth = SpotifyAuth(credentials_path=spotify_env)
    assert auth.mode == "token"
    assert auth.source == "telegram"
    mode, token = auth.search_spec()
    assert mode == "official"
    assert token.startswith("BQ")


def test_spotify_auth_client_credentials_cache_and_reload(spotify_env):
    set_client_credentials(spotify_env, "id", "secret")
    calls: list[tuple[str, str]] = []

    def fetch(client_id, client_secret):
        calls.append((client_id, client_secret))
        return "client-token"

    auth = SpotifyAuth(credentials_path=spotify_env, fetcher=fetch)
    assert auth.search_spec() == ("official", "client-token")
    assert auth.search_spec() == ("official", "client-token")
    assert calls == [("id", "secret")]

    set_client_credentials(spotify_env, "id", "new-secret")
    assert auth.search_spec() == ("official", "client-token")
    assert calls == [("id", "secret"), ("id", "new-secret")]


def test_spotify_auth_invalidate_refetches(spotify_env):
    set_client_credentials(spotify_env, "id", "secret")
    calls = []

    def fetch(client_id, client_secret):
        calls.append((client_id, client_secret))
        return f"token-{len(calls)}"

    auth = SpotifyAuth(credentials_path=spotify_env, fetcher=fetch)
    assert auth.search_spec()[1] == "token-1"
    auth.invalidate()
    assert auth.search_spec()[1] == "token-2"


def test_spotify_auth_env_fallback(spotify_env, monkeypatch):
    monkeypatch.setenv("SPOTIFY_CLIENT_ID", "env-id")
    monkeypatch.setenv("SPOTIFY_CLIENT_SECRET", "env-secret")
    auth = SpotifyAuth(credentials_path=spotify_env)
    assert auth.mode == "client"
    assert auth.source == "env"


def test_search_provider_retries_once_on_auth_failure(spotify_env, monkeypatch):
    import api

    set_client_credentials(spotify_env, "id", "secret")
    auth = SpotifyAuth(credentials_path=spotify_env, fetcher=lambda i, s: "token")
    seen = []

    def fake_run(query, limit, **kwargs):
        seen.append(kwargs)
        if len(seen) == 1:
            raise SearchError("spotify_auth_failed", 502, "rejected")
        return {"tracks": [], "albums": [], "playlists": []}

    monkeypatch.setattr(api, "run_search_job", fake_run)
    provider = make_search_provider(auth, timeout=20)
    assert provider("x", 1) == {"tracks": [], "albums": [], "playlists": []}
    assert len(seen) == 2
    assert seen[0]["spotify_mode"] == "official"
    assert seen[0]["spotify_token"] == "token"


def test_search_cache_drops_expired_entries():
    def runner(query, limit):
        return {"tracks": [], "albums": [], "playlists": [], "query": query}

    search = SearchRunner(runner, ttl=0)
    search.search("first", 1)
    search.search("second", 1)
    assert len(search._cache) == 1
    assert next(iter(search._cache)) == ("second", 1)


def test_cover_cache_honours_byte_budget():
    payload = b"x" * 10
    covers = CoverCache(fetcher=lambda url: (payload, "image/jpeg"), max_bytes=15)
    covers.get("https://i.scdn.co/image/a")
    covers.get("https://i.scdn.co/image/b")
    assert covers._bytes == 10
    assert len(covers._items) == 1


def test_start_api_thread_single_container_mode(monkeypatch, tmp_path, spotify_env):
    monkeypatch.setenv("API_TOKEN", "thread-token")
    monkeypatch.setenv("API_BIND", "127.0.0.1")
    monkeypatch.setenv("API_PORT", "0")
    monkeypatch.setenv("QUEUE_DB_PATH", str(tmp_path / "queue.db"))
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_ID", "123456789")
    monkeypatch.delenv("TELEGRAM_ALLOWED_USER_IDS", raising=False)
    monkeypatch.delenv("API_QUEUE_USER", raising=False)

    queue = QueueManager(str(tmp_path / "thread-queue.db"))
    server = start_api_thread(logging.getLogger("test.api"), queue=queue)
    assert server is not None
    assert server.app.queue is queue
    assert server.app.queue_user == 123456789
    try:
        port = server.server_address[1]
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/health",
            headers={"Authorization": "Bearer thread-token"},
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            assert response.status == 200
            assert json.load(response)["service"] == "spoty_loop"
    finally:
        server.shutdown()
        server.server_close()

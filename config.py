"""Shared configuration, logging, and setup utilities (parent, stdlib-only)."""

import html
import json
import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path

os.environ.setdefault("TQDM_DISABLE", "1")  # suppress SpotiFLAC's tqdm progress bars

# Subprocess entry point (download jobs + one-shot maintenance commands).
# Lives in the same dir as the parent, so paths are stable inside Docker.
JOB_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "download_job.py")
# Periodic signed-session refresh (SpotiFLAC 5.x extensions). Runs in a
# subprocess because the parent must never import SpotiFLAC.
SESSION_REFRESH_SCRIPT = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "session_refresh.py"
)
SESSION_REFRESH_INTERVAL = int(os.environ.get("SESSION_REFRESH_INTERVAL", "1800"))
# 30 min default: several retry chances before the ~5h expiry. The env
# override lets a deployment hand refresh ownership to another machine.


def esc(value) -> str:
    """HTML-escape arbitrary text for Telegram parse_mode='HTML' messages."""
    return html.escape(str(value), quote=False)


def load_env(path: str | Path) -> None:
    """Load a simple KEY=VALUE .env file without adding a dependency.

    Existing environment variables win (`setdefault`), so Docker/compose
    values are not overwritten by the file.
    """
    path = Path(path)
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        os.environ.setdefault(key.strip(), val.strip())


def allowed_user_ids(env: dict | None = None) -> set[int]:
    """Parse the allowlist (comma-separated ids, legacy single id)."""
    source = os.environ if env is None else env
    ids: set[int] = set()
    for part in str(source.get("TELEGRAM_ALLOWED_USER_IDS", "")).split(","):
        part = part.strip()
        if part.isdigit():
            ids.add(int(part))
    legacy = str(source.get("TELEGRAM_ALLOWED_USER_ID", "")).strip()
    if legacy.isdigit():
        ids.add(int(legacy))
    return ids


def first_allowed_user_id(env: dict | None = None) -> int | None:
    """Smallest allowlisted id, used as the default chat/API queue owner."""
    ids = allowed_user_ids(env)
    return min(ids) if ids else None


def file_log_path(logger: logging.Logger) -> str | None:
    """Path of the logger's file handler, if it has one.

    Do not index `logger.handlers[0]`: handler order is an implementation
    detail, and a test logger may only have a StreamHandler.
    """
    for handler in logger.handlers:
        path = getattr(handler, "baseFilename", None)
        if path:
            return str(path)
    return None


# Download engine
DEFAULT_SERVICES = ["qobuz", "deezer", "tidal", "amazon"]
# Tag enrichment priority: first provider with a value wins each blank field.
# Deezer first keeps Laila/Deezer metadata consistent (Apple was overriding
# genre/label/credits); Apple and SoundCloud only fill gaps.
ENRICH_PROVIDERS = ["deezer", "apple", "soundcloud"]
MAX_CONCURRENT = 2
PER_TRACK_TIMEOUT = 180  # whole-track budget across every provider + retry
# Per-request network timeout inside each provider.  SpotiFLAC reuses
# timeout_s for both; with one value a hung Qobuz stream ate the whole track
# budget and the Deezer fallback never ran (spotiflac_patch._patch_provider_timeout).
PROVIDER_IO_TIMEOUT = 30
PER_TRACK_RETRIES = 3

# Queue
MAX_PARALLEL_JOBS = 2
MAX_QUEUE_RETRIES = 15
MAX_TRACK_RETRIES = 10  # give up on a track after this many failed attempts
MAX_DOWNLOAD_TIMEOUT = 7200  # 2h — last-resort cap on a whole job (per-track timeouts are the primary limiter)
STALL_TIMEOUT = 1800         # 30min — a job that makes no per-track progress this long is stuck
MAX_QUEUE_AGE = 86400  # 24h — give up if item has been in queue this long
RETRY_BACKOFF_BASE = 5    # seconds, doubles each retry
MAX_RETRY_BACKOFF = 3600  # 1h cap
# Idle worker poll: the API writes to SQLite from another process/thread and
# cannot wake the bot's asyncio.Event. 30s keeps API-queued links responsive
# while still costing only two tiny SELECTs per minute when idle.
WORKER_IDLE_POLL_MAX = 30
# Spotify answers 406/429 when it rate-limits our IP. Every retry builds a
# fresh metadata client (2+ hits on open.spotify.com), so per-item backoff
# alone keeps hammering it. On this error the worker pauses the whole queue.
SPOTIFY_BLOCKED_ERROR = "spotify_blocked"
SPOTIFY_BLOCK_PAUSE = 1800  # 30min
SCRIPT_MAX_CONCURRENT = 5  # default for utility scripts


def _clean_folder_name(value: object) -> str:
    """A safe single folder name under the music root, or empty."""
    raw = str(value or "").strip()
    if not raw or raw.startswith("."):
        return ""
    if "/" in raw or "\\" in raw or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return ""
    return raw


def load_config(logger: logging.Logger) -> dict:
    path = os.path.expanduser("~/.spotiflac/config.json")
    try:
        with open(path) as f:
            cfg = json.load(f)
    except FileNotFoundError:
        logger.warning("Config not found at %s, using defaults", path)
        cfg = {}
    except json.JSONDecodeError as e:
        logger.warning("Config parse error at %s: %s, using defaults", path, e)
        cfg = {}
    folder_template = cfg.get("folderTemplate", "{album_artist}/{album}")
    commands_folder = _clean_folder_name(cfg.get("commandsFolder"))
    if cfg.get("commandsFolder") and not commands_folder:
        logger.warning(
            "Ignoring invalid commandsFolder %r (must be one folder name)",
            cfg.get("commandsFolder"),
        )
    services = cfg.get("services", DEFAULT_SERVICES)
    if isinstance(services, str):
        services = [s.strip() for s in services.split(",")]
    return {
        # expanduser: config.default.json ships "~/Music", which would
        # otherwise create a literal "~" directory under the working dir.
        "output_dir": os.path.expanduser(cfg.get("downloadPath") or "~/Music"),
        "filename_format": cfg.get("filenameTemplate", "{artist} - {title}"),
        "use_artist_subfolders": "{album_artist}" in folder_template,
        "use_album_subfolders": "{album}" in folder_template,
        "first_artist_only": cfg.get("useFirstArtistOnly", True),
        "embed_lyrics": cfg.get("embedLyrics", True),
        "lyrics_providers": cfg.get("lyricsProviders") or [],
        "quality": cfg.get("tidalQuality", "LOSSLESS"),
        "commands_folder": commands_folder,
        "services": services,
        "max_download_timeout": int(cfg.get("maxDownloadTimeout", MAX_DOWNLOAD_TIMEOUT)),
        "stall_timeout": int(cfg.get("stallTimeoutSeconds", STALL_TIMEOUT)),
    }


def silence_spotiflac_loggers() -> None:
    """No-op SpotiFLAC's own loggers (inlined so the parent never imports SpotiFLAC).

    Runs in the parent too, where it's a harmless no-op (no SpotiFLAC loggers
    exist yet); the subprocess calls setup_logger after importing SpotiFLAC
    and this silences them there.
    """
    for name in list(logging.root.manager.loggerDict):
        if name.startswith("SpotiFLAC"):
            logging.getLogger(name).setLevel(logging.CRITICAL)
    for noisy in ("httpx", "httpcore", "nodriver"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def data_dir() -> Path:
    """SpotiFLAC/application data directory (persisted volume in Docker)."""
    raw = os.environ.get("SPOTIFLAC_DATA_DIR", "").strip()
    return Path(raw).expanduser() if raw else Path(os.path.expanduser("~/.spotiflac"))


def setup_logger(log_path: str | Path | None = None) -> logging.Logger:
    if log_path is None:
        # Keep the bot/worker log on the mounted data volume so session
        # refresh errors survive a container update.
        log_path = data_dir() / "spoty_loop.log"
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            log_path = Path(__file__).parent / "spoty_loop.log"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
        handlers=[
            RotatingFileHandler(log_path, maxBytes=5 * 1024 * 1024, backupCount=3),
            logging.StreamHandler(),
        ],
    )
    logger = logging.getLogger("spoty_loop")
    logger.info("Logging to %s", log_path)

    silence_spotiflac_loggers()

    return logger
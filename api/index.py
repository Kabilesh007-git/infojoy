import base64
import gzip
import hashlib
import json
import logging
import os
import re
import secrets
import sys
import threading
import time
import uuid
import warnings
import zlib
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import BoundedSemaphore, Event, Lock, Thread
from urllib.parse import urlparse
from xml.sax.saxutils import escape as xml_escape

import requests
from flask import (
    Flask,
    Response,
    abort,
    flash,
    g,
    get_flashed_messages,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for,
)
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from requests.adapters import HTTPAdapter

# ============================================================
# PROJECT ROOT & LOGGING
# ============================================================

BASE_DIR = os.path.dirname(
    os.path.dirname(
        os.path.abspath(__file__)
    )
)

if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from logging_utils import (
    configure_logging,
    get_logger,
    log_error,
    log_event,
    log_http_request,
    log_http_response,
    redact_sensitive,
)

configure_logging()
logger = get_logger("infojoy.web")

from downloader import MovieDownloader, classify_download_error, get_download_folder
from download_engine.errors import DownloadEngineError, DownloadErrorCode
from download_engine.fair_scheduler import FairUserJobScheduler, get_fair_connection_budget
from download_engine.sessions import DownloadSessionManager, is_valid_download_id
from download_engine.media_validator import MediaValidationEngine
from download_engine.pipeline import PipelineManager
from download_engine.states import DownloadState
from download_integration import (
    NormalizedDownloadRequest,
    resolve_from_details_token,
    sanitize_download_filename,
)
from job_store import create_job_store
from processing_unit import get_cache_stats, get_cached_titles, rg
from providers import get_registry
from providers.catalog_data import (
    CATALOG_ITEMS,
    filter_catalog,
    find_catalog_item,
    get_catalog_sections,
)
from extract import ExtractBG
from security import safe_session_request, validate_safe_url
from storage import create_storage_backend, is_safe_filename, owner_storage_tag
from user_store import UserStore
from video_watermark_tools import (
    AuthorizationRequiredError,
    FFmpegUnavailableError,
    SUPPORTED_EXTENSIONS as WATERMARK_SUPPORTED_EXTENSIONS,
    WatermarkToolError,
    is_ffmpeg_available,
    probe_video,
    remove_authorized_watermark,
)


# ============================================================
# ENVIRONMENT & FLASK APP
# ============================================================

IS_VERCEL = (
    os.getenv("VERCEL") == "1"
    or os.getenv("VERCEL_ENV") is not None
)

STATIC_DIR = os.path.join(BASE_DIR, "public", "static")
if not os.path.isdir(STATIC_DIR):
    STATIC_DIR = os.path.join(BASE_DIR, "static")

app = Flask(
    __name__,
    template_folder=os.path.join(BASE_DIR, "templates"),
    static_folder=STATIC_DIR,
    static_url_path="/static",
)

def _load_dotenv_if_present(env_path: str) -> None:
    """Load key=value pairs from a local .env file without overriding existing env vars."""
    if not os.path.isfile(env_path):
        return
    try:
        with open(env_path, "r", encoding="utf-8") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key = key.strip()
                val = val.strip().strip('"').strip("'")
                if key and key not in os.environ:
                    os.environ[key] = val
    except OSError as exc:
        logger.warning("Could not read .env file: %s", exc)


def resolve_secret_key() -> tuple[str, bool]:
    """Return (secret_key, is_configured) enforcing INFOJOY_REQUIRE_SECRET_KEY=1."""
    configured = os.getenv("FLASK_SECRET_KEY", "").strip()
    if configured:
        return configured, True
    if os.getenv("INFOJOY_REQUIRE_SECRET_KEY", "0") == "1":
        raise RuntimeError(
            "FLASK_SECRET_KEY environment variable is required when INFOJOY_REQUIRE_SECRET_KEY=1."
        )
    warnings.warn(
        "FLASK_SECRET_KEY is not set; using an ephemeral per-process secret key. "
        "Set FLASK_SECRET_KEY in production so signed tokens and sessions remain "
        "consistent across workers and restarts.",
        RuntimeWarning,
        stacklevel=2,
    )
    return secrets.token_hex(32), False


_load_dotenv_if_present(os.path.join(BASE_DIR, ".env"))
_secret_key, SECRET_KEY_CONFIGURED = resolve_secret_key()

app.secret_key = _secret_key
_SESSION_TTL_HOURS = max(1, int(os.getenv("INFOJOY_SESSION_TTL_HOURS", "24") or "24"))
app.config.update(
    SESSION_COOKIE_NAME="infojoy_session",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=IS_VERCEL,
    PERMANENT_SESSION_LIFETIME=timedelta(hours=_SESSION_TTL_HOURS),
    SEND_FILE_MAX_AGE_DEFAULT=86400,
)

# Signed stateless serializer so serverless invocations & stateless flows share movie state
_serializer = URLSafeTimedSerializer(app.secret_key, salt="infojoy-state-v2")
STATE_MAX_AGE = 60 * 60 * 4  # 4 hours
_MAX_TOKEN_LENGTH = 32768
_MAX_DECOMPRESSED_BYTES = 65536
_JOB_ID_RE = re.compile(r"^[a-f0-9]{32}$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")

_DEFAULT_USER_DB = os.path.join("/tmp" if IS_VERCEL else BASE_DIR, "infojoy_users.db")
_USER_STORE = UserStore(os.getenv("INFOJOY_DB_PATH", _DEFAULT_USER_DB))


def _current_user():
    if hasattr(g, "_cached_user"):
        return g._cached_user
    uid = session.get("user_id")
    if not uid:
        g._cached_user = None
        return None
    try:
        user = _USER_STORE.get_user(int(uid))
        g._cached_user = user
        return user
    except Exception:
        g._cached_user = None
        return None


# ============================================================
# CSRF PROTECTION (auth/user state-changing APIs)
# Token lives in the signed session cookie; JS fetches it from
# /api/csrf-token (never embedded in cached HTML) and sends it
# back as the X-CSRF-Token header on every mutation.
# ============================================================

_CSRF_SESSION_KEY = "csrf_token"
_CSRF_PROTECTED_PREFIXES = ("/api/auth/", "/api/user/", "/api/session/")
_CSRF_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
_ID_LOCK_EXEMPT_PATHS = frozenset({
    "/api/session/identity",
    "/api/session/new",
    "/api/csrf-token",
    "/api/auth/me",
    "/api/auth/login",
    "/api/auth/register",
    "/api/auth/logout",
})


def _csrf_token(rotate: bool = False) -> str:
    token = session.get(_CSRF_SESSION_KEY)
    if rotate or not token:
        token = secrets.token_urlsafe(32)
        session[_CSRF_SESSION_KEY] = token
    return token


def _is_same_origin_request() -> bool:
    """Verify Origin/Referer matches the request host when present on mutating requests."""
    host = (request.host or "").split(":")[0].lower()
    origin = (request.headers.get("Origin") or "").strip()
    if origin:
        try:
            parsed = urlparse(origin)
            return (parsed.hostname or "").lower() == host
        except ValueError:
            return False
    referer = (request.headers.get("Referer") or "").strip()
    if referer:
        try:
            parsed = urlparse(referer)
            return (parsed.hostname or "").lower() == host
        except ValueError:
            return False
    return True


@app.before_request
def _enforce_csrf():
    # Enforce per-tab/client locked random ID when X-Infojoy-Client-Id is explicitly sent.
    claimed_uid = (request.headers.get("X-Infojoy-Client-Id") or "").strip()
    if claimed_uid and request.path not in _ID_LOCK_EXEMPT_PATHS:
        active_uid = session.get("infojoy_uid")
        if active_uid and not secrets.compare_digest(str(active_uid), claimed_uid):
            return jsonify({
                "success": False,
                "code": "session_id_mismatch",
                "active_user_id": active_uid,
                "claimed_user_id": claimed_uid,
                "error": "Your workspace session ID changed. Refresh to stay isolated in your active ID.",
            }), 409

    if request.method in _CSRF_SAFE_METHODS:
        return None
    if not _is_same_origin_request():
        return jsonify({
            "success": False,
            "error": "Cross-origin state-changing request rejected.",
        }), 403
    if not request.path.startswith(_CSRF_PROTECTED_PREFIXES):
        return None
    expected = session.get(_CSRF_SESSION_KEY) or ""
    supplied = request.headers.get("X-CSRF-Token", "") or ""
    if not expected or not supplied or not secrets.compare_digest(expected, supplied):
        return jsonify({
            "success": False,
            "error": "CSRF token missing or invalid. Refresh the page and try again.",
        }), 403
    return None


@app.route("/api/csrf-token")
def api_csrf_token():
    owner_id = _get_owner_id()
    resp = jsonify({
        "success": True,
        "csrf_token": _csrf_token(),
        "user_id": owner_id,
        "short_id": _format_short_owner_id(owner_id),
        "hashed_tag": owner_storage_tag(owner_id),
    })
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/api/session/identity")
def api_session_identity():
    """Return the visitor's pinned random individual ID (without changing it)."""
    owner_id = _get_owner_id()
    user = _current_user()
    resp = jsonify({
        "success": True,
        "user_id": owner_id,
        "short_id": _format_short_owner_id(owner_id),
        "hashed_tag": owner_storage_tag(owner_id),
        "authenticated": bool(user),
        "user": user,
    })
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/api/session/new", methods=["POST"])
def api_session_new():
    """Explicitly rotate to a brand-new isolated random individual ID."""
    session.pop("user_id", None)
    new_uid = _generate_random_owner_id()
    session["infojoy_uid"] = new_uid
    session.permanent = True
    resp = jsonify({
        "success": True,
        "user_id": new_uid,
        "short_id": _format_short_owner_id(new_uid),
        "hashed_tag": owner_storage_tag(new_uid),
        "csrf_token": _csrf_token(rotate=True),
    })
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _clean_query_text(raw: str, max_len: int = 120) -> str:
    cleaned = _CONTROL_CHARS_RE.sub(" ", str(raw or "")).strip()
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].strip()
    return cleaned


def _encode_state(payload: dict, kind: str) -> str:
    """Compress and cryptographically sign a typed JSON-serializable state dict."""
    tagged = dict(payload)
    tagged["_k"] = kind
    raw = json.dumps(tagged, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    compressed = base64.urlsafe_b64encode(zlib.compress(raw, level=6)).decode("ascii")
    return _serializer.dumps(compressed)


def _decode_state_detailed(token: str, expected_kind: str = None):
    """Verify, bound-decompress, and deserialize a signed state token with error reason."""
    if not token or not isinstance(token, str):
        return None, "missing"
    if len(token) > _MAX_TOKEN_LENGTH:
        return None, "invalid"
    try:
        compressed = _serializer.loads(token, max_age=STATE_MAX_AGE)
        if not isinstance(compressed, str) or len(compressed) > _MAX_TOKEN_LENGTH:
            return None, "invalid"
        raw_compressed = base64.urlsafe_b64decode(compressed.encode("ascii"))
        decomp = zlib.decompressobj()
        raw = decomp.decompress(raw_compressed, _MAX_DECOMPRESSED_BYTES + 1)
        if len(raw) > _MAX_DECOMPRESSED_BYTES or decomp.unconsumed_tail:
            return None, "invalid"
        raw += decomp.flush(_MAX_DECOMPRESSED_BYTES - len(raw))
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            return None, "invalid"
        if expected_kind is not None and data.get("_k") != expected_kind:
            return None, "invalid"
        return data, None
    except SignatureExpired:
        return None, "expired"
    except (BadSignature, ValueError, TypeError, zlib.error):
        return None, "invalid"


def _decode_state(token: str, expected_kind: str = None):
    """Verify, bound-decompress, and deserialize a signed state token."""
    data, _ = _decode_state_detailed(token, expected_kind=expected_kind)
    return data


class _LinkStub:
    """Minimal BS4-tag-compatible wrapper for stateless quality link reconstruction."""

    def __init__(self, text: str, href: str):
        self._text = str(text or "")
        self._href = str(href or "")

    def get(self, attr, default=None):
        if attr == "href":
            return self._href
        return default

    def get_text(self, separator=" ", strip=False):
        return self._text.strip() if strip else self._text


class _YearStub:
    def __init__(self, year):
        self.year = year


def _compact_details(details: dict) -> dict:
    """Keep details dict compact for stateless token transport."""
    if not isinstance(details, dict):
        return {}
    cleaned = {}
    for k, v in details.items():
        if v is None:
            continue
        text = str(v).strip()
        if not text:
            continue
        if k == "Overview" and len(text) > 700:
            text = text[:697].rstrip() + "..."
        elif len(text) > 260:
            text = text[:257].rstrip() + "..."
        cleaned[str(k)] = text
    return cleaned


def _serialize_stage1(data) -> str:
    quality_items = []
    for link in getattr(data, "links", []) or []:
        try:
            text = link.get_text(" ", strip=True)
            href = link.get("href", "")
            if text and href:
                quality_items.append({"t": text, "h": href})
        except Exception:
            continue

    payload = {
        "m": getattr(data, "movie_name", ""),
        "y": getattr(getattr(data, "dow_pc", None), "year", None),
        "q": quality_items,
        "p": getattr(data, "poster", None),
        "b": getattr(data, "bg_poster", None),
        "f": getattr(data, "fallback_poster", None),
        "d": _compact_details(getattr(data, "details", {}) or {}),
    }
    return _encode_state(payload, kind="stage1")


def _restore_stage1(token: str):
    payload = _decode_state(token, expected_kind="stage1")
    if not payload or not payload.get("m") or not isinstance(payload.get("q"), list) or not payload["q"]:
        return None

    data = rg(payload["m"], "360")
    data.dow_pc = _YearStub(payload.get("y"))
    data.poster = payload.get("p")
    data.bg_poster = payload.get("b")
    data.fallback_poster = payload.get("f")
    data.details = payload.get("d") or {}
    data.links = [_LinkStub(item.get("t", ""), item.get("h", "")) for item in payload.get("q", []) if isinstance(item, dict)]
    data.count = [item.get("t", "") for item in payload.get("q", []) if isinstance(item, dict) and item.get("t")]
    return data if data.count else None


def _serialize_details(
    movie: str,
    quality: str,
    poster,
    bg_poster,
    details: dict,
    final_link: str,
    qualities: list = None,
    *,
    content_id: str = "",
    language: str = "",
    filename: str = "",
) -> str:
    payload = {
        "m": movie,
        "q": quality,
        "p": poster,
        "b": bg_poster,
        "d": _compact_details(details),
        "l": final_link,
        "ct": "movie",
    }
    if content_id:
        payload["cid"] = str(content_id)
    if language:
        payload["lang"] = str(language)
    if filename:
        payload["fn"] = str(filename)
    if qualities:
        payload["qs"] = [str(x).strip() for x in qualities if str(x).strip()][:20]
    return _encode_state(payload, kind="details")


# ============================================================
# ISOLATED PER-USER DOWNLOAD JOB REGISTRY
# ============================================================

_jobs_registry_lock = Lock()
download_lock = _jobs_registry_lock  # Backwards-compatible alias
_download_jobs = {}
_JOB_STORE = create_job_store()
_SESSION_MANAGER = DownloadSessionManager(_JOB_STORE)
_STORAGE = create_storage_backend(is_vercel=IS_VERCEL)
_MAX_CONCURRENT_DOWNLOADS = max(1, int(os.getenv("INFOJOY_MAX_CONCURRENT_DOWNLOADS", "24") or "24"))
_MAX_CONCURRENT_DOWNLOADS_PER_USER = max(1, int(os.getenv("INFOJOY_MAX_USER_DOWNLOADS", "4") or "4"))
_JOB_RETENTION_SECONDS = max(60, int(os.getenv("INFOJOY_JOB_RETENTION_SECONDS", "600") or "600"))
_MAX_STORED_FINISHED_JOBS = max(64, int(os.getenv("INFOJOY_MAX_STORED_FINISHED_JOBS", "1024") or "1024"))
_DOWNLOAD_JOB_TIMEOUT_SECONDS = max(60, int(os.getenv("INFOJOY_DOWNLOAD_TIMEOUT", "1800") or "1800"))
_DOWNLOAD_EXECUTOR = ThreadPoolExecutor(
    max_workers=_MAX_CONCURRENT_DOWNLOADS,
    thread_name_prefix="infojoy-dl-worker",
)
_DOWNLOAD_SCHEDULER = FairUserJobScheduler(
    max_global_active=_MAX_CONCURRENT_DOWNLOADS,
    max_user_active=_MAX_CONCURRENT_DOWNLOADS_PER_USER,
    max_user_queued=max(4, _MAX_CONCURRENT_DOWNLOADS_PER_USER * 2),
)
_SHARED_MEDIA_VALIDATOR = MediaValidationEngine(
    resolve_dns=False,
    url_validator=lambda u, **kw: validate_safe_url(u, **kw),
)
_FILES_CACHE_TTL = float(os.getenv("INFOJOY_FILES_CACHE_TTL", "2.0") or "2.0")
_FILES_CACHE_LOCK = Lock()
_FILES_CACHE: dict[str, tuple[float, str, list]] = {}
_OWNER_ID_RE = re.compile(r"^[a-zA-Z0-9_.:-]{4,64}$")


def _generate_random_owner_id() -> str:
    """Create a cryptographically hashed random individual workspace/session ID."""
    raw_entropy = (
        secrets.token_bytes(32)
        + os.urandom(16)
        + f"{time.time_ns()}:{os.getpid()}:{threading.get_ident()}".encode("utf-8")
    )
    digest = hashlib.sha256(raw_entropy).hexdigest()[:24]
    return f"ij_{digest}"


def _format_short_owner_id(owner_id: str) -> str:
    clean = str(owner_id or "").strip()
    if clean.startswith("ij_") and len(clean) >= 11:
        return f"IJ-{clean[3:11].upper()}"
    return f"IJ-{hashlib.sha256(clean.encode('utf-8')).hexdigest()[:8].upper()}"


def _get_owner_id() -> str:
    """Return a stable, signed-cookie-backed random individual ID for this user."""
    uid = session.get("infojoy_uid")
    if not uid or not isinstance(uid, str) or not _OWNER_ID_RE.fullmatch(uid):
        uid = _generate_random_owner_id()
        session["infojoy_uid"] = uid
        session.permanent = True
    return uid


def _movie_job_key(movie_name: str, quality: str, content_type: str = "movie", content_id: str = "") -> str:
    ctype = str(content_type or "movie").strip().lower()
    cid = str(content_id or movie_name or "").strip().lower()
    return f"{ctype}::{cid}::{str(quality or '').strip().lower()}"


_DISPLAY_STATUS_MAP = {
    "idle": "Waiting",
    "waiting": "Waiting",
    "queued": "Waiting",
    "starting": "Connecting",
    "connecting": "Connecting",
    "downloading": "Downloading",
    "paused": "Paused",
    "cancelling": "Cancelling",
    "finalizing": "Processing",
    "completed": "Completed",
    "error": "Failed",
    "failed": "Failed",
    "cancelled": "Cancelled",
    "expired": "Expired",
}


def _display_status_for(raw_status: str) -> str:
    return _DISPLAY_STATUS_MAP.get(str(raw_status or "idle").lower(), "Waiting")


def _default_download_status(job_id: str = ""):
    return {
        "job_id": job_id,
        "status": "idle",
        "display_status": "Waiting",
        "running": False,
        "completed": False,
        "cancelled": False,
        "cancel_requested": False,
        "can_retry": False,
        "error": None,
        "movie_name": "",
        "content_type": "movie",
        "content_id": "",
        "content_title": "",
        "language": "",
        "quality": "",
        "poster": "",
        "details_url": "",
        "percentage": 0,
        "downloaded": 0,
        "total": 0,
        "speed": 0,
        "connections": 0,
        "mode": "Ready",
        "eta": "00:00",
        "elapsed": "00:00",
        "filename": "",
        "file_basename": "",
        "file_available": False,
        "storage_backend": _STORAGE.backend_name,
        "started_at": "",
        "completed_at": "",
        "expires_at": "",
        "message": "",
    }


def _prune_finished_jobs_locked(now: float = None):
    if now is None:
        now = time.time()
    finished = []
    for jid, job in list(_download_jobs.items()):
        with job["lock"]:
            is_running = bool(job["status"].get("running"))
        finished_at = job.get("finished_at")
        if not is_running and finished_at is not None:
            if now - finished_at > _JOB_RETENTION_SECONDS:
                _download_jobs.pop(jid, None)
            else:
                finished.append((finished_at, jid))
    if len(finished) > _MAX_STORED_FINISHED_JOBS:
        finished.sort()
        for _, jid in finished[: len(finished) - _MAX_STORED_FINISHED_JOBS]:
            _download_jobs.pop(jid, None)


def _count_active_jobs_locked(owner_id: str = None) -> int:
    count = 0
    for job in _download_jobs.values():
        if owner_id is not None and job.get("owner_id") != owner_id:
            continue
        with job["lock"]:
            if job["status"].get("running"):
                count += 1
    return count


def _snapshot_job_status(job: dict) -> dict:
    with job["lock"]:
        snap = job["status"].copy()
        cached_avail = job.get("_file_available_cached")
        did = job.get("download_id") or snap.get("download_id") or ""
    st = str(snap.get("status") or "idle").lower()
    snap["display_status"] = _display_status_for(st)
    snap["storage_backend"] = _STORAGE.backend_name
    if did:
        snap["download_id"] = did
        snap["session_url"] = f"/{did}"
    if snap.get("completed") and snap.get("file_basename"):
        if cached_avail is None:
            if did and _STORAGE.backend_name == "local":
                cached_avail = bool(_SESSION_MANAGER.layout.resolve_completed_media_file(did, snap["file_basename"]))
            if not cached_avail:
                cached_avail = _STORAGE.exists(snap["file_basename"], owner_id=job.get("owner_id", ""))
            with job["lock"]:
                job["_file_available_cached"] = cached_avail
        snap["file_available"] = bool(cached_avail)
    else:
        snap["file_available"] = False
    snap["can_retry"] = st in ("error", "failed", "cancelled", "expired") and bool(job.get("details_token"))
    return snap


def _persist_job_snapshot(job: dict) -> None:
    """Mirror the current job snapshot to the configured JobStore and SessionManager."""
    try:
        snap = _snapshot_job_status(job)
        snap["_updated_at"] = time.time()
        snap["_owner_id"] = job["owner_id"]
        if job.get("details_token"):
            snap["_details_token"] = job["details_token"]
        _JOB_STORE.save_snapshot(
            job["id"],
            job["owner_id"],
            snap,
            ttl=_JOB_RETENTION_SECONDS,
        )
        did = job.get("download_id") or snap.get("download_id")
        if did:
            _SESSION_MANAGER.sync_from_job_status(did, snap)
    except Exception as exc:
        logger.debug("Job snapshot persistence skipped for %s: %s", job.get("id"), exc)


def _get_owner_jobs(owner_id: str, limit: int = 20) -> list[dict]:
    with _jobs_registry_lock:
        _prune_finished_jobs_locked()
        owned = [j for j in _download_jobs.values() if j["owner_id"] == owner_id]
    owned.sort(key=lambda j: j["created_at"], reverse=True)
    snaps = [_snapshot_job_status(j) for j in owned[:limit]]
    seen_ids = {s.get("job_id") for s in snaps if s.get("job_id")}

    # Merge any snapshots persisted in shared JobStore (e.g., across restarts or workers)
    if len(snaps) < limit:
        try:
            stored_list = _JOB_STORE.list_owner_snapshots(owner_id, limit=limit)
            for stored in stored_list:
                jid = stored.get("job_id")
                if not jid or jid in seen_ids:
                    continue
                if stored.get("_owner_id") and stored.get("_owner_id") != owner_id:
                    continue
                item = dict(stored)
                item.pop("_owner_id", None)
                item.pop("_details_token", None)
                item.setdefault("display_status", _display_status_for(item.get("status")))
                snaps.append(item)
                seen_ids.add(jid)
                if len(snaps) >= limit:
                    break
        except Exception as exc:
            logger.debug("JobStore owner merge skipped: %s", exc)

    return snaps[:limit]


def _get_owner_latest_status(owner_id: str, movie_key: str = None) -> dict:
    with _jobs_registry_lock:
        _prune_finished_jobs_locked()
        owned = [
            j for j in _download_jobs.values()
            if j["owner_id"] == owner_id and (movie_key is None or j.get("movie_key") == movie_key)
        ]
    if owned:
        owned.sort(key=lambda j: j["created_at"], reverse=True)
        return _snapshot_job_status(owned[0])

    # Fallback to shared JobStore when not found in local memory (post-restart / multi-instance)
    try:
        stored_list = _JOB_STORE.list_owner_snapshots(owner_id, limit=20)
        for stored in stored_list:
            if stored.get("_owner_id") and stored.get("_owner_id") != owner_id:
                continue
            if movie_key is not None:
                mk = _movie_job_key(
                    stored.get("movie_name", ""),
                    stored.get("quality", ""),
                    stored.get("content_type", "movie"),
                    stored.get("content_id", ""),
                )
                if mk != movie_key:
                    continue
            item = dict(stored)
            item.pop("_owner_id", None)
            item.pop("_details_token", None)
            item.setdefault("display_status", _display_status_for(item.get("status")))
            return item
    except Exception as exc:
        logger.debug("JobStore latest-status lookup skipped: %s", exc)

    return _default_download_status()


def _get_job_for_owner(job_id: str, owner_id: str):
    """Return (job_dict, http_code, error_message)."""
    if not job_id or not _JOB_ID_RE.fullmatch(job_id):
        return None, 400, "Invalid download job ID."
    with _jobs_registry_lock:
        _prune_finished_jobs_locked()
        job = _download_jobs.get(job_id)
    if not job:
        return None, 404, "Download job not found or expired."
    if job["owner_id"] != owner_id:
        return None, 403, "You do not have access to this download job."
    return job, 200, None


def _get_job_snapshot_from_store(job_id: str, owner_id: str):
    """Look up a job snapshot in shared JobStore with consistent ownership checks.

    Returns (snapshot_dict, http_code, error_message).
    """
    try:
        stored = _JOB_STORE.get_snapshot(job_id)
    except Exception as exc:
        logger.debug("JobStore lookup failed for %s: %s", job_id, exc)
        stored = None
    if not stored:
        return None, 404, "Download job not found or expired."
    stored_owner = stored.get("_owner_id")
    if stored_owner and stored_owner != owner_id:
        return None, 403, "You do not have access to this download job."
    cleaned = dict(stored)
    cleaned.pop("_owner_id", None)
    cleaned.pop("_details_token", None)
    cleaned.setdefault("display_status", _display_status_for(cleaned.get("status")))
    return cleaned, 200, None


def _get_job_status_for_owner(job_id: str, owner_id: str):
    """Return (status_copy, http_code, error_message)."""
    job, code, err = _get_job_for_owner(job_id, owner_id)
    if err:
        return None, code, err
    return _snapshot_job_status(job), 200, None


def _format_file_size(size_bytes):
    if size_bytes >= 1024 ** 3:
        return f"{size_bytes / (1024 ** 3):.2f} GB"
    return f"{size_bytes / (1024 ** 2):.2f} MB"


def _invalidate_files_cache(owner_id: str = None) -> None:
    with _FILES_CACHE_LOCK:
        if owner_id is None:
            _FILES_CACHE.clear()
        else:
            _FILES_CACHE.pop(owner_id, None)


def _list_downloaded_files(owner_id: str = "", force_refresh: bool = False):
    now = time.monotonic()
    folder = _STORAGE.location_label()
    cache_key = str(owner_id or "")
    if not force_refresh and _FILES_CACHE_TTL > 0:
        with _FILES_CACHE_LOCK:
            cached = _FILES_CACHE.get(cache_key)
            if (
                cached
                and cached[0] > 0
                and cached[1] == folder
                and (now - cached[0]) < _FILES_CACHE_TTL
            ):
                return cached[1], list(cached[2])
    files = _STORAGE.list_files(owner_id=cache_key)
    with _FILES_CACHE_LOCK:
        if len(_FILES_CACHE) > 512:
            _FILES_CACHE.clear()
        _FILES_CACHE[cache_key] = (time.monotonic(), folder, list(files))
    return folder, files


# ============================================================
# CONCURRENCY, RATE LIMITING, COMPRESSION, CACHE & POOLING
# ============================================================

_RATE_LOCK = Lock()
_RATE_BUCKETS = {}
_RATE_LAST_PRUNE = 0.0
_RATE_LIMIT_SEARCH = max(5, int(os.getenv("INFOJOY_RATE_LIMIT_SEARCH", "30") or "30"))
_RATE_LIMIT_PROXY = max(60, int(os.getenv("INFOJOY_RATE_LIMIT_PROXY", "480") or "480"))
_RATE_LIMIT_DOWNLOAD = max(5, int(os.getenv("INFOJOY_RATE_LIMIT_DOWNLOAD", "20") or "20"))
_RATE_LIMIT_AUTH = max(5, int(os.getenv("INFOJOY_RATE_LIMIT_AUTH", "15") or "15"))
_RATE_LIMIT_WATERMARK = max(3, int(os.getenv("INFOJOY_RATE_LIMIT_WATERMARK", "10") or "10"))
_RATE_WINDOW_SEC = 60

_METRICS_LOCK = Lock()
_API_LATENCIES_MS: deque[float] = deque(maxlen=512)
_API_REQUEST_TOTAL = 0
_API_ERROR_TOTAL = 0


def _record_api_metric(elapsed_ms: float | None, status_code: int) -> None:
    global _API_REQUEST_TOTAL, _API_ERROR_TOTAL
    with _METRICS_LOCK:
        _API_REQUEST_TOTAL += 1
        if status_code >= 500:
            _API_ERROR_TOTAL += 1
        if elapsed_ms is not None:
            _API_LATENCIES_MS.append(float(elapsed_ms))


def _get_api_metrics() -> dict:
    with _METRICS_LOCK:
        samples = sorted(_API_LATENCIES_MS)
        total = _API_REQUEST_TOTAL
        errors = _API_ERROR_TOTAL
    if not samples:
        return {"requests_total": total, "errors_5xx": errors, "avg_ms": 0.0, "p95_ms": 0.0}
    p95_idx = min(len(samples) - 1, int(round(0.95 * (len(samples) - 1))))
    return {
        "requests_total": total,
        "errors_5xx": errors,
        "avg_ms": round(sum(samples) / len(samples), 2),
        "p95_ms": round(samples[p95_idx], 2),
    }
_TRUST_PROXY_HEADERS = IS_VERCEL or os.getenv("INFOJOY_TRUST_PROXY", "0") == "1"

_MAX_PROXY_CONCURRENCY = max(4, int(os.getenv("INFOJOY_MAX_PROXY_CONCURRENCY", "64") or "64"))
_PROXY_GATE = BoundedSemaphore(_MAX_PROXY_CONCURRENCY)
_PROXY_THREAD_LOCAL = threading.local()

# Pre-rendered & pre-gzipped static HTML cache for ultra-fast public page serving
_STATIC_HTML_LOCK = Lock()
_STATIC_HTML_CACHE = {}

_COMPRESSIBLE_TYPES = (
    "text/html",
    "text/css",
    "text/plain",
    "text/xml",
    "application/json",
    "application/javascript",
    "application/xml",
    "image/svg+xml",
)


def _client_ip() -> str:
    if _TRUST_PROXY_HEADERS:
        forwarded = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        if forwarded:
            return forwarded
        real_ip = (request.headers.get("X-Real-IP") or "").strip()
        if real_ip:
            return real_ip
    return (request.remote_addr or "unknown").strip()


def _check_rate_limit(scope: str, limit: int, window_sec: int = _RATE_WINDOW_SEC):
    """Thread-safe sliding-window per-IP + per-user-ID rate limiter. Returns (allowed, retry_after)."""
    global _RATE_LAST_PRUNE
    now = time.monotonic()
    owner_scope = str(session.get("infojoy_uid") or request.headers.get("X-Infojoy-Client-Id") or "").strip()
    key = (scope, _client_ip(), owner_scope)

    with _RATE_LOCK:
        if now - _RATE_LAST_PRUNE > 120 or len(_RATE_BUCKETS) > 4096:
            cutoff = now - window_sec
            stale_keys = [k for k, q in _RATE_BUCKETS.items() if not q or q[-1] < cutoff]
            for k in stale_keys:
                _RATE_BUCKETS.pop(k, None)
            _RATE_LAST_PRUNE = now

        bucket = _RATE_BUCKETS.get(key)
        if bucket is None:
            bucket = deque()
            _RATE_BUCKETS[key] = bucket

        cutoff = now - window_sec
        while bucket and bucket[0] < cutoff:
            bucket.popleft()

        if len(bucket) >= limit:
            retry_after = max(1, int(window_sec - (now - bucket[0])) + 1)
            return False, retry_after

        bucket.append(now)
        return True, 0


def _get_proxy_session() -> requests.Session:
    sess = getattr(_PROXY_THREAD_LOCAL, "session", None)
    if sess is None:
        sess = requests.Session()
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=32)
        sess.mount("http://", adapter)
        sess.mount("https://", adapter)
        _PROXY_THREAD_LOCAL.session = sess
    return sess


def _serve_cached_page(cache_key: str, template_name: str, **context):
    """Serve pre-rendered + pre-gzipped HTML for public pages to handle 100+ concurrent hits in <1ms."""
    with _STATIC_HTML_LOCK:
        entry = _STATIC_HTML_CACHE.get(cache_key)

    if entry is None:
        html_str = render_template(template_name, **context)
        raw_bytes = html_str.encode("utf-8")
        gz_bytes = gzip.compress(raw_bytes, compresslevel=6)
        entry = (raw_bytes, gz_bytes)
        with _STATIC_HTML_LOCK:
            _STATIC_HTML_CACHE[cache_key] = entry

    raw_bytes, gz_bytes = entry
    accepts_gzip = "gzip" in (request.headers.get("Accept-Encoding") or "").lower()
    if accepts_gzip and len(gz_bytes) < len(raw_bytes):
        resp = Response(gz_bytes, status=200, mimetype="text/html; charset=utf-8")
        resp.headers["Content-Encoding"] = "gzip"
        resp.headers["Content-Length"] = str(len(gz_bytes))
        resp.headers["Vary"] = "Accept-Encoding"
        return resp

    resp = Response(raw_bytes, status=200, mimetype="text/html; charset=utf-8")
    resp.headers["Content-Length"] = str(len(raw_bytes))
    resp.headers["Vary"] = "Accept-Encoding"
    return resp


@app.before_request
def _log_incoming_request():
    g._req_start = time.perf_counter()
    if request.path.startswith("/static/"):
        return
    req_url = request.full_path.rstrip("?") if request.query_string else request.path
    log_http_request(
        logger,
        request.method,
        req_url,
        module_tag="API",
        stage_tag="REQUEST",
        level=logging.DEBUG if request.path == "/status" else logging.INFO,
    )


@app.after_request
def apply_perf_and_security_headers(response):
    if not request.path.startswith("/static/"):
        t0 = getattr(g, "_req_start", None)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0 if t0 is not None else None
        _record_api_metric(elapsed_ms, response.status_code)
        req_url = request.full_path.rstrip("?") if request.query_string else request.path
        log_http_response(
            logger,
            request.method,
            req_url,
            response.status_code,
            elapsed_ms=elapsed_ms,
            module_tag="API",
            stage_tag="RESPONSE",
            level=logging.DEBUG if request.path == "/status" else logging.INFO,
        )
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
    response.headers.setdefault(
        "Permissions-Policy",
        "geolocation=(), microphone=(), camera=(), payment=(), "
        "fullscreen=(self), picture-in-picture=(self), autoplay=(self)",
    )
    # CSP: own static + TMDB artwork + Google Fonts + official YouTube
    # trailer embeds. Inline script/style remain allowed because the
    # existing templates use them; object/base/form vectors are locked.
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com data:; "
        "img-src 'self' data: https:; "
        "media-src 'self' blob: https:; "
        "connect-src 'self'; "
        "frame-src https://www.youtube-nocookie.com https://www.youtube.com; "
        "object-src 'none'; base-uri 'self'; form-action 'self'; "
        "frame-ancestors 'self'",
    )
    if IS_VERCEL or request.is_secure:
        response.headers.setdefault(
            "Strict-Transport-Security",
            "max-age=31536000; includeSubDomains",
        )

    # Never cache personalized / auth responses.
    if request.path.startswith(("/api/auth/", "/api/user/", "/api/session/", "/api/watermark/", "/api/csrf-token")) or request.path in (
        "/watchlist",
        "/profile",
        "/downloads",
        "/watermark",
    ):
        response.headers["Cache-Control"] = "no-store"
    elif (
        request.method == "GET"
        and response.status_code == 200
        and "Cache-Control" not in response.headers
        and "Set-Cookie" not in response.headers
    ):
        if request.path in (
            "/features", "/about", "/robots.txt", "/sitemap.xml",
            "/google270a3b9c6e96d6b4.html", "/movies", "/series", "/discover",
        ) or request.path.startswith(("/title/", "/movie/", "/watch/")):
            response.headers["Cache-Control"] = "public, max-age=300, stale-while-revalidate=600"
        elif request.path in ("/", "/search"):
            response.headers["Cache-Control"] = "public, max-age=60, stale-while-revalidate=300"
        elif request.path in ("/api/discover", "/api/search"):
            response.headers["Cache-Control"] = "public, max-age=60, stale-while-revalidate=300"
        elif request.path == "/api/suggestions":
            response.headers["Cache-Control"] = "public, max-age=30, stale-while-revalidate=120"

    if (
        response.status_code == 200
        and not response.direct_passthrough
        and "Content-Encoding" not in response.headers
        and "gzip" in (request.headers.get("Accept-Encoding") or "").lower()
    ):
        content_type = (response.content_type or "").split(";")[0].strip().lower()
        if content_type in _COMPRESSIBLE_TYPES:
            body = response.get_data()
            if len(body) >= 1024:
                compressed = gzip.compress(body, compresslevel=5)
                if len(compressed) < len(body):
                    response.set_data(compressed)
                    response.headers["Content-Encoding"] = "gzip"
                    response.headers["Content-Length"] = str(len(compressed))
                    vary = response.headers.get("Vary", "")
                    if "Accept-Encoding" not in vary:
                        response.headers["Vary"] = (f"{vary}, Accept-Encoding" if vary else "Accept-Encoding")

    return response


# ============================================================
# ERROR HANDLERS
# ============================================================

def _wants_json_error() -> bool:
    if request.path.startswith("/api/") or request.path in (
        "/select_quality",
        "/start_download",
        "/cancel_download",
        "/retry_download",
        "/download_status",
        "/status",
        "/delete_file",
        "/web_stream_chunk",
    ):
        return True
    best = request.accept_mimetypes.best_match(["application/json", "text/html"])
    return best == "application/json" and request.accept_mimetypes[best] > request.accept_mimetypes["text/html"]


def _structured_error_response(code: int, title: str, message: str):
    if _wants_json_error():
        return jsonify({
            "success": False,
            "code": code,
            "error": message,
        }), code
    return render_template(
        "error.html",
        code=code,
        title=title,
        message=message,
        is_vercel=IS_VERCEL,
    ), code


@app.errorhandler(400)
def handle_400(err):
    return _structured_error_response(400, "Bad Request", "The request could not be understood or was missing required parameters.")


@app.errorhandler(401)
def handle_401(err):
    return _structured_error_response(401, "Unauthorized", "Authentication is required or your session has expired.")


@app.errorhandler(403)
def handle_403(err):
    return _structured_error_response(403, "Forbidden", "You do not have permission to access this resource.")


@app.errorhandler(404)
def handle_404(err):
    return _structured_error_response(404, "Page Not Found", "The page or movie resource you requested could not be found or has expired.")


@app.errorhandler(408)
def handle_408(err):
    return _structured_error_response(408, "Request Timeout", "The request took too long to complete. Please try again.")


@app.errorhandler(429)
def handle_429(err):
    return _structured_error_response(429, "Too Many Requests", "You have made too many requests in a short time. Please wait a moment and try again.")


@app.errorhandler(500)
def handle_500(err):
    log_error(logger, "API", "ERROR", err, message=f"Unhandled server error on {request.method} {request.path}")
    return _structured_error_response(500, "Something Went Wrong", "An unexpected error occurred while processing your request. Please try again.")


@app.errorhandler(502)
def handle_502(err):
    return _structured_error_response(502, "Bad Gateway", "An upstream media or metadata service returned an invalid response.")


@app.errorhandler(503)
def handle_503(err):
    return _structured_error_response(503, "Service Unavailable", "The service is temporarily busy or unavailable. Please try again shortly.")


@app.errorhandler(504)
def handle_504(err):
    return _structured_error_response(504, "Gateway Timeout", "An upstream service timed out while processing your request.")


# ============================================================
# HEALTH & VERIFICATION
# ============================================================

@app.route("/health")
@app.route("/api/health")
def health():
    with _jobs_registry_lock:
        active_jobs = _count_active_jobs_locked()

    job_store_health = _JOB_STORE.health()
    storage_health = _STORAGE.health()
    db_health = _USER_STORE.health()
    cache_stats = get_cache_stats()
    api_metrics = _get_api_metrics()

    warnings_list = []
    if not SECRET_KEY_CONFIGURED:
        warnings_list.append("FLASK_SECRET_KEY is not configured; sessions and signed tokens use an ephemeral key.")
    if not storage_health.get("persistent"):
        warnings_list.append("Persistent server storage is not configured; downloads are delivered directly to the browser.")
    if not job_store_health.get("ok"):
        warnings_list.append("Shared job store reported an error.")
    if not storage_health.get("ok"):
        warnings_list.append("Storage backend is unavailable.")
    if not db_health.get("ok"):
        warnings_list.append("User database reported an error.")

    api_status = "online"
    search_status = "online"
    storage_status = "online" if (storage_health.get("ok") and storage_health.get("persistent")) else ("degraded" if storage_health.get("ok") else "unavailable")
    job_store_status = "online" if job_store_health.get("ok") else "unavailable"
    db_status = "online" if db_health.get("ok") else "unavailable"

    if not job_store_health.get("ok") or not storage_health.get("ok") or not db_health.get("ok"):
        overall_status = "unavailable"
    elif (IS_VERCEL and not SECRET_KEY_CONFIGURED) or not storage_health.get("persistent"):
        overall_status = "degraded"
    else:
        overall_status = "online"

    return jsonify({
        "status": "ok",
        "overall_status": overall_status,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "environment": "vercel" if IS_VERCEL else "local",
        "secret_key_configured": SECRET_KEY_CONFIGURED,
        "active_download_jobs": active_jobs,
        "components": {
            "api": {"status": api_status, "label": "API Server", **api_metrics},
            "search": {
                "status": search_status,
                "label": "Search Service",
                "cached_titles": cache_stats.get("stage1_entries", 0),
                "hit_rate_pct": cache_stats.get("hit_rate_pct", 0.0),
            },
            "storage": {
                "status": storage_status,
                "label": "Storage",
                "backend": storage_health.get("backend", "unknown"),
                "persistent": bool(storage_health.get("persistent")),
            },
            "job_store": {
                "status": job_store_status,
                "label": "Job Store",
                "backend": job_store_health.get("backend", "unknown"),
            },
            "database": {
                "status": db_status,
                "label": "User Database",
                **db_health,
            },
        },
        "workers": {
            "download_max_workers": _MAX_CONCURRENT_DOWNLOADS,
            "download_active": active_jobs,
            "watermark_max_workers": _MAX_CONCURRENT_WATERMARKS,
            "fair_scheduler": _DOWNLOAD_SCHEDULER.stats(),
            "connection_budget": get_fair_connection_budget().stats(),
        },
        "warnings": warnings_list,
        "job_store": job_store_health,
        "storage": storage_health,
        "database": db_health,
        "metrics": api_metrics,
        "cache": cache_stats,
        "providers": get_registry().health(),
        "limits": {
            "search_per_min_per_ip": _RATE_LIMIT_SEARCH,
            "proxy_per_min_per_ip": _RATE_LIMIT_PROXY,
            "auth_per_min_per_ip": _RATE_LIMIT_AUTH,
            "max_proxy_concurrency": _MAX_PROXY_CONCURRENCY,
            "max_concurrent_downloads": _MAX_CONCURRENT_DOWNLOADS,
        },
    })


@app.route("/api/suggestions")
def api_suggestions():
    """Return real search suggestions from backend cache and live TMDB search (no fabricated data)."""
    allowed, retry_after = _check_rate_limit("search", _RATE_LIMIT_SEARCH * 2)
    if not allowed:
        resp = jsonify({"success": False, "suggestions": [], "error": "Too many suggestion requests."})
        resp.headers["Retry-After"] = str(retry_after)
        return resp, 429

    query = _clean_query_text(request.args.get("q", ""), max_len=80)
    registry = get_registry()
    if len(query) < 2:
        cached = get_cached_titles("", limit=4)
        cat_sugs = registry.get_suggestions("", limit=4)
        seen_init = {s["title"].lower() for s in cached if s.get("title")}
        for item in cat_sugs:
            if item["title"].lower() not in seen_init:
                cached.append(item)
                seen_init.add(item["title"].lower())
        return jsonify({
            "success": True,
            "query": query,
            "suggestions": cached[:6],
        })

    suggestions = get_cached_titles(query, limit=6)
    seen = {s["title"].lower() for s in suggestions if s.get("title")}

    if len(suggestions) < 6:
        for item in registry.get_suggestions(query, limit=6):
            if item["title"].lower() not in seen:
                suggestions.append(item)
                seen.add(item["title"].lower())
                if len(suggestions) >= 6:
                    break

    if len(suggestions) < 6:
        for item in filter_catalog(query=query):
            title = item.get("title") or ""
            if title and title.lower() not in seen:
                suggestions.append({
                    "id": item.get("id") or "",
                    "title": title,
                    "year": item.get("year") or "",
                    "poster": item.get("poster") or "",
                    "source": "catalog",
                    "media_type": item.get("media_type") or "movie",
                })
                seen.add(title.lower())
                if len(suggestions) >= 6:
                    break

    # Query TMDB search cache / live TMDB only if we have fewer than 6 cached results
    if len(suggestions) < 6 and request.args.get("live", "1") != "0":
        try:
            extractor = ExtractBG(query)
            cards = extractor.prefetch_search() or []
            for card in cards:
                titles = card.get("titles") or []
                title = str(titles[0]).strip() if titles else ""
                if not title or title.lower() in seen:
                    continue
                seen.add(title.lower())
                suggestions.append({
                    "title": title,
                    "year": card.get("year") or "",
                    "poster": card.get("poster") or "",
                    "source": "tmdb",
                })
                if len(suggestions) >= 6:
                    break
        except Exception as exc:
            logger.debug("Live suggestion lookup failed for '%s': %s", query, exc)

    return jsonify({
        "success": True,
        "query": query,
        "suggestions": suggestions[:6],
    })


@app.route("/favicon.ico")
def favicon():
    icon_dir = os.path.join(STATIC_DIR, "images")
    if os.path.isfile(os.path.join(icon_dir, "favicon.svg")):
        return send_from_directory(icon_dir, "favicon.svg", mimetype="image/svg+xml")
    return "", 204


SITE_URL = os.getenv("INFOJOY_SITE_URL", "https://infojoy.vercel.app").rstrip("/")
GOOGLE_SITE_VERIFICATION = os.getenv("GOOGLE_SITE_VERIFICATION", "").strip()
PROXY_MAX_CHUNK_BYTES = int(3.5 * 1024 * 1024)  # 3.5 MB cap to stay safely under Vercel 4.5 MB payload limit


@app.context_processor
def inject_seo_globals():
    return {
        "site_url": SITE_URL,
        "google_site_verification": GOOGLE_SITE_VERIFICATION,
    }


def _is_safe_proxy_url(url: str) -> bool:
    ok, _ = validate_safe_url(url, resolve_dns=True)
    return ok


def _proxy_headers(url: str, range_header: str = None) -> dict:
    parsed = urlparse(url)
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/142.0.0.0 Safari/537.36"
        ),
        "Accept": "*/*",
        "Accept-Encoding": "identity",
        "Accept-Language": "en-US,en;q=0.9",
        "Connection": "keep-alive",
    }
    if parsed.scheme and parsed.netloc:
        headers["Referer"] = f"{parsed.scheme}://{parsed.netloc}/"
    if range_header:
        headers["Range"] = range_header
    return headers


_GOOGLE_VERIFICATION_CONTENT = None
_GOOGLE_VERIFICATION_LOADED = False


@app.route("/google270a3b9c6e96d6b4.html")
def google_verification():
    global _GOOGLE_VERIFICATION_CONTENT, _GOOGLE_VERIFICATION_LOADED
    if not _GOOGLE_VERIFICATION_LOADED:
        public_path = os.path.join(BASE_DIR, "public", "google270a3b9c6e96d6b4.html")
        root_path = os.path.join(BASE_DIR, "google270a3b9c6e96d6b4.html")
        target = public_path if os.path.isfile(public_path) else root_path
        if os.path.isfile(target):
            with open(target, "rb") as f:
                _GOOGLE_VERIFICATION_CONTENT = f.read()
        _GOOGLE_VERIFICATION_LOADED = True
    if _GOOGLE_VERIFICATION_CONTENT is None:
        abort(404)
    return Response(_GOOGLE_VERIFICATION_CONTENT, mimetype="text/html; charset=utf-8")


_ROBOTS_TXT_CACHE = None


@app.route("/robots.txt")
def robots_txt():
    global _ROBOTS_TXT_CACHE
    with _STATIC_HTML_LOCK:
        cached = _ROBOTS_TXT_CACHE
    if cached is None:
        lines = [
            "User-agent: *",
            "Allow: /",
            "Allow: /features",
            "Allow: /about",
            "Allow: /google270a3b9c6e96d6b4.html",
            "Disallow: /downdload",
            "Disallow: /select_quality",
            "Disallow: /movie_details",
            "Disallow: /start_download",
            "Disallow: /cancel_download",
            "Disallow: /retry_download",
            "Disallow: /download_status",
            "Disallow: /status",
            "Disallow: /download_file/",
            "Disallow: /delete_file",
            "Disallow: /web_stream_chunk",
            "Disallow: /health",
            "Disallow: /downloads",
            "Disallow: /watermark",
            "Disallow: /watchlist",
            "Disallow: /profile",
            "Disallow: /api/",
            "",
            f"Sitemap: {SITE_URL}/sitemap.xml",
        ]
        cached = ("\n".join(lines) + "\n").encode("utf-8")
        with _STATIC_HTML_LOCK:
            _ROBOTS_TXT_CACHE = cached
    return Response(cached, mimetype="text/plain; charset=utf-8")


_SITEMAP_CACHE = {"date": "", "xml": b""}


@app.route("/sitemap.xml")
def sitemap_xml():
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    with _STATIC_HTML_LOCK:
        cached_date = _SITEMAP_CACHE["date"]
        cached_xml = _SITEMAP_CACHE["xml"]
    if cached_date != today or not cached_xml:
        pages = [
            (f"{SITE_URL}/", "daily", "1.0"),
            (f"{SITE_URL}/movies", "daily", "0.9"),
            (f"{SITE_URL}/series", "daily", "0.9"),
            (f"{SITE_URL}/discover", "daily", "0.9"),
            (f"{SITE_URL}/search", "weekly", "0.7"),
            (f"{SITE_URL}/features", "weekly", "0.8"),
            (f"{SITE_URL}/about", "monthly", "0.8"),
        ]
        xml_parts = [
            '<?xml version="1.0" encoding="UTF-8"?>',
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
        ]
        for loc, changefreq, priority in pages:
            xml_parts.extend([
                "  <url>",
                f"    <loc>{xml_escape(loc)}</loc>",
                f"    <lastmod>{today}</lastmod>",
                f"    <changefreq>{changefreq}</changefreq>",
                f"    <priority>{priority}</priority>",
                "  </url>",
            ])
        xml_parts.append("</urlset>")
        cached_xml = ("\n".join(xml_parts) + "\n").encode("utf-8")
        with _STATIC_HTML_LOCK:
            _SITEMAP_CACHE["date"] = today
            _SITEMAP_CACHE["xml"] = cached_xml
    return Response(cached_xml, mimetype="application/xml; charset=utf-8")


@app.route("/web_stream_chunk")
def web_stream_chunk():
    """Signed same-origin HTTP Range chunk proxy with strict SSRF & redirect validation."""
    allowed, retry_after = _check_rate_limit("proxy", _RATE_LIMIT_PROXY)
    if not allowed:
        resp = jsonify({"ok": False, "error": "Too many chunk requests. Please slow down."})
        resp.headers["Retry-After"] = str(retry_after)
        return resp, 429

    token = request.args.get("t", "").strip()
    token_data, token_err = _decode_state_detailed(token, expected_kind="details") if token else (None, "missing")
    if not token_data or not token_data.get("l"):
        msg = (
            "Your download session has expired. Please refresh the page or search again."
            if token_err == "expired"
            else "Your download session has expired or is invalid. Please search for the movie again to refresh the link."
        )
        return jsonify({
            "ok": False,
            "error_code": "session_expired",
            "source": "infojoy_auth",
            "error": msg,
        }), 403

    target_url = str(token_data["l"]).strip()
    # Fast syntactic check here; safe_session_request performs full DNS + IP validation on every hop
    safe_ok, _ = validate_safe_url(target_url, resolve_dns=False)
    if not safe_ok:
        return jsonify({
            "ok": False,
            "error_code": "ssrf_blocked",
            "source": "infojoy_security",
            "error": "This media host is blocked by security policy.",
        }), 403

    if not _PROXY_GATE.acquire(timeout=8):
        return jsonify({"ok": False, "error": "Server proxy is busy. Please retry shortly."}), 503

    try:
        proxy_session = _get_proxy_session()
        probe = request.args.get("probe") == "1"
        if probe:
            try:
                resp = safe_session_request(
                    proxy_session,
                    "GET",
                    target_url,
                    headers_factory=lambda u: _proxy_headers(u, "bytes=0-0"),
                    stream=True,
                    timeout=(8, 12),
                )
                with resp:
                    if resp.status_code == 403:
                        return jsonify({
                            "ok": False,
                            "status": 403,
                            "error_code": "upstream_403",
                            "source": "upstream_media",
                            "error": "The media provider denied access (HTTP 403). Search again to refresh the link.",
                        }), 502
                    if resp.status_code == 404:
                        return jsonify({
                            "ok": False,
                            "status": 404,
                            "error_code": "upstream_404",
                            "source": "upstream_media",
                            "error": "The media file was not found on the provider (HTTP 404).",
                        }), 502

                    content_type = (resp.headers.get("Content-Type") or "").lower()
                    if "text/html" in content_type:
                        return jsonify({
                            "ok": False,
                            "status": resp.status_code,
                            "error": "Media server returned a web page instead of a video file.",
                        }), 502

                    supports_ranges = resp.status_code == 206
                    total_bytes = 0
                    if supports_ranges:
                        cr = resp.headers.get("Content-Range") or ""
                        if "/" in cr:
                            total_part = cr.rsplit("/", 1)[-1].strip()
                            if total_part.isdigit():
                                total_bytes = int(total_part)
                    elif resp.ok:
                        cl = resp.headers.get("Content-Length") or ""
                        if cl.strip().isdigit():
                            total_bytes = int(cl.strip())

                    return jsonify({
                        "ok": resp.status_code in (200, 206),
                        "status": resp.status_code,
                        "supports_ranges": supports_ranges,
                        "total": total_bytes,
                        "content_type": content_type or "video/mp4",
                    }), 200 if resp.status_code in (200, 206) else 502
            except ValueError:
                return jsonify({"ok": False, "error": "Media redirect blocked."}), 403
            except requests.RequestException as e:
                logger.warning("Proxy probe failed: %s", e)
                return jsonify({"ok": False, "error": "Upstream media server is currently unreachable."}), 502

        range_header = (request.headers.get("Range") or "").strip()
        match = re.fullmatch(r"bytes=(\d+)-(\d+)", range_header)
        if not match:
            return jsonify({"ok": False, "error": "A bounded Range header is required."}), 400

        start = int(match.group(1))
        end = int(match.group(2))
        if end < start:
            return jsonify({"ok": False, "error": "Invalid byte range."}), 400
        if (end - start + 1) > PROXY_MAX_CHUNK_BYTES:
            end = start + PROXY_MAX_CHUNK_BYTES - 1

        upstream = None
        for attempt in range(3):
            try:
                upstream = safe_session_request(
                    proxy_session,
                    "GET",
                    target_url,
                    headers_factory=lambda u: _proxy_headers(u, f"bytes={start}-{end}"),
                    stream=True,
                    timeout=(8, 35),
                )
                if upstream.status_code in (429, 502, 503, 504) and attempt < 2:
                    upstream.close()
                    time.sleep(0.2 * (attempt + 1))
                    continue
                break
            except ValueError:
                return jsonify({"ok": False, "error": "Media redirect blocked."}), 403
            except requests.RequestException as e:
                if attempt < 2:
                    time.sleep(0.2 * (attempt + 1))
                    continue
                logger.warning("Proxy stream error: %s", e)
                return jsonify({"ok": False, "error": "Media stream could not be retrieved."}), 502

        if upstream.status_code not in (200, 206):
            status_code = upstream.status_code
            upstream.close()
            if status_code == 403:
                return jsonify({
                    "ok": False,
                    "error_code": "upstream_403",
                    "source": "upstream_media",
                    "upstream_status": 403,
                    "error": "The media provider denied access (HTTP 403). The link may have expired — search again for a fresh link.",
                }), 502
            if status_code == 404:
                return jsonify({
                    "ok": False,
                    "error_code": "upstream_404",
                    "source": "upstream_media",
                    "upstream_status": 404,
                    "error": "The media file was not found on the provider (HTTP 404). It may have been removed or moved.",
                }), 502
            return jsonify({
                "ok": False,
                "error_code": f"upstream_{status_code}",
                "source": "upstream_media",
                "upstream_status": status_code,
                "error": f"Media server returned HTTP {status_code}.",
            }), 502

        content_type = (upstream.headers.get("Content-Type") or "video/mp4").strip()
        if "text/html" in content_type.lower():
            upstream.close()
            return jsonify({"ok": False, "error": "Media server returned HTML instead of video."}), 502

        chunks = []
        bytes_read = 0
        max_len = end - start + 1
        try:
            for chunk in upstream.iter_content(chunk_size=256 * 1024):
                if not chunk:
                    continue
                remaining = max_len - bytes_read
                if remaining <= 0:
                    break
                if len(chunk) > remaining:
                    chunk = chunk[:remaining]
                chunks.append(chunk)
                bytes_read += len(chunk)
        finally:
            upstream.close()

        data_bytes = b"".join(chunks)
        resp_headers = {
            "Content-Type": content_type,
            "Content-Length": str(len(data_bytes)),
            "Accept-Ranges": "bytes",
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        }
        if upstream.headers.get("Content-Range"):
            resp_headers["Content-Range"] = upstream.headers["Content-Range"]
        else:
            resp_headers["Content-Range"] = f"bytes {start}-{start + max(0, len(data_bytes) - 1)}/*"

        return Response(data_bytes, status=206 if upstream.status_code == 206 else 200, headers=resp_headers)
    finally:
        _PROXY_GATE.release()


# ============================================================
# HOME & PUBLIC SEO PAGES
# ============================================================

@app.route("/")
def home():
    flashed = get_flashed_messages()
    msg = flashed[0] if flashed else request.args.get("error", "")
    msg = _clean_query_text(msg, max_len=240) if msg else ""
    sections = get_catalog_sections()
    if not msg:
        return _serve_cached_page(
            "home",
            "index.html",
            message="",
            is_vercel=IS_VERCEL,
            catalog_sections=sections,
            catalog_items=CATALOG_ITEMS,
        )
    return render_template(
        "index.html",
        message=msg,
        is_vercel=IS_VERCEL,
        catalog_sections=sections,
        catalog_items=CATALOG_ITEMS,
    )


@app.route("/discover")
def discover():
    query = _clean_query_text(request.args.get("q", ""), max_len=120)
    media_type = _clean_query_text(request.args.get("type", "all"), max_len=20).lower()
    genre = _clean_query_text(request.args.get("genre", "all"), max_len=40).lower()
    year = _clean_query_text(request.args.get("year", "all"), max_len=20)
    language = _clean_query_text(request.args.get("language", "all"), max_len=30)
    sort = _clean_query_text(request.args.get("sort", "popular"), max_len=20).lower()
    items = filter_catalog(
        query=query,
        media_type=media_type,
        genre=genre,
        year=year,
        language=language,
        sort=sort,
    )
    return render_template(
        "discover.html",
        query=query,
        media_type=media_type,
        genre=genre,
        year=year,
        language=language,
        sort=sort,
        items=items,
        is_vercel=IS_VERCEL,
    )


@app.route("/api/discover")
def api_discover():
    allowed, retry_after = _check_rate_limit("search", _RATE_LIMIT_SEARCH * 2)
    if not allowed:
        resp = jsonify({"success": False, "error": "Too many requests."})
        resp.headers["Retry-After"] = str(retry_after)
        return resp, 429

    query = _clean_query_text(request.args.get("q", ""), max_len=120)
    media_type = _clean_query_text(request.args.get("type", "all"), max_len=20).lower()
    genre = _clean_query_text(request.args.get("genre", "all"), max_len=40).lower()
    year = _clean_query_text(request.args.get("year", "all"), max_len=20)
    language = _clean_query_text(request.args.get("language", "all"), max_len=30)
    sort = _clean_query_text(request.args.get("sort", "popular"), max_len=20).lower()
    try:
        page = max(1, int(request.args.get("page", "1") or "1"))
        per_page = max(1, min(100, int(request.args.get("per_page", "48") or "48")))
    except ValueError:
        return jsonify({"success": False, "error": "Invalid pagination parameters."}), 400

    all_items = filter_catalog(
        query=query,
        media_type=media_type,
        genre=genre,
        year=year,
        language=language,
        sort=sort,
    )
    total = len(all_items)
    total_pages = max(1, (total + per_page - 1) // per_page)
    start = (page - 1) * per_page
    paged_items = all_items[start:start + per_page]
    return jsonify({
        "success": True,
        "count": len(paged_items),
        "total": total,
        "page": page,
        "per_page": per_page,
        "total_pages": total_pages,
        "items": paged_items,
    })



# ============================================================
# CATALOG PAGES: MOVIES / SERIES / SEARCH / WATCHLIST / PROFILE / WATCH
# Legal discovery only: TMDB catalog metadata + official trailers.
# ============================================================

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,79}$")
_CATALOG_GENRES = sorted({g for item in CATALOG_ITEMS for g in item.get("genres", [])})
_CATALOG_YEARS = sorted({int(item["year"]) for item in CATALOG_ITEMS if item.get("year")}, reverse=True)


def _validated_catalog_filters(default_type: str = "all"):
    """Parse + validate catalog filter params. Returns (filters, error_response)."""
    if len(request.args.get("q", "")) > 200:
        return None, (jsonify({"success": False, "error": "Search query is too long."}), 400)
    query = _clean_query_text(request.args.get("q", ""), max_len=120)
    media_type = _clean_query_text(request.args.get("type", default_type), max_len=20).lower()
    if media_type not in ("all", "movie", "series"):
        return None, (jsonify({"success": False, "error": "Invalid media type filter."}), 400)
    genre = _clean_query_text(request.args.get("genre", "all"), max_len=40).lower()
    if genre != "all" and genre not in {g.lower() for g in _CATALOG_GENRES}:
        return None, (jsonify({"success": False, "error": "Invalid genre filter."}), 400)
    year = _clean_query_text(request.args.get("year", "all"), max_len=20)
    if year not in ("all", "2020s", "2010s", "classic") and not (
        year.isdigit() and 1900 <= int(year) <= 2100
    ):
        return None, (jsonify({"success": False, "error": "Invalid year filter."}), 400)
    sort = _clean_query_text(request.args.get("sort", "popular"), max_len=20).lower()
    if sort not in ("popular", "rating", "newest", "title"):
        return None, (jsonify({"success": False, "error": "Invalid sort option."}), 400)
    raw_rating = _clean_query_text(request.args.get("rating", "all"), max_len=10)
    min_rating = 0.0
    if raw_rating != "all":
        try:
            min_rating = float(raw_rating)
        except ValueError:
            return None, (jsonify({"success": False, "error": "Invalid rating filter."}), 400)
        if not 0 <= min_rating <= 10:
            return None, (jsonify({"success": False, "error": "Rating filter must be between 0 and 10."}), 400)
    return {
        "query": query,
        "media_type": media_type,
        "genre": genre,
        "year": year,
        "sort": sort,
        "rating": raw_rating,
        "min_rating": min_rating,
    }, None


def _filtered_catalog(filters: dict) -> list:
    items = filter_catalog(
        query=filters["query"],
        media_type=filters["media_type"],
        genre=filters["genre"],
        year=filters["year"],
        sort=filters["sort"],
    )
    if filters["min_rating"]:
        items = [i for i in items if (i.get("rating") or 0) >= filters["min_rating"]]
    return items


def _render_catalog_page(mode: str, heading: str, subheading: str, default_type: str):
    filters, error = _validated_catalog_filters(default_type=default_type)
    if error:
        return error
    if mode in ("movies", "series"):
        filters["media_type"] = default_type
    items = _filtered_catalog(filters)
    trending = get_catalog_sections().get("trending", [])[:6]
    return render_template(
        "catalog.html",
        mode=mode,
        heading=heading,
        subheading=subheading,
        items=items,
        trending=trending,
        genres=_CATALOG_GENRES,
        years=_CATALOG_YEARS,
        is_vercel=IS_VERCEL,
        **filters,
    )


@app.route("/movies")
def movies_page():
    return _render_catalog_page(
        "movies",
        "Hollywood Movies",
        "Popular, top-rated and latest Hollywood movies with official trailers.",
        "movie",
    )


@app.route("/series")
def series_page():
    return _render_catalog_page(
        "series",
        "Web Series",
        "Acclaimed web series and television, with official trailers and details.",
        "series",
    )


@app.route("/search")
def search_page():
    return _render_catalog_page(
        "search",
        "Search INFOJOY",
        "Search by title, actor, director or genre, then narrow by year and rating.",
        "all",
    )


def _enrich_saved_items(saved: list) -> list:
    """Merge a user's saved rows with catalog metadata for card rendering."""
    enriched = []
    for row in saved or []:
        item = find_catalog_item(str(row.get("id") or ""))
        if item:
            merged = dict(item)
            merged.update({k: v for k, v in row.items() if k in ("progress_sec", "duration_sec", "added_at", "viewed_at")})
            enriched.append(merged)
        else:
            enriched.append({
                "id": row.get("id") or "",
                "title": row.get("title") or "Untitled",
                "poster": row.get("poster") or "/static/images/backdrops/interstellar.jpg",
                "backdrop": "",
                "year": row.get("year") or "",
                "rating": row.get("rating") or "",
                "media_type": row.get("media_type") or "movie",
                "genres": [],
                "progress_sec": row.get("progress_sec") or 0,
                "duration_sec": row.get("duration_sec") or 0,
            })
    return enriched


@app.route("/watchlist")
def watchlist_page():
    user = _current_user()
    items = _enrich_saved_items(_USER_STORE.get_watchlist(user["id"])) if user else []
    return render_template(
        "watchlist.html",
        user=user,
        items=items,
        recommended=get_catalog_sections().get("recommended", [])[:6],
        is_vercel=IS_VERCEL,
    )


@app.route("/profile")
def profile_page():
    user = _current_user()
    watchlist = _enrich_saved_items(_USER_STORE.get_watchlist(user["id"])) if user else []
    history = _enrich_saved_items(_USER_STORE.get_history(user["id"])) if user else []
    return render_template(
        "profile.html",
        user=user,
        watchlist=watchlist,
        history=history,
        is_vercel=IS_VERCEL,
    )


@app.route("/watch/<slug>")
def watch_page(slug: str):
    """Premium official-trailer player page (legal playback only)."""
    if not _SLUG_RE.match(slug or ""):
        abort(404)
    item = find_catalog_item(slug)
    if not item:
        abort(404)
    item_genres = {g.lower() for g in item.get("genres", [])}
    recommended = [
        other for other in CATALOG_ITEMS
        if other["id"] != item["id"]
        and (item_genres & {g.lower() for g in other.get("genres", [])})
    ][:8]
    if len(recommended) < 4:
        for other in get_catalog_sections().get("recommended", []):
            if other["id"] != item["id"] and other not in recommended:
                recommended.append(other)
            if len(recommended) >= 8:
                break
    return render_template(
        "watch.html",
        item=item,
        recommended=recommended,
        is_vercel=IS_VERCEL,
    )


# ============================================================
# USER ACCOUNTS, PROFILE, WATCHLIST & VIEWING HISTORY API
# ============================================================

@app.route("/api/auth/register", methods=["POST"])
def api_auth_register():
    allowed, retry_after = _check_rate_limit("auth", _RATE_LIMIT_AUTH)
    if not allowed:
        resp = jsonify({"success": False, "error": "Too many registration attempts. Please wait."})
        resp.headers["Retry-After"] = str(retry_after)
        return resp, 429
    data = request.get_json(silent=True) or {}
    user, err = _USER_STORE.register(
        data.get("username", ""),
        data.get("email", ""),
        data.get("password", ""),
        data.get("display_name", ""),
    )
    if err or not user:
        return jsonify({"success": False, "error": err or "Registration failed."}), 400
    prev_user_id = session.get("user_id")
    if prev_user_id and int(prev_user_id) != int(user["id"]):
        session["infojoy_uid"] = _generate_random_owner_id()
    owner_id = _get_owner_id()
    session["user_id"] = user["id"]
    session.permanent = True
    return jsonify({
        "success": True,
        "user": user,
        "user_id": owner_id,
        "short_id": _format_short_owner_id(owner_id),
        "csrf_token": _csrf_token(rotate=True),
        "watchlist": _USER_STORE.get_watchlist(user["id"]),
        "history": _USER_STORE.get_history(user["id"]),
    }), 201


@app.route("/api/auth/login", methods=["POST"])
def api_auth_login():
    allowed, retry_after = _check_rate_limit("auth", _RATE_LIMIT_AUTH)
    if not allowed:
        resp = jsonify({"success": False, "error": "Too many login attempts. Please wait before trying again."})
        resp.headers["Retry-After"] = str(retry_after)
        return resp, 429
    data = request.get_json(silent=True) or {}
    user = _USER_STORE.authenticate(data.get("identifier", ""), data.get("password", ""))
    if not user:
        return jsonify({"success": False, "error": "Invalid username/email or password."}), 401
    prev_user_id = session.get("user_id")
    if prev_user_id and int(prev_user_id) != int(user["id"]):
        session["infojoy_uid"] = _generate_random_owner_id()
    owner_id = _get_owner_id()
    session["user_id"] = user["id"]
    session.permanent = True
    return jsonify({
        "success": True,
        "user": user,
        "user_id": owner_id,
        "short_id": _format_short_owner_id(owner_id),
        "csrf_token": _csrf_token(rotate=True),
        "watchlist": _USER_STORE.get_watchlist(user["id"]),
        "history": _USER_STORE.get_history(user["id"]),
    })


@app.route("/api/auth/logout", methods=["POST"])
def api_auth_logout():
    session.pop("user_id", None)
    new_uid = _generate_random_owner_id()
    session["infojoy_uid"] = new_uid
    return jsonify({
        "success": True,
        "user_id": new_uid,
        "short_id": _format_short_owner_id(new_uid),
        "hashed_tag": owner_storage_tag(new_uid),
        "csrf_token": _csrf_token(rotate=True),
    })


@app.route("/api/auth/me")
def api_auth_me():
    owner_id = _get_owner_id()
    user = _current_user()
    if not user:
        return jsonify({
            "success": True,
            "authenticated": False,
            "user": None,
            "user_id": owner_id,
            "short_id": _format_short_owner_id(owner_id),
        })
    return jsonify({
        "success": True,
        "authenticated": True,
        "user": user,
        "user_id": owner_id,
        "short_id": _format_short_owner_id(owner_id),
        "watchlist": _USER_STORE.get_watchlist(user["id"]),
        "history": _USER_STORE.get_history(user["id"]),
    })


@app.route("/api/user/profile", methods=["POST"])
def api_user_profile():
    user = _current_user()
    if not user:
        return jsonify({"success": False, "error": "Authentication required."}), 401
    data = request.get_json(silent=True) or {}
    updated = _USER_STORE.update_profile(
        user["id"],
        display_name=data.get("display_name"),
        preferred_quality=data.get("preferred_quality"),
    )
    return jsonify({"success": True, "user": updated})


@app.route("/api/user/watchlist", methods=["GET", "POST", "DELETE"])
def api_user_watchlist():
    user = _current_user()
    if not user:
        return jsonify({"success": False, "error": "Authentication required."}), 401
    if request.method == "GET":
        return jsonify({"success": True, "items": _USER_STORE.get_watchlist(user["id"])})
    data = request.get_json(silent=True) or {}
    if request.method == "DELETE":
        items = _USER_STORE.remove_watchlist(user["id"], data.get("id", ""))
        return jsonify({"success": True, "saved": False, "items": items})
    saved, items = _USER_STORE.toggle_watchlist(user["id"], data)
    return jsonify({"success": True, "saved": saved, "items": items})


@app.route("/api/user/history", methods=["GET", "POST", "DELETE"])
def api_user_history():
    user = _current_user()
    if not user:
        return jsonify({"success": False, "error": "Authentication required."}), 401
    if request.method == "GET":
        return jsonify({"success": True, "items": _USER_STORE.get_history(user["id"])})
    if request.method == "DELETE":
        _USER_STORE.clear_history(user["id"])
        return jsonify({"success": True, "items": []})
    data = request.get_json(silent=True) or {}
    items = _USER_STORE.upsert_history(user["id"], data)
    return jsonify({"success": True, "items": items})


@app.route("/movie/<slug>")
@app.route("/title/<slug>")
def title_detail(slug: str):
    if not _SLUG_RE.match(slug or ""):
        abort(404)
    item = find_catalog_item(slug)
    if not item:
        abort(404)
    item_genres = {g.lower() for g in item.get("genres", [])}
    similar = [
        other for other in CATALOG_ITEMS
        if other["id"] != item["id"]
        and (item_genres & {g.lower() for g in other.get("genres", [])})
    ][:10]
    details = {
        "Added On": str(item.get("year") or ""),
        "Movie Rating": f"{item['rating']}/10" if item.get("rating") else "",
        "Genres": ", ".join(item.get("genres", [])),
        "Overview": item.get("overview", ""),
        "Director": item.get("director", "N/A"),
        "Starring": ", ".join(item.get("cast", [])) or "N/A",
        "Duration": item.get("runtime", "N/A"),
        "Language": item.get("language", "English"),
        "Download Format": "MP4",
    }
    return render_template(
        "movie_details.html",
        movie=item["title"],
        search_query=item.get("search_query", item["title"]),
        poster=item.get("poster"),
        bg_poster=item.get("backdrop") or item.get("poster"),
        details=details,
        quality="",
        has_download=False,
        content_type=item.get("media_type", "movie"),
        content_id=item["id"],
        details_token="",
        download_status={},
        catalog_item=item,
        similar_items=similar,
        is_vercel=IS_VERCEL,
    )


@app.route("/features")
def features():
    return _serve_cached_page("features", "features.html", is_vercel=IS_VERCEL)


@app.route("/about")
def about():
    return _serve_cached_page("about", "about.html", is_vercel=IS_VERCEL)


# ============================================================
# MOVIE SEARCH API
# ============================================================

@app.route("/api/search")
def api_unified_search():
    allowed, retry_after = _check_rate_limit("search", _RATE_LIMIT_SEARCH * 2)
    if not allowed:
        resp = jsonify({"success": False, "error": "Too many search requests."})
        resp.headers["Retry-After"] = str(retry_after)
        return resp, 429

    query = _clean_query_text(request.args.get("q", ""), max_len=120)
    include_live = request.args.get("live", "0") == "1"
    try:
        page = max(1, int(request.args.get("page", "1") or "1"))
        per_page = max(1, min(48, int(request.args.get("per_page", "18") or "18")))
    except ValueError:
        return jsonify({"success": False, "error": "Invalid pagination parameters."}), 400

    result = get_registry().search_all(
        query,
        media_type="movie",
        include_live_tmdb=include_live,
        page=page,
        per_page=per_page,
    )
    return jsonify({"success": True, "query": query, "type": "movie", **result})


# ============================================================
# MOVIE PROCESSING
# ============================================================

def downdload_process(movie):
    """Run movie discovery in request-isolated state so 100+ users never collide."""
    try:
        data = rg(movie, 360)
        ok = data.stage1()
        counts = [item for item in getattr(data, "count", []) if item] if ok else []
        return (data, counts) if ok and counts else (None, [])
    except Exception as e:
        log_error(logger, "API", "STAGE 1", e, message=f"Movie processing error for '{movie}'", level=logging.WARNING)
        return None, []


# ============================================================
# SEARCH MOVIE
# ============================================================

@app.route("/downdload", methods=["POST", "GET"])
def download():
    if request.method == "GET":
        return redirect(url_for("home"))

    allowed, retry_after = _check_rate_limit("search", _RATE_LIMIT_SEARCH)
    if not allowed:
        flash(f"Too many searches. Please wait {retry_after} seconds and try again.")
        return redirect(url_for("home"))

    movie = _clean_query_text(request.form.get("movie", ""), max_len=120)

    if not movie:
        flash("Please enter a movie name to search.")
        return redirect(url_for("home"))

    try:
        data, counts = downdload_process(movie)
    except Exception:
        flash(f'Processing failed for "{movie}". Please try again.')
        return redirect(url_for("home"))

    if data is None or not counts:
        flash(f'Movie "{movie}" was not found or processing failed. Please try another title.')
        return redirect(url_for("home"))

    movie_token = _serialize_stage1(data)

    return render_template(
        "index1.html",
        movie=movie,
        counts=counts,
        movie_token=movie_token,
        poster=getattr(data, "poster", None),
        year=getattr(getattr(data, "dow_pc", None), "year", None),
        details=getattr(data, "details", {}) or {},
        is_vercel=IS_VERCEL,
    )


# ============================================================
# SELECT QUALITY
# ============================================================

@app.route("/select_quality", methods=["POST"])
def select_quality():
    allowed, retry_after = _check_rate_limit("search", _RATE_LIMIT_SEARCH)
    if not allowed:
        resp = jsonify({
            "success": False,
            "error": f"Too many requests. Please wait {retry_after} seconds.",
        })
        resp.headers["Retry-After"] = str(retry_after)
        return resp, 429

    movie = _clean_query_text(request.form.get("movie", ""), max_len=120)
    quality = _clean_query_text(request.form.get("quality", ""), max_len=80)
    movie_token = request.form.get("movie_token", "").strip()

    if not movie:
        msg = "Movie name missing. Please search again."
        flash(msg)
        return jsonify({"success": False, "error": msg, "redirect": url_for("home")}), 400

    if not quality:
        msg = "Quality missing. Please search again."
        flash(msg)
        return jsonify({"success": False, "error": msg, "redirect": url_for("home")}), 400

    data = _restore_stage1(movie_token) if movie_token else None
    if data is None:
        msg = "Movie session expired. Please search again."
        flash(msg)
        return jsonify({"success": False, "error": msg, "redirect": url_for("home")}), 404

    available_qualities = [str(item).strip() for item in getattr(data, "count", []) if str(item).strip()]
    wanted_q_lower = quality.lower().strip()
    if available_qualities and not any(
        wanted_q_lower in q.lower() or wanted_q_lower in getattr(lnk, "get", lambda *_: "")("href", "").lower()
        for q, lnk in zip(available_qualities, getattr(data, "links", []) or [])
    ):
        msg = f"Selected quality '{quality}' is not available for this movie."
        return jsonify({"success": False, "error": msg}), 422

    try:
        data.quality = quality
        ok = data.continue_process()
    except Exception as e:
        logger.warning("continue_process failed for '%s': %s", movie, e)
        msg = "Processing failed while resolving download link. Please try again."
        flash(msg)
        return jsonify({"success": False, "error": msg, "redirect": url_for("home")}), 500

    poster = getattr(data, "poster", None)
    bg_poster = getattr(data, "bg_poster", None)
    details = getattr(data, "details", {}) or {}
    final_link = getattr(data, "f_link", None)
    movie_title = details.get("Movie") or getattr(data, "movie_name", movie)

    if not ok or not final_link:
        msg = "Final download link could not be resolved for this movie."
        flash(msg)
        return jsonify({"success": False, "error": msg, "redirect": url_for("home")}), 500

    safe_ok, safe_reason = validate_safe_url(str(final_link), resolve_dns=False)
    if not safe_ok:
        msg = f"Resolved download link failed security validation: {safe_reason}"
        return jsonify({"success": False, "error": msg, "redirect": url_for("home")}), 400

    details_token = _serialize_details(
        movie=movie_title,
        quality=quality,
        poster=poster,
        bg_poster=bg_poster,
        details=details,
        final_link=final_link,
        qualities=available_qualities,
        content_id=f"movie:{movie_title.strip().lower()}",
        language=str(details.get("Language") or ""),
        filename=sanitize_download_filename(movie_title, quality),
    )

    return jsonify({
        "success": True,
        "movie": movie_title,
        "quality": quality,
        "qualities": available_qualities,
        "poster": poster,
        "bg_poster": bg_poster,
        "details": details,
        "next": url_for("movie_details", t=details_token),
    })


# ============================================================
# MOVIE DETAILS
# ============================================================

@app.route("/movie_details")
def movie_details():
    token = request.args.get("t", "").strip()
    token_data, token_err = _decode_state_detailed(token, expected_kind="details") if token else (None, "missing")

    if not token_data or not token_data.get("l"):
        if token_err == "expired":
            flash("Your download session has expired. Please search again.")
        else:
            flash("Movie not found or session expired. Please search again.")
        return redirect(url_for("home"))

    details_token = token
    movie_title = token_data.get("m") or "Movie"
    poster = token_data.get("p")
    bg_poster = token_data.get("b")
    details = token_data.get("d") or {}
    quality = token_data.get("q") or ""
    final_link = token_data.get("l")
    content_id = token_data.get("cid") or ""

    owner_id = _get_owner_id()
    movie_key = _movie_job_key(movie_title, quality, "movie", content_id)
    status_snapshot = _get_owner_latest_status(owner_id, movie_key=movie_key)
    catalog_item = find_catalog_item(movie_title)
    if catalog_item:
        item_genres = {g.lower() for g in catalog_item.get("genres", [])}
        similar_items = [
            other for other in CATALOG_ITEMS
            if other["id"] != catalog_item["id"]
            and (item_genres & {g.lower() for g in other.get("genres", [])})
        ][:10]
    else:
        similar_items = CATALOG_ITEMS[:10]

    return render_template(
        "movie_details.html",
        movie=movie_title,
        search_query=movie_title,
        poster=poster,
        bg_poster=bg_poster,
        details=details,
        quality=quality,
        has_download=bool(final_link),
        content_type="movie",
        content_id=content_id,
        details_token=details_token,
        download_status=status_snapshot,
        catalog_item=catalog_item,
        similar_items=similar_items,
        is_vercel=IS_VERCEL,
    )


# ============================================================
# RUN DOWNLOAD (Localhost / dedicated server only)
# ============================================================

def run_download(job_id: str, target_data):
    with _jobs_registry_lock:
        job = _download_jobs.get(job_id)
    if not job:
        return

    job_status = job["status"]
    job_lock = job["lock"]
    cancel_event = job["cancel_event"]
    owner_id = job["owner_id"]

    try:
        if target_data is None:
            raise ValueError("Movie data not found")

        final_link = getattr(target_data, "f_link", None)
        if not final_link:
            raise ValueError("Final download link not found")

        with job_lock:
            early_cancel = cancel_event.is_set() or job_status.get("cancel_requested", False)
            if early_cancel:
                cancel_event.set()
                job_status.update({
                    "status": "cancelled",
                    "running": False,
                    "completed": False,
                    "cancelled": True,
                    "cancel_requested": False,
                    "error": None,
                    "message": "Download cancelled",
                    "eta": "00:00",
                })
                job["finished_at"] = time.time()
                return

        source_page_url = str(getattr(target_data, "source_page_url", "") or "").strip()
        if source_page_url:
            raw_hosts = os.getenv("INFOJOY_ALLOWED_PIPELINE_HOSTS", "").strip()
            allowed_hosts = {h.strip().lower() for h in raw_hosts.split(",") if h.strip()} or None

            def _on_pipe_progress(stages_snap, failed_stage):
                with job_lock:
                    job_status["pipeline_stages"] = stages_snap
                    job_status["failed_stage"] = failed_stage
                    if failed_stage is None:
                        job_status["status"] = DownloadState.RESOLVING.value
                        job_status["display_status"] = "Resolving"
                _persist_job_snapshot(job)

            pm = PipelineManager(
                allowed_hosts=allowed_hosts,
                resolve_dns=False,
                url_validator=validate_safe_url,
            )
            pipe_res = pm.run(
                source_page_url,
                preferred_quality=str(getattr(target_data, "quality", "") or ""),
                cancel_event=cancel_event,
                on_progress=_on_pipe_progress,
            )
            with job_lock:
                job_status["pipeline_stages"] = pipe_res.stages
                job_status["failed_stage"] = pipe_res.failed_stage
                job_status["movie_metadata"] = pipe_res.movie_metadata
                job_status["reference_id"] = pipe_res.reference_id
            if pipe_res.status == "cancelled":
                cancel_event.set()
                with job_lock:
                    job_status.update({
                        "status": DownloadState.CANCELLED.value,
                        "running": False,
                        "completed": False,
                        "cancelled": True,
                        "cancel_requested": False,
                        "error_code": DownloadErrorCode.DOWNLOAD_CANCELLED.value,
                        "error": None,
                        "message": "Download cancelled",
                        "eta": "00:00",
                    })
                    job["finished_at"] = time.time()
                return
            if pipe_res.status != "completed" or not pipe_res.resolved_media_url:
                raise DownloadEngineError(
                    DownloadErrorCode(pipe_res.error_code) if pipe_res.error_code in DownloadErrorCode._value2member_map_ else DownloadErrorCode.RESOURCE_UNAVAILABLE,
                    pipe_res.error or "Failed to resolve authorized media URL.",
                    failed_stage=pipe_res.failed_stage,
                    source_url=source_page_url,
                )
            target_data.f_link = pipe_res.resolved_media_url
            final_link = pipe_res.resolved_media_url
        else:
            with job_lock:
                job_status["status"] = DownloadState.VALIDATING.value
                job_status["display_status"] = "Validating"
                job_status["message"] = "Validating media resource..."

            validation_res = _SHARED_MEDIA_VALIDATOR.validate(final_link)
            if validation_res is not None:
                target_data.pre_validated = validation_res

        with job_lock:
            if cancel_event.is_set() or job_status.get("cancel_requested", False):
                cancel_event.set()
                job_status.update({
                    "status": DownloadState.CANCELLED.value,
                    "running": False,
                    "completed": False,
                    "cancelled": True,
                    "cancel_requested": False,
                    "error_code": DownloadErrorCode.DOWNLOAD_CANCELLED.value,
                    "error": None,
                    "message": "Download cancelled",
                    "eta": "00:00",
                })
                job["finished_at"] = time.time()
                return
            job_status["status"] = DownloadState.DOWNLOADING.value
            job_status["display_status"] = "Downloading"

        downloader = MovieDownloader(
            target_data,
            owner_id=owner_id,
            job_id=job_id,
            session_dir=job.get("session_dir"),
            temp_filepath=job.get("temp_filepath"),
        )
        with job_lock:
            if cancel_event.is_set() or job_status.get("cancel_requested", False):
                cancel_event.set()
                job_status.update({
                    "status": "cancelled",
                    "running": False,
                    "completed": False,
                    "cancelled": True,
                    "cancel_requested": False,
                    "error": None,
                    "message": "Download cancelled",
                    "eta": "00:00",
                })
                job["finished_at"] = time.time()
                return
            job["downloader"] = downloader

        # Watch external shared JobStore (e.g., Redis) for cross-instance cancel requests & sync progress
        stop_watcher = Event()
        if _JOB_STORE.backend_name != "memory":
            def _watch_external_cancel():
                while not stop_watcher.wait(1.0):
                    if cancel_event.is_set():
                        return
                    try:
                        if _JOB_STORE.is_cancel_requested(job_id):
                            cancel_event.set()
                            with job_lock:
                                if job_status.get("running"):
                                    job_status["cancel_requested"] = True
                                    job_status["status"] = "cancelling"
                                    job_status["speed"] = 0
                                    job_status["eta"] = "00:00"
                                    dl_ref = job.get("downloader")
                                else:
                                    dl_ref = None
                            if dl_ref is not None:
                                try:
                                    dl_ref.cancel()
                                except Exception:
                                    pass
                            return
                        _persist_job_snapshot(job)
                    except Exception:
                        continue

            Thread(target=_watch_external_cancel, name=f"infojoy-cw-{job_id[:8]}", daemon=True).start()

        try:
            try:
                downloader.download(job_status, job_lock, cancel_event=cancel_event)
            except TypeError:
                downloader.download(job_status, job_lock)
        finally:
            stop_watcher.set()

        with job_lock:
            current_state = job_status.get("status")
            if current_state != "completed" and (cancel_event.is_set() or job_status.get("cancel_requested") or job_status.get("cancelled")):
                job_status.update({
                    "status": "cancelled",
                    "running": False,
                    "completed": False,
                    "cancelled": True,
                    "cancel_requested": False,
                    "percentage": 0,
                    "downloaded": 0,
                    "speed": 0,
                    "connections": 0,
                    "error": None,
                    "message": "Download cancelled",
                    "eta": "00:00",
                })
                job["finished_at"] = time.time()
                return

            finished_iso = datetime.now(timezone.utc).isoformat()
            expires_iso = datetime.fromtimestamp(time.time() + _JOB_RETENTION_SECONDS, tz=timezone.utc).isoformat()
            current_state = job_status.get("status")
            if current_state == "completed":
                job_status.update({
                    "running": False,
                    "completed": True,
                    "cancelled": False,
                    "cancel_requested": False,
                    "error": None,
                    "percentage": 100,
                    "eta": "00:00",
                    "completed_at": finished_iso,
                    "expires_at": expires_iso,
                    "message": job_status.get("message") or "Download completed",
                })
                _invalidate_files_cache(owner_id)
            elif current_state not in ("error", "cancelled"):
                job_status.update({
                    "status": DownloadState.FAILED.value,
                    "running": False,
                    "completed": False,
                    "cancelled": False,
                    "error": "Download did not complete.",
                    "completed_at": finished_iso,
                    "expires_at": expires_iso,
                    "message": "Download did not complete.",
                })
            else:
                job_status.setdefault("completed_at", finished_iso)
                job_status.setdefault("expires_at", expires_iso)
            job["finished_at"] = time.time()

    except DownloadEngineError as e:
        log_error(
            logger,
            "API",
            f"STAGE {e.failed_stage}" if e.failed_stage else "DOWNLOAD",
            e,
            message=f"Download job {job_id[:8]} failed [{e.code.value}]",
            level=logging.WARNING,
        )
        with job_lock:
            job_status["running"] = False
            job_status.update({
                "status": "failed",
                "completed": False,
                "cancelled": False,
                "error_code": e.code.value,
                "error": e.user_message,
                "message": e.user_message,
            })
            job["finished_at"] = time.time()
    except Exception as e:
        log_error(logger, "API", "DOWNLOAD", e, message=f"Download job {job_id[:8]} failed", level=logging.WARNING)
        err_code, public_err = classify_download_error(e)
        with job_lock:
            job_status["running"] = False
            if cancel_event.is_set() or job_status.get("cancel_requested"):
                job_status.update({
                    "status": "cancelled",
                    "completed": False,
                    "cancelled": True,
                    "cancel_requested": False,
                    "error_code": DownloadErrorCode.DOWNLOAD_CANCELLED.value,
                    "error": None,
                    "message": "Download cancelled",
                    "eta": "00:00",
                })
            else:
                job_status.update({
                    "status": DownloadState.FAILED.value,
                    "completed": False,
                    "cancelled": False,
                    "error_code": err_code,
                    "error": public_err,
                    "message": public_err,
                })
            job["finished_at"] = time.time()
    finally:
        with job_lock:
            job["downloader"] = None
        movie_key = job.get("movie_key") or ""
        if movie_key:
            _JOB_STORE.release_active_key(owner_id, movie_key, job_id)
        _JOB_STORE.release_user_slot(owner_id, job_id)
        _persist_job_snapshot(job)


def _launch_download_job(owner_id: str, details_token: str, req_or_token_data):
    """Create and launch an isolated download job from a NormalizedDownloadRequest or verified token dict."""
    if isinstance(req_or_token_data, NormalizedDownloadRequest):
        req = req_or_token_data
        safe_ok, safe_reason = validate_safe_url(str(req.authorized_source), resolve_dns=False)
        if not safe_ok:
            return None, 400, f"Download URL blocked: {safe_reason}"
    else:
        req, code, err = resolve_from_details_token(req_or_token_data, owner_id=owner_id)
        if err:
            return None, code, err

    restored = req.to_downloader_target()
    movie_key = req.content_key()

    job_id = uuid.uuid4().hex
    cancel_event = Event()
    job_lock = Lock()
    job_status = _default_download_status(job_id=job_id)
    job_status.update({
        "status": DownloadState.QUEUED.value,
        "display_status": "Processing",
        "running": True,
        "movie_name": req.content_title,
        "content_type": "movie",
        "content_id": req.content_id,
        "content_title": req.content_title,
        "language": req.language,
        "quality": req.quality,
        "poster": req.poster,
        "details_url": url_for("movie_details", t=details_token) if details_token else "",
        "mode": "Initializing...",
        "started_at": datetime.now(timezone.utc).isoformat(),
        "completed_at": "",
        "expires_at": "",
        "message": "Starting turbo download...",
    })

    claimed_id = _JOB_STORE.claim_active_key(owner_id, movie_key, job_id, ttl=_DOWNLOAD_JOB_TIMEOUT_SECONDS)
    if claimed_id != job_id:
        return claimed_id, 200, None

    with _jobs_registry_lock:
        _prune_finished_jobs_locked()
        # Prevent duplicate active jobs for the same user + content + quality
        for existing_id, existing_job in _download_jobs.items():
            if existing_job["owner_id"] == owner_id and existing_job.get("movie_key") == movie_key:
                with existing_job["lock"]:
                    if existing_job["status"].get("running"):
                        _JOB_STORE.release_active_key(owner_id, movie_key, job_id)
                        return existing_id, 200, None

        if _count_active_jobs_locked(owner_id=owner_id) >= _MAX_CONCURRENT_DOWNLOADS_PER_USER:
            _JOB_STORE.release_active_key(owner_id, movie_key, job_id)
            return None, 429, (
                f"You already have {_MAX_CONCURRENT_DOWNLOADS_PER_USER} active downloads in your workspace. "
                "Wait for one to finish or cancel one before starting another."
            )
        if not _JOB_STORE.claim_user_slot(owner_id, job_id, _MAX_CONCURRENT_DOWNLOADS_PER_USER, ttl=_DOWNLOAD_JOB_TIMEOUT_SECONDS):
            _JOB_STORE.release_active_key(owner_id, movie_key, job_id)
            return None, 429, (
                f"You already have {_MAX_CONCURRENT_DOWNLOADS_PER_USER} active downloads in your workspace. "
                "Wait for one to finish or cancel one before starting another."
            )

        sess_doc = _SESSION_MANAGER.create_session(
            owner_id=owner_id,
            job_id=job_id,
            movie_name=req.content_title,
            quality=req.quality,
            content_type=req.content_type,
            content_id=req.content_id,
            language=req.language,
            poster=req.poster,
            qualities=req.qualities,
            details_url=url_for("movie_details", t=details_token) if details_token else "",
        )
        download_id = sess_doc["download_id"]
        try:
            session_dir = _SESSION_MANAGER.layout.session_dir(download_id, create=True)
            temp_filepath = _SESSION_MANAGER.layout.temp_part_path(download_id)
        except Exception:
            session_dir = None
            temp_filepath = None

        job_status["download_id"] = download_id
        job_status["session_url"] = f"/{download_id}"

        _download_jobs[job_id] = job_entry = {
            "id": job_id,
            "download_id": download_id,
            "session_dir": session_dir,
            "temp_filepath": temp_filepath,
            "owner_id": owner_id,
            "lock": job_lock,
            "status": job_status,
            "cancel_event": cancel_event,
            "downloader": None,
            "details_token": details_token,
            "movie_key": movie_key,
            "qualities": req.qualities,
            "created_at": time.time(),
            "finished_at": None,
        }

    _persist_job_snapshot(job_entry)

    accepted, _ = _DOWNLOAD_SCHEDULER.submit(owner_id, job_id, run_download, job_id, restored)
    if not accepted:
        with _jobs_registry_lock:
            _download_jobs.pop(job_id, None)
        _JOB_STORE.release_active_key(owner_id, movie_key, job_id)
        _JOB_STORE.release_user_slot(owner_id, job_id)
        return None, 429, "Your download queue is full. Please wait for an active download to finish."
    return job_id, 200, None


# ============================================================
# START / RETRY / CANCEL DOWNLOAD
# ============================================================

@app.route("/start_download", methods=["POST"])
def start_download():
    if IS_VERCEL:
        return jsonify({
            "success": False,
            "vercel_mode": True,
            "error": "Cloud/mobile mode uses Direct Download to save straight to your device.",
        }), 200

    allowed, retry_after = _check_rate_limit("download", _RATE_LIMIT_DOWNLOAD)
    if not allowed:
        resp = jsonify({
            "success": False,
            "error": f"Too many download requests. Please wait {retry_after} seconds.",
        })
        resp.headers["Retry-After"] = str(retry_after)
        return resp, 429

    payload = request.get_json(silent=True) or request.form or {}
    owner_id = _get_owner_id()
    details_token = str(payload.get("details_token") or "").strip()

    if details_token:
        token_data, token_err = _decode_state_detailed(details_token, expected_kind="details")
        if token_err == "expired":
            return jsonify({
                "success": False,
                "error": "Download session expired. Please refresh the page or search again.",
            }), 401
        if token_err == "invalid" or not token_data:
            return jsonify({
                "success": False,
                "error": "Invalid download token. Please search again.",
            }), 403
        if not token_data.get("l"):
            return jsonify({
                "success": False,
                "error": "Movie data not found. Please search again.",
            }), 404

        req, code, err = resolve_from_details_token(token_data, owner_id=owner_id)
        if err:
            return jsonify({"success": False, "error": err}), code
    else:
        return jsonify({
            "success": False,
            "error": "Movie data not found. Please search again.",
        }), 404

    job_id, code, err = _launch_download_job(owner_id, details_token, req)
    if err:
        return jsonify({"success": False, "error": err}), code

    did = _SESSION_MANAGER.get_download_id_for_job(job_id) or ""
    return jsonify({
        "success": True,
        "job_id": job_id,
        "download_id": did,
        "session_url": f"/{did}" if did else "",
        "content_type": req.content_type,
        "content_id": req.content_id,
        "filename": req.filename,
        "message": "Download started",
    })


@app.route("/retry_download", methods=["POST"])
def retry_download():
    if IS_VERCEL:
        return jsonify({
            "success": False,
            "vercel_mode": True,
            "error": "Cloud/mobile mode uses client-side streaming.",
        }), 200

    allowed, retry_after = _check_rate_limit("download", _RATE_LIMIT_DOWNLOAD)
    if not allowed:
        resp = jsonify({
            "success": False,
            "error": f"Too many retry requests. Please wait {retry_after} seconds.",
        })
        resp.headers["Retry-After"] = str(retry_after)
        return resp, 429

    owner_id = _get_owner_id()
    payload = request.get_json(silent=True) or request.form or {}
    job_id = str(payload.get("job_id") or request.args.get("job_id") or "").strip()

    job, code, err = _get_job_for_owner(job_id, owner_id)
    if err:
        if code == 404:
            try:
                stored = _JOB_STORE.get_snapshot(job_id)
            except Exception:
                stored = None
            if not stored:
                return jsonify({"success": False, "error": err}), 404
            if stored.get("_owner_id") and stored.get("_owner_id") != owner_id:
                return jsonify({"success": False, "error": "You do not have access to this download job."}), 403
            if stored.get("running"):
                return jsonify({"success": False, "error": "Download is already running."}), 409
            details_token = stored.get("_details_token") or ""
        else:
            return jsonify({"success": False, "error": err}), code
    else:
        with job["lock"]:
            if job["status"].get("running"):
                return jsonify({"success": False, "error": "Download is already running."}), 409
            details_token = job.get("details_token") or ""

    token_data = _decode_state(details_token, expected_kind="details") if details_token else None
    if not token_data or not token_data.get("l"):
        return jsonify({"success": False, "error": "Movie session expired. Please search again."}), 410

    new_job_id, launch_code, launch_err = _launch_download_job(owner_id, details_token, token_data)
    if launch_err:
        return jsonify({"success": False, "error": launch_err}), launch_code

    did = _SESSION_MANAGER.get_download_id_for_job(new_job_id) or ""
    return jsonify({
        "success": True,
        "job_id": new_job_id,
        "download_id": did,
        "session_url": f"/{did}" if did else "",
        "message": "Download restarted",
    })


@app.route("/cancel_download", methods=["POST"])
def cancel_download():
    owner_id = _get_owner_id()
    payload = request.get_json(silent=True) or request.form or {}
    requested_job_id = str(payload.get("job_id") or request.args.get("job_id") or "").strip()

    job = None
    if requested_job_id:
        job, code, err = _get_job_for_owner(requested_job_id, owner_id)
        if err:
            # Fallback to shared JobStore (Redis / multi-instance / post-restart)
            if code == 404:
                stored, store_code, store_err = _get_job_snapshot_from_store(requested_job_id, owner_id)
                if store_err:
                    return jsonify({"success": False, "error": store_err}), store_code
                stored_st = str(stored.get("status") or "").lower()
                if stored_st == "completed" or stored.get("completed"):
                    return jsonify({
                        "success": False,
                        "status": "completed",
                        "error": "Download has already completed and cannot be cancelled.",
                    }), 409
                if stored_st == "finalizing":
                    return jsonify({
                        "success": False,
                        "status": "finalizing",
                        "error": "Download is finalizing and can no longer be cancelled.",
                    }), 409
                if stored_st == "cancelled" or stored.get("cancelled"):
                    return jsonify({
                        "success": True,
                        "already_cancelled": True,
                        "status": "cancelled",
                        "job_id": requested_job_id,
                        "message": "Download already cancelled",
                    })
                if stored_st == "cancelling" or stored.get("cancel_requested"):
                    try:
                        _JOB_STORE.request_cancel(requested_job_id)
                    except Exception as exc:
                        logger.debug("Cancel flag persistence skipped for %s: %s", requested_job_id, exc)
                    return jsonify({
                        "success": True,
                        "already_cancelled": True,
                        "status": "cancelling",
                        "job_id": requested_job_id,
                        "message": "Cancellation already requested",
                    })
                if stored.get("running"):
                    try:
                        _JOB_STORE.request_cancel(requested_job_id)
                    except Exception as exc:
                        logger.debug("Cancel flag persistence skipped for %s: %s", requested_job_id, exc)
                    return jsonify({
                        "success": True,
                        "job_id": requested_job_id,
                        "status": "cancelling",
                        "message": "Cancel requested",
                    })
                return jsonify({"success": False, "error": "No download is running"}), 400
            return jsonify({"success": False, "error": err}), code
    else:
        with _jobs_registry_lock:
            _prune_finished_jobs_locked()
            owned_candidates = [j for j in _download_jobs.values() if j["owner_id"] == owner_id]
        owned_candidates.sort(key=lambda j: j["created_at"], reverse=True)
        for candidate in owned_candidates:
            with candidate["lock"]:
                if candidate["status"].get("running"):
                    job = candidate
                    break

    if not job:
        return jsonify({"success": False, "error": "No download is running"}), 400

    downloader_ref = None
    already_cancelling = False
    with job["lock"]:
        current_st = str(job["status"].get("status") or "").lower()
        # Check terminal/non-cancellable states BEFORE running flag to close race windows
        if current_st == "completed" or job["status"].get("completed"):
            return jsonify({
                "success": False,
                "status": "completed",
                "error": "Download has already completed and cannot be cancelled.",
            }), 409
        if current_st == "finalizing":
            return jsonify({
                "success": False,
                "status": "finalizing",
                "error": "Download is finalizing and can no longer be cancelled.",
            }), 409
        if current_st == "cancelled" or job["status"].get("cancelled"):
            return jsonify({
                "success": True,
                "already_cancelled": True,
                "status": "cancelled",
                "job_id": job["id"],
                "message": "Download already cancelled",
            })
        if not job["status"].get("running"):
            return jsonify({"success": False, "error": "No download is running"}), 400
        if current_st == "cancelling" or job["status"].get("cancel_requested"):
            already_cancelling = True
        job["status"]["cancel_requested"] = True
        job["status"]["status"] = "cancelling"
        job["status"]["speed"] = 0
        job["status"]["eta"] = "00:00"
        job["status"]["message"] = "Cancelling download..."
        job["cancel_event"].set()
        downloader_ref = job.get("downloader")
        job_id = job["id"]

    try:
        _JOB_STORE.request_cancel(job_id)
    except Exception as exc:
        logger.debug("Cancel flag persistence skipped for %s: %s", job_id, exc)
    _persist_job_snapshot(job)

    if downloader_ref is not None:
        try:
            downloader_ref.cancel()
        except Exception:
            pass
    elif _DOWNLOAD_SCHEDULER.cancel_queued(job_id):
        with job["lock"]:
            job["status"].update({
                "status": "cancelled",
                "running": False,
                "completed": False,
                "cancelled": True,
                "cancel_requested": False,
                "percentage": 0,
                "downloaded": 0,
                "speed": 0,
                "connections": 0,
                "error": None,
                "message": "Download cancelled",
                "eta": "00:00",
            })
            job["finished_at"] = time.time()
        movie_key = job.get("movie_key") or ""
        if movie_key:
            _JOB_STORE.release_active_key(owner_id, movie_key, job_id)
        _JOB_STORE.release_user_slot(owner_id, job_id)
        _persist_job_snapshot(job)
        return jsonify({
            "success": True,
            "job_id": job_id,
            "status": "cancelled",
            "message": "Download cancelled",
        })

    if already_cancelling:
        return jsonify({
            "success": True,
            "already_cancelled": True,
            "status": "cancelling",
            "job_id": job_id,
            "message": "Cancellation already requested",
        })

    return jsonify({
        "success": True,
        "job_id": job_id,
        "message": "Cancel requested",
    })


# ============================================================
# DOWNLOAD STATUS
# ============================================================

@app.route("/download_status")
def get_download_status():
    owner_id = _get_owner_id()
    job_id = request.args.get("job_id", "").strip()
    if job_id:
        status_copy, code, err = _get_job_status_for_owner(job_id, owner_id)
        if not err:
            return jsonify(status_copy)
        # Fallback to shared JobStore when job is missing from local memory (multi-instance / post-restart)
        if code == 404:
            stored, store_code, store_err = _get_job_snapshot_from_store(job_id, owner_id)
            if not store_err:
                return jsonify(stored)
            if store_code == 403:
                return jsonify({"success": False, "error": store_err}), 403
            return jsonify({
                "success": False,
                "status": "expired",
                "display_status": "Expired",
                "error": "Download job not found or expired.",
            }), 404
        return jsonify({"success": False, "error": err}), code
    return jsonify(_get_owner_latest_status(owner_id))


@app.route("/status")
def status():
    owner_id = _get_owner_id()
    job_id = request.args.get("job_id", "").strip()
    movie_token = request.args.get("movie_token", "").strip()
    details_token = request.args.get("details_token", "").strip()

    job = None
    if job_id:
        job, code, err = _get_job_for_owner(job_id, owner_id)
        if err:
            if code == 404:
                stored, store_code, store_err = _get_job_snapshot_from_store(job_id, owner_id)
                if not store_err:
                    current_status = stored
                elif store_code == 403:
                    return jsonify({"success": False, "error": store_err}), 403
                else:
                    return jsonify({
                        "success": False,
                        "status": "expired",
                        "display_status": "Expired",
                        "error": "Download job not found or expired.",
                    }), 404
            else:
                return jsonify({"success": False, "error": err}), code
        else:
            current_status = _snapshot_job_status(job)
    else:
        current_status = _get_owner_latest_status(owner_id)
        resolved_jid = current_status.get("job_id")
        if resolved_jid:
            with _jobs_registry_lock:
                job = _download_jobs.get(resolved_jid)

    qualities = []
    if movie_token:
        payload = _decode_state(movie_token, expected_kind="stage1")
        if payload and isinstance(payload.get("q"), list):
            qualities = [
                str(item.get("t")).strip()
                for item in payload["q"]
                if isinstance(item, dict) and str(item.get("t") or "").strip()
            ]
    elif details_token:
        payload = _decode_state(details_token, expected_kind="details")
        if payload:
            if isinstance(payload.get("qs"), list) and payload["qs"]:
                qualities = [str(x).strip() for x in payload["qs"] if str(x).strip()]
            elif payload.get("q"):
                qualities = [str(payload["q"]).strip()]

    if not qualities and job is not None:
        stored_qs = job.get("qualities") or []
        if stored_qs:
            qualities = [str(x).strip() for x in stored_qs if str(x).strip()]

    if not qualities and current_status.get("quality"):
        qualities = [str(current_status["quality"]).strip()]

    owner_jobs = _get_owner_jobs(owner_id, limit=15)
    owner_active = sum(1 for j in owner_jobs if j.get("running"))

    return jsonify({
        "qualities": qualities,
        "quality": current_status.get("quality", ""),
        "download": current_status,
        "jobs": owner_jobs,
        "active_jobs": owner_active,
        "environment": "vercel" if IS_VERCEL else "local",
    })


# ============================================================
# DOWNLOADS MANAGER & FILE SERVING
# ============================================================

@app.route("/api/download_jobs")
def api_download_jobs():
    """Return owner's download jobs, stored files, and storage health for live UI refresh."""
    owner_id = _get_owner_id()
    folder, files = _list_downloaded_files(owner_id=owner_id)
    owner_jobs = _get_owner_jobs(owner_id, limit=30)
    return jsonify({
        "success": True,
        "user_id": owner_id,
        "short_id": _format_short_owner_id(owner_id),
        "hashed_tag": owner_storage_tag(owner_id),
        "jobs": owner_jobs,
        "files": files,
        "folder": folder,
        "storage": _STORAGE.health(),
        "environment": "vercel" if IS_VERCEL else "local",
    })


@app.route("/downloads")
def downloads_page():
    owner_id = _get_owner_id()
    folder, files = _list_downloaded_files(owner_id=owner_id)
    owner_jobs = _get_owner_jobs(owner_id, limit=30)
    active_status = next((j for j in owner_jobs if j.get("running")), None) or (
        owner_jobs[0] if owner_jobs else _default_download_status()
    )
    return render_template(
        "downloads.html",
        files=files,
        folder=folder,
        storage_info=_STORAGE.health(),
        active_status=active_status,
        jobs=owner_jobs,
        owner_id=owner_id,
        short_id=_format_short_owner_id(owner_id),
        is_vercel=IS_VERCEL,
    )


@app.route("/api/downloads/share", methods=["POST"])
def api_downloads_share():
    """Create a short-lived signed share link for an owned, completed download."""
    csrf_err = _enforce_csrf()
    if csrf_err:
        return csrf_err

    data = request.get_json(silent=True) or request.form or {}
    filename = str(data.get("filename") or "").strip()
    ok, safe_name = is_safe_filename(filename)
    if not ok:
        return jsonify({"success": False, "error": "Invalid filename."}), 400

    owner_id = _get_owner_id()
    if not _STORAGE.exists(safe_name, owner_id=owner_id):
        return jsonify({"success": False, "error": "File not found in your downloads."}), 404

    ttl = 3600
    token = _encode_state(
        {"fn": safe_name, "oid": owner_id, "exp": int(time.time()) + ttl},
        kind="download_share",
    )
    share_path = url_for("shared_download_file", token=token)
    share_url = f"{request.host_url.rstrip('/')}{share_path}"
    log_event(logger, logging.INFO, "API", "SHARE", "Created expiring download share link | file=%s | ttl=%ss", safe_name, ttl)
    return jsonify({"success": True, "share_url": share_url, "share_path": share_path, "expires_in": ttl})


@app.route("/shared/<token>")
def shared_download_file(token: str):
    """Serve an owned completed download via an expiring signed share token."""
    payload, reason = _decode_state_detailed(token, expected_kind="download_share")
    if payload is None:
        code = 410 if reason == "expired" else 404
        return render_template(
            "error.html",
            code=code,
            title="Share Link Expired" if code == 410 else "Share Link Invalid",
            message="This shared download link has expired or is invalid.",
            is_vercel=IS_VERCEL,
        ), code

    exp = int(payload.get("exp") or 0)
    if exp and time.time() > exp:
        return render_template(
            "error.html",
            code=410,
            title="Share Link Expired",
            message="This shared download link has expired.",
            is_vercel=IS_VERCEL,
        ), 410

    ok, safe_name = is_safe_filename(str(payload.get("fn") or ""))
    owner_id = str(payload.get("oid") or "")
    if not ok or not owner_id or not _STORAGE.exists(safe_name, owner_id=owner_id):
        abort(404)

    if _STORAGE.backend_name == "s3":
        signed_url = _STORAGE.get_download_url(safe_name, owner_id=owner_id)
        if not signed_url:
            abort(404)
        return redirect(signed_url, code=302)

    file_path = _STORAGE.resolve_local_path(safe_name, owner_id=owner_id)
    if not file_path:
        abort(404)
    return send_from_directory(os.path.dirname(file_path), os.path.basename(file_path), as_attachment=True)


@app.route("/download_file/<path:filename>")
def download_file(filename):
    wants_json = request.args.get("format") == "json" or _wants_json_error()
    ok, safe_name = is_safe_filename(filename)
    if not ok:
        if wants_json:
            return jsonify({"success": False, "error": "Invalid filename."}), 400
        abort(400)

    owner_id = _get_owner_id()

    if _STORAGE.backend_name == "ephemeral":
        if wants_json:
            return jsonify({
                "success": False,
                "error": "Persistent cloud storage is not configured on this deployment.",
                "file_available": False,
            }), 503
        return render_template(
            "error.html",
            code=503,
            title="Cloud Storage Not Configured",
            message="Files are delivered directly through your browser on Vercel because persistent server storage is not configured.",
            is_vercel=IS_VERCEL,
        ), 503

    if _STORAGE.backend_name == "s3":
        signed_url = _STORAGE.get_download_url(safe_name, owner_id=owner_id)
        if not signed_url:
            if wants_json:
                return jsonify({"success": False, "error": "File is unavailable or expired.", "file_available": False}), 404
            abort(404)
        return redirect(signed_url, code=302)

    full_path = _STORAGE.resolve_local_path(safe_name, owner_id=owner_id)
    if (not full_path or not os.path.isfile(full_path)) and _STORAGE.backend_name == "local":
        for sess in _SESSION_MANAGER.list_owner_sessions(owner_id, limit=50):
            cand = _SESSION_MANAGER.layout.resolve_completed_media_file(sess["download_id"], safe_name, exact_only=True)
            if cand and os.path.isfile(cand):
                full_path = cand
                break
    if not full_path or not os.path.isfile(full_path):
        if wants_json:
            return jsonify({
                "success": False,
                "error": "File not found or has expired from storage.",
                "file_available": False,
            }), 404
        return render_template(
            "error.html",
            code=404,
            title="File Unavailable",
            message="This downloaded file is no longer available or belongs to another session. Please search again to re-download it.",
            is_vercel=IS_VERCEL,
        ), 404

    as_attachment = request.args.get("inline") != "1"
    return send_from_directory(
        os.path.dirname(full_path),
        safe_name,
        as_attachment=as_attachment,
        download_name=safe_name,
    )


@app.route("/delete_file", methods=["POST"])
def delete_file():
    payload = request.get_json(silent=True) or request.form or {}
    filename = (payload.get("filename") or "").strip()
    ok_name, safe_name = is_safe_filename(filename)
    if not ok_name:
        return jsonify({"success": False, "error": "Invalid filename."}), 400

    # Guard against deleting another user's file or an actively downloading file
    owner_id = _get_owner_id()
    with _jobs_registry_lock:
        owners_for_file = set()
        for job in _download_jobs.values():
            with job["lock"]:
                base = job["status"].get("file_basename") or ""
                is_running = bool(job["status"].get("running"))
            if base == safe_name:
                if is_running and job["owner_id"] == owner_id:
                    return jsonify({"success": False, "error": "Cannot delete a file while a download is active."}), 409
                owners_for_file.add(job["owner_id"])
    if owners_for_file and owner_id not in owners_for_file and not _STORAGE.exists(safe_name, owner_id=owner_id):
        return jsonify({"success": False, "error": "You do not have permission to delete this file."}), 403

    ok, code, msg = _STORAGE.delete(safe_name, owner_id=owner_id)
    if not ok:
        return jsonify({"success": False, "error": msg}), code
    with _jobs_registry_lock:
        for job in _download_jobs.values():
            if job.get("owner_id") == owner_id:
                with job["lock"]:
                    if job["status"].get("file_basename") == safe_name:
                        job["_file_available_cached"] = False
    _invalidate_files_cache(owner_id)
    return jsonify({"success": True, "message": msg})


# ============================================================
# WATERMARK REMOVER STUDIO (STRICT PER-ID ISOLATION)
# ============================================================

_watermark_jobs_lock = Lock()
_watermark_jobs: dict[str, dict] = {}
_WATERMARK_DIR = os.path.join("/tmp" if IS_VERCEL else BASE_DIR, "watermark_workspace")
_MAX_WATERMARK_UPLOAD_BYTES = max(10, int(os.getenv("INFOJOY_MAX_WATERMARK_UPLOAD_MB", "250") or "250")) * 1024 * 1024
_MAX_CONCURRENT_WATERMARKS = max(1, int(os.getenv("INFOJOY_MAX_CONCURRENT_WATERMARKS", "8") or "8"))
_MAX_CONCURRENT_WATERMARKS_PER_USER = max(1, int(os.getenv("INFOJOY_MAX_USER_WATERMARKS", "2") or "2"))
_WATERMARK_RETENTION_SECONDS = max(60, int(os.getenv("INFOJOY_WATERMARK_RETENTION_SECONDS", "1800") or "1800"))
_WATERMARK_EXECUTOR = ThreadPoolExecutor(
    max_workers=_MAX_CONCURRENT_WATERMARKS,
    thread_name_prefix="infojoy-wm-worker",
)


def _prune_finished_watermark_jobs_locked(now: float | None = None) -> None:
    if now is None:
        now = time.time()
    finished = []
    for jid, job in list(_watermark_jobs.items()):
        with job["lock"]:
            is_running = bool(job["status"].get("running"))
        finished_at = job.get("finished_at")
        if not is_running and finished_at is not None:
            if now - finished_at > _WATERMARK_RETENTION_SECONDS:
                _watermark_jobs.pop(jid, None)
            else:
                finished.append((finished_at, jid))
    if len(finished) > 256:
        finished.sort()
        for _, jid in finished[: len(finished) - 256]:
            _watermark_jobs.pop(jid, None)


def _count_active_watermark_jobs_locked(owner_id: str | None = None) -> int:
    count = 0
    for job in _watermark_jobs.values():
        if owner_id is not None and job.get("owner_id") != owner_id:
            continue
        with job["lock"]:
            if job["status"].get("running"):
                count += 1
    return count


def _owner_watermark_dir(owner_id: str) -> str:
    tag = owner_storage_tag(owner_id) or "guest"
    path = os.path.join(_WATERMARK_DIR, tag)
    os.makedirs(path, exist_ok=True)
    return path


def _snapshot_watermark_job(job: dict) -> dict:
    with job["lock"]:
        snap = dict(job["status"])
    out_path = job.get("output_path") or ""
    snap["file_available"] = bool(snap.get("completed") and out_path and os.path.isfile(out_path))
    return snap


def _get_owner_watermark_jobs(owner_id: str, limit: int = 20) -> list[dict]:
    with _watermark_jobs_lock:
        _prune_finished_watermark_jobs_locked()
        owned = [j for j in _watermark_jobs.values() if j["owner_id"] == owner_id]
    owned.sort(key=lambda j: j["created_at"], reverse=True)
    return [_snapshot_watermark_job(j) for j in owned[:limit]]


def _get_watermark_job_for_owner(job_id: str, owner_id: str):
    if not job_id or not _JOB_ID_RE.fullmatch(job_id):
        return None, 400, "Invalid watermark job ID."
    with _watermark_jobs_lock:
        _prune_finished_watermark_jobs_locked()
        job = _watermark_jobs.get(job_id)
    if not job:
        return None, 404, "Watermark job not found or expired."
    if job["owner_id"] != owner_id:
        return None, 403, "You do not have access to this watermark job."
    return job, 200, None


def _run_watermark_job(job_id: str) -> None:
    with _watermark_jobs_lock:
        job = _watermark_jobs.get(job_id)
    if not job:
        return
    job_lock = job["lock"]
    job_status = job["status"]
    cancel_event = job["cancel_event"]

    def _on_progress(pct: float, msg: str) -> None:
        with job_lock:
            job_status["percentage"] = round(float(pct), 1)
            job_status["message"] = msg

    try:
        with job_lock:
            job_status["status"] = "processing"
            job_status["message"] = "Removing watermark regions..."

        result = remove_authorized_watermark(
            job["input_path"],
            job["output_path"],
            regions=job["regions"],
            mode=job["mode"],
            strength=job["strength"],
            authorized=True,
            ownership_note=f"owner:{job['owner_id']}",
            on_progress=_on_progress,
            cancel_event=cancel_event,
        )
        with job_lock:
            job_status.update({
                "status": "completed",
                "running": False,
                "completed": True,
                "percentage": 100.0,
                "bytes_written": result.bytes_written,
                "regions_applied": result.regions_applied,
                "message": "Watermark removed successfully.",
                "completed_at": datetime.now(timezone.utc).isoformat(),
            })
    except AuthorizationRequiredError as exc:
        with job_lock:
            job_status.update({
                "status": "failed",
                "running": False,
                "completed": False,
                "error": str(exc),
                "message": str(exc),
            })
    except FFmpegUnavailableError as exc:
        with job_lock:
            job_status.update({
                "status": "failed",
                "running": False,
                "completed": False,
                "error": str(exc),
                "message": "Server ffmpeg is unavailable; use browser mode.",
            })
    except WatermarkToolError as exc:
        cancelled = cancel_event.is_set() or "cancelled" in str(exc).lower()
        with job_lock:
            job_status.update({
                "status": "cancelled" if cancelled else "failed",
                "running": False,
                "completed": False,
                "cancelled": cancelled,
                "error": None if cancelled else str(exc),
                "message": "Cancelled" if cancelled else str(exc),
            })
    except Exception as exc:
        logger.warning("Watermark job %s failed: %s", job_id, exc)
        with job_lock:
            job_status.update({
                "status": "failed",
                "running": False,
                "completed": False,
                "error": str(exc),
                "message": "Watermark processing failed.",
            })
    finally:
        job["finished_at"] = time.time()
        if job.get("delete_input_after") and job.get("input_path"):
            try:
                if os.path.isfile(job["input_path"]):
                    os.remove(job["input_path"])
            except OSError:
                pass


@app.route("/watermark")
def watermark_page():
    owner_id = _get_owner_id()
    _, files = _list_downloaded_files(owner_id=owner_id)
    video_files = [
        f for f in files
        if os.path.splitext(f.get("name", ""))[1].lower() in WATERMARK_SUPPORTED_EXTENSIONS
    ]
    return render_template(
        "watermark.html",
        owner_id=owner_id,
        short_id=_format_short_owner_id(owner_id),
        files=video_files,
        jobs=_get_owner_watermark_jobs(owner_id),
        server_ffmpeg=is_ffmpeg_available(),
        preselect_file=request.args.get("file", "").strip(),
        is_vercel=IS_VERCEL,
    )


@app.route("/api/watermark/capabilities")
def api_watermark_capabilities():
    owner_id = _get_owner_id()
    return jsonify({
        "success": True,
        "user_id": owner_id,
        "short_id": _format_short_owner_id(owner_id),
        "server_ffmpeg": is_ffmpeg_available(),
        "browser_studio": True,
        "supported_extensions": sorted(WATERMARK_SUPPORTED_EXTENSIONS),
        "modes": [
            {"id": "delogo", "label": "Smart Delogo (Border Interpolation)"},
            {"id": "smooth_blur", "label": "Delogo + Smooth Feather Blend"},
            {"id": "box_blur", "label": "Soft Blur Cover"},
        ],
        "max_upload_mb": _MAX_WATERMARK_UPLOAD_BYTES // (1024 * 1024),
    })


@app.route("/api/watermark/jobs")
def api_watermark_jobs():
    owner_id = _get_owner_id()
    _, files = _list_downloaded_files(owner_id=owner_id)
    video_files = [
        f for f in files
        if os.path.splitext(f.get("name", ""))[1].lower() in WATERMARK_SUPPORTED_EXTENSIONS
    ]
    return jsonify({
        "success": True,
        "user_id": owner_id,
        "short_id": _format_short_owner_id(owner_id),
        "server_ffmpeg": is_ffmpeg_available(),
        "jobs": _get_owner_watermark_jobs(owner_id),
        "files": video_files,
    })


@app.route("/api/watermark/process", methods=["POST"])
def api_watermark_process():
    allowed, retry_after = _check_rate_limit("watermark", _RATE_LIMIT_WATERMARK)
    if not allowed:
        resp = jsonify({"success": False, "error": f"Too many watermark requests. Please wait {retry_after} seconds."})
        resp.headers["Retry-After"] = str(retry_after)
        return resp, 429

    owner_id = _get_owner_id()

    if request.content_type and "multipart/form-data" in request.content_type.lower():
        raw_auth = str(request.form.get("authorized") or "").strip().lower()
        authorized = raw_auth in ("1", "true", "yes", "on")
        source_filename = str(request.form.get("source_filename") or "").strip()
        mode = str(request.form.get("mode") or "delogo").strip().lower()
        strength_raw = request.form.get("strength") or "5"
        regions_raw = request.form.get("regions") or "[]"
        try:
            regions = json.loads(regions_raw)
        except ValueError:
            return jsonify({"success": False, "error": "Invalid regions JSON."}), 400
        uploaded_file = request.files.get("video")
    else:
        payload = request.get_json(silent=True) or {}
        raw_auth = payload.get("authorized")
        authorized = raw_auth is True or str(raw_auth or "").strip().lower() in ("1", "true", "yes", "on")
        source_filename = str(payload.get("source_filename") or "").strip()
        mode = str(payload.get("mode") or "delogo").strip().lower()
        strength_raw = payload.get("strength") or 5
        regions = payload.get("regions") or []
        if not regions and all(k in payload for k in ("x", "y", "width", "height")):
            regions = [{
                "x": payload["x"],
                "y": payload["y"],
                "width": payload["width"],
                "height": payload["height"],
                "start_time": payload.get("start_time"),
                "end_time": payload.get("end_time"),
            }]
        uploaded_file = None

    if not authorized:
        return jsonify({
            "success": False,
            "error": "Please confirm you own or have permission to edit this video before removing watermarks.",
        }), 400

    if not isinstance(regions, list) or not regions:
        return jsonify({"success": False, "error": "Select at least one watermark region."}), 400

    try:
        strength = max(1, min(10, int(strength_raw)))
    except (TypeError, ValueError):
        strength = 5

    if mode not in ("delogo", "smooth_blur", "box_blur"):
        return jsonify({"success": False, "error": "Unsupported watermark removal mode."}), 400

    if not is_ffmpeg_available():
        return jsonify({
            "success": False,
            "ffmpeg_available": False,
            "use_browser_studio": True,
            "error": "Server ffmpeg is not installed. Use the Browser Watermark Studio engine for instant local removal.",
        }), 503

    owner_dir = _owner_watermark_dir(owner_id)
    job_id = uuid.uuid4().hex
    delete_input_after = False

    if uploaded_file and uploaded_file.filename:
        orig_name = os.path.basename(uploaded_file.filename)
        ext = os.path.splitext(orig_name)[1].lower()
        if ext not in WATERMARK_SUPPORTED_EXTENSIONS:
            return jsonify({"success": False, "error": f"Unsupported video format '{ext}'."}), 400
        safe_base = sanitize_download_filename(os.path.splitext(orig_name)[0], "", extension=ext)
        input_path = os.path.join(owner_dir, f"in_{job_id[:8]}_{safe_base}")
        uploaded_file.save(input_path)
        if os.path.getsize(input_path) > _MAX_WATERMARK_UPLOAD_BYTES:
            try:
                os.remove(input_path)
            except OSError:
                pass
            return jsonify({"success": False, "error": "Uploaded video exceeds size limit."}), 413
        display_name = safe_base
        delete_input_after = True
    elif source_filename:
        ok_name, safe_name = is_safe_filename(source_filename)
        if not ok_name:
            return jsonify({"success": False, "error": "Invalid source filename."}), 400
        resolved = _STORAGE.resolve_local_path(safe_name, owner_id=owner_id)
        if not resolved or not os.path.isfile(resolved):
            return jsonify({"success": False, "error": "Video not found in your personal workspace."}), 404
        input_path = resolved
        display_name = safe_name
    else:
        return jsonify({"success": False, "error": "Choose one of your videos or upload a video file."}), 400

    stem, ext = os.path.splitext(display_name)
    out_ext = ext if ext.lower() in WATERMARK_SUPPORTED_EXTENSIONS else ".mp4"
    output_filename = sanitize_download_filename(f"{stem}_clean", "", extension=out_ext)
    output_path = os.path.join(owner_dir, f"out_{job_id[:8]}_{output_filename}")

    job_lock = Lock()
    cancel_event = Event()
    status_dict = {
        "job_id": job_id,
        "status": "queued",
        "running": True,
        "completed": False,
        "cancelled": False,
        "percentage": 0.0,
        "source_name": display_name,
        "output_filename": output_filename,
        "mode": mode,
        "regions_count": len(regions),
        "bytes_written": 0,
        "error": None,
        "message": "Queued for watermark removal...",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "completed_at": "",
    }
    job_entry = {
        "id": job_id,
        "owner_id": owner_id,
        "lock": job_lock,
        "status": status_dict,
        "cancel_event": cancel_event,
        "input_path": input_path,
        "output_path": output_path,
        "regions": regions,
        "mode": mode,
        "strength": strength,
        "delete_input_after": delete_input_after,
        "created_at": time.time(),
    }

    with _watermark_jobs_lock:
        _prune_finished_watermark_jobs_locked()
        if _count_active_watermark_jobs_locked(owner_id=owner_id) >= _MAX_CONCURRENT_WATERMARKS_PER_USER:
            return jsonify({
                "success": False,
                "error": f"You already have {_MAX_CONCURRENT_WATERMARKS_PER_USER} active watermark jobs. Wait for one to finish.",
            }), 429
        if _count_active_watermark_jobs_locked() >= _MAX_CONCURRENT_WATERMARKS:
            return jsonify({"success": False, "error": "Server watermark capacity reached. Please try again shortly."}), 429
        _watermark_jobs[job_id] = job_entry

    _WATERMARK_EXECUTOR.submit(_run_watermark_job, job_id)
    return jsonify({
        "success": True,
        "job_id": job_id,
        "user_id": owner_id,
        "job": _snapshot_watermark_job(job_entry),
    })


@app.route("/api/watermark/status")
def api_watermark_status():
    owner_id = _get_owner_id()
    job_id = request.args.get("job_id", "").strip()
    job, code, err = _get_watermark_job_for_owner(job_id, owner_id)
    if err:
        return jsonify({"success": False, "error": err}), code
    return jsonify({"success": True, "job": _snapshot_watermark_job(job)})


@app.route("/api/watermark/cancel", methods=["POST"])
def api_watermark_cancel():
    owner_id = _get_owner_id()
    payload = request.get_json(silent=True) or {}
    job_id = str(payload.get("job_id") or "").strip()
    job, code, err = _get_watermark_job_for_owner(job_id, owner_id)
    if err:
        return jsonify({"success": False, "error": err}), code
    job["cancel_event"].set()
    with job["lock"]:
        if job["status"].get("running"):
            job["status"]["status"] = "cancelling"
            job["status"]["message"] = "Cancelling..."
    return jsonify({"success": True, "job_id": job_id})


@app.route("/api/watermark/download/<job_id>")
def api_watermark_download(job_id):
    owner_id = _get_owner_id()
    job, code, err = _get_watermark_job_for_owner(job_id, owner_id)
    if err:
        return jsonify({"success": False, "error": err}), code
    out_path = job.get("output_path") or ""
    if not out_path or not os.path.isfile(out_path):
        return jsonify({"success": False, "error": "Processed file not available."}), 404
    as_attachment = request.args.get("inline") != "1"
    return send_from_directory(
        os.path.dirname(out_path),
        os.path.basename(out_path),
        as_attachment=as_attachment,
        download_name=job["status"].get("output_filename") or os.path.basename(out_path),
    )


@app.route("/api/watermark/delete", methods=["POST"])
def api_watermark_delete():
    owner_id = _get_owner_id()
    payload = request.get_json(silent=True) or {}
    job_id = str(payload.get("job_id") or "").strip()
    job, code, err = _get_watermark_job_for_owner(job_id, owner_id)
    if err:
        return jsonify({"success": False, "error": err}), code
    with job["lock"]:
        if job["status"].get("running"):
            return jsonify({"success": False, "error": "Cancel the active job before deleting it."}), 409
    with _watermark_jobs_lock:
        _watermark_jobs.pop(job_id, None)
    out_path = job.get("output_path") or ""
    if out_path and os.path.isfile(out_path):
        try:
            os.remove(out_path)
        except OSError:
            pass
    return jsonify({"success": True})


# ============================================================
# INDEPENDENT SESSION-BASED DOWNLOAD API & ROUTING
# ============================================================


def _resolve_session_job(download_id: str, owner_id: str):
    """Return (session_dict, live_job_dict_or_None, http_status, err_msg)."""
    sess, code, err = _SESSION_MANAGER.get_session_for_owner(download_id, owner_id)
    if err:
        return None, None, code, err
    jid = sess.get("job_id") or ""
    live_job = None
    if jid:
        with _jobs_registry_lock:
            live_job = _download_jobs.get(jid)
        if live_job is not None and live_job.get("owner_id") == owner_id:
            snap = _snapshot_job_status(live_job)
            updated = _SESSION_MANAGER.sync_from_job_status(download_id, snap)
            if updated:
                sess = dict(updated)
                if "metadata" in (sess or {}):
                    pass
    return sess, live_job, 200, None


@app.route("/api/download/create", methods=["POST"])
def api_download_create():
    """Create an independent download session and enqueue it in the fair scheduler."""
    return start_download()


@app.route("/api/download/history")
def api_download_history():
    """Return independent download session history belonging strictly to the current user."""
    owner_id = _get_owner_id()
    sessions = _SESSION_MANAGER.list_owner_sessions(owner_id, limit=50)
    return jsonify({
        "success": True,
        "user_id": owner_id,
        "short_id": _format_short_owner_id(owner_id),
        "sessions": sessions,
    })


@app.route("/api/download/<download_id>/status")
def api_download_session_status(download_id: str):
    owner_id = _get_owner_id()
    sess, _live, code, err = _resolve_session_job(download_id, owner_id)
    if err:
        return jsonify({"success": False, "error": err}), code
    return jsonify({"success": True, "session": sess})


@app.route("/api/download/<download_id>/metadata")
def api_download_session_metadata(download_id: str):
    owner_id = _get_owner_id()
    sess, _live, code, err = _resolve_session_job(download_id, owner_id)
    if err:
        return jsonify({"success": False, "error": err}), code
    meta = sess.get("metadata") or {
        "download_id": sess["download_id"],
        "movie_name": sess.get("movie_name", ""),
        "quality": sess.get("quality", ""),
        "content_type": sess.get("content_type", "movie"),
        "content_id": sess.get("content_id", ""),
        "created_at": sess.get("created_at", ""),
    }
    return jsonify({"success": True, "metadata": meta})


@app.route("/api/download/<download_id>/cancel", methods=["POST"])
def api_download_session_cancel(download_id: str):
    owner_id = _get_owner_id()
    sess, _live, code, err = _resolve_session_job(download_id, owner_id)
    if err:
        return jsonify({"success": False, "error": err}), code
    jid = sess.get("job_id") or ""
    if not jid:
        return jsonify({"success": False, "error": "No active job for this session."}), 400
    # Delegate to the unified cancellation logic using the verified job_id
    with app.test_request_context(
        "/cancel_download",
        method="POST",
        json={"job_id": jid},
        headers=dict(request.headers),
    ):
        session["infojoy_uid"] = owner_id
        return cancel_download()


@app.route("/api/download/<download_id>/file")
def api_download_session_file(download_id: str):
    owner_id = _get_owner_id()
    sess, _live, code, err = _resolve_session_job(download_id, owner_id)
    if err:
        return jsonify({"success": False, "error": err}), code
    if sess.get("status") != "completed":
        return jsonify({"success": False, "error": "Download is not completed yet."}), 409

    preferred = sess.get("file_basename") or ""
    local_path = _SESSION_MANAGER.layout.resolve_completed_media_file(download_id, preferred)
    if local_path and os.path.isfile(local_path):
        dl_name = os.path.basename(local_path)
        return send_from_directory(
            os.path.dirname(local_path),
            dl_name,
            as_attachment=(request.args.get("inline") != "1"),
            download_name=dl_name,
        )
    if preferred:
        return download_file(preferred)
    return jsonify({"success": False, "error": "Session file not found or expired."}), 404


@app.route("/<download_id>")
def download_session_page(download_id: str):
    """Render an independent download session page at /<download_id>."""
    if not is_valid_download_id(download_id):
        abort(404)
    owner_id = _get_owner_id()
    sess, _live, code, err = _resolve_session_job(download_id, owner_id)
    if err:
        return render_template(
            "error.html",
            code=code,
            title="Session Not Found" if code == 404 else "Access Denied",
            message=err,
            is_vercel=IS_VERCEL,
        ), code
    return render_template(
        "session.html",
        session_data=sess,
        download_id=download_id,
        short_id=_format_short_owner_id(owner_id),
        is_vercel=IS_VERCEL,
    )


# ============================================================
# LOCAL / PRODUCTION ENTRY POINT
# ============================================================

if __name__ == "__main__":
    port = int(os.getenv("PORT", "5000") or "5000")
    debug_mode = os.getenv("FLASK_DEBUG", "0") == "1"
    if not debug_mode:
        try:
            from waitress import serve
            threads = max(16, int(os.getenv("INFOJOY_WAITRESS_THREADS", "64") or "64"))
            conn_limit = max(128, int(os.getenv("INFOJOY_WAITRESS_CONNECTION_LIMIT", "1024") or "1024"))
            backlog = max(128, int(os.getenv("INFOJOY_WAITRESS_BACKLOG", "1024") or "1024"))
            logger.info("Starting INFOJOY with Waitress on http://0.0.0.0:%d (threads=%d)", port, threads)
            serve(
                app,
                host="0.0.0.0",
                port=port,
                threads=threads,
                connection_limit=conn_limit,
                backlog=backlog,
                channel_timeout=60,
            )
            raise SystemExit(0)
        except ImportError:
            pass

    app.run(
        host="0.0.0.0",
        port=port,
        debug=debug_mode,
        threaded=True,
    )

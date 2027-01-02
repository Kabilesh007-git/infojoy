"""Independent per-download session lifecycle, storage isolation, and coordination for INFOJOY.

Each download receives:
- A cryptographically secure 16-hex-character ``download_id`` (64 bits entropy).
- An isolated directory ``<download_root>/sessions/<download_id>/`` containing:
  - ``session.json``  (lifecycle state, ownership, worker heartbeat, timestamps)
  - ``metadata.json`` (sanitized public movie metadata — never private source URLs)
  - ``progress.json`` (live percentage, downloaded, total, speed, ETA)
  - final media file (e.g., ``movie.mp4``)
- An isolated temp path ``<download_root>/temp/<download_id>.part``.
- A validated state machine preventing illegal transitions (e.g. completed -> running).
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from typing import Optional

from downloader import get_download_folder

logger = logging.getLogger("infojoy.sessions")

DOWNLOAD_ID_RE = re.compile(r"^[a-f0-9]{16}$")

SESSION_STATES = frozenset({
    "created",
    "queued",
    "preparing",
    "running",
    "paused",
    "completed",
    "cancelling",
    "cancelled",
    "failed",
    "expired",
})

_ALLOWED_SESSION_TRANSITIONS: dict[str, frozenset[str]] = {
    "created": frozenset({"queued", "preparing", "running", "completed", "cancelling", "cancelled", "failed", "expired"}),
    "queued": frozenset({"preparing", "running", "completed", "cancelling", "cancelled", "failed", "expired"}),
    "preparing": frozenset({"running", "completed", "cancelling", "cancelled", "failed", "expired"}),
    "running": frozenset({"paused", "completed", "cancelling", "cancelled", "failed", "expired"}),
    "paused": frozenset({"running", "queued", "cancelling", "cancelled", "failed", "expired"}),
    "cancelling": frozenset({"cancelled", "completed", "failed"}),
    "completed": frozenset({"expired"}),
    "cancelled": frozenset({"queued", "expired"}),
    "failed": frozenset({"queued", "expired"}),
    "expired": frozenset(),
}

# Map internal DownloadState / MovieDownloader statuses -> canonical session status
_INTERNAL_TO_SESSION_STATE = {
    "idle": "created",
    "waiting": "queued",
    "queued": "queued",
    "resolving": "preparing",
    "validating": "preparing",
    "starting": "preparing",
    "connecting": "preparing",
    "downloading": "running",
    "finalizing": "running",
    "paused": "paused",
    "cancelling": "cancelling",
    "cancelled": "cancelled",
    "completed": "completed",
    "error": "failed",
    "failed": "failed",
    "expired": "expired",
}


def generate_download_id() -> str:
    """Return a cryptographically secure 16-char lowercase hex download session ID."""
    return secrets.token_hex(8)


def is_valid_download_id(download_id: str) -> bool:
    return bool(download_id and isinstance(download_id, str) and DOWNLOAD_ID_RE.fullmatch(download_id))


def map_internal_status(raw_status: str) -> str:
    return _INTERNAL_TO_SESSION_STATE.get(str(raw_status or "").strip().lower(), "queued")


def can_transition_session(current: str, target: str) -> bool:
    cur = str(current or "created").lower()
    tgt = str(target or "").lower()
    if cur == tgt:
        return tgt in SESSION_STATES
    return tgt in _ALLOWED_SESSION_TRANSITIONS.get(cur, frozenset())


def validate_session_transition(current: str, target: str) -> str:
    cur = str(current or "created").lower()
    tgt = str(target or "").lower()
    if not can_transition_session(cur, tgt):
        raise ValueError(f"Illegal session state transition: {cur} -> {tgt}")
    return tgt


def _utc_iso(ts: Optional[float] = None) -> str:
    dt = datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc)
    return dt.isoformat()


def _atomic_write_json(path: str, payload: dict) -> None:
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, separators=(",", ":"))
        os.replace(tmp, path)
    except OSError as exc:
        logger.debug("Atomic JSON write failed for %s: %s", path, exc)
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def _safe_read_json(path: str) -> Optional[dict]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


class SessionStorageLayout:
    """Manages isolated per-session directories and temp paths with traversal guards."""

    def __init__(self, base_dir: Optional[str] = None) -> None:
        self._explicit_base = base_dir

    def root_dir(self) -> str:
        raw = self._explicit_base or get_download_folder()
        return os.path.realpath(raw)

    def sessions_root(self) -> str:
        root = self.root_dir()
        path = os.path.realpath(os.path.join(root, "sessions"))
        if not path.startswith(root + os.sep):
            raise ValueError("Invalid sessions root path")
        os.makedirs(path, exist_ok=True)
        return path

    def temp_root(self) -> str:
        root = self.root_dir()
        path = os.path.realpath(os.path.join(root, "temp"))
        if not path.startswith(root + os.sep):
            raise ValueError("Invalid temp root path")
        os.makedirs(path, exist_ok=True)
        return path

    def session_dir(self, download_id: str, *, create: bool = True) -> str:
        if not is_valid_download_id(download_id):
            raise ValueError("Invalid download_id")
        sroot = self.sessions_root()
        sdir = os.path.realpath(os.path.join(sroot, download_id))
        if not sdir.startswith(sroot + os.sep):
            raise ValueError("Path traversal detected in session_dir")
        if create:
            os.makedirs(sdir, exist_ok=True)
        return sdir

    def temp_part_path(self, download_id: str) -> str:
        if not is_valid_download_id(download_id):
            raise ValueError("Invalid download_id")
        troot = self.temp_root()
        tpath = os.path.realpath(os.path.join(troot, f"{download_id}.part"))
        if not tpath.startswith(troot + os.sep):
            raise ValueError("Path traversal detected in temp_part_path")
        return tpath

    def session_file_path(self, download_id: str, filename: str) -> str:
        sdir = self.session_dir(download_id, create=False)
        raw = str(filename or "").strip()
        if not raw or "/" in raw or "\\" in raw or ".." in raw or "\x00" in raw:
            raise ValueError("Invalid session filename")
        clean = os.path.basename(raw)
        if not clean or clean in (".", ".."):
            raise ValueError("Invalid session filename")
        full = os.path.realpath(os.path.join(sdir, clean))
        if not full.startswith(sdir + os.sep):
            raise ValueError("Path traversal detected in session_file_path")
        return full

    def write_session_files(
        self,
        download_id: str,
        *,
        session_doc: Optional[dict] = None,
        metadata_doc: Optional[dict] = None,
        progress_doc: Optional[dict] = None,
    ) -> None:
        sdir = self.session_dir(download_id, create=True)
        if session_doc is not None:
            _atomic_write_json(os.path.join(sdir, "session.json"), session_doc)
        if metadata_doc is not None:
            _atomic_write_json(os.path.join(sdir, "metadata.json"), metadata_doc)
        if progress_doc is not None:
            _atomic_write_json(os.path.join(sdir, "progress.json"), progress_doc)

    def read_session(self, download_id: str) -> Optional[dict]:
        if not is_valid_download_id(download_id):
            return None
        try:
            sdir = self.session_dir(download_id, create=False)
        except ValueError:
            return None
        if not os.path.isdir(sdir):
            return None
        sess = _safe_read_json(os.path.join(sdir, "session.json"))
        if not sess:
            return None
        prog = _safe_read_json(os.path.join(sdir, "progress.json")) or {}
        meta = _safe_read_json(os.path.join(sdir, "metadata.json")) or {}
        merged = dict(sess)
        merged["progress"] = prog
        merged["metadata"] = meta
        return merged

    def resolve_completed_media_file(self, download_id: str, preferred_name: str = "", *, exact_only: bool = False) -> Optional[str]:
        if not is_valid_download_id(download_id):
            return None
        try:
            sdir = self.session_dir(download_id, create=False)
        except ValueError:
            return None
        if not os.path.isdir(sdir):
            return None
        if preferred_name:
            try:
                cand = self.session_file_path(download_id, preferred_name)
                if os.path.isfile(cand):
                    return cand
            except ValueError:
                pass
        if exact_only:
            return None
        # Fallback: look for movie.mp4 or any .mp4 in the session directory
        for name in ("movie.mp4",):
            cand = os.path.join(sdir, name)
            if os.path.isfile(cand):
                return cand
        try:
            for entry in os.scandir(sdir):
                if entry.is_file() and entry.name.lower().endswith(".mp4"):
                    return entry.path
        except OSError:
            pass
        return None


class DownloadSessionManager:
    """Coordinates independent download sessions across memory, disk layout, and JobStore."""

    def __init__(self, job_store, layout: Optional[SessionStorageLayout] = None, worker_id: Optional[str] = None) -> None:
        self._store = job_store
        self._layout = layout or SessionStorageLayout()
        self._worker_id = worker_id or f"worker_{os.getpid()}"
        self._lock = threading.Lock()
        self._sessions: dict[str, dict] = {}
        self._job_to_download: dict[str, str] = {}

    @property
    def layout(self) -> SessionStorageLayout:
        return self._layout

    def create_session(
        self,
        *,
        owner_id: str,
        job_id: str,
        movie_name: str,
        quality: str = "",
        content_type: str = "movie",
        content_id: str = "",
        language: str = "",
        poster: str = "",
        qualities: Optional[list[str]] = None,
        details_url: str = "",
        download_id: Optional[str] = None,
    ) -> dict:
        """Create an isolated download session with a cryptographic download_id."""
        did = download_id if (download_id and is_valid_download_id(download_id)) else generate_download_id()
        now_ts = time.time()
        now_iso = _utc_iso(now_ts)

        session_doc = {
            "download_id": did,
            "job_id": job_id,
            "user_id": owner_id,
            "movie_name": movie_name,
            "quality": quality,
            "content_type": content_type,
            "content_id": content_id,
            "status": "created",
            "percentage": 0.0,
            "downloaded": 0,
            "total": 0,
            "speed": 0.0,
            "speed_display": "0.00 MB/s",
            "eta": "00:00",
            "elapsed": "00:00",
            "connections": 0,
            "mode": "Initializing...",
            "file_basename": "",
            "file_available": False,
            "error": None,
            "error_code": None,
            "message": "Session created",
            "worker_id": self._worker_id,
            "created_at": now_iso,
            "updated_at": now_iso,
            "_updated_ts": now_ts,
            "session_url": f"/{did}",
        }
        metadata_doc = {
            "download_id": did,
            "movie_name": movie_name,
            "quality": quality,
            "content_type": content_type,
            "content_id": content_id,
            "language": language,
            "poster": poster,
            "qualities": list(qualities or ([quality] if quality else [])),
            "details_url": details_url,
            "created_at": now_iso,
        }
        progress_doc = {
            "download_id": did,
            "status": "created",
            "percentage": 0.0,
            "downloaded": 0,
            "total": 0,
            "speed": 0.0,
            "eta": "00:00",
            "elapsed": "00:00",
            "updated_at": now_iso,
        }

        with self._lock:
            self._sessions[did] = {
                "session": dict(session_doc),
                "metadata": dict(metadata_doc),
                "progress": dict(progress_doc),
            }
            self._job_to_download[job_id] = did

        try:
            self._layout.write_session_files(
                did,
                session_doc=session_doc,
                metadata_doc=metadata_doc,
                progress_doc=progress_doc,
            )
        except Exception as exc:
            logger.debug("Session disk init skipped for %s: %s", did, exc)

        self._persist_to_store(did, owner_id, session_doc, metadata_doc)
        return dict(session_doc)

    def _persist_to_store(self, download_id: str, owner_id: str, session_doc: dict, metadata_doc: Optional[dict] = None) -> None:
        if self._store is None:
            return
        try:
            if hasattr(self._store, "save_session"):
                payload = dict(session_doc)
                if metadata_doc:
                    payload["metadata"] = dict(metadata_doc)
                self._store.save_session(download_id, owner_id, payload)
        except Exception as exc:
            logger.debug("Session store persist skipped for %s: %s", download_id, exc)

    def get_download_id_for_job(self, job_id: str) -> Optional[str]:
        with self._lock:
            return self._job_to_download.get(job_id)

    def sync_from_job_status(
        self,
        download_id: str,
        job_status: dict,
        *,
        force_disk: bool = False,
    ) -> Optional[dict]:
        """Update session state from a job's status dict, enforcing valid transitions."""
        if not is_valid_download_id(download_id):
            return None

        now_ts = time.time()
        now_iso = _utc_iso(now_ts)
        target_state = map_internal_status(job_status.get("status", "queued"))

        with self._lock:
            entry = self._sessions.get(download_id)
            if entry is None:
                return None
            sess = entry["session"]
            cur_state = sess.get("status", "created")
            if not can_transition_session(cur_state, target_state):
                target_state = cur_state

            dl_mb = float(job_status.get("downloaded") or 0)
            tot_mb = float(job_status.get("total") or 0)
            spd_mb = float(job_status.get("speed") or 0)
            pct = float(job_status.get("percentage") or 0)

            sess.update({
                "status": target_state,
                "percentage": round(pct, 2),
                "downloaded": dl_mb,
                "total": tot_mb,
                "speed": round(spd_mb, 2),
                "speed_display": f"{spd_mb:.2f} MB/s",
                "eta": str(job_status.get("eta") or "00:00"),
                "elapsed": str(job_status.get("elapsed") or "00:00"),
                "connections": int(job_status.get("connections") or 0),
                "mode": str(job_status.get("mode") or ""),
                "file_basename": str(job_status.get("file_basename") or sess.get("file_basename") or ""),
                "file_available": bool(job_status.get("file_available") or (target_state == "completed")),
                "error": job_status.get("error"),
                "error_code": job_status.get("error_code"),
                "message": str(job_status.get("message") or ""),
                "worker_id": self._worker_id,
                "updated_at": now_iso,
                "_updated_ts": now_ts,
            })
            prog = entry["progress"]
            prog.update({
                "status": target_state,
                "percentage": sess["percentage"],
                "downloaded": dl_mb,
                "total": tot_mb,
                "speed": sess["speed"],
                "eta": sess["eta"],
                "elapsed": sess["elapsed"],
                "updated_at": now_iso,
            })
            snap = dict(sess)
            meta_copy = dict(entry["metadata"])
            prog_copy = dict(prog)
            owner_id = sess["user_id"]

        if force_disk or target_state in ("completed", "cancelled", "failed", "expired", "queued", "preparing"):
            try:
                self._layout.write_session_files(
                    download_id,
                    session_doc=snap,
                    progress_doc=prog_copy,
                )
            except Exception:
                pass
            self._persist_to_store(download_id, owner_id, snap, meta_copy)

        return snap

    def get_session_for_owner(self, download_id: str, owner_id: str) -> tuple[Optional[dict], int, Optional[str]]:
        """Return (public_session_dict, http_status, error_message)."""
        if not is_valid_download_id(download_id):
            return None, 404, "Download session not found."

        entry_sess = None
        entry_meta = None
        with self._lock:
            entry = self._sessions.get(download_id)
            if entry is not None:
                entry_sess = dict(entry["session"])
                entry_meta = dict(entry["metadata"])

        if entry_sess is None and self._store is not None and hasattr(self._store, "get_session"):
            try:
                stored = self._store.get_session(download_id)
                if stored:
                    entry_meta = stored.get("metadata") or {}
                    entry_sess = {k: v for k, v in stored.items() if k != "metadata"}
            except Exception:
                pass

        if entry_sess is None:
            disk = self._layout.read_session(download_id)
            if disk:
                entry_meta = disk.get("metadata") or {}
                entry_sess = {k: v for k, v in disk.items() if k not in ("metadata", "progress")}

        if entry_sess is None:
            return None, 404, "Download session not found or expired."

        if entry_sess.get("user_id") != owner_id:
            return None, 403, "You do not have permission to access this download session."

        result = dict(entry_sess)
        if entry_meta:
            result["metadata"] = dict(entry_meta)
        # Never expose internal filesystem paths
        result.pop("filename", None)
        return result, 200, None

    def list_owner_sessions(self, owner_id: str, limit: int = 30) -> list[dict]:
        """Return all sessions owned by ``owner_id``, newest first."""
        by_id: dict[str, dict] = {}
        with self._lock:
            for did, entry in self._sessions.items():
                if entry["session"].get("user_id") == owner_id:
                    item = dict(entry["session"])
                    item.pop("filename", None)
                    by_id[did] = item

        if self._store is not None and hasattr(self._store, "list_owner_sessions"):
            try:
                for stored in self._store.list_owner_sessions(owner_id, limit=limit):
                    did = stored.get("download_id")
                    if did and did not in by_id and stored.get("user_id") == owner_id:
                        item = {k: v for k, v in stored.items() if k != "metadata"}
                        item.pop("filename", None)
                        by_id[did] = item
            except Exception:
                pass

        items = sorted(by_id.values(), key=lambda x: x.get("created_at", ""), reverse=True)
        return items[:limit]

"""Pluggable download storage abstraction for INFOJOY.

Backends:
    * ``LocalDiskStorage`` (default for local / dedicated Waitress or Gunicorn servers):
      stores completed files in ``get_download_folder()`` with strict ``realpath``
      path-traversal checks.
    * ``S3CompatibleStorage`` (optional external object storage, e.g., Cloudflare R2,
      AWS S3, Backblaze B2, MinIO): activates when all required env vars are set
      AND ``boto3`` is installed. Never exposes secret credentials.
    * ``EphemeralCloudStorage`` (default on Vercel when external object storage is
      NOT configured): honestly reports ``persistent=False`` so the UI never falsely
      claims that files are stored permanently in ``/tmp``.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Optional

from downloader import get_download_folder

logger = logging.getLogger("infojoy.storage")

_INTERNAL_SUFFIXES = (".part", ".tmp", ".meta.json")

_REQUIRED_S3_VARS = (
    "INFOJOY_S3_BUCKET",
    "INFOJOY_S3_ACCESS_KEY_ID",
    "INFOJOY_S3_SECRET_ACCESS_KEY",
)


def _format_size(size_bytes: int) -> str:
    if size_bytes >= 1024 ** 3:
        return f"{size_bytes / (1024 ** 3):.2f} GB"
    return f"{size_bytes / (1024 ** 2):.2f} MB"


def is_safe_filename(filename: str) -> tuple[bool, str]:
    """Validate that a filename is a single clean basename without traversal or temp suffixes."""
    if not filename or not isinstance(filename, str):
        return False, ""
    cleaned = filename.strip()
    if "\x00" in cleaned or "/" in cleaned or "\\" in cleaned:
        return False, ""
    base = os.path.basename(cleaned)
    if not base or base != cleaned or base in (".", ".."):
        return False, ""
    lower = base.lower()
    if any(lower.endswith(sfx) for sfx in _INTERNAL_SUFFIXES):
        return False, ""
    return True, base


class BaseStorageBackend:
    """Common interface for INFOJOY download file storage."""

    backend_name = "base"
    persistent = False

    def location_label(self) -> str:
        return "Unavailable"

    def exists(self, filename: str) -> bool:
        return False

    def resolve_local_path(self, filename: str) -> Optional[str]:
        return None

    def list_files(self) -> list[dict]:
        return []

    def delete(self, filename: str) -> tuple[bool, int, str]:
        return False, 503, "Storage backend does not support deleting files."

    def get_download_url(self, filename: str, *, expires_in: int = 3600) -> Optional[str]:
        return None

    def health(self) -> dict:
        return {
            "backend": self.backend_name,
            "persistent": self.persistent,
            "location": self.location_label(),
            "ok": True,
        }


class LocalDiskStorage(BaseStorageBackend):
    """Stores completed downloads on the local/dedicated server filesystem."""

    backend_name = "local"
    persistent = True

    def _folder(self) -> Optional[str]:
        try:
            return os.path.realpath(get_download_folder())
        except (OSError, PermissionError):
            return None

    def location_label(self) -> str:
        folder = self._folder()
        return folder if folder else "Unavailable"

    def resolve_local_path(self, filename: str) -> Optional[str]:
        ok, safe = is_safe_filename(filename)
        if not ok:
            return None
        folder = self._folder()
        if not folder:
            return None
        full_path = os.path.realpath(os.path.join(folder, safe))
        if not full_path.startswith(folder + os.sep):
            return None
        return full_path

    def exists(self, filename: str) -> bool:
        path = self.resolve_local_path(filename)
        return bool(path and os.path.isfile(path))

    def list_files(self) -> list[dict]:
        folder = self._folder()
        if not folder:
            return []
        items = []
        try:
            for entry in os.scandir(folder):
                if not entry.is_file():
                    continue
                ok, safe = is_safe_filename(entry.name)
                if not ok:
                    continue
                stat = entry.stat()
                modified_dt = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
                items.append({
                    "name": safe,
                    "size_bytes": stat.st_size,
                    "size_display": _format_size(stat.st_size),
                    "modified": modified_dt.astimezone().strftime("%b %d, %Y • %I:%M %p"),
                    "modified_iso": modified_dt.isoformat(),
                    "mtime": stat.st_mtime,
                    "available": True,
                    "storage_backend": self.backend_name,
                })
            items.sort(key=lambda x: x["mtime"], reverse=True)
        except OSError:
            pass
        return items

    def delete(self, filename: str) -> tuple[bool, int, str]:
        ok, safe = is_safe_filename(filename)
        if not ok:
            return False, 400, "Invalid filename."
        full_path = self.resolve_local_path(safe)
        if not full_path:
            return False, 400, "Invalid file path."
        if not os.path.isfile(full_path):
            return False, 404, "File not found or already deleted."
        try:
            os.remove(full_path)
            return True, 200, "File deleted."
        except OSError as exc:
            logger.warning("Failed to delete '%s': %s", safe, exc)
            return False, 500, "Could not delete file."

    def health(self) -> dict:
        folder = self._folder()
        return {
            "backend": self.backend_name,
            "persistent": self.persistent,
            "location": folder or "Unavailable",
            "ok": bool(folder),
        }


class EphemeralCloudStorage(BaseStorageBackend):
    """Honest fallback for serverless environments (Vercel) without external object storage."""

    backend_name = "ephemeral"
    persistent = False

    def __init__(self, reason: str = ""):
        self.reason = reason or (
            "Serverless hosting (Vercel) does not provide persistent local storage. "
            "Configure external S3-compatible object storage to keep files available in the cloud."
        )

    def location_label(self) -> str:
        return "Cloud (Browser Delivery — No Persistent Server Storage)"

    def delete(self, filename: str) -> tuple[bool, int, str]:
        return False, 503, "Persistent cloud storage is not configured on this deployment."

    def health(self) -> dict:
        return {
            "backend": self.backend_name,
            "persistent": False,
            "location": self.location_label(),
            "ok": True,
            "note": self.reason,
        }


class S3CompatibleStorage(BaseStorageBackend):
    """Optional S3-compatible object storage backend (requires ``boto3`` + env vars)."""

    backend_name = "s3"
    persistent = True

    def __init__(self, bucket: str, access_key: str, secret_key: str, endpoint: str = "", region: str = "auto", prefix: str = "infojoy/"):
        import boto3  # Optional dependency; imported only when configured

        self._bucket = bucket
        self._prefix = prefix.strip("/") + "/" if prefix.strip("/") else ""
        self._client = boto3.client(
            "s3",
            endpoint_url=endpoint or None,
            region_name=region or "auto",
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
        )

    def _key(self, filename: str) -> str:
        return f"{self._prefix}{filename}"

    def location_label(self) -> str:
        return f"Object Storage ({self._bucket})"

    def exists(self, filename: str) -> bool:
        ok, safe = is_safe_filename(filename)
        if not ok:
            return False
        try:
            self._client.head_object(Bucket=self._bucket, Key=self._key(safe))
            return True
        except Exception:
            return False

    def list_files(self) -> list[dict]:
        items = []
        try:
            resp = self._client.list_objects_v2(Bucket=self._bucket, Prefix=self._prefix)
            for obj in resp.get("Contents", []) or []:
                key = obj.get("Key", "")
                name = key[len(self._prefix):] if self._prefix and key.startswith(self._prefix) else key
                ok, safe = is_safe_filename(name)
                if not ok:
                    continue
                size = int(obj.get("Size", 0))
                lm = obj.get("LastModified")
                items.append({
                    "name": safe,
                    "size_bytes": size,
                    "size_display": _format_size(size),
                    "modified": lm.strftime("%b %d, %Y • %I:%M %p") if lm else "",
                    "modified_iso": lm.isoformat() if lm else "",
                    "mtime": lm.timestamp() if lm else 0.0,
                    "available": True,
                    "storage_backend": self.backend_name,
                })
            items.sort(key=lambda x: x["mtime"], reverse=True)
        except Exception as exc:
            logger.warning("S3 list_objects_v2 failed: %s", exc)
        return items

    def delete(self, filename: str) -> tuple[bool, int, str]:
        ok, safe = is_safe_filename(filename)
        if not ok:
            return False, 400, "Invalid filename."
        try:
            self._client.delete_object(Bucket=self._bucket, Key=self._key(safe))
            return True, 200, "File deleted."
        except Exception as exc:
            logger.warning("S3 delete_object failed for '%s': %s", safe, exc)
            return False, 500, "Could not delete file from object storage."

    def get_download_url(self, filename: str, *, expires_in: int = 3600) -> Optional[str]:
        ok, safe = is_safe_filename(filename)
        if not ok:
            return None
        try:
            return self._client.generate_presigned_url(
                "get_object",
                Params={
                    "Bucket": self._bucket,
                    "Key": self._key(safe),
                    "ResponseContentDisposition": f'attachment; filename="{safe}"',
                },
                ExpiresIn=max(60, min(86400, int(expires_in))),
            )
        except Exception as exc:
            logger.warning("S3 presigned URL generation failed for '%s': %s", safe, exc)
            return None

    def health(self) -> dict:
        return {
            "backend": self.backend_name,
            "persistent": True,
            "bucket": self._bucket,
            "location": self.location_label(),
            "ok": True,
        }


def get_missing_s3_env_vars() -> list[str]:
    return [name for name in _REQUIRED_S3_VARS if not os.getenv(name, "").strip()]


def create_storage_backend(*, is_vercel: bool = False) -> BaseStorageBackend:
    """Instantiate S3-compatible storage if fully configured, else safe local/ephemeral fallback."""
    missing = get_missing_s3_env_vars()
    if not missing:
        bucket = os.getenv("INFOJOY_S3_BUCKET", "").strip()
        access_key = os.getenv("INFOJOY_S3_ACCESS_KEY_ID", "").strip()
        secret_key = os.getenv("INFOJOY_S3_SECRET_ACCESS_KEY", "").strip()
        endpoint = os.getenv("INFOJOY_S3_ENDPOINT", "").strip()
        region = os.getenv("INFOJOY_S3_REGION", "auto").strip()
        prefix = os.getenv("INFOJOY_S3_PREFIX", "infojoy/").strip()
        try:
            storage = S3CompatibleStorage(bucket, access_key, secret_key, endpoint=endpoint, region=region, prefix=prefix)
            logger.info("Using S3CompatibleStorage (bucket=%s).", bucket)
            return storage
        except ImportError:
            logger.warning("S3 env vars are set, but optional package 'boto3' is not installed; falling back.")
        except Exception as exc:
            logger.warning("Could not initialize S3CompatibleStorage (%s); falling back.", exc)

    if is_vercel:
        return EphemeralCloudStorage(
            reason=(
                "External object storage is not configured (missing: "
                + ", ".join(missing or ["boto3"])
                + "). Downloads are delivered via your browser; files are not persisted on Vercel."
            )
        )
    return LocalDiskStorage()

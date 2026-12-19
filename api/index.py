import base64
import json
import os
import sys
import time
import traceback
import zlib
from datetime import datetime
from threading import Thread, Lock

from flask import (
    Flask,
    render_template,
    request,
    jsonify,
    send_from_directory,
    abort,
    redirect,
    url_for,
    flash,
    get_flashed_messages,
)
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired

# ============================================================
# PROJECT ROOT
# ============================================================

BASE_DIR = os.path.dirname(
    os.path.dirname(
        os.path.abspath(__file__)
    )
)

if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from processing_unit import rg
from downloader import MovieDownloader, get_download_folder, probe_download_url


# ============================================================
# ENVIRONMENT & FLASK APP
# ============================================================

IS_VERCEL = (
    os.getenv("VERCEL") == "1"
    or os.getenv("VERCEL_ENV") is not None
)

_PUBLIC_STATIC = os.path.join(BASE_DIR, "public", "static")
_STATIC_DIR = _PUBLIC_STATIC if os.path.isdir(_PUBLIC_STATIC) else os.path.join(BASE_DIR, "static")

app = Flask(
    __name__,
    template_folder=os.path.join(BASE_DIR, "templates"),
    static_folder=_STATIC_DIR,
    static_url_path="/static",
)
app.secret_key = os.getenv("FLASK_SECRET_KEY", "infojoy-cinema-session-secret")
app.config.update(
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=IS_VERCEL,
    SEND_FILE_MAX_AGE_DEFAULT=31536000,
)


@app.after_request
def _add_perf_headers(response):
    path = request.path or ""
    if path.startswith("/static/"):
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    elif path in ("/download_status", "/status", "/health", "/probe_link"):
        response.headers["Cache-Control"] = "no-store"
    return response

# Signed stateless serializer so Vercel serverless invocations share movie state
_serializer = URLSafeTimedSerializer(app.secret_key, salt="infojoy-state-v1")
STATE_MAX_AGE = 60 * 60 * 4  # 4 hours


def _encode_state(payload: dict) -> str:
    """Compress and cryptographically sign a JSON-serializable state dict."""
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    compressed = base64.urlsafe_b64encode(zlib.compress(raw, level=6)).decode("ascii")
    return _serializer.dumps(compressed)


def _decode_state(token: str):
    """Verify, decompress, and deserialize a signed state token."""
    if not token:
        return None
    try:
        compressed = _serializer.loads(token, max_age=STATE_MAX_AGE)
        raw = zlib.decompress(base64.urlsafe_b64decode(compressed.encode("ascii")))
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else None
    except (BadSignature, SignatureExpired, ValueError, TypeError, zlib.error):
        return None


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
    return _encode_state(payload)


def _restore_stage1(token: str):
    payload = _decode_state(token)
    if not payload or not payload.get("m") or not payload.get("q"):
        return None

    data = rg(payload["m"], "360")
    data.start_time = time.time()
    data.dow_pc = _YearStub(payload.get("y"))
    data.poster = payload.get("p")
    data.bg_poster = payload.get("b")
    data.fallback_poster = payload.get("f")
    data.details = payload.get("d") or {}
    data.links = [_LinkStub(item.get("t", ""), item.get("h", "")) for item in payload.get("q", [])]
    data.count = [item.get("t", "") for item in payload.get("q", []) if item.get("t")]
    return data


def _serialize_details(movie: str, quality: str, poster, bg_poster, details: dict, final_link: str) -> str:
    payload = {
        "m": movie,
        "q": quality,
        "p": poster,
        "b": bg_poster,
        "d": _compact_details(details),
        "l": final_link,
    }
    return _encode_state(payload)


# ============================================================
# GLOBAL DATA (used as warm cache / localhost turbo downloader)
# ============================================================

current_data = None
base_data = []

data_lock = Lock()
download_lock = Lock()


# ============================================================
# DOWNLOAD STATUS
# ============================================================

def _default_download_status():
    return {
        "status": "idle",
        "running": False,
        "completed": False,
        "cancelled": False,
        "cancel_requested": False,
        "error": None,
        "movie_name": "",
        "quality": "",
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
        "message": ""
    }


download_status = _default_download_status()


def reset_download_status():
    with download_lock:
        download_status.update(_default_download_status())


def _format_file_size(size_bytes):
    if size_bytes >= 1024 ** 3:
        return f"{size_bytes / (1024 ** 3):.2f} GB"
    return f"{size_bytes / (1024 ** 2):.2f} MB"


def _list_downloaded_files():
    if IS_VERCEL:
        return "Device Downloads", []
    try:
        folder = get_download_folder()
    except (OSError, PermissionError):
        return "Unavailable", []
    items = []
    try:
        for entry in os.scandir(folder):
            if not entry.is_file():
                continue
            if entry.name.endswith(".part"):
                continue
            stat = entry.stat()
            items.append({
                "name": entry.name,
                "size_bytes": stat.st_size,
                "size_display": _format_file_size(stat.st_size),
                "modified": datetime.fromtimestamp(stat.st_mtime).strftime("%b %d, %Y • %I:%M %p"),
                "mtime": stat.st_mtime
            })
        items.sort(key=lambda x: x["mtime"], reverse=True)
    except OSError:
        pass
    return folder, items


# ============================================================
# HEALTH & VERIFICATION
# ============================================================

@app.route("/health")
def health():
    return jsonify({
        "status": "ok",
        "environment": "vercel" if IS_VERCEL else "local",
    })


@app.route("/google270a3b9c6e96d6b4.html")
def google_verification():
    public_file = os.path.join(BASE_DIR, "public", "google270a3b9c6e96d6b4.html")
    if os.path.isfile(public_file):
        return send_from_directory(os.path.join(BASE_DIR, "public"), "google270a3b9c6e96d6b4.html")
    return send_from_directory(BASE_DIR, "google270a3b9c6e96d6b4.html")


@app.route("/probe_link", methods=["POST"])
def probe_link():
    """Fast single-trip probe to check final URL, real file size, Range support, and CORS."""
    payload = request.get_json(silent=True) or request.form
    url = (payload.get("url") or "").strip()
    if not url:
        return jsonify({"ok": False, "error": "URL is required"}), 400
    try:
        final_url, total_size, supports_ranges, content_type, cors_origin = probe_download_url(
            url,
            timeout=(5, 7),
        )
        return jsonify({
            "ok": True,
            "final_url": final_url,
            "total_size": total_size,
            "size_display": _format_file_size(total_size) if total_size > 0 else "",
            "supports_ranges": supports_ranges,
            "content_type": content_type,
            "cors_allowed": bool(cors_origin),
        })
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 502


# ============================================================
# HOME
# ============================================================

@app.route("/")
def home():
    flashed = get_flashed_messages()
    msg = flashed[0] if flashed else request.args.get("error", "")
    return render_template(
        "index.html",
        message=msg,
        is_vercel=IS_VERCEL,
        turbo_workers=MovieDownloader.DEFAULT_WORKERS,
    )


# ============================================================
# MOVIE PROCESSING
# ============================================================

def downdload_process(movie):
    global current_data

    try:
        print()
        print("=" * 60)
        print("MOVIE PROCESSING")
        print("=" * 60)
        print("Movie:", movie)

        data = rg(movie, 360)
        ok = data.stage1()

        with data_lock:
            if ok and getattr(data, "count", None):
                current_data = data
                base_data[:] = [item for item in data.count if item]
            else:
                current_data = None
                base_data.clear()

        print("QUALITIES:", base_data)
        print("Movie processing completed:", ok)
        print("=" * 60)

    except Exception as e:
        print()
        print("=" * 60)
        print("MOVIE PROCESSING ERROR")
        print("=" * 60)
        print("Movie:", movie)
        print("Error:", e)
        traceback.print_exc()
        print("=" * 60)

        with data_lock:
            current_data = None
            base_data.clear()


# ============================================================
# SEARCH MOVIE
# ============================================================

@app.route("/downdload", methods=["POST", "GET"])
def download():
    global current_data

    if request.method == "GET":
        return redirect(url_for("home"))

    movie = request.form.get("movie", "").strip()

    if not movie:
        flash("Please enter a movie name to search.")
        return redirect(url_for("home"))

    print()
    print("=" * 60)
    print("SEARCH REQUEST")
    print("=" * 60)
    print("Movie:", movie)

    with data_lock:
        current_data = None
        base_data.clear()

    reset_download_status()

    try:
        downdload_process(movie)
    except Exception:
        flash(f'Processing failed for "{movie}". Please try again.')
        return redirect(url_for("home"))

    with data_lock:
        data = current_data
        counts = list(base_data)

    if data is None or not counts:
        flash(f'Movie "{movie}" was not found or processing failed. Please try another title.')
        return redirect(url_for("home"))

    movie_token = _serialize_stage1(data)

    print("AVAILABLE QUALITIES:", counts)
    print("=" * 60)

    return render_template(
        "index1.html",
        movie=movie,
        counts=counts,
        movie_token=movie_token,
        poster=getattr(data, "poster", None),
        is_vercel=IS_VERCEL,
    )


# ============================================================
# SELECT QUALITY
# ============================================================

@app.route("/select_quality", methods=["POST"])
def select_quality():
    global current_data

    movie = request.form.get("movie", "").strip()
    quality = request.form.get("quality", "").strip()
    movie_token = request.form.get("movie_token", "").strip()

    print()
    print("=" * 60)
    print("QUALITY SELECTION")
    print("=" * 60)
    print("Movie:", movie)
    print("Quality:", quality)

    if not movie:
        msg = "Movie name missing. Please search again."
        flash(msg)
        return jsonify({
            "success": False,
            "error": msg,
            "redirect": url_for("home")
        }), 400

    if not quality:
        msg = "Quality missing. Please search again."
        flash(msg)
        return jsonify({
            "success": False,
            "error": msg,
            "redirect": url_for("home")
        }), 400

    # Try warm instance cache first; fall back to stateless signed token (essential for Vercel)
    with data_lock:
        data = current_data

    if data is None or getattr(data, "movie_name", "").strip().lower() != movie.lower():
        data = _restore_stage1(movie_token)

    if data is None:
        msg = "Movie session expired. Please search again."
        flash(msg)
        return jsonify({
            "success": False,
            "error": msg,
            "redirect": url_for("home")
        }), 404

    reset_download_status()

    try:
        data.quality = quality
        print("Selected quality:", data.quality)
        ok = data.continue_process()
        print("Continue process completed:", ok)
    except Exception as e:
        print()
        print("=" * 60)
        print("CONTINUE PROCESS ERROR")
        print("=" * 60)
        print("Error:", e)
        traceback.print_exc()
        print("=" * 60)

        msg = f"Processing failed: {e}"
        flash(msg)
        return jsonify({
            "success": False,
            "error": msg,
            "redirect": url_for("home")
        }), 500

    poster = getattr(data, "poster", None)
    bg_poster = getattr(data, "bg_poster", None)
    details = getattr(data, "details", {}) or {}
    final_link = getattr(data, "f_link", None)
    movie_title = details.get("Movie") or getattr(data, "movie_name", movie)

    print("--------------------------------")
    print("Final Link:", final_link)
    print("Poster:", poster)
    print("Background:", bg_poster)
    print("Details:", details)
    print("--------------------------------")

    if not ok or not final_link:
        msg = "Final download link could not be resolved for this movie."
        flash(msg)
        return jsonify({
            "success": False,
            "error": msg,
            "redirect": url_for("home")
        }), 500

    with data_lock:
        current_data = data

    details_token = _serialize_details(
        movie=movie_title,
        quality=quality,
        poster=poster,
        bg_poster=bg_poster,
        details=details,
        final_link=final_link,
    )

    return jsonify({
        "success": True,
        "movie": movie_title,
        "quality": quality,
        "poster": poster,
        "bg_poster": bg_poster,
        "details": details,
        "link": final_link,
        "next": url_for("movie_details", t=details_token)
    })


# ============================================================
# MOVIE DETAILS
# ============================================================

@app.route("/movie_details")
def movie_details():
    token = request.args.get("t", "").strip()
    token_data = _decode_state(token) if token else None

    if token_data and token_data.get("l"):
        movie_title = token_data.get("m") or "Movie"
        poster = token_data.get("p")
        bg_poster = token_data.get("b")
        details = token_data.get("d") or {}
        quality = token_data.get("q") or ""
        final_link = token_data.get("l")
    else:
        with data_lock:
            data = current_data

        if data is None or not getattr(data, "f_link", None):
            flash("Movie not found or session expired. Please search again.")
            return redirect(url_for("home"))

        poster = getattr(data, "poster", None)
        bg_poster = getattr(data, "bg_poster", None)
        details = getattr(data, "details", {}) or {}
        quality = getattr(data, "quality", "")
        final_link = getattr(data, "f_link", None)
        movie_title = details.get("Movie") or getattr(data, "movie_name", "Movie")

    with download_lock:
        status_snapshot = download_status.copy()

    return render_template(
        "movie_details.html",
        movie=movie_title,
        poster=poster,
        bg_poster=bg_poster,
        details=details,
        quality=quality,
        link=final_link,
        download_status=status_snapshot,
        is_vercel=IS_VERCEL,
        turbo_workers=MovieDownloader.DEFAULT_WORKERS,
    )


# ============================================================
# RUN DOWNLOAD (Localhost / dedicated server only)
# ============================================================

def run_download():
    global current_data

    try:
        print()
        print("=" * 60)
        print("DOWNLOAD STARTED")
        print("=" * 60)

        with data_lock:
            data = current_data

        if data is None:
            raise Exception("Movie data not found")

        final_link = getattr(data, "f_link", None)
        if not final_link:
            raise Exception("Final download link not found")

        print("Final link:", final_link)

        downloader = MovieDownloader(data)
        downloader.download(download_status, download_lock)

        with download_lock:
            if download_status.get("cancel_requested") or download_status.get("cancelled"):
                download_status.update({
                    "status": "cancelled",
                    "running": False,
                    "completed": False,
                    "cancelled": True,
                    "cancel_requested": False,
                    "error": None,
                    "message": "Download cancelled",
                    "eta": "00:00"
                })
                print("DOWNLOAD CANCELLED")
                return

            if download_status.get("status") != "error":
                download_status.update({
                    "status": "completed",
                    "running": False,
                    "completed": True,
                    "cancelled": False,
                    "cancel_requested": False,
                    "error": None,
                    "percentage": 100,
                    "eta": "00:00",
                    "message": "Download completed"
                })

        print()
        print("=" * 60)
        print("DOWNLOAD COMPLETED")
        print("=" * 60)

    except Exception as e:
        print()
        print("=" * 60)
        print("DOWNLOAD ERROR")
        print("=" * 60)
        print("Error:", e)
        traceback.print_exc()
        print("=" * 60)

        with download_lock:
            download_status["running"] = False
            if download_status.get("cancel_requested"):
                download_status.update({
                    "status": "cancelled",
                    "completed": False,
                    "cancelled": True,
                    "cancel_requested": False,
                    "error": None,
                    "message": "Download cancelled",
                    "eta": "00:00"
                })
            else:
                download_status.update({
                    "status": "error",
                    "completed": False,
                    "cancelled": False,
                    "error": str(e),
                    "message": f"Download failed: {e}"
                })


# ============================================================
# START DOWNLOAD
# ============================================================

@app.route("/start_download", methods=["POST"])
def start_download():
    if IS_VERCEL:
        return jsonify({
            "success": False,
            "vercel_mode": True,
            "error": "Cloud/mobile mode uses Direct Download to save straight to your device."
        }), 200

    with data_lock:
        data = current_data

    if data is None:
        return jsonify({
            "success": False,
            "error": "Movie data not found. Please search again."
        }), 404

    final_link = getattr(data, "f_link", None)
    if not final_link:
        return jsonify({
            "success": False,
            "error": "Final download link not found"
        }), 400

    with download_lock:
        if download_status["running"]:
            return jsonify({
                "success": False,
                "error": "Download already running"
            }), 409

        download_status.update(_default_download_status())
        download_status.update({
            "status": "starting",
            "running": True,
            "movie_name": getattr(data, "movie_name", ""),
            "quality": getattr(data, "quality", ""),
            "mode": "Initializing...",
            "message": "Starting turbo download..."
        })

    print()
    print("=" * 60)
    print("START DOWNLOAD REQUEST")
    print("=" * 60)

    thread = Thread(
        target=run_download,
        daemon=True
    )
    thread.start()

    return jsonify({
        "success": True,
        "message": "Download started"
    })


# ============================================================
# CANCEL DOWNLOAD
# ============================================================

@app.route("/cancel_download", methods=["POST"])
def cancel_download():
    with download_lock:
        if not download_status["running"]:
            return jsonify({
                "success": False,
                "error": "No download is running"
            }), 400

        download_status["cancel_requested"] = True
        download_status["status"] = "cancelling"
        download_status["message"] = "Cancelling download..."

    print()
    print("=" * 60)
    print("CANCEL REQUESTED")
    print("=" * 60)

    return jsonify({
        "success": True,
        "message": "Cancel requested"
    })


# ============================================================
# DOWNLOAD STATUS
# ============================================================

@app.route("/download_status")
def get_download_status():
    with download_lock:
        status = download_status.copy()
    return jsonify(status)


@app.route("/status")
def status():
    with download_lock:
        current_status = download_status.copy()
    with data_lock:
        qualities = list(base_data)
    return jsonify({
        "qualities": qualities,
        "download": current_status,
        "environment": "vercel" if IS_VERCEL else "local",
    })


# ============================================================
# DOWNLOADS MANAGER & FILE SERVING
# ============================================================

@app.route("/downloads")
def downloads_page():
    folder, files = _list_downloaded_files()
    with download_lock:
        active_status = download_status.copy()
    return render_template(
        "downloads.html",
        files=files,
        folder=folder,
        active_status=active_status,
        is_vercel=IS_VERCEL,
    )


@app.route("/download_file/<path:filename>")
def download_file(filename):
    folder = get_download_folder()
    safe_name = os.path.basename(filename)
    if not safe_name or safe_name != filename or safe_name.endswith(".part"):
        abort(400)

    full_path = os.path.abspath(os.path.join(folder, safe_name))
    if not full_path.startswith(os.path.abspath(folder) + os.sep) or not os.path.isfile(full_path):
        abort(404)

    return send_from_directory(
        folder,
        safe_name,
        as_attachment=True
    )


@app.route("/delete_file", methods=["POST"])
def delete_file():
    payload = request.get_json(silent=True) or request.form
    filename = (payload.get("filename") or "").strip()
    safe_name = os.path.basename(filename)

    if not safe_name or safe_name != filename or safe_name.endswith(".part"):
        return jsonify({"success": False, "error": "Invalid filename"}), 400

    folder = get_download_folder()
    full_path = os.path.abspath(os.path.join(folder, safe_name))

    if not full_path.startswith(os.path.abspath(folder) + os.sep):
        return jsonify({"success": False, "error": "Invalid file path"}), 400

    if not os.path.isfile(full_path):
        return jsonify({"success": False, "error": "File not found"}), 404

    try:
        os.remove(full_path)
        return jsonify({"success": True})
    except OSError as e:
        return jsonify({"success": False, "error": str(e)}), 500


# ============================================================
# LOCAL DEVELOPMENT
# ============================================================

if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=5000,
        debug=True
    )

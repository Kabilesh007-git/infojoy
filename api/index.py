import base64
import ipaddress
import json
import os
import re
import socket
import sys
import traceback
import zlib
from datetime import datetime, timezone
from threading import Thread, Lock
from urllib.parse import urlparse

import requests
from flask import (
    Flask,
    Response,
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
from downloader import MovieDownloader, get_download_folder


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
app.secret_key = os.getenv("FLASK_SECRET_KEY", "infojoy-cinema-session-secret")
app.config.update(
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=IS_VERCEL,
    SEND_FILE_MAX_AGE_DEFAULT=86400,
)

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


@app.route("/favicon.ico")
def favicon():
    icon_dir = os.path.join(STATIC_DIR, "images")
    if os.path.isfile(os.path.join(icon_dir, "favicon.svg")):
        return send_from_directory(icon_dir, "favicon.svg", mimetype="image/svg+xml")
    return "", 204


SITE_URL = os.getenv("INFOJOY_SITE_URL", "https://infojoy.vercel.app").rstrip("/")
GOOGLE_SITE_VERIFICATION = os.getenv("GOOGLE_SITE_VERIFICATION", "").strip()
PROXY_MAX_CHUNK_BYTES = 3 * 1024 * 1024  # 3 MB cap to stay safely under Vercel 4.5 MB payload limit


@app.context_processor
def inject_seo_globals():
    return {
        "site_url": SITE_URL,
        "google_site_verification": GOOGLE_SITE_VERIFICATION,
    }


def _is_safe_proxy_url(url: str) -> bool:
    """Block non-HTTP(S) schemes and private/loopback/metadata hosts."""
    if not url:
        return False
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        return False
    blocked_names = {
        "localhost",
        "metadata.google.internal",
        "metadata.goog",
        "169.254.169.254",
    }
    if hostname in blocked_names or hostname.endswith(".local"):
        return False
    try:
        ip = ipaddress.ip_address(hostname)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return False
    except ValueError:
        try:
            resolved = socket.getaddrinfo(hostname, None, proto=socket.IPPROTO_TCP)
            for _, _, _, _, sockaddr in resolved:
                ip = ipaddress.ip_address(sockaddr[0])
                if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                    return False
        except OSError:
            return False
    return True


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
        "Connection": "close",
    }
    if parsed.scheme and parsed.netloc:
        headers["Referer"] = f"{parsed.scheme}://{parsed.netloc}/"
    if range_header:
        headers["Range"] = range_header
    return headers


@app.route("/google270a3b9c6e96d6b4.html")
def google_verification():
    public_dir = os.path.join(BASE_DIR, "public")
    if os.path.isfile(os.path.join(public_dir, "google270a3b9c6e96d6b4.html")):
        return send_from_directory(public_dir, "google270a3b9c6e96d6b4.html")
    return send_from_directory(BASE_DIR, "google270a3b9c6e96d6b4.html")


@app.route("/robots.txt")
def robots_txt():
    lines = [
        "User-agent: *",
        "Allow: /",
        "Allow: /features",
        "Allow: /about",
        "Disallow: /downdload",
        "Disallow: /select_quality",
        "Disallow: /movie_details",
        "Disallow: /start_download",
        "Disallow: /cancel_download",
        "Disallow: /download_status",
        "Disallow: /status",
        "Disallow: /download_file/",
        "Disallow: /delete_file",
        "Disallow: /web_stream_chunk",
        "Disallow: /health",
        "Disallow: /downloads",
        "",
        f"Sitemap: {SITE_URL}/sitemap.xml",
    ]
    return Response("\n".join(lines) + "\n", mimetype="text/plain; charset=utf-8")


@app.route("/sitemap.xml")
def sitemap_xml():
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    pages = [
        (f"{SITE_URL}/", "daily", "1.0"),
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
            f"    <loc>{loc}</loc>",
            f"    <lastmod>{today}</lastmod>",
            f"    <changefreq>{changefreq}</changefreq>",
            f"    <priority>{priority}</priority>",
            "  </url>",
        ])
    xml_parts.append("</urlset>")
    return Response("\n".join(xml_parts) + "\n", mimetype="application/xml; charset=utf-8")


@app.route("/web_stream_chunk")
def web_stream_chunk():
    """Signed same-origin HTTP Range chunk proxy to bypass third-party CORS on web downloads."""
    token = request.args.get("t", "").strip()
    token_data = _decode_state(token) if token else None
    if not token_data or not token_data.get("l"):
        return jsonify({"ok": False, "error": "Invalid or expired download session."}), 403

    target_url = str(token_data["l"]).strip()
    if not _is_safe_proxy_url(target_url):
        return jsonify({"ok": False, "error": "Unsupported media host."}), 403

    probe = request.args.get("probe") == "1"
    if probe:
        try:
            with requests.get(
                target_url,
                headers=_proxy_headers(target_url, "bytes=0-0"),
                stream=True,
                timeout=(8, 12),
                allow_redirects=True,
            ) as resp:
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
        except requests.RequestException as e:
            return jsonify({"ok": False, "error": f"Upstream media server unreachable: {e}"}), 502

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

    try:
        upstream = requests.get(
            target_url,
            headers=_proxy_headers(target_url, f"bytes={start}-{end}"),
            stream=True,
            timeout=(10, 45),
            allow_redirects=True,
        )
    except requests.RequestException as e:
        return jsonify({"ok": False, "error": f"Media stream error: {e}"}), 502

    if upstream.status_code not in (200, 206):
        status_code = upstream.status_code
        upstream.close()
        return jsonify({"ok": False, "error": f"Media server returned HTTP {status_code}"}), 502

    content_type = (upstream.headers.get("Content-Type") or "video/mp4").strip()
    if "text/html" in content_type.lower():
        upstream.close()
        return jsonify({"ok": False, "error": "Media server returned HTML instead of video."}), 502

    chunks = []
    bytes_read = 0
    max_len = end - start + 1
    try:
        for chunk in upstream.iter_content(chunk_size=128 * 1024):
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


# ============================================================
# HOME & PUBLIC SEO PAGES
# ============================================================

@app.route("/")
def home():
    flashed = get_flashed_messages()
    msg = flashed[0] if flashed else request.args.get("error", "")
    return render_template("index.html", message=msg, is_vercel=IS_VERCEL)


@app.route("/features")
def features():
    return render_template("features.html", is_vercel=IS_VERCEL)


@app.route("/about")
def about():
    return render_template("about.html", is_vercel=IS_VERCEL)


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

    details_token = ""
    if token_data and token_data.get("l"):
        details_token = token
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
        details_token = _serialize_details(
            movie=movie_title,
            quality=quality,
            poster=poster,
            bg_poster=bg_poster,
            details=details,
            final_link=final_link,
        )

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
        details_token=details_token,
        download_status=status_snapshot,
        is_vercel=IS_VERCEL,
    )


# ============================================================
# RUN DOWNLOAD (Localhost / dedicated server only)
# ============================================================

def run_download(target_data=None):
    try:
        print()
        print("=" * 60)
        print("DOWNLOAD STARTED")
        print("=" * 60)

        data = target_data
        if data is None:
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

    payload = request.get_json(silent=True) or request.form or {}
    details_token = str(payload.get("details_token") or "").strip()

    with data_lock:
        data = current_data

    if (data is None or not getattr(data, "f_link", None)) and details_token:
        token_data = _decode_state(details_token)
        if token_data and token_data.get("l"):
            restored = rg(token_data.get("m") or "movie", token_data.get("q") or "")
            restored.details = token_data.get("d") or {}
            restored.f_link = token_data.get("l")
            restored.poster = token_data.get("p")
            restored.bg_poster = token_data.get("b")
            data = restored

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
        args=(data,),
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
        debug=True,
        threaded=True,
    )

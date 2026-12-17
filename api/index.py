import os
import sys
import traceback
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
# FLASK APP
# ============================================================

app = Flask(
    __name__,
    template_folder=os.path.join(BASE_DIR, "templates"),
    static_folder=os.path.join(BASE_DIR, "static")
)
app.secret_key = os.getenv("FLASK_SECRET_KEY", "infojoy-cinema-session-secret")


# ============================================================
# GLOBAL DATA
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
    folder = get_download_folder()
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
# HOME
# ============================================================

@app.route("/")
def home():
    flashed = get_flashed_messages()
    msg = flashed[0] if flashed else request.args.get("error", "")
    return render_template("index.html", message=msg)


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
        thread = Thread(
            target=downdload_process,
            args=(movie,),
            daemon=True
        )
        thread.start()
        thread.join()
    except Exception:
        flash(f'Processing failed for "{movie}". Please try again.')
        return redirect(url_for("home"))

    with data_lock:
        data = current_data
        counts = list(base_data)

    if data is None or not counts:
        flash(f'Movie "{movie}" was not found or processing failed. Please try another title.')
        return redirect(url_for("home"))

    print("AVAILABLE QUALITIES:", counts)
    print("=" * 60)

    return render_template(
        "index1.html",
        movie=movie,
        counts=counts
    )


# ============================================================
# SELECT QUALITY
# ============================================================

@app.route("/select_quality", methods=["POST"])
def select_quality():
    global current_data

    movie = request.form.get("movie", "").strip()
    quality = request.form.get("quality", "").strip()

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

    with data_lock:
        data = current_data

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

    return jsonify({
        "success": True,
        "movie": movie,
        "quality": quality,
        "poster": poster,
        "bg_poster": bg_poster,
        "details": details,
        "link": final_link,
        "next": "/movie_details"
    })


# ============================================================
# MOVIE DETAILS
# ============================================================

@app.route("/movie_details")
def movie_details():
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
        download_status=status_snapshot
    )


# ============================================================
# RUN DOWNLOAD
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
        "download": current_status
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
        active_status=active_status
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

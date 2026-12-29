"""Production WSGI entry point for INFOJOY.

Usage:
    Linux/macOS (Gunicorn — single-process multi-threaded keeps local job state shared):
        gunicorn -w 1 --threads 64 -b 0.0.0.0:5050 --timeout 60 wsgi:app

    Windows (Waitress):
        waitress-serve --host=0.0.0.0 --port=5050 --threads=64 --connection-limit=256 wsgi:app

    Local CLI:
        python wsgi.py
"""

import os

from api.index import app

__all__ = ["app"]


if __name__ == "__main__":
    host = os.getenv("INFOJOY_HOST", "127.0.0.1")
    port = int(os.getenv("INFOJOY_PORT", "5050"))
    if os.getenv("INFOJOY_USE_WAITRESS", "1") == "1":
        from waitress import serve

        serve(app, host=host, port=port, threads=64, connection_limit=256)
    else:
        app.run(host=host, port=port, debug=False, use_reloader=False)

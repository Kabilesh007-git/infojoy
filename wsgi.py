"""Production WSGI entry point for INFOJOY.

Usage:
    Linux/macOS (Gunicorn — single-process multi-threaded keeps local job state shared):
        gunicorn -w 1 --threads 64 -b 0.0.0.0:5000 --timeout 60 wsgi:app

    Windows (Waitress):
        waitress-serve --host=0.0.0.0 --port=5000 --threads=64 --connection-limit=256 wsgi:app
"""

from api.index import app

__all__ = ["app"]

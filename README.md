# INFOJOY

High-speed movie discovery and download web app built with Flask, `aiohttp`, BeautifulSoup (`lxml`), and an adaptive multi-stream HTTP byte-range downloader.

## Key Features & Performance

- **Two-wave async discovery (`dow_process.py`)**: Checks recent releases first, streams pages with early `<title>` abort, cancels remaining requests shortly after the first verified hit, and caches results with a thread-safe TTL cache.
- **Parallel metadata & artwork (`extract.py`, `processing_unit.py`)**: Runs TMDB search in parallel with source discovery, reuses prefetched cards, parses HTML with `lxml`, and shares thread-local HTTP keep-alive sessions with short TTL caches.
- **Adaptive 16-stream turbo downloader (`downloader.py`)**: Uses thread-local tuned sockets (`TCP_NODELAY`, 1 MB `SO_RCVBUF`), contiguous initial byte ranges with dynamic work-stealing (eliminates slow tails), 1 MB chunks, 2 MB buffered writes, single-trip `Range: bytes=0-0` probing, and safe fallback if a server ignores `Range` headers.
- **Vercel serverless ready (`vercel.json`, `public/`, `api/index.py`)**: Stateless signed tokens carry movie state across invocations, static assets are served from Vercel's Edge CDN (`public/static/`), and web downloads auto-probe via `/probe_link` to choose parallel disk streaming (up to 6 Range streams) or instant native browser download when CORS is blocked.

## Local Development

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python api\index.py
```

Open `http://127.0.0.1:5000`.

## Deploy to Vercel

1. Push the repository to GitHub (or deploy directly with the Vercel CLI).
2. In Vercel, import the project (no custom build command needed).
3. Add environment variable:
   - `FLASK_SECRET_KEY` — any long random string (used to sign stateless tokens and session cookies).
4. Deploy with:

```powershell
npm i -g vercel
vercel --prod
```

## Environment Variables

See [`.env.example`](.env.example).

| Variable | Default | Purpose |
| --- | --- | --- |
| `FLASK_SECRET_KEY` | dev fallback | Signs stateless movie tokens & Flask session cookies |
| `INFOJOY_DOWNLOAD_WORKERS` | `16` | Parallel streams for local `MovieDownloader` (1–32) |
| `INFOJOY_DOWNLOAD_DIR` | `~/Downloads/Infojoy` | Custom local download folder |

> Note: On Vercel serverless functions, files are not saved to server disk. Use the **Start Web Download** or **Direct Link** buttons to save directly to your device.

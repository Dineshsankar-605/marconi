# Tech Stack

- **Language:** Python 3.10+ (`int | None`, `dict[str, ...]` type syntax) for backend; vanilla HTML5 / CSS3 / ES2022 JS for `static/` (no Node/npm build step required).
- **Dependencies:** Runtime packages in `requirements.txt`; test packages (`pytest`, `hypothesis`) in `requirements-dev.txt`. No `textual`, `textual-serve`, or `rich`.
- **OS & Hosting:** Developed on Windows (PowerShell). Deployed on **Render Free Tier** via Docker (`0.0.0.0:$PORT`, ephemeral filesystem auto-seeded on startup).

## Libraries
| Package | Import | Used in |
|---|---|---|
| `cryptography` | `cryptography.x509`, `hazmat` | Self-signed ECDSA P-256 TLS cert generation (`server.py`) |
| `ddgs` | `from ddgs import DDGS` | Web search retrieval (`server.py`) |
| `google-genai` | `from google import genai` | Gemini Gemtext summarization (`server.py`) |
| `fastapi` | `from fastapi import FastAPI` | HTTP API, SSE streaming, static file serving (`web_app.py`) |
| `uvicorn` | `uvicorn` | ASGI server (`web_app.py`) |
| `httpx` | `import httpx` | Async live HTTPS fetching for the 2G comparison race (`web_app.py`) |
| `python-dotenv` | `from dotenv import load_dotenv` | Loads a local `.env` (if present) at `web_app.py` startup; never used in Docker (`.env` is not copied) |

Standard library covers the rest: `socket`, `ssl`, `threading`, `asyncio`, `sqlite3` (with FTS5), `urllib.parse`, `time`, `re`, and `json`.

## Protocol details (Gemini Protocol)
- **Transport:** Mandatory TLS 1.3 (`minimum_version = TLSv1_3`) with SNI, TCP port **1965**. Server binds `0.0.0.0`; local FastAPI bridge connects to `127.0.0.1:1965` with `server_hostname="localhost"`, trusting `cert.pem` as its CA file (standard TOFU model for external Gemini clients like Lagrange/Amfora).
- **Certs:** Server auto-generates an ECDSA P-256 `cert.pem`/`key.pem` if either is missing. Never print or commit `key.pem`.
- **Request format:** Single UTF-8 CRLF-terminated absolute URL (`<URL>\r\n`), **max 1024 bytes**, no U+FEFF BOM, spaces percent-encoded as `%20`. Connections close after a single request/response transaction.
- **Response format:** `<2-digit-status><SPACE><META>\r\n` (`META` max 1024 bytes UTF-8), followed by response body **only** on `2x` status codes, then immediate socket close.
- **Status codes:**
  - `10 Enter search query\r\n` — returned when `/search` is requested without a query string.
  - `20 text/gemini; charset=utf-8\r\n` — successful Gemtext capsule or search answer.
  - `20 text/plain; charset=utf-8\r\n` — health check (`/ping` -> `PONG`).
  - `40 <reason>\r\n` — temporary server/backend failure.
  - `44 <seconds>\r\n` — slow down / upstream rate limit when no fallback is available.
  - `51 Not found\r\n` — unknown route.
  - `59 Bad request\r\n` — request > 1024 bytes, missing CRLF, wrong scheme, or malformed URL.
- **Routes:**
  - `gemini://localhost/` — root home capsule with links to search and showcase topics.
  - `gemini://localhost/topics` — menu of preloaded showcase entries (`=> gemini://localhost/search?...`).
  - `gemini://localhost/ping` — returns `20 text/plain; charset=utf-8\r\nPONG`.
  - `gemini://localhost/search` (no query) — returns `10 Enter search query\r\n`.
  - `gemini://localhost/search?<percent-encoded-query>` — returns cached or synthesized Gemtext answer.
- **Gemtext (`text/gemini`) rules:** Only valid Gemtext line types (`#`/`##`/`###` headings, `* ` flat bullets, `> ` quotes, `=> <url> [label]` links, plain text paragraphs, and ` ``` ` preformatted blocks). No inline HTML, Markdown bold/italic (`**`), or scripts.

## Configuration
- `GEMINI_API_KEY` is read from the environment at runtime only. Never hard-code it or bake it into the `Dockerfile` (`ENV`/`ARG`).
- `PORT` defaults to `8000` locally and is injected automatically by Render in production.
- Gemini models are tried in this exact order in `fetch_web_and_summarize`: `gemini-3.5-flash-lite`, `gemini-3.8-flash`, `gemini-3.6-flash`. These are the current production API model IDs. **Do not change, rename, reorder, or "correct" them**, even if they look unfamiliar.

## Common commands
```powershell
pip install -r requirements.txt
pip install -r requirements-dev.txt   # adds pytest + hypothesis

$env:GEMINI_API_KEY="..."           # Required for live AI answers
uvicorn web_app:app --reload --port 8000   # Local dev: seeds DB, starts Gemini server (:1965), serves web UI
python -m pytest                    # Protocol, cache, and Hypothesis tests (isolated temp DBs)
python benchmark.py --https         # Byte table for README (--https needs network)

python seed_cache.py                # Rebuild offline_cache.db with curated Gemtext seed packs
python server.py                    # Run TLS Gemini protocol server alone on :1965 (Ctrl+C to stop)
docker build -t gemini-2g-search .; docker run --rm -p 8000:8000 -e PORT=8000 -e GEMINI_API_KEY gemini-2g-search
```

## Testing rules
- Tests must never touch the real `offline_cache.db`. Use `fresh_db()` / `readonly_db` fixtures in `tests/conftest.py`.
- In Hypothesis `@given` tests, never use function-scoped fixtures (`tmp_path`, `monkeypatch`); use `fresh_db()`.
- No live network calls in tests (mock DDGS, Gemini, and HTTPS fetches).
- If a protocol or cache-integrity test fails, fix the implementation—do not weaken the test.

## UI/UX & coding conventions
- **Carbon & Industrial Amber UI:** Dark matte palette only: canvas `#0C0A09`, cards/inputs `#1C1917`, 1px borders `#292524`, primary text `#FAFAF9`, muted text `#A8A29E`. Amber `#F59E0B` for accents, focus rings, the active link profile, the primary button, and the in-flight Gemini bar. Emerald `#10B981` only for a Gemini win, cache hits (`seed_pack`/`cache_hit` badges), and `% data saved`. Red `#EF4444` only for the in-flight HTTPS bar and HTTPS timeouts/no-carrier/fetch failures. No phosphor green, CRT scanlines, glow, or retro terminal borders. System sans-serif (`Inter`, system-ui) for prose; monospace only for telemetry (bytes, timers, TTFB, rates) and the Raw Gemini Wire view.
- **SQL safety:** Only `cache.py` issues SQL. Always use parameterized SQL (`?` placeholders) through `cache._connect()`, which commits or rolls back and always closes the connection (`with sqlite3.connect(...)` alone does not close).
- **Streaming SSE:** Use `text/event-stream` with `Cache-Control: no-cache` and `X-Accel-Buffering: no` headers so Render's reverse proxy flushes chunks immediately.
- **Server logging:** Keep step-tagged logs (`[*]`, `[1/3]`...) with `flush=True`.
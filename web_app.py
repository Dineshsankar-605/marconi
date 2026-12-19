"""FastAPI bridge for the Gemini 2G search engine.

On startup it seeds the cache, starts (or reuses) the TLS 1.3 Gemini server on
:1965, and serves the static UI plus three endpoints:

* ``GET /api/health``  server status, AI availability, showcase entries
* ``GET /api/search``  one real Gemini protocol request, returned as JSON
* ``GET /api/race``    SSE race: real HTTPS fetch vs real Gemini fetch, both
                       passed through the same token-bucket + RTT link simulator

Run locally with ``uvicorn web_app:app --port 8000`` or ``python web_app.py``.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
import ssl
import subprocess
import sys
import time
import unicodedata
import zlib
from collections import deque
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import AsyncIterator, Awaitable, Callable
from urllib.parse import quote, quote_plus, unquote, urljoin, urlsplit

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask

import cache
import seed_cache
from server import CERT_FILE, GEMTEXT_MIME, assemble_answer
from server import PORT as GEMINI_PORT

ROOT = Path(__file__).resolve().parent
STATIC_DIR = ROOT / "static"
GEMINI_HOST = "127.0.0.1"
SNI_HOST = "localhost"
READY_TIMEOUT_SEC = 20
READY_POLL_SEC = 0.2
SUPERVISE_INTERVAL_SEC = 5
MAX_RESTARTS_PER_MIN = 5
STOP_TIMEOUT_SEC = 5
PING_TIMEOUT_SEC = 2
RACE_TIMEOUT_SEC = 30
MAX_CONCURRENT_RACES = 4
MAX_HTTPS_BYTES = 2 * 1024 * 1024  # cap on compressed wire bytes (headers + body)
MAX_HTTPS_REDIRECTS = 5
HTML_PREVIEW_BYTES = 450  # UTF-8 bytes of decoded HTML shown as inert text in the UI
MAX_DECOMPRESSED_BYTES = 8 * 1024 * 1024  # stop inflating (and counting) past this
INFLATE_STEP = 64 * 1024
# The race only ever talks to these registrable domains (and their subdomains).
ALLOWED_HTTPS_DOMAINS = ("wikipedia.org", "duckduckgo.com")
MAX_CONCURRENT_SEARCHES = 8
# Per-IP sliding windows, applied on top of the global concurrency caps.
RATE_WINDOW_SEC = 60.0
SEARCH_RATE_LIMIT = 15
RACE_RATE_LIMIT = 6
MAX_TRACKED_IPS = 10_000  # bounds limiter memory under spoofed X-Forwarded-For floods
GEMINI_READ_TIMEOUT_SEC = 60  # covers DDGS (5 s) + 3 models x 15 s
GEMINI_CONNECT_TIMEOUT_SEC = 10
MAX_QUERY_CHARS = 300
PROGRESS_INTERVAL_SEC = 0.1
UNTHROTTLED_CHUNK = 4096
SEARCH_URL_PREFIX = "gemini://localhost/search?"
# Wikimedia's User-Agent policy asks automated clients to include contact details.
HTTPS_USER_AGENT = "Gemini2GSearch/1.0 (https://github.com/Dineshsankar-605/marconi)"

SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
SECURITY_HEADERS = {
    "content-security-policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'; "
        "object-src 'none'"
    ),
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "no-referrer",
    "cross-origin-opener-policy": "same-origin",
}


def _log(message: str) -> None:
    print(message, flush=True)


def load_local_env(path: Path = ROOT / ".env") -> bool:
    """Load a local .env file if python-dotenv and the file exist. Real env vars win.

    Values are never logged. The Docker image does not contain .env (see .dockerignore).
    """
    try:
        from dotenv import load_dotenv
    except ImportError:
        return False
    if not path.is_file():
        return False
    return bool(load_dotenv(path, override=False))


# ---------------------------------------------------------------------------
# Link simulator
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class LinkProfile:
    id: str
    label: str
    rate_bps: int | None  # None = unthrottled, 0 = offline
    rtt_ms: int

    def as_dict(self) -> dict:
        return {"id": self.id, "label": self.label, "rate_bps": self.rate_bps, "rtt_ms": self.rtt_ms}


PROFILES: dict[str, LinkProfile] = {
    p.id: p
    for p in (
        LinkProfile("wifi", "Wi-Fi", None, 0),
        LinkProfile("gprs_40k", "40k 2G", 40_000, 500),
        LinkProfile("gsm_9k6", "9.6k", 9_600, 700),
        LinkProfile("ultra_2k4", "2.4k", 2_400, 1_000),
        LinkProfile("offline", "Offline", 0, 0),
    )
}

Clock = Callable[[], float]
Sleep = Callable[[float], Awaitable[None]]


class TokenBucket:
    """Async token bucket. Starts full; refills at ``rate`` bytes/s up to ``capacity``."""

    def __init__(self, rate_bytes_per_sec: float, capacity: float,
                 clock: Clock = time.monotonic, sleep: Sleep = asyncio.sleep):
        if rate_bytes_per_sec <= 0 or capacity < 1:
            raise ValueError("rate and capacity must be positive")
        self.rate = float(rate_bytes_per_sec)
        self.capacity = float(capacity)
        self._clock = clock
        self._sleep = sleep
        self.tokens = self.capacity
        self._last = clock()

    def _refill(self) -> None:
        now = self._clock()
        self.tokens = min(self.capacity, self.tokens + max(0.0, now - self._last) * self.rate)
        self._last = now

    async def consume(self, n: int) -> None:
        remaining = int(n)
        max_piece = max(1, int(self.capacity))
        while remaining > 0:
            piece = min(remaining, max_piece)
            self._refill()
            while self.tokens + 1e-9 < piece:
                await self._sleep((piece - self.tokens) / self.rate)
                self._refill()
            self.tokens -= piece
            remaining -= piece


class LinkSimulator:
    """Per-side link: RTT charges plus a token bucket on received bytes.

    Delays are added on top of real I/O. When the real transfer is slower than the
    profile, tokens accumulate (up to capacity) and no extra delay is added.
    """

    def __init__(self, profile: LinkProfile, *, clock: Clock = time.monotonic,
                 sleep: Sleep = asyncio.sleep):
        if profile.rate_bps == 0:
            raise ValueError("the Offline profile has no link")
        self.profile = profile
        self._sleep = sleep
        self._first_byte_charged = False
        self.rtt_sec = profile.rtt_ms / 1000.0
        if profile.rate_bps is None:
            self.bucket: TokenBucket | None = None
            self.chunk_size = UNTHROTTLED_CHUNK
        else:
            rate = profile.rate_bps / 8.0
            capacity = max(128.0, rate * 0.1)
            self.bucket = TokenBucket(rate, capacity, clock, sleep)
            self.chunk_size = int(capacity)

    async def _charge_rtt(self, count: int) -> None:
        if self.bucket is not None and self.rtt_sec > 0 and count > 0:
            await self._sleep(self.rtt_sec * count)

    async def handshake(self) -> None:
        await self._charge_rtt(2)  # TCP + TLS 1.3

    async def first_byte(self) -> None:
        if not self._first_byte_charged:
            self._first_byte_charged = True
            await self._charge_rtt(1)

    async def redirect(self, same_host: bool) -> None:
        await self._charge_rtt(1 if same_host else 3)

    async def receive(self, n: int) -> None:
        await self.first_byte()
        if self.bucket is not None and n > 0:
            await self.bucket.consume(n)


# ---------------------------------------------------------------------------
# Bridge client (real Gemini protocol over TLS 1.3)
# ---------------------------------------------------------------------------

class GeminiProtocolError(Exception):
    pass


class GeminiUnavailable(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass
class GeminiResult:
    status: int
    meta: str
    body: bytes
    raw: bytes
    tls_version: str
    ttfb_ms: float | None
    elapsed_ms: float


_HEADER_RE = re.compile(rb"^(\d\d) ([^\r\n]*)\r\n")


def gemini_client_context() -> ssl.SSLContext:
    """TLS 1.3 client context trusting only cert.pem. Built per request."""
    context = ssl.create_default_context(cafile=CERT_FILE)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    return context


def build_search_url(query: str) -> str:
    url = SEARCH_URL_PREFIX + quote(query, safe="")
    if len(url.encode("utf-8")) > 1024:
        raise ValueError("search URL over 1024 bytes")
    return url


def parse_response(raw: bytes) -> tuple[int, str, bytes]:
    m = _HEADER_RE.match(raw)
    if not m:
        raise GeminiProtocolError("missing or malformed response header")
    try:
        meta = m.group(2).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise GeminiProtocolError("response header is not UTF-8") from exc
    return int(m.group(1)), meta, raw[m.end():]


async def gemini_fetch(
    url: str,
    *,
    link: LinkSimulator | None = None,
    on_bytes: Callable[[int], Awaitable[None]] | None = None,
    on_phase: Callable[[str], Awaitable[None]] | None = None,
) -> GeminiResult:
    t0 = time.monotonic()
    if on_phase:
        await on_phase("handshake")
    if link:
        await link.handshake()
    try:
        context = gemini_client_context()
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(GEMINI_HOST, GEMINI_PORT, ssl=context, server_hostname=SNI_HOST),
            GEMINI_CONNECT_TIMEOUT_SEC,
        )
    except ssl.SSLCertVerificationError as exc:
        raise GeminiUnavailable("tls_verify_failed") from exc
    except (OSError, ssl.SSLError, asyncio.TimeoutError) as exc:
        raise GeminiUnavailable("server_unavailable") from exc

    raw = bytearray()
    ttfb_ms: float | None = None
    try:
        ssl_object = writer.get_extra_info("ssl_object")
        tls_version = ssl_object.version() if ssl_object else ""
        writer.write(url.encode("utf-8") + b"\r\n")
        await writer.drain()
        if on_phase:
            await on_phase("waiting")
        chunk = link.chunk_size if link else UNTHROTTLED_CHUNK
        while True:
            try:
                data = await asyncio.wait_for(reader.read(chunk), GEMINI_READ_TIMEOUT_SEC)
            except (ssl.SSLError, ConnectionResetError, asyncio.IncompleteReadError):
                if raw:
                    break  # EOF without close_notify after a complete response
                raise
            if not data:
                break
            if link:
                await link.receive(len(data))
            if ttfb_ms is None:
                ttfb_ms = round((time.monotonic() - t0) * 1000, 1)
                if on_phase:
                    await on_phase("receiving")
            raw += data
            if on_bytes:
                await on_bytes(len(raw))
    except (ConnectionError, ssl.SSLError) as exc:
        raise GeminiUnavailable("server_unavailable") from exc
    finally:
        writer.close()
        try:
            await asyncio.wait_for(writer.wait_closed(), 2)
        except Exception:
            pass

    status, meta, body = parse_response(bytes(raw))
    return GeminiResult(status, meta, body, bytes(raw), tls_version, ttfb_ms,
                        round((time.monotonic() - t0) * 1000, 1))


async def ping_gemini(timeout: float = PING_TIMEOUT_SEC) -> GeminiResult | None:
    try:
        result = await asyncio.wait_for(gemini_fetch("gemini://localhost/ping"), timeout)
    except Exception:
        return None
    return result if result.status == 20 and result.body == b"PONG" else None


# ---------------------------------------------------------------------------
# Server supervisor
# ---------------------------------------------------------------------------

class ServerSupervisor:
    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None
        self.owned = False
        self.ready = False
        self._restarts: deque[float] = deque()
        self._task: asyncio.Task | None = None
        self._budget_warned = False

    def _spawn(self) -> None:
        kwargs: dict = {}
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        # stdout/stderr are inherited so Render shows server logs (D7). stdin is a pipe
        # we never write to: if this process dies (even by SIGKILL) the child reads EOF
        # and exits (--exit-with-parent), so no orphan keeps holding :1965.
        self.proc = subprocess.Popen(
            [sys.executable, str(ROOT / "server.py"), "--exit-with-parent"],
            cwd=ROOT, stdin=subprocess.PIPE, **kwargs
        )
        self.owned = True
        _log(f"[*] Started Gemini server (pid {self.proc.pid}).")

    async def wait_ready(self, timeout: float = READY_TIMEOUT_SEC) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.proc is not None and self.proc.poll() is not None:
                return False
            if Path(CERT_FILE).exists() and await ping_gemini():
                return True
            await asyncio.sleep(READY_POLL_SEC)
        return False

    async def start(self) -> None:
        if await ping_gemini():
            self.owned = False
            self.ready = True
            _log(f"[*] Reusing the Gemini server already running on :{GEMINI_PORT}.")
            return
        self._spawn()
        self.ready = await self.wait_ready()
        if self.ready:
            _log(f"[*] Gemini server ready on :{GEMINI_PORT}.")
        else:
            _log("[!] Gemini server not ready; running in degraded mode.")
        self._task = asyncio.create_task(self._supervise())

    async def _supervise(self) -> None:
        while True:
            await asyncio.sleep(SUPERVISE_INTERVAL_SEC)
            if not self.owned or self.proc is None or self.proc.poll() is None:
                continue
            now = time.monotonic()
            while self._restarts and now - self._restarts[0] > 60:
                self._restarts.popleft()
            if len(self._restarts) >= MAX_RESTARTS_PER_MIN:
                if not self._budget_warned:
                    _log("[!] Gemini server restart budget exhausted; waiting.")
                    self._budget_warned = True
                continue
            self._budget_warned = False
            self._restarts.append(now)
            _log(f"[!] Gemini server exited (code {self.proc.returncode}); restarting.")
            self._close_stdin()
            self._spawn()
            self.ready = await self.wait_ready()

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        if not self.owned or self.proc is None:
            return
        if self.proc.poll() is not None:
            self._close_stdin()
            return
        self.proc.terminate()
        try:
            await asyncio.to_thread(self.proc.wait, STOP_TIMEOUT_SEC)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            await asyncio.to_thread(self.proc.wait)
        self._close_stdin()
        _log("[*] Gemini server stopped.")

    def _close_stdin(self) -> None:
        if self.proc is not None and self.proc.stdin is not None:
            try:
                self.proc.stdin.close()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# App, lifespan, middleware
# ---------------------------------------------------------------------------

def _new_http_client(transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        http2=False,
        follow_redirects=False,
        timeout=httpx.Timeout(10.0),
        headers={"User-Agent": HTTPS_USER_AGENT, "Accept-Encoding": "gzip, deflate"},
        transport=transport,
    )


def _prepare_cache() -> int:
    cache.init_cache()
    return seed_cache.ensure_seeded()


@asynccontextmanager
async def lifespan(app: FastAPI):
    load_local_env()
    inserted = await asyncio.to_thread(_prepare_cache)
    _log(f"[*] Cache ready ({cache.count_seed_packs()} seed packs, {inserted} inserted).")
    supervisor = ServerSupervisor()
    app.state.supervisor = supervisor
    app.state.http = _new_http_client()
    await supervisor.start()
    try:
        yield
    finally:
        await app.state.http.aclose()
        await supervisor.stop()


class SecurityHeadersMiddleware:
    """Pure ASGI middleware (keeps SSE streaming and disconnect handling intact)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = [(k, v) for k, v in message.get("headers", [])
                           if k.decode("latin-1").lower() not in SECURITY_HEADERS]
                headers += [(k.encode("latin-1"), v.encode("latin-1")) for k, v in SECURITY_HEADERS.items()]
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)


app = FastAPI(title="Gemini 2G Search", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(SecurityHeadersMiddleware)


def _http_client(request: Request) -> httpx.AsyncClient:
    client = getattr(request.app.state, "http", None)
    if client is None:
        client = request.app.state.http = _new_http_client()
    return client


class SlidingWindowLimiter:
    """In-memory per-key sliding-window limiter (one process, no external store).

    ``allow(key)`` records a hit and returns True if ``key`` has had fewer than
    ``limit`` hits in the last ``window`` seconds. Rejected requests are not recorded,
    so a client that backs off regains access as its old hits leave the window.
    """

    def __init__(self, limit: int, window: float, clock: Clock = time.monotonic,
                 max_keys: int = MAX_TRACKED_IPS):
        self.limit = limit
        self.window = window
        self.max_keys = max_keys
        self._clock = clock
        self._hits: dict[str, deque[float]] = {}

    def reset(self) -> None:
        self._hits.clear()

    def _evict(self, now: float) -> None:
        for key in [k for k, q in self._hits.items() if not q or now - q[-1] >= self.window]:
            del self._hits[key]
        while len(self._hits) >= self.max_keys:  # still full: drop the oldest-tracked key
            del self._hits[next(iter(self._hits))]

    def allow(self, key: str) -> bool:
        now = self._clock()
        hits = self._hits.get(key)
        if hits is None:
            if len(self._hits) >= self.max_keys:
                self._evict(now)
            hits = self._hits[key] = deque()
        while hits and now - hits[0] >= self.window:
            hits.popleft()
        if len(hits) >= self.limit:
            return False
        hits.append(now)
        return True

    def retry_after(self, key: str) -> int:
        hits = self._hits.get(key)
        if not hits:
            return 1
        return max(1, int(self.window - (self._clock() - hits[0])) + 1)


RATE_LIMITERS: dict[str, SlidingWindowLimiter] = {
    "search": SlidingWindowLimiter(SEARCH_RATE_LIMIT, RATE_WINDOW_SEC),
    "race": SlidingWindowLimiter(RACE_RATE_LIMIT, RATE_WINDOW_SEC),
}


def reset_rate_limits() -> None:
    """Clear every per-IP window (used by the test suite between tests)."""
    for limiter in RATE_LIMITERS.values():
        limiter.reset()


def client_ip(request: Request) -> str:
    """First X-Forwarded-For entry if it is a valid IP, else the socket peer address."""
    forwarded = request.headers.get("x-forwarded-for", "")
    first = forwarded.split(",", 1)[0].strip()
    if first:
        try:
            return str(ipaddress.ip_address(first))  # canonical form; junk is ignored
        except ValueError:
            pass
    return request.client.host if request.client else "unknown"


def _rate_limited(request: Request, name: str) -> JSONResponse | None:
    limiter = RATE_LIMITERS[name]
    ip = client_ip(request)
    if limiter.allow(ip):
        return None
    return JSONResponse({"error": "rate_limited", "limit": limiter.limit, "window_sec": int(limiter.window)},
                        status_code=429, headers={"Retry-After": str(limiter.retry_after(ip))})


def _netloc(value: str) -> str | None:
    try:
        parts = urlsplit(value.strip())
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None  # includes Origin: null (sandboxed iframes, file://)
    return parts.netloc.lower()


def _cross_origin(request: Request) -> JSONResponse | None:
    """403 if a present Origin or Referer names a different host than the Host header.

    Requests carrying neither header (curl, CLI tools, the test client) are allowed.
    Every header that is present must match.
    """
    present = [request.headers[h] for h in ("origin", "referer") if h in request.headers]
    if not present:
        return None
    host = request.headers.get("host", "").strip().lower()
    if host and all(_netloc(value) == host for value in present):
        return None
    return JSONResponse({"error": "cross_origin_forbidden"}, status_code=403)


def _guard(request: Request, name: str) -> JSONResponse | None:
    return _cross_origin(request) or _rate_limited(request, name)


def _validate_query(q: str | None) -> tuple[str | None, str | None]:
    """Return (query, error)."""
    query = (q or "").strip()
    if not query:
        return None, "query is required"
    if len(query) > MAX_QUERY_CHARS:
        return None, f"query is longer than {MAX_QUERY_CHARS} characters"
    if any(unicodedata.category(ch) in ("Cc", "Cs") for ch in query):
        return None, "query contains control characters"
    if not cache.normalize_query(query):
        return None, "query has no letters or digits"
    try:
        build_search_url(query)
    except ValueError:
        return None, "query is too long once encoded"
    return query, None


def _bad_request(message: str) -> JSONResponse:
    return JSONResponse({"error": "invalid_request", "message": message}, status_code=400)


# ---------------------------------------------------------------------------
# /api/health and /api/search
# ---------------------------------------------------------------------------

@app.get("/api/health")
async def api_health() -> JSONResponse:
    result = await ping_gemini()
    entries = await asyncio.to_thread(cache.get_cached_entries, cache.SEED_PACK)
    return JSONResponse({
        "status": "ok" if result else "degraded",
        "gemini_server": {
            "up": result is not None,
            "host": GEMINI_HOST,
            "port": GEMINI_PORT,
            "tls_version": result.tls_version if result else None,
        },
        "ai_enabled": bool(os.getenv("GEMINI_API_KEY")),
        "seed_packs": len(entries),
        "showcase": [{"label": e.title or e.normalized_query.title(), "query": e.normalized_query}
                     for e in entries],
        "profiles": [p.as_dict() for p in PROFILES.values()],
    })


_active_searches = 0


@app.get("/api/search")
async def api_search(request: Request, q: str | None = None) -> JSONResponse:
    global _active_searches
    blocked = _guard(request, "search")
    if blocked is not None:
        return blocked
    query, error = _validate_query(q)
    if error:
        return _bad_request(error)
    if _active_searches >= MAX_CONCURRENT_SEARCHES:
        return JSONResponse({"error": "busy"}, status_code=503)
    _active_searches += 1
    try:
        return await _search(query)
    finally:
        _active_searches -= 1


async def _search(query: str) -> JSONResponse:
    try:
        result = await asyncio.wait_for(gemini_fetch(build_search_url(query)), GEMINI_READ_TIMEOUT_SEC + 5)
    except GeminiUnavailable as exc:
        return JSONResponse({"error": "gemini_server_unavailable", "detail": exc.code}, status_code=503)
    except GeminiProtocolError:
        return JSONResponse({"error": "protocol_error"}, status_code=502)
    except asyncio.TimeoutError:
        return JSONResponse({"error": "gemini_timeout"}, status_code=504)
    body_text = result.body.decode("utf-8", errors="replace")
    source = cache.split_footer(body_text)[1] if result.status == 20 else None
    return JSONResponse({
        "query": query,
        "gemini_status": result.status,
        "meta": result.meta,
        "source": source,
        "gemtext": body_text,
        "raw_wire": result.raw.decode("utf-8", errors="replace"),
        "bytes": len(result.raw),
        "elapsed_ms": result.elapsed_ms,
        "tls_version": result.tls_version,
    })


# ---------------------------------------------------------------------------
# Race
# ---------------------------------------------------------------------------

def format_sse(name: str, data: dict) -> str:
    return f"event: {name}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


def wikipedia_search_url(query: str) -> str:
    return f"https://en.wikipedia.org/w/index.php?search={quote_plus(query)}"


def duckduckgo_search_url(query: str) -> str:
    return f"https://html.duckduckgo.com/html/?q={quote_plus(query)}"


def https_header_bytes(response: httpx.Response) -> int:
    status_line = f"HTTP/1.1 {response.status_code} {response.reason_phrase}\r\n"
    return len(status_line.encode("latin-1", "replace")) + sum(
        len(k) + len(v) + 4 for k, v in response.headers.raw
    ) + 2


class _ServerError(Exception):
    pass


def sanitize_preview(raw: bytes, limit: int = HTML_PREVIEW_BYTES) -> str:
    """First ``limit`` bytes of an HTML body as inert plain text, at most ``limit`` UTF-8 bytes.

    A multi-byte character cut by the limit is dropped, never split. CR/CRLF become LF;
    other control and format characters (NUL, ESC, bidi overrides) are removed. The
    result is data for ``textContent`` only and is never parsed as HTML.
    """
    text = bytes(raw[:limit]).decode("utf-8", errors="ignore")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(ch for ch in text
                   if ch in "\n\t" or unicodedata.category(ch) not in ("Cc", "Cf", "Cs"))
    return cache._cut_utf8(text, limit)


class _BodyInspector:
    """Watches raw (still compressed) body chunks of one HTTPS response.

    Inflates gzip/deflate incrementally to count decompressed bytes and keep the first
    ``HTML_PREVIEW_BYTES`` of HTML. Inflation output is bounded per step and stops at
    ``MAX_DECOMPRESSED_BYTES``, so a decompression bomb costs bounded memory and CPU.
    Encodings it can't decode (``br``, ``zstd``, unknown) only report wire bytes.
    """

    def __init__(self, content_encoding: str | None):
        self.encoding = (content_encoding or "").strip().lower() or "identity"
        self.decodable = self.encoding in ("identity", "gzip", "x-gzip", "deflate")
        self.decompressed = 0
        self.capped = False
        self.failed = False
        self._preview = bytearray()
        self._seen_input = False
        self._inflater = None
        if self.encoding in ("gzip", "x-gzip"):
            self._inflater = zlib.decompressobj(16 + zlib.MAX_WBITS)
        elif self.encoding == "deflate":
            self._inflater = zlib.decompressobj()  # zlib-wrapped; raw deflate tried on error

    def _take(self, data: bytes) -> None:
        room = HTML_PREVIEW_BYTES - len(self._preview)
        if room > 0:
            self._preview += data[:room]
        self.decompressed += len(data)
        if self.decompressed >= MAX_DECOMPRESSED_BYTES:
            self.capped = True

    def feed(self, chunk: bytes) -> None:
        if not chunk or not self.decodable or self.failed or self.capped:
            return
        first_input = not self._seen_input
        self._seen_input = True
        if self._inflater is None:
            self._take(chunk)
            return
        data = chunk
        while data and not self.capped and not self._inflater.eof:
            try:
                out = self._inflater.decompress(data, INFLATE_STEP)
            except zlib.error:
                if self.encoding == "deflate" and first_input and self.decompressed == 0:
                    # Some servers send raw deflate (no zlib header) as "deflate".
                    self._inflater = zlib.decompressobj(-zlib.MAX_WBITS)
                    first_input = False
                    continue
                self.failed = True
                return
            self._take(out)
            tail = self._inflater.unconsumed_tail
            if not out and tail == data:
                break
            data = tail

    def telemetry(self) -> dict:
        compressed = self._inflater is not None
        readable = self.decodable and not self.failed
        return {
            "content_encoding": self.encoding,
            "decompressed_bytes": self.decompressed if compressed and readable else None,
            "decompressed_capped": self.capped,
            "html_preview": sanitize_preview(self._preview) if readable else None,
        }


def is_search_results_page(url: str) -> bool:
    """True if ``url`` is a search-results page, False if it is a Wikipedia article.

    Wikipedia's ``/w/index.php?search=`` either stays on the results shell or
    redirects to ``/wiki/<Title>`` when a title matches. DuckDuckGo HTML is always
    a results page.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").rstrip(".").lower()
    if host == "wikipedia.org" or host.endswith(".wikipedia.org"):
        if parts.path.startswith("/wiki/"):
            title = unquote(parts.path[len("/wiki/"):]).casefold()
            return title.startswith("special:search")
        return True
    return host == "duckduckgo.com" or host.endswith(".duckduckgo.com")


class _SideProgress:
    """Per-side byte counter that emits coalesced progress events (max one per 100 ms)."""

    def __init__(self, side: str, emit: Callable[[str, dict], None]):
        self.side = side
        self.emit = emit
        self.bytes = 0
        self.total: int | None = None
        self.phase = "handshake"
        self._last = float("-inf")

    def update(self, *, bytes_: int | None = None, phase: str | None = None, force: bool = False) -> None:
        if bytes_ is not None:
            self.bytes = bytes_
        changed_phase = phase is not None and phase != self.phase
        if phase is not None:
            self.phase = phase
        now = time.monotonic()
        if force or changed_phase or now - self._last >= PROGRESS_INTERVAL_SEC:
            self._last = now
            self.emit("progress", {"side": self.side, "bytes": self.bytes,
                                   "total_bytes": self.total, "phase": self.phase})


def is_allowed_https_url(url: str) -> bool:
    """True only for https URLs on the race's search hosts, default port, no userinfo."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    host = (parts.hostname or "").rstrip(".").lower()
    if parts.scheme != "https" or port not in (None, 443):
        return False
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        return False
    return any(host == base or host.endswith("." + base) for base in ALLOWED_HTTPS_DOMAINS)


async def _fetch_https_once(http: httpx.AsyncClient, url: str, link: LinkSimulator,
                            progress: _SideProgress, t0: float, first: bool) -> dict:
    if not is_allowed_https_url(url):
        raise httpx.InvalidURL("URL is not on the HTTPS allowlist")
    header_bytes = body_bytes = redirects = 0
    ttfb_ms: float | None = None
    truncated = False
    current = url
    while True:
        response = await http.send(http.build_request("GET", current), stream=True)
        try:
            if first and redirects == 0 and response.status_code >= 500:
                raise _ServerError(response.status_code)
            location = response.headers.get("location")
            is_redirect = 300 <= response.status_code < 400 and location and redirects < MAX_HTTPS_REDIRECTS
            hb = https_header_bytes(response)
            if not is_redirect:
                length = response.headers.get("content-length")
                if length and length.isdigit():
                    progress.total = header_bytes + body_bytes + hb + int(length)
            # Header bytes go through the link in chunk-sized pieces, like the body, so
            # progress (and the byte count on timeout) reflects a partial header block.
            for offset in range(0, hb, link.chunk_size):
                piece = min(link.chunk_size, hb - offset)
                await link.receive(piece)
                if ttfb_ms is None:
                    ttfb_ms = round((time.monotonic() - t0) * 1000, 1)
                header_bytes += piece
                progress.update(bytes_=header_bytes + body_bytes, phase="receiving")
            # aiter_raw() yields the bytes as received (still gzip/deflate-encoded), so
            # body_bytes and the 2 MB cap count wire bytes, not decompressed size.
            inspector = _BodyInspector(response.headers.get("content-encoding"))
            async for chunk in response.aiter_raw(link.chunk_size):
                room = MAX_HTTPS_BYTES - (header_bytes + body_bytes)
                if room <= 0:
                    truncated = True
                    break
                if len(chunk) > room:
                    chunk = chunk[:room]
                    truncated = True
                await link.receive(len(chunk))
                body_bytes += len(chunk)
                inspector.feed(chunk)
                progress.update(bytes_=header_bytes + body_bytes)
                if truncated:
                    break
            next_url = urljoin(current, location) if is_redirect else None
            blocked = next_url is not None and not is_allowed_https_url(next_url)
            if next_url is not None and not blocked and not truncated:
                same_host = urlsplit(next_url).netloc == urlsplit(current).netloc
                await link.redirect(same_host)
                redirects += 1
                current = next_url
                continue
            info = {
                "url": current, "http_status": response.status_code, "header_bytes": header_bytes,
                "body_bytes": body_bytes, "bytes": header_bytes + body_bytes, "redirects": redirects,
                "ttfb_ms": ttfb_ms, "truncated": truncated,
                # Wire totals over every hop (redirect responses included).
                "wire_headers_bytes": header_bytes, "wire_body_bytes": body_bytes,
                "final_url": current, "redirect_count": redirects,
                "is_search_page": is_search_results_page(current),
                # content_encoding, decompressed_*, html_preview describe the final response.
                **inspector.telemetry(),
            }
            if blocked:
                # SSRF guard: never follow a redirect off the allowlisted search hosts.
                info["redirect_blocked"] = True
            return info
        finally:
            await response.aclose()


async def race_events(query: str, profile: LinkProfile, request: Request,
                      http: httpx.AsyncClient) -> AsyncIterator[str]:
    queue: asyncio.Queue[tuple[str, dict]] = asyncio.Queue()
    t0 = time.monotonic()

    def t_ms() -> float:
        return round((time.monotonic() - t0) * 1000, 1)

    def emit(name: str, data: dict) -> None:
        queue.put_nowait((name, {"t_ms": t_ms(), **data}))

    progress = {"gemini": _SideProgress("gemini", emit), "https": _SideProgress("https", emit)}
    offline = profile.rate_bps == 0

    async def gemini_side() -> None:
        p = progress["gemini"]
        if offline:
            hit = await asyncio.to_thread(cache.lookup_cache, query)
            if hit is not None:
                label = "seed_pack" if hit.source_type == cache.SEED_PACK else "cache_hit"
                emit("done", {"side": "gemini", "status": 20, "meta": GEMTEXT_MIME, "source": label,
                              "gemtext": assemble_answer(hit.payload, label, query), "raw_wire": None,
                              "bytes": 0, "ttfb_ms": None, "elapsed_ms": t_ms(), "tls_version": None})
            else:
                emit("done", {"side": "gemini", "status": None, "meta": None, "source": "offline_miss",
                              "gemtext": None, "raw_wire": None, "bytes": 0, "ttfb_ms": None,
                              "elapsed_ms": t_ms(), "tls_version": None})
            return
        link = LinkSimulator(profile)

        async def on_bytes(n: int) -> None:
            p.update(bytes_=n)

        async def on_phase(phase: str) -> None:
            p.update(phase=phase, force=True)

        try:
            result = await gemini_fetch(build_search_url(query), link=link, on_bytes=on_bytes, on_phase=on_phase)
        except GeminiUnavailable as exc:
            emit("error", {"side": "gemini", "reason": "server_unavailable", "bytes": p.bytes,
                           "elapsed_ms": t_ms(), "message": exc.code})
            return
        except GeminiProtocolError:
            emit("error", {"side": "gemini", "reason": "protocol_error", "bytes": p.bytes,
                           "elapsed_ms": t_ms(), "message": "malformed Gemini response"})
            return
        p.update(bytes_=len(result.raw), force=True)
        body_text = result.body.decode("utf-8", errors="replace")
        emit("done", {
            "side": "gemini", "status": result.status, "meta": result.meta,
            "source": cache.split_footer(body_text)[1] if result.status == 20 else None,
            "gemtext": body_text, "raw_wire": result.raw.decode("utf-8", errors="replace"),
            "bytes": len(result.raw), "ttfb_ms": result.ttfb_ms, "elapsed_ms": t_ms(),
            "tls_version": result.tls_version,
        })

    async def https_side() -> None:
        p = progress["https"]
        if offline:
            emit("error", {"side": "https", "reason": "no_carrier", "bytes": 0, "elapsed_ms": 0,
                           "message": "No carrier: the link is offline."})
            return
        link = LinkSimulator(profile)
        candidates = [wikipedia_search_url(query), duckduckgo_search_url(query)]
        for index, url in enumerate(candidates):
            last = index == len(candidates) - 1
            p.update(phase="handshake", force=True)
            await link.handshake()
            p.update(phase="waiting", force=True)
            try:
                info = await _fetch_https_once(http, url, link, p, t0, first=not last)
            except (httpx.HTTPError, _ServerError) as exc:
                if last:
                    emit("error", {"side": "https", "reason": "fetch_failed", "bytes": p.bytes,
                                   "elapsed_ms": t_ms(), "message": type(exc).__name__})
                    return
                continue
            p.update(bytes_=info["bytes"], force=True)
            emit("done", {"side": "https", **info, "elapsed_ms": t_ms()})
            return

    for side in ("https", "gemini"):
        yield format_sse("start", {"side": side, "t_ms": 0.0, "profile": profile.as_dict(), "query": query})

    tasks = {"gemini": asyncio.create_task(gemini_side()), "https": asyncio.create_task(https_side())}
    results: dict[str, tuple[str, dict]] = {}
    timed_out = False
    try:
        while len(results) < 2:
            remaining = RACE_TIMEOUT_SEC - (time.monotonic() - t0)
            if remaining <= 0 and not timed_out:
                timed_out = True
                for side, task in tasks.items():
                    if side in results:
                        continue
                    task.cancel()
                    try:
                        await task
                    except (asyncio.CancelledError, Exception):
                        pass
                    emit("error", {"side": side, "reason": "timeout", "bytes": progress[side].bytes,
                                   "elapsed_ms": t_ms(), "message": f"no answer within {RACE_TIMEOUT_SEC} s"})
            wait = 0.5 if timed_out else min(0.5, max(0.01, remaining))
            try:
                name, data = await asyncio.wait_for(queue.get(), wait)
            except asyncio.TimeoutError:
                if await request.is_disconnected():
                    return
                for side, task in tasks.items():
                    if side in results or not task.done() or task.cancelled():
                        continue
                    exc = task.exception()
                    if exc is not None and queue.empty():
                        _log(f"[!] Race {side} side failed: {type(exc).__name__}")
                        emit("error", {"side": side,
                                       "reason": "fetch_failed" if side == "https" else "server_unavailable",
                                       "bytes": progress[side].bytes, "elapsed_ms": t_ms(),
                                       "message": type(exc).__name__})
                continue
            if name in ("done", "error"):
                if data["side"] in results:
                    continue
                results[data["side"]] = (name, data)
            yield format_sse(name, data)
        yield format_sse("summary", _summary(results, t_ms()))
    finally:
        for task in tasks.values():
            task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)


def _summary(results: dict[str, tuple[str, dict]], now_ms: float) -> dict:
    g_name, g = results["gemini"]
    h_name, h = results["https"]
    g_ok = g_name == "done" and isinstance(g.get("status"), int) and 20 <= g["status"] < 30
    h_ok = h_name == "done"
    finishers = [(d["t_ms"], side) for side, ok, d in (("gemini", g_ok, g), ("https", h_ok, h)) if ok]
    winner = min(finishers)[1] if finishers else "none"
    g_bytes, h_bytes = int(g.get("bytes") or 0), int(h.get("bytes") or 0)
    saved = round((1 - g_bytes / h_bytes) * 100, 1) if h_bytes > 0 else None
    lower_bound = h_name == "error" and h.get("reason") == "timeout" or bool(h.get("truncated"))
    return {"side": "race", "t_ms": now_ms, "winner": winner, "gemini_bytes": g_bytes, "https_bytes": h_bytes,
            "gemini_ms": g.get("elapsed_ms"), "https_ms": h.get("elapsed_ms"),
            "data_saved_pct": saved, "data_saved_is_lower_bound": bool(lower_bound and saved is not None)}


class _RaceSlot:
    def __init__(self) -> None:
        global _active_races
        _active_races += 1
        self._released = False

    def release(self) -> None:
        global _active_races
        if not self._released:
            self._released = True
            _active_races -= 1


_active_races = 0


@app.get("/api/race")
async def api_race(request: Request, q: str | None = None, profile: str | None = None):
    blocked = _guard(request, "race")
    if blocked is not None:
        return blocked
    query, error = _validate_query(q)
    if error:
        return _bad_request(error)
    link_profile = PROFILES.get(profile or "")
    if link_profile is None:
        return _bad_request(f"profile must be one of: {', '.join(PROFILES)}")
    if _active_races >= MAX_CONCURRENT_RACES:
        return JSONResponse({"error": "busy"}, status_code=503)
    slot = _RaceSlot()
    http = _http_client(request)

    async def stream() -> AsyncIterator[str]:
        try:
            async with aclosing(race_events(query, link_profile, request, http)) as events:
                async for chunk in events:
                    yield chunk
        finally:
            slot.release()

    return _SlotStreamingResponse(slot, stream(), media_type="text/event-stream", headers=SSE_HEADERS,
                                  background=BackgroundTask(slot.release))


class _SlotStreamingResponse(StreamingResponse):
    """Releases the race slot however the response ends, including a client that
    disconnects before the generator starts (whose ``finally`` would never run)."""

    def __init__(self, slot: _RaceSlot, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._slot = slot

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._slot.release()
            aclose = getattr(self.body_iterator, "aclose", None)
            if aclose is not None:
                try:
                    await aclose()  # cancels both race tasks and closes their sockets
                except Exception:
                    pass


# Static UI last, so /api/* routes take precedence.
app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")


def listen_port(value: str | None) -> int:
    """$PORT as Render injects it; empty or invalid falls back to 8000 (like ${PORT:-8000})."""
    try:
        port = int((value or "").strip())
    except ValueError:
        return 8000
    return port if 0 < port < 65536 else 8000


if __name__ == "__main__":
    load_local_env()
    uvicorn.run(app, host="0.0.0.0", port=listen_port(os.getenv("PORT")),
                proxy_headers=True, forwarded_allow_ips="*")

# Gemini 2G Search

A low-bandwidth search engine built on the [Gemini protocol](https://geminiprotocol.net/) (`gemini://`, TLS 1.3, port 1965) and Google's Gemini AI models. You ask a question and get back a short, clean Gemtext answer of a few hundred bytes. A modern search results page is often 40 KB or more before any CSS, scripts, or images.

The web UI races the same query over standard HTTPS and over the Gemini protocol through the same simulated slow link, so you can watch the difference in bytes and seconds.

## Contents

- [The problem](#the-problem)
- [How it works](#how-it-works)
- [Architecture](#architecture)
- [The 2G race](#the-2g-race)
- [Bytes on the wire](#bytes-on-the-wire)
- [Quick start](#quick-start)
- [Deploying to Render](#deploying-to-render)
- [Tests](#tests)
- [Limits](#limits)
- [License](#license)

## The problem

Billions of people still reach the internet over 2G, congested 3G, satellite, or metered links. On a 9.6 kbps link, a single 40 KB HTML search results page takes more than 30 seconds to arrive, and that is before the browser asks for stylesheets, scripts, fonts, and images. Many pages time out completely.

Most questions don't need that page. They need a few facts. This project answers with only the facts, in a format small enough to load in a couple of seconds on a slow link:

- **The Gemini protocol** has a one-line request, a two-digit status header, no cookies, no scripts, and one request per connection. The whole exchange is a few hundred bytes plus the TLS handshake.
- **Gemini AI** turns live web search results into a Gemtext summary under 1,300 bytes, small enough to fit in one TCP segment.
- **A SQLite cache** answers repeated and near-identical questions locally, so the AI is never asked the same question twice within a cache period.

## How it works

1. **Gemini protocol server (`server.py`).** Listens on TCP 1965 over TLS 1.3 only. It reads one CRLF-terminated URL (at most 1024 bytes), sends one response header, sends a body only for `20` responses, sends TLS `close_notify`, and closes the connection.

   | Request | Response |
   |---|---|
   | `gemini://localhost/` | `20 text/gemini; charset=utf-8` + home capsule |
   | `gemini://localhost/topics` | `20` + one link per showcase topic |
   | `gemini://localhost/ping` | `20 text/plain; charset=utf-8` + `PONG` |
   | `gemini://localhost/search` (no query) | `10 Enter search query` |
   | `gemini://localhost/search?<query>` | `20` + Gemtext answer, or `40` / `44` |
   | anything else | `51 Not found` |
   | malformed, oversized, wrong scheme or host | `59 Bad request` |

2. **Search answers.** On a cache miss, the server runs a DuckDuckGo search (3 results) and asks Gemini to summarize it as Gemtext. Models are tried in a fixed order: `gemini-3.5-flash-lite`, then `gemini-3.8-flash`, then `gemini-3.6-flash`. Generation uses `temperature=0.1`. Model output is cleaned into valid Gemtext under 1,300 bytes: Markdown bullets become `* `, deep headings are capped at `###`, and HTML and emphasis are removed. When an answer is too long it is cut back to the last complete line or sentence. A word-boundary cut (marked `…`) is used only when a single line is longer than the space left for the whole answer.

3. **Graceful fallback.** If every model fails, times out, or is rate limited, the server answers with cleaned web snippets instead. After a `429`, it stops calling Gemini for the cooldown period the API asks for (60 seconds if it doesn't say). With no snippets either, it returns `44 <seconds>` during a rate limit and `40 Search backend unavailable` otherwise. Fallback answers are never cached, so a real AI answer can replace them later.

4. **Two-tier cache (`cache.py`).**
   - **Tier 1:** exact match after normalization (Unicode NFKC, case folding, punctuation and whitespace removed). `Why is the sky blue?` and `why is the SKY blue` share one entry.
   - **Tier 2:** an FTS5 keyword search with strict guards. A match needs at least 60% keyword overlap and must have the same numbers, the same negation words, and the same time sensitivity. `gps work` will not match `gps work 2027` or `gps not work`. A query may not add a significant (non-stopword) term the cached question lacks, so `what to do in case of a heart attack in the forest` misses the cached `what to do in case of a heart attack`, while `heart attack what to do?` still hits it.
   - **Smart TTL:** time-sensitive questions (weather, prices, news, scores, `today`, the current year, and similar) expire after 15 minutes. Everything else lasts 30 days. Showcase entries never expire.
   - Concurrent identical misses wait for one Gemini call instead of each making their own.

5. **Source footer.** Every search answer ends with one line such as `> source: seed_pack`. Possible values are `seed_pack`, `cache_hit`, `live_ai`, and `fallback_snippet`. The footer is added when the response is sent, never stored, so a cached answer is always reported as a cache hit.

6. **Safety guardrails.** The prompt tells the model to reply only `UNSURE` when it is not confident, or when the question asks for local phone numbers, exact drug doses, or real-time local facts. An `UNSURE` reply becomes an honest "cannot answer reliably" message and is never cached. For emergency queries (a word-boundary keyword and symptom list: `heart attack`, `chest pain`, `not breathing`, `anaphylaxis`, `snakebite`, and others) and on every refusal, the hardcoded line `> Emergency: Dial 112 (Global/IN/EU), 911 (US/CA), 999 (UK), 000 (AU).` is added directly above the footer. Like the footer, it is added at response time for every source (showcase, cache hit, live AI, snippets), never stored, and its bytes are reserved before truncation so it is never cut.

7. **Showcase entries (`seed_cache.py`).** Ten hand-written general-knowledge answers (photosynthesis, GPS, vaccines, TLS, compound interest, and others) are loaded on every startup. A fresh container always has instant demo answers.

8. **Web bridge (`web_app.py`).** A FastAPI app that seeds the cache, starts and supervises `server.py`, serves the UI from `static/`, and exposes three endpoints. It talks to the Gemini server only as a real TLS 1.3 Gemini client that trusts the server's own certificate.

   | Endpoint | Purpose |
   |---|---|
   | `GET /api/health` | Server status, TLS version, whether AI is enabled, showcase topics |
   | `GET /api/search?q=` | One real Gemini request, returned as JSON with the raw wire bytes |
   | `GET /api/race?q=&profile=` | The 2G race, streamed as server-sent events |

## Architecture

```mermaid
flowchart LR
    UI["Browser UI (static/)"] -- "fetch / EventSource" --> API["web_app.py (FastAPI, :$PORT)"]
    API -- "Gemini request over TLS 1.3" --> GS["server.py (:1965)"]
    API -- "real HTTPS GET" --> WEB["Wikipedia / DuckDuckGo HTML"]
    GS --> C["cache.py"]
    C --> DB[("offline_cache.db: SQLite + FTS5")]
    GS -- "cache miss" --> DDG["DuckDuckGo search"]
    GS -- "cache miss" --> GEM["Gemini API"]
    SEED["seed_cache.py"] --> C
```

| File | Role |
|---|---|
| `server.py` | TLS 1.3 Gemini server: request parsing, routing, status codes, AI and fallback, certificate auto-generation |
| `cache.py` | The only module that touches SQLite: schema, normalization, two-tier lookup, TTL, Gemtext validation |
| `seed_cache.py` | The 10 showcase entries and the seeding CLI (`python seed_cache.py [--reset]`) |
| `web_app.py` | FastAPI bridge, server supervisor, Gemini client, link simulator, race |
| `static/` | Single-page UI in plain HTML, CSS, and JavaScript (no build step, no third-party code) |
| `benchmark.py` | Reproducible byte measurements for the table below |
| `tests/` | pytest + Hypothesis suite |

Tech: Python 3.12 (also tested on 3.15), `cryptography`, `ddgs`, `google-genai`, `fastapi`, `uvicorn`, `httpx`, `python-dotenv`, and SQLite FTS5 from the standard library.

## The 2G race

Pick a link speed and run a query. Both sides start at the same moment:

- **Standard HTTPS** makes a real `GET` of a Wikipedia search results page, or DuckDuckGo HTML if Wikipedia fails. It counts the status line, headers, and raw (still compressed) body.
- **Gemini Protocol + Gemini AI** makes a real TLS 1.3 Gemini request to the local server and counts the response header and body.

Each side's bytes pass through its own token bucket at the selected rate. The selected round-trip time is added for the TCP and TLS handshakes, the first byte, and any redirects. The simulator only adds delay on top of real I/O. There are no scripted progress bars or precomputed numbers. A side that hasn't finished after 30 seconds is stopped, and its bytes so far are reported.

| Profile | Rate | Added RTT |
|---|---|---|
| Wi-Fi | unthrottled | 0 ms |
| 40k 2G | 40 kbps | 500 ms |
| 9.6k | 9.6 kbps | 700 ms |
| 2.4k | 2.4 kbps | 1,000 ms |
| Offline | no carrier | local cache only |

### Results

Measured with the query `how does gps work` (served from a showcase entry on the Gemini side):

| Profile | HTTPS bytes | HTTPS time | Gemini bytes | Gemini time | Data saved |
|---|---:|---:|---:|---:|---:|
| Wi-Fi | 41,265 | 1.27 s | 530 | 0.01 s | 98.7% |
| 40k 2G | 40,938 | 12.17 s | 530 | 1.54 s | 98.7% |
| 9.6k | 26,997 (timed out) | > 30 s | 530 | 2.58 s | ≥ 98.0% |
| 2.4k | 6,784 (timed out) | > 30 s | 530 | 4.70 s | ≥ 92.2% |
| Offline | 0 (no carrier) | n/a | 0 (local cache) | 0.01 s | n/a |

At 9.6k and 2.4k the HTTPS page never finished, so "data saved" is a lower bound based on the bytes received before the 30-second cutoff. At 2.4k, Wikipedia's response headers alone (about 9.4 KB) take over 30 seconds.

How to read the numbers:

- HTTPS counts the HTML document only. A browser would also download CSS, JavaScript, fonts, and images. TLS handshake bytes are not counted on either side.
- The HTTPS side includes real internet latency to Wikipedia on top of the simulated link. The Gemini side runs over loopback, which slightly favors it.
- A cache miss on the Gemini side includes the DuckDuckGo and Gemini API time, often 2 to 8 seconds, so HTTPS can win on Wi-Fi for a brand-new question. The UI shows that result as it is.

## Bytes on the wire

From `python benchmark.py` (in-memory TLS 1.3 with throwaway certificates; the real certificate and database are not touched):

| Item | Bytes | 40 kbps | 9.6 kbps | 2.4 kbps |
|---|---:|---:|---:|---:|
| Gemini request (URL + CRLF) | 55 | 0.01 s | 0.05 s | 0.18 s |
| `20` response header | 31 | 0.01 s | 0.03 s | 0.10 s |
| Root capsule response | 291 | 0.06 s | 0.24 s | 0.97 s |
| Showcase response (smallest) | 454 | 0.09 s | 0.38 s | 1.51 s |
| Showcase response (largest) | 562 | 0.11 s | 0.47 s | 1.87 s |
| All 10 showcase responses combined | 5,161 | 1.03 s | 4.30 s | 17.20 s |
| TLS 1.3 handshake, ECDSA P-256 certificate | 3,866 | 0.77 s | 3.22 s | 12.89 s |
| TLS 1.3 handshake, RSA-2048 certificate | 4,448 | 0.89 s | 3.71 s | 14.83 s |
| Full Gemini fetch over TLS 1.3 (ECDSA) | 4,484 | 0.90 s | 3.74 s | 14.95 s |
| HTTPS fetch of the same 488 B payload (ECDSA, typical HTTP/1.1 headers) | 5,037 | 1.01 s | 4.20 s | 16.79 s |
| HTTPS Wikipedia search page (headers + compressed body, no TLS) | 48,845 | 9.77 s | 40.70 s | 162.82 s |

The TLS handshake is most of the cost of a Gemini fetch, which is why the server uses a small ECDSA P-256 certificate. Search response bodies are capped at 1,300 UTF-8 bytes, including the `> source:` line, its trailing `\r\n`, and the emergency line when present. With the 31-byte `20` header and about 22 bytes of TLS 1.3 record overhead, that is about 1,353 bytes, which fits in one 1,460-byte Ethernet TCP segment.

Protocol vs payload, for `why is the sky blue`:

* Protocol overhead: the Gemini fetch is 4,484 B. HTTPS carrying the identical Gemtext body is 5,037 B. The protocol alone saves 553 B (11%).
* Content size: the Wikipedia HTML response is 48,845 B. The same-payload HTTPS response is 770 B. The minimal payload saves 48,075 B (98%).

The HTTPS rows were measured with `python benchmark.py --https` on 2026-12-19. The same-payload headers are a modeled, typical nginx-style set (see `PLAIN_HTTP_*_HEADERS` in `benchmark.py`).

## Quick start

Requires Python 3.10 or newer. Run all commands from the repository root.

```powershell
git clone https://github.com/Dineshsankar-605/marconi.git
cd marconi
python -m pip install -r requirements-dev.txt

# Optional: live AI answers. Without a key, uncached queries return web snippets.
$env:GEMINI_API_KEY = "your-key"        # PowerShell
# export GEMINI_API_KEY="your-key"      # bash

uvicorn web_app:app --port 8000
```

Open <http://localhost:8000>. On startup the app creates `offline_cache.db` with the showcase entries, generates a self-signed `cert.pem` and `key.pem` if they are missing, and starts the Gemini server on port 1965.

You can also put `GEMINI_API_KEY=...` in a `.env` file in the repository root. `web_app.py` loads it at startup if it exists, and real environment variables take precedence. `.env`, the key files, and the database are git-ignored and excluded from the Docker image.

Other commands:

```powershell
python server.py               # Gemini server alone on :1965 (Ctrl+C to stop)
python seed_cache.py           # add any missing showcase entries
python seed_cache.py --reset   # delete and rebuild the cache database
python benchmark.py --https    # byte table (--https needs network access)
```

Any Gemini client, such as [Lagrange](https://gmi.skyjake.fi/lagrange/) or [Amfora](https://github.com/makeworld-net/amfora), can connect to `gemini://localhost/` while the server runs locally. Accept the self-signed certificate on first use.

## Deploying to Render

The repository includes a `Dockerfile` (`python:3.12-slim`, non-root user with UID 1000, `CMD ["python", "web_app.py"]`).

1. Create a **Web Service** on Render from this repository and choose the **Docker** runtime.
2. Add `GEMINI_API_KEY` as an environment variable in the Render dashboard. Never put it in the `Dockerfile`.
3. Render sets `PORT`, and `web_app.py` binds to `0.0.0.0:$PORT`. Optionally set the health check path to `/api/health`.

Things to know:

- **Ephemeral disk.** Each cold start generates a new TLS certificate and a freshly seeded cache, so showcase answers work immediately. Live answers cached before a restart are lost.
- **Port 1965 stays internal.** Render only routes HTTP traffic on `$PORT`. External Gemini clients can reach the Gemini server only in local or self-hosted runs.
- **One container, two processes.** `web_app.py` starts `server.py` as a child process, restarts it if it exits (at most 5 times a minute), and stops it on shutdown. Both processes log to stdout, which Render shows in its log view.
- **Free tier.** The service sleeps when idle, so the first request after a pause is slow. Free-tier Gemini API quotas are small. The cache, the 429 cooldown, and the limit of 4 concurrent races protect them.

To test the image locally:

```powershell
docker build -t gemini-2g-search .
docker run --rm -p 8000:8000 -e PORT=8000 -e GEMINI_API_KEY gemini-2g-search
```

## Tests

```powershell
python -m pip install -r requirements-dev.txt
python -m pytest
```

The suite uses pytest and Hypothesis property-based tests and takes about two minutes. It covers:

- **Gemini framing:** the 1024-byte URL limit, missing CRLF, BOM and invalid UTF-8, wrong scheme, host, port, userinfo or fragment, every route and status code, body only on `20`, and a real loopback TLS 1.3 round trip that proves TLS 1.2 is refused and the server sends `close_notify`.
- **Gemtext:** any model output, including HTML, Markdown, broken code fences, and control characters, becomes valid Gemtext under the byte budget. Every search response is under 1,300 bytes with exactly one source footer, and truncation ends on a complete line or sentence.
- **Cache:** normalization variants, Tier 2 acceptance and rejection rules, hostile FTS5 input, cache and index consistency, protected showcase entries, TTL boundaries, and migration of an old database schema.
- **Safety:** `temperature=0.1`, `UNSURE` refusals that are never cached, the emergency keyword and symptom detector (and its lookalikes), and the emergency line appearing exactly once and whole above the footer on every source, including old cached rows that already contain one.
- **AI fallback:** the exact model order, fallback for every failure type, `44` and `40` responses, the rate-limit cooldown, fallback answers never cached, and 8 concurrent identical misses making a single Gemini call.
- **Web app and race:** the token bucket rate bound, round-trip delays, security headers, input validation, real races against a loopback Gemini server with mocked HTTPS, the 30-second timeout, the DuckDuckGo fallback, the Offline profile opening no connections, and the UI color palette.

Tests never touch the real `offline_cache.db`, and they fail if any code tries to reach a non-loopback address. DuckDuckGo, Gemini, and HTTPS are replaced with fakes.

## Limits

- Answers are AI summaries of three web results. They can be wrong or out of date, so check anything important against a primary source.
- Showcase answers were written for this project and checked against the source named for each entry. They are general explanations, not professional advice.
- The race simulates a link's speed and latency. It does not simulate packet loss, jitter, or radio wake-up delays.
- The server certificate is self-signed. The web app trusts it explicitly; other Gemini clients use trust-on-first-use.

## License

MIT. Copyright (c) 2026 Dinesh S. See [LICENSE](LICENSE).

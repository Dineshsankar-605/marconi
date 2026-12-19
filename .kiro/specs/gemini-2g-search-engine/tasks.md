# Implementation Plan

Work through the tasks in order. Each task names the requirements it satisfies. Property numbers (P1 to P20) refer to "Correctness Properties" in `design.md`. Tasks marked `*` are optional.

Until task 5.1 rewrites the test suite, the existing `verify-protocol-on-save` hook runs the old Gopher tests on every save of `server.py` or `seed_cache.py`, and those failures are expected.

- [x] 1. Pre-flight
  - [x] 1.1 Confirm a backup before any file is replaced or deleted
    - The workspace is not a git repository. Ask the user to choose: run `git init` and commit the current tree as a baseline, or confirm another backup exists. Do not continue until the user answers.
    - _Requirements: 12.4_
  - [x] 1.2 Install the new runtime dependencies locally
    - `pip` is not on PATH here; use `python -m pip install fastapi uvicorn httpx`.
    - Verify with `python -c "import fastapi, uvicorn, httpx"`.
    - _Requirements: 20.1_

- [x] 2. Build `cache.py`
  - [x] 2.1 Add constants, normalization, keywords, and TTL classification
    - `ROOT`, `DB_PATH`, `SEED_PACK`, `LIVE_CACHE`, `EVERGREEN_TTL`, `TIME_SENSITIVE_TTL`, `GEMTEXT_BYTE_LIMIT`, `TIER2_MIN_JACCARD`, `TIER2_CANDIDATES`, `STOP_WORDS`, `NEGATIONS`, `TIME_SENSITIVE_TERMS`, `TIME_SENSITIVE_PHRASES`.
    - `normalize_query`, `query_key`, `keywords`, `is_time_sensitive`, `classify_ttl`, as specified in the design.
    - _Requirements: 7.7, 8.2, 9.2, 9.3, 9.5_
  - [x] 2.2 Add the Gemtext helpers
    - `FOOTER_PREFIX`, `SEARCH_LABELS`, `MAX_FOOTER_BYTES`, `validate_gemtext`, `to_gemtext`, `with_footer`, `split_footer`.
    - `to_gemtext` must truncate on line or sentence boundaries (word/UTF-8 fallback only for a single line that cannot fit) and keep fences balanced.
    - _Requirements: 4.1, 4.2, 4.3, 4.4, 4.5, 4.6_
  - [x] 2.3 Add connection handling and `init_cache`
    - `_connect()` opens, commits or rolls back, and always closes; `_WRITE_LOCK`; `BEGIN IMMEDIATE` for writes; WAL; `busy_timeout`.
    - Create the schema and index from the design.
    - Detect the legacy maritime schema and rename the file (and `-wal`/`-shm`) to `offline_cache.legacy-<UTC timestamp>.db` before creating a fresh database.
    - _Requirements: 7.2, 7.3, 7.4, 7.6_
  - [x] 2.4 Add the write and listing functions
    - `save_to_cache` with all refusal rules (empty, invalid Gemtext, 1,300-byte limit, `> source:` or `> Emergency:` line, unknown `source_type`, live over seed) and the single-transaction `cache` + `cache_fts` upsert.
    - `clear_live_cache`, `get_cached_entries`, `count_seed_packs`.
    - _Requirements: 7.5, 7.8, 9.6, 10.3, 10.4_
  - [x] 2.5 Add `lookup_cache` with Tier 1 and Tier 2
    - Tier 1 by `query_key` with freshness check; Tier 2 FTS5 `normalized_query : ("k1" OR ...)` with `bm25`, limit 10, then the Jaccard, digit, negation, and time-class guards and the tie-break order.
    - Catch FTS5 `OperationalError` as a miss; catch `database is locked` and return `None`.
    - Accept `now=` and `db_path=`.
    - _Requirements: 8.1, 8.3, 8.4, 8.5, 8.6, 8.7, 8.8, 8.9, 9.1, 9.4, 9.7_

- [x] 3. Rewrite `seed_cache.py`
  - [x] 3.1 Write the showcase packs
    - Replace `MARITIME_PACKS` with `SEED_PACKS`: the 10 topics in the design table, each original Gemtext starting with `# `, under about 700 bytes, with `source_ref` naming the authority used to check the facts.
    - Check each body with `cache.validate_gemtext` and confirm `len(cache.with_footer(body + "\n" + server.EMERGENCY_NUMBERS_LINE, "fallback_snippet").encode()) < 1300`.
    - _Requirements: 11.1, 11.2, 11.3_
  - [x] 3.2 Add the seeding API and CLI
    - `ensure_seeded(db_path=None) -> int`, `seed_database(reset=False, db_path=None) -> int`, `main(argv)` with `--reset`.
    - All writes go through `cache.init_cache()` and `cache.save_to_cache(..., source_type="seed_pack")`; no SQL in this file.
    - _Requirements: 7.1, 11.4, 11.5_

- [x] 4. Convert `server.py` to the Gemini protocol
  - [x] 4.1 Update constants and keep the TLS setup
    - `ROOT`, `HOST = "0.0.0.0"`, `PORT = 1965`, root-relative `CERT_FILE`/`KEY_FILE`, `ALLOWED_HOSTS`, `MAX_URL_BYTES`, `READ_TIMEOUT_SEC`, `GEMINI_MODELS` with the exact three IDs in the exact order, `MODEL_TIMEOUT_MS`, `DEFAULT_COOLDOWN_SEC`, MIME constants.
    - Keep the `ensure_certificates()` body; only add path parameters with defaults and change the `ORGANIZATION_NAME` string (pending open question 3).
    - Extract `build_tls_context()` with the three existing TLS lines unchanged.
    - Remove `ROOT_MENU`, `WATER_MENU`, and every `\r\n.\r\n` terminator.
    - _Requirements: 1.1, 1.2, 1.3, 1.4, 5.2, 12.3_
  - [x] 4.2 Add request reading and parsing
    - `GeminiRequest`, `BadRequest`, `GeminiResponse.to_bytes()` (body only for `2x`).
    - `read_request()` loop with the 1026-byte cap and timeout; `parse_gemini_request()` with every rejection rule in the design.
    - _Requirements: 2.1 to 2.8, 3.1, 3.3_
  - [x] 4.3 Add capsules and routing
    - `ROOT_CAPSULE`, `topics_capsule()` built from `cache.get_cached_entries("seed_pack")`, and `route_request()` following the routing table, including the `40 Temporary server error` catch-all.
    - _Requirements: 3.2, 3.5 to 3.11_
  - [x] 4.4 Add the network wrappers and prompt
    - `web_search()` (DDGS, `timeout=5`, `max_results=3`, `[]` on error) and `call_gemini()` (timeout and `HttpRetryOptions(attempts=1)`).
    - `build_prompt()` with the new Gemtext rules and the untrusted-context instruction; `snippets_to_gemtext()`.
    - _Requirements: 5.1, 5.3, 5.4, 5.5, 6.2_
  - [x] 4.5 Add the miss path with fallback and cooldown
    - `fetch_web_and_summarize()`: models in `GEMINI_MODELS` order, rate-limit classification, retry-delay parsing, lock-guarded `_cooldown_until`, `live_ai` save and response, `fallback_snippet` response (not cached), `44 <seconds>` and `40 Search backend unavailable`.
    - Use an injectable monotonic clock so tests can control the cooldown.
    - Keep the `[1/3]`, `[2/3]`, `[3/3]` step logs with `flush=True`; never log the API key.
    - _Requirements: 5.6, 5.7, 6.1, 6.3 to 6.9_
  - [x] 4.6 Add `search_answer()` with cache and single flight
    - Cache hit labels `seed_pack` or `cache_hit`; per-key lock registry with reference counting; re-check inside the lock.
    - _Requirements: 8.10, 10.1, 10.2_
  - [x] 4.7 Update connection handling and startup
    - `handle_client()`: `read_request`, `route_request`, `sendall`, `unwrap()` for `close_notify`, existing `finally` close, one-line request log.
    - Extract `serve(sock, context, stop)`; `start_server()` runs `ensure_certificates`, `build_tls_context`, `cache.init_cache`, `seed_cache.ensure_seeded`, then binds and serves.
    - _Requirements: 1.5, 1.6, 1.7, 3.4, 11.6_

- [x] 5. Rewrite the tests
  - [x] 5.1 Rewrite `tests/conftest.py`
    - Hypothesis profile, `_guard_real_db` (hash plus `-wal`/`-shm` check), `_block_network` (loopback only), `seeded_template`, `fresh_db`, `readonly_db`, `fake_backend`, as described in the design's testing strategy.
    - Remove every reference to `client`.
    - _Requirements: 22.1, 22.2, 22.3, 22.4_
  - [x] 5.2 Add Gemini framing tests
    - P1, P2, P3, P4; example tests for `/`, `/topics`, `/ping`, `/search` (no query and empty query), unknown path, and the `40` catch-all.
    - P20 loopback TLS 1.3 round trip with temp certificates, single-transaction close, and TLS 1.2 rejection.
    - _Requirements: 22.5_
  - [x] 5.3 Add Gemtext tests
    - P5, P6, P19.
    - _Requirements: 22.6_
  - [x] 5.4 Add cache and TTL tests
    - P10, P11, P12, P13, P15, P16, P17; example tests for legacy-schema migration (built in a temp folder) and `get_cached_entries`.
    - _Requirements: 22.7_
  - [x] 5.5 Add AI fallback tests
    - P7 (including the exact `GEMINI_MODELS` tuple), P8, P9, P18 (including the 8-thread single-flight test).
    - _Requirements: 22.8_

- [x] 6. Checkpoint: run `python -m pytest`
  - All tests must pass. Fix the implementation, not the tests (22.9). Ask the user if a failure points to a requirement problem.

- [x] 7. Remove the legacy code
  - Only after task 1.1 is confirmed: delete `client.py`, `demo.py`, and `web_demo.py`.
  - Search the repository (excluding `.kiro/specs/` and `README.md`) for `textual`, `rich`, `7070`, `Gopher`, `RFC 1436`, `MARITIME_PACKS`, and `\r\n.\r\n`, and remove what remains in code.
  - _Requirements: 12.1, 12.2, 12.3_

- [x] 8. Build `web_app.py`
  - [x] 8.1 Add the app skeleton and server supervisor
    - Constants, `from server import PORT, CERT_FILE`, `ServerSupervisor` (reuse, spawn with process-group flags, readiness wait, 5-second supervision, restart budget, owned-only stop), lifespan (init cache, ensure seeded, supervisor, shared `httpx.AsyncClient`), security-header middleware, `StaticFiles` mount after the API routes, `__main__` with Uvicorn on `0.0.0.0:$PORT`.
    - _Requirements: 13.1 to 13.10_
  - [x] 8.2 Add the Bridge_Client
    - `gemini_client_context()`, `build_search_url()`, `parse_response()`, `gemini_fetch()` with optional `LinkSimulator` and byte callback, `GeminiResult`, `GeminiProtocolError`.
    - _Requirements: 14.1, 14.2, 14.3_
  - [x] 8.3 Add the Link_Simulator
    - `LinkProfile`, `PROFILES` (ids, labels, rates, RTTs from the design), `TokenBucket` with injectable clock and sleep, `LinkSimulator` with `handshake`, `first_byte`, `redirect`, `receive`.
    - _Requirements: 16.1 to 16.7_
  - [x]* 8.4 Add the token bucket property test
    - P14 with a fake clock and fake sleep; no real waiting.
    - _Requirements: 16.3_
  - [x] 8.5 Add `/api/health` and `/api/search`
    - Response shapes from Requirement 14; 400 for bad input; 503 for an unreachable server; footer parsed with `cache.split_footer`.
    - _Requirements: 14.4 to 14.7_
  - [x] 8.6 Add the HTTPS race side
    - Wikipedia then DuckDuckGo HTML; manual redirects with RTT charges; header byte formula; `aiter_raw` through the simulator; 2 MB cap.
    - _Requirements: 15.4, 15.13_
  - [x] 8.7 Add the race orchestrator and `/api/race`
    - `race_events()`, `format_sse()`, the event schema from the design, 100 ms progress coalescing, 30-second timeout, disconnect cancellation, `Offline` handling with no sockets, `summary` with winner and `data_saved_pct`, concurrency semaphore, and the two SSE headers.
    - _Requirements: 15.1 to 15.3, 15.5 to 15.12_

- [x] 9. Build the UI in `static/`
  - [x] 9.1 Write `static/index.html`
    - Semantic structure for the header, search form, showcase pills, link-speed radio group (default `9.6k`), the two race cards, and the summary strip; `<script type="module" src="/app.js">` and `<link rel="stylesheet" href="/styles.css">` only, with no inline script or style.
    - _Requirements: 17.1 to 17.4, 17.13_
  - [x] 9.2 Write `static/styles.css`
    - CSS custom properties for the eight color tokens and two font stacks; the color state table; responsive grid with the 768 px breakpoint; focus rings; `prefers-reduced-motion`; no glow, scanlines, or phosphor green.
    - _Requirements: 18.1 to 18.8_
  - [x] 9.3 Write `static/app.js`
    - `api`, `RaceView` with the shared byte scale, `renderGemtext` (DOM APIs only, safe link handling, footer hidden), `renderWire` (visible CR/LF), telemetry formatting, `EventSource` lifecycle (close on new race, `summary`, and `onerror`), health display, and inline error messages.
    - _Requirements: 17.5 to 17.12, 19.1, 19.2, 19.3_

- [x] 10. Update dependencies and deployment files
  - `requirements.txt`: `cryptography`, `ddgs`, `google-genai`, `fastapi`, `uvicorn`, `httpx`. Leave `requirements-dev.txt` as is.
  - `Dockerfile` as in the design (python:3.12-slim, UID 1000, `PORT=8000`, `CMD ["python", "web_app.py"]`, no API key).
  - Add `offline_cache.db-wal`, `offline_cache.db-shm`, and `offline_cache.legacy-*.db` to `.gitignore` and `.dockerignore`.
  - _Requirements: 20.1 to 20.6_

- [x] 11. Update `benchmark.py`
  - Remove the `demo` import; use `seed_cache.SEED_PACKS`, `server.ROOT_CAPSULE`, `cache.with_footer`, and `cache.DB_PATH`.
  - Keep `write_cert` and `tls_exchange_bytes`; replace the Gopher rows with the Gemini rows from the design; add the 40, 9.6, and 2.4 kbps columns; keep `--https`.
  - Run `python benchmark.py` and confirm it completes without touching `cert.pem`, `key.pem`, or `offline_cache.db`.
  - _Requirements: 21.1 to 21.5_

- [x] 12. Sync the steering docs and the save hook
  - Update `tech.md` (UI palette section), `structure.md` (`styles.css` description), and `product.md` ("clean, neutral" wording) to describe the Carbon & Industrial Amber system.
  - Update the `verify-protocol-on-save` hook matcher to `server.py`, `cache.py`, `seed_cache.py`, `web_app.py`, and `tests/*.py`, using the `createHook` tool or the Agent Hooks UI rather than writing the JSON by hand.
  - _Requirements: 23.1, 23.2_

- [x] 13. Final checkpoint
  - Run `python -m pytest`; all tests pass.
  - Start `uvicorn web_app:app --port 8000` as a background process; check `/api/health`, one `/api/search`, and one race per profile; confirm the Raw Gemini Wire view shows `20 text/gemini; charset=utf-8` and the footer; stop the process.
  - If Docker is available, run `docker build` and `docker run --rm -p 8000:8000 -e PORT=8000 -e GEMINI_API_KEY <image>` and repeat the health check. If it is not available, say so.
  - Report that `README.md` and the `safety-auditor` agent are still out of date (out of scope).

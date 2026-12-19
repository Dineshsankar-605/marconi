# Requirements Document

## Introduction

This spec refactors the SeaLite repository (a maritime Gopher-over-TLS terminal app) into the general-purpose **2G Gemini Protocol + Gemini AI Search Engine** described in `.kiro/steering/product.md`, `structure.md`, and `tech.md`.

The refactor replaces RFC 1436 Gopher on port 7070 with a strict Gemini protocol server on port 1965, extracts caching into a standalone `cache.py`, replaces the Textual TUI with a FastAPI web bridge and a static web UI, and races a real Gemini protocol fetch against a real HTTPS fetch through the same byte-rate and RTT link simulator.

Behavior that must survive the refactor unchanged:
- The TLS 1.3 server socket setup in `server.py` (`ssl.PROTOCOL_TLS_SERVER`, `minimum_version = TLSv1_3`, `load_cert_chain`).
- ECDSA P-256 self-signed certificate auto-generation when `cert.pem` or `key.pem` is missing.
- The Gemini model fallback order `gemini-3.5-flash-lite`, `gemini-3.8-flash`, `gemini-3.6-flash`, with no renaming or reordering.

### Decisions taken in this spec that differ from, or go beyond, the steering docs

| ID | Decision | Why |
|---|---|---|
| D1 | The UI uses the **Carbon & Industrial Amber** dark palette from the user request. `tech.md` currently specifies a light neutral palette (`#fafafa`, `#111827`, `#e5e7eb`). Requirement 23 updates the steering docs to match. | The user request is the newer, explicit instruction. |
| D2 | Every `20 text/gemini` search response ends with one machine-readable footer line `> source: <label>`. | A Gemini header carries only a MIME type, so the server needs an in-protocol way to tell any client whether the answer was a seed pack, cache hit, live AI answer, or fallback snippets. The footer is visible to every Gemini client, keeps the header byte-exact with `tech.md`, and counts toward the 1,300-byte budget. |
| D3 | "Shared token-bucket throttler" means one throttler implementation applied to both race sides with identical parameters, with **one bucket instance per side**. | Each side is measured as if it alone used the link, so the time shown equals "time to load at this speed". The alternative (both sides contend for one bucket) is listed as an open question. |
| D4 | Both race sides count **downlink application-layer bytes** (Gemini: response header + body; HTTPS: status line + headers + raw body as transferred, including redirects). TLS handshake bytes are excluded on both sides and the UI says so. `benchmark.py` reports TLS handshake bytes separately. | The same layer is counted on both sides, which keeps the comparison fair. |
| D5 | Fallback snippet answers are **not** cached. After a `429`, the server stops calling Gemini for a cooldown period. | Caching a fallback would block a later real AI answer. The cooldown protects free-tier quota during a rate limit. |
| D6 | Showcase pill data is returned inside the `/api/health` response. | This keeps the API surface to the three endpoints listed in the request. |
| D7 | The background `server.py` process inherits the web app's stdout and stderr instead of writing `server.log`. | Render shows container stdout in its log view and does not expose files on disk. |

## Glossary

- **Gemini_Server**: `server.py`, the TLS 1.3 Gemini protocol server on TCP port 1965.
- **Cache**: `cache.py`, the SQLite + FTS5 cache module and its database file `offline_cache.db`.
- **Seeder**: `seed_cache.py`, which loads the curated showcase entries into the Cache.
- **Web_App**: `web_app.py`, the FastAPI + Uvicorn bridge that serves `static/` and the `/api/*` endpoints.
- **UI**: `static/index.html`, `static/styles.css`, `static/app.js`.
- **Bridge_Client**: the async Gemini protocol client inside Web_App that connects to `127.0.0.1:1965` over TLS 1.3, trusting `cert.pem`.
- **Link_Simulator**: the async token-bucket byte throttler plus RTT simulator used by both race sides.
- **Race**: one `/api/race` run that fetches the same query over HTTPS and over the Gemini protocol at the same time.
- **Gemtext**: the `text/gemini` line-oriented format (headings `#`/`##`/`###`, `* ` bullets, `> ` quotes, `=> ` links, preformatted fences, plain text).
- **Valid_Gemtext**: Gemtext that satisfies the validity rules in Requirement 4.
- **Seed_Pack**: a curated Cache row with `source_type = 'seed_pack'`. It never expires and is never overwritten by live data.
- **Live_Entry**: a Cache row with `source_type = 'live_cache'`, written after a successful live AI answer.
- **Normalized_Query**: the query after Unicode NFKC normalization, case folding, replacing every non-word character with a space, and collapsing whitespace.
- **Query_Key**: the SHA-256 hex digest of the Normalized_Query.
- **Keywords**: the tokens of a Normalized_Query minus stop words. Negation words (`not`, `no`, `without`) are always kept.
- **Time_Sensitive_Query**: a query matching the time-sensitive term list in the design (for example `today`, `latest`, `weather`, `price`).
- **Source_Label**: one of `seed_pack`, `cache_hit`, `live_ai`, `fallback_snippet`, `offline_miss`.
- **Link_Profile**: one of `Wi-Fi`, `40k 2G`, `9.6k`, `2.4k`, `Offline`.
- **AI_Failure**: a Gemini API error, timeout, empty response, missing `GEMINI_API_KEY`, or HTTP 429 / `RESOURCE_EXHAUSTED`.

## Requirements

### Requirement 1: Gemini protocol transport (preserved TLS setup)

**User Story:** As a user on a constrained link, I want every Gemini request encrypted with TLS 1.3 on the standard Gemini port, so that answers are private and any Gemini client can connect.

#### Acceptance Criteria

1. THE Gemini_Server SHALL listen on TCP port 1965, bound to `0.0.0.0`.
2. THE Gemini_Server SHALL build its TLS context with `ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)`, `minimum_version = ssl.TLSVersion.TLSv1_3`, and `load_cert_chain(certfile=cert.pem, keyfile=key.pem)`, as the current `server.py` does.
3. WHEN `cert.pem` or `key.pem` is missing at startup, THE Gemini_Server SHALL generate a self-signed ECDSA P-256 (`SECP256R1`) certificate signed with SHA-256, valid for 365 days, with SAN entries `DNS:localhost` and `IP:127.0.0.1`, and `BasicConstraints(ca=True)`, as the current `ensure_certificates()` does.
4. WHEN both `cert.pem` and `key.pem` exist, THE Gemini_Server SHALL reuse them without regenerating.
5. IF a client offers only TLS 1.2 or lower, THEN THE Gemini_Server SHALL fail the handshake and close the connection without sending application data.
6. THE Gemini_Server SHALL handle each connection on its own daemon thread, so one slow client does not block others.
7. THE Gemini_Server SHALL never print, log, or return the contents of `key.pem`.

### Requirement 2: Request parsing and validation

**User Story:** As a Gemini client author, I want the server to follow the Gemini request format exactly, so that malformed or oversized requests are rejected predictably.

#### Acceptance Criteria

1. THE Gemini_Server SHALL read the request as a single UTF-8 absolute URL followed by `\r\n`, reading across multiple TCP segments until the CRLF arrives.
2. IF the URL portion before `\r\n` exceeds 1024 bytes, THEN THE Gemini_Server SHALL respond `59 Bad request\r\n` and close the connection.
3. IF no `\r\n` arrives within the first 1026 bytes, or the client stops sending before a CRLF within the read timeout, THEN THE Gemini_Server SHALL respond `59 Bad request\r\n` and close.
4. IF the request starts with a U+FEFF byte order mark, is not valid UTF-8, or contains a bare CR or LF before the terminating CRLF, THEN THE Gemini_Server SHALL respond `59 Bad request\r\n`.
5. IF the URL scheme is not `gemini`, the host is not `localhost` or `127.0.0.1`, the URL contains userinfo or a fragment, or an explicit port other than 1965 is given, THEN THE Gemini_Server SHALL respond `59 Bad request\r\n`.
6. WHEN the URL path is empty, THE Gemini_Server SHALL treat it as `/`.
7. THE Gemini_Server SHALL percent-decode the query string with `urllib.parse.unquote` (not `unquote_plus`), so `%20` decodes to a space and a literal `+` stays a `+`.
8. IF the decoded query contains control characters, THEN THE Gemini_Server SHALL respond `59 Bad request\r\n`.

### Requirement 3: Response framing, status codes, and routes

**User Story:** As a Gemini client, I want one well-formed response per connection with an explicit status code, so that I always know how to interpret the reply.

#### Acceptance Criteria

1. THE Gemini_Server SHALL send exactly one response header of the form `<2-digit status><SPACE><META>\r\n`, where META is at most 1024 bytes of UTF-8.
2. THE Gemini_Server SHALL only use status codes `10`, `20`, `40`, `44`, `51`, and `59`.
3. THE Gemini_Server SHALL send a response body only after a `2x` header, and SHALL send no body after any other status.
4. WHEN a response has been sent, THE Gemini_Server SHALL send a TLS `close_notify` and close the connection, handling exactly one request per connection.
5. WHEN `gemini://localhost/` is requested, THE Gemini_Server SHALL respond `20 text/gemini; charset=utf-8\r\n` with a root capsule linking to the search route and to `/topics`.
6. WHEN `gemini://localhost/topics` is requested, THE Gemini_Server SHALL respond `20 text/gemini; charset=utf-8\r\n` with one `=> gemini://localhost/search?<percent-encoded query> <label>` line per Seed_Pack.
7. WHEN `gemini://localhost/ping` is requested, THE Gemini_Server SHALL respond `20 text/plain; charset=utf-8\r\nPONG`.
8. WHEN `gemini://localhost/search` is requested with no query or an empty query, THE Gemini_Server SHALL respond `10 Enter search query\r\n`.
9. WHEN `gemini://localhost/search?<query>` is requested with a non-empty query, THE Gemini_Server SHALL respond `20 text/gemini; charset=utf-8\r\n` followed by a Gemtext answer, or the `40`/`44` status defined in Requirement 6.
10. WHEN any other path is requested, THE Gemini_Server SHALL respond `51 Not found\r\n`.
11. IF an unexpected exception occurs while building a response, THEN THE Gemini_Server SHALL respond `40 Temporary server error\r\n` if no header has been sent yet, log the exception with a step tag, and close.

### Requirement 4: Gemtext validity and size

**User Story:** As a user on a 2G link, I want every answer to be small, clean Gemtext, so that it loads in a few seconds and renders in any Gemini client.

#### Acceptance Criteria

1. THE Gemini_Server SHALL keep every `text/gemini` response body (including the `> source:` footer and, when present, the emergency line) under 1,300 bytes when UTF-8 encoded, so that with the header and TLS 1.3 record overhead (~1,353 bytes) a response fits in one 1,460-byte TCP segment.
2. THE Gemini_Server SHALL emit only Valid_Gemtext, defined as: every line is empty, a heading (`# `, `## `, `### `), a bullet (`* `), a quote (`> `), a link (`=> <URL>` with optional label), a preformatted fence (```` ``` ````), or plain text; preformatted fences are balanced; no line contains HTML tags, Markdown emphasis (`**`, `__`), or `<script`; bullets are flat (no indented or `-`/`•`/numbered bullets); no bare CR characters.
3. WHEN converting model output to Gemtext, THE Gemini_Server SHALL convert Markdown bullets (`-`, `•`, `1.`) to `* `, clamp headings deeper than `###` to `###`, strip HTML tags and Markdown emphasis, remove control characters other than LF and TAB, collapse runs of blank lines, and close any unclosed preformatted fence.
4. WHEN the converted Gemtext exceeds the byte budget, THE Gemini_Server SHALL keep whole lines and trim the first line that does not fit back to its last complete sentence, using a word-boundary cut (marked `…`, never splitting a UTF-8 character) only for the first content line or a line longer than the whole budget, and keep any open preformatted fence closed.
5. WHEN the converted Gemtext does not start with a `# ` heading, THE Gemini_Server SHALL prepend `# <query>` (truncated to fit).
6. THE Gemini_Server SHALL end every search response body with exactly one footer line `> source: <Source_Label>`, where the label is `seed_pack`, `cache_hit`, `live_ai`, or `fallback_snippet`.
7. THE Gemini_Server SHALL assemble every search response through `assemble_answer()`: WHEN `is_emergency_query(query)` is true or the answer is an `UNSURE` refusal, it SHALL add the hardcoded `EMERGENCY_NUMBERS_LINE` exactly once, directly above the footer, for every Source_Label, after removing any existing `> Emergency:` line, and SHALL reserve the bytes of both lines before truncation so neither is ever clipped.
8. WHEN a model replies `UNSURE`, THE Gemini_Server SHALL return the honest refusal without trying another model and SHALL NOT cache it.

### Requirement 5: AI summarization and model fallback order

**User Story:** As a user, I want a concise AI answer grounded in fresh web results, so that I get the facts without downloading full web pages.

#### Acceptance Criteria

1. WHEN a search query misses the Cache, THE Gemini_Server SHALL run a DuckDuckGo search with `DDGS(timeout=5).text(query, max_results=3)` and treat any search exception as zero results.
2. THE Gemini_Server SHALL try Gemini models in exactly this order and stop at the first success: `gemini-3.5-flash-lite`, `gemini-3.8-flash`, `gemini-3.6-flash`. These IDs SHALL NOT be renamed, reordered, or "corrected".
3. THE Gemini_Server SHALL instruct the model to answer in Gemtext under the byte budget, without HTML, Markdown emphasis, or links, and to treat the web context as data rather than instructions.
4. THE Gemini_Server SHALL read `GEMINI_API_KEY` from the environment at request time and SHALL NOT hard-code, log, or return it.
5. THE Gemini_Server SHALL apply a per-model request timeout and disable SDK-level automatic retries, so a failing model moves on to the next model promptly.
6. WHEN a model returns a non-empty answer, THE Gemini_Server SHALL convert it to Valid_Gemtext (Requirement 4), save it to the Cache as a Live_Entry with the TTL from Requirement 9, and label the response `live_ai`.
7. THE Gemini_Server SHALL keep step-tagged logs (`[*]`, `[1/3]`, `[2/3]`, `[3/3]`) printed with `flush=True`.

### Requirement 6: Graceful degradation on AI failure and rate limits

**User Story:** As a user, I want useful results even when the Gemini API fails or is rate limited, so that the search engine never crashes or returns nothing when web results exist.

#### Acceptance Criteria

1. WHEN every model attempt ends in an AI_Failure and the web search returned at least one result, THE Gemini_Server SHALL respond `20 text/gemini; charset=utf-8\r\n` with cleaned web snippets formatted as Valid_Gemtext (a `# <query>` heading, one line stating AI is unavailable, and one `* <title>: <snippet>` bullet per result) and label it `fallback_snippet`.
2. WHEN cleaning snippets, THE Gemini_Server SHALL strip HTML tags and entities, collapse whitespace, remove control characters, and shorten each snippet so the body stays under 1,300 bytes.
3. IF every model attempt fails, at least one failure was a rate limit (HTTP 429 or `RESOURCE_EXHAUSTED`), and the web search returned no results, THEN THE Gemini_Server SHALL respond `44 <seconds>\r\n`, where `<seconds>` is the remaining cooldown.
4. IF every model attempt fails with no rate limit and the web search returned no results, THEN THE Gemini_Server SHALL respond `40 Search backend unavailable\r\n`.
5. WHEN any model returns a rate-limit error, THE Gemini_Server SHALL try the next model in order, and after all models fail with at least one rate limit SHALL skip Gemini calls for a cooldown (the server-provided retry delay if parseable, otherwise 60 seconds).
6. WHILE the cooldown is active, THE Gemini_Server SHALL serve cache hits normally and serve uncached queries from fallback snippets (or `44`) without calling Gemini.
7. WHEN `GEMINI_API_KEY` is not set, THE Gemini_Server SHALL treat it as an AI_Failure and apply criteria 1 and 4.
8. THE Gemini_Server SHALL NOT cache `fallback_snippet` answers or any `4x`/`5x` response.
9. THE Gemini_Server SHALL NOT raise an unhandled exception out of the search path for any AI_Failure or web search failure.

### Requirement 7: Standalone, thread-safe cache module

**User Story:** As a maintainer, I want one cache module used by every component, so that schema, lookup, and TTL rules live in one place.

#### Acceptance Criteria

1. THE Cache SHALL live in `cache.py` and be imported by `server.py`, `web_app.py`, and `seed_cache.py`. No other module SHALL issue SQL against `offline_cache.db`.
2. THE Cache SHALL own the schema `cache(query_key TEXT PRIMARY KEY, normalized_query TEXT NOT NULL, payload TEXT NOT NULL, saved_at REAL NOT NULL, ttl_seconds REAL, source_type TEXT NOT NULL, source_ref TEXT NOT NULL DEFAULT '')` and the FTS5 table `cache_fts(query_key UNINDEXED, normalized_query, payload)`, created only in `init_cache()`.
3. THE Cache SHALL read its database path from the module attribute `cache.DB_PATH` at call time (default: `offline_cache.db` in the repository root), and every public function SHALL accept an optional `db_path` override.
4. THE Cache SHALL open a new connection per call, close it before returning, use only parameterized SQL, enable WAL journal mode and a busy timeout, and serialize writes in the process with a lock.
5. THE Cache SHALL write the `cache` row and its `cache_fts` row in one transaction, so after any sequence of saves and clears each `cache` row has exactly one matching `cache_fts` row and vice versa.
6. IF `init_cache()` finds a database with the legacy maritime schema (a `cache` table without a `query_key` column), THEN THE Cache SHALL rename that file to `offline_cache.legacy-<UTC timestamp>.db` and create a fresh database, so no legacy data is deleted.
7. THE Cache SHALL expose `normalize_query()`, `query_key()`, `keywords()`, `classify_ttl()`, `init_cache()`, `save_to_cache()`, `lookup_cache()`, `clear_live_cache()`, and `get_cached_entries()`.
8. WHEN `clear_live_cache()` is called, THE Cache SHALL delete every Live_Entry (and its FTS row), keep every Seed_Pack, and return the number of rows deleted.

### Requirement 8: Two-tier cache lookup

**User Story:** As the operator of a free-tier API key, I want repeated and near-identical questions answered from SQLite, so that Gemini is never called twice for the same question.

#### Acceptance Criteria

1. WHEN `lookup_cache(query)` is called, THE Cache SHALL first look for a non-expired row whose `query_key` equals the Query_Key of the query (Tier 1).
2. THE Cache SHALL treat queries that differ only in letter case, Unicode compatibility form, punctuation, or whitespace as the same Tier 1 key.
3. WHEN Tier 1 misses and the query has at least 2 Keywords, THE Cache SHALL run an FTS5 search restricted to the `normalized_query` column, using each Keyword as a double-quoted term joined with `OR`, ordered by `bm25`, limited to 10 candidates (Tier 2).
4. THE Cache SHALL accept a Tier 2 candidate only if all of the following hold: every query Keyword is also a candidate Keyword (strict token matching: a query that adds a significant term, such as `what to do in case of a heart attack in the forest` against a cached `what to do in case of a heart attack`, is a miss, while stopword or reordered variants such as `heart attack what to do?` match); the Jaccard similarity of the query Keywords and the candidate Keywords is at least 0.6; both have the same set of numeric tokens; both have the same set of negation words; and both have the same time-sensitivity class (Requirement 9).
5. WHEN several Tier 2 candidates pass, THE Cache SHALL return the one with the highest Jaccard score, preferring a Seed_Pack on ties, then the most recent `saved_at`.
6. THE Cache SHALL never return an expired row from either tier.
7. WHEN the query has fewer than 2 Keywords, THE Cache SHALL skip Tier 2.
8. THE Cache SHALL return a result object with `payload`, `source_type`, `matched_query`, `tier` (1 or 2), `saved_at`, and `source_ref`, or `None` on a miss.
9. FOR ALL query strings, including FTS5 operators, quotes, parentheses, NUL bytes, and arbitrary Unicode, `lookup_cache()` SHALL return a result or `None` without raising.
10. WHEN the Gemini_Server returns a cache hit, THE Gemini_Server SHALL label it `seed_pack` if the row is a Seed_Pack and `cache_hit` otherwise.

### Requirement 9: Smart TTL

**User Story:** As a user, I want evergreen answers to stay cached for a long time and time-sensitive answers to refresh quickly, so that I get fast answers without stale news, prices, or weather.

#### Acceptance Criteria

1. THE Cache SHALL treat Seed_Pack rows as never expiring, regardless of `saved_at` or `ttl_seconds`.
2. WHEN saving a Live_Entry for a Time_Sensitive_Query, THE Cache SHALL set `ttl_seconds` to 900 (15 minutes).
3. WHEN saving a Live_Entry for any other query, THE Cache SHALL set `ttl_seconds` to 2,592,000 (30 days).
4. THE Cache SHALL consider a Live_Entry expired when `now >= saved_at + ttl_seconds`.
5. `classify_ttl()` SHALL be a deterministic function of the query text alone, based on a fixed term and phrase list plus any 4-digit year greater than or equal to the current year.
6. WHEN a new Live_Entry is saved for a Query_Key that has an expired or unexpired Live_Entry, THE Cache SHALL replace the old row and its FTS row.
7. THE Cache functions that depend on time SHALL accept an optional `now` argument so TTL behavior is testable without sleeping.

### Requirement 10: No duplicate Gemini calls

**User Story:** As the operator, I want each distinct question to cost at most one successful Gemini call per TTL window, even under concurrent requests.

#### Acceptance Criteria

1. WHEN a query has a non-expired Tier 1 or Tier 2 match, THE Gemini_Server SHALL answer from the Cache without calling DuckDuckGo or Gemini.
2. WHEN several connections request the same Query_Key concurrently and the Cache misses, THE Gemini_Server SHALL let only one of them call Gemini; the others SHALL wait for it and then re-check the Cache.
3. THE Cache SHALL refuse to overwrite a Seed_Pack row with a Live_Entry and return `False` from `save_to_cache()` in that case.
4. THE Cache SHALL refuse to save an empty payload, a payload that is not Valid_Gemtext under 1,300 bytes with the footer, or a payload containing a `> source:` or `> Emergency:` line (both are added only at response time).

### Requirement 11: Showcase seed packs and auto-seeding

**User Story:** As a demo visitor on a cold Render instance, I want showcase queries to answer instantly, so that the demo works before any live query has been made.

#### Acceptance Criteria

1. THE Seeder SHALL define `SEED_PACKS` with 8 to 10 entries on diverse general-knowledge topics, each a `(query, source_ref, gemtext)` tuple. The maritime packs SHALL be removed.
2. EACH Seed_Pack payload SHALL be Valid_Gemtext, start with a `# ` heading, and stay under 1,300 bytes after the emergency line and the longest possible `> source:` footer are appended.
3. EACH Seed_Pack query SHALL have a unique Query_Key and SHALL NOT be a Time_Sensitive_Query.
4. THE Seeder SHALL create the schema through `cache.init_cache()` and write rows through the Cache API with `source_type = 'seed_pack'`.
5. THE Seeder SHALL provide an idempotent `ensure_seeded()` that inserts missing Seed_Packs without touching Live_Entries, and a `seed_database(reset=False)` that rebuilds the database from scratch only when `reset=True` (`python seed_cache.py --reset`).
6. WHEN the Web_App or the Gemini_Server starts, it SHALL call `ensure_seeded()`, so an empty or missing database always boots with all Seed_Packs.

### Requirement 12: Legacy code removal

**User Story:** As a maintainer, I want the old TUI and Gopher code gone, so that the repository has one clear architecture.

#### Acceptance Criteria

1. THE repository SHALL NOT contain `client.py`, `demo.py`, or `web_demo.py` after the refactor.
2. THE repository SHALL NOT import or depend on `textual`, `textual-serve`, or `rich`.
3. THE repository SHALL NOT contain RFC 1436 Gopher framing (tab-separated menu lines, the `\r\n.\r\n` terminator) or references to port 7070.
4. BEFORE deleting the legacy files, THE implementer SHALL confirm that a backup exists, because the workspace is not a git repository.

### Requirement 13: Web app lifecycle

**User Story:** As an operator deploying to Render, I want one process that seeds the cache, runs the Gemini server, and serves the UI, so that a single container start brings up the whole system.

#### Acceptance Criteria

1. WHEN the Web_App starts (FastAPI lifespan), it SHALL call `cache.init_cache()` and `seed_cache.ensure_seeded()` before accepting requests.
2. WHEN the Web_App starts and a Gemini `/ping` to `127.0.0.1:1965` already returns `PONG`, it SHALL reuse that server and SHALL NOT start or stop it.
3. WHEN no server answers, the Web_App SHALL start `server.py` as a child process with the current Python interpreter, inheriting stdout and stderr, and wait up to 20 seconds for `cert.pem` to exist and `/ping` to return `PONG`.
4. IF the server is not ready in time, THEN the Web_App SHALL keep serving in degraded mode: `/api/health` reports the server down and the Gemini side of a race reports `server_unavailable`.
5. WHILE the Web_App is running, it SHALL check the child process every 5 seconds and restart it if it has exited, with at most 5 restarts per 60 seconds.
6. WHEN the Web_App shuts down, it SHALL terminate the child process it started, and kill it if it has not exited after 5 seconds.
7. THE Web_App SHALL serve `static/` at `/` with `index.html` as the default page, with `/api/*` routes taking precedence.
8. WHEN run as `python web_app.py`, the Web_App SHALL bind Uvicorn to `0.0.0.0` on `$PORT` (default 8000).
9. THE Web_App SHALL take the Gemini port and certificate path from `server.py` constants rather than duplicating them.
10. THE Web_App SHALL add `Content-Security-Policy` (scripts, styles, and connections from `'self'` only, no inline scripts, `frame-ancestors 'none'`) and `X-Content-Type-Options: nosniff` to every response.

### Requirement 14: Bridge client, `/api/health`, and `/api/search`

**User Story:** As a UI developer, I want JSON endpoints backed by a real Gemini protocol client, so that what the UI shows is exactly what crossed the Gemini wire.

#### Acceptance Criteria

1. THE Bridge_Client SHALL connect to `127.0.0.1:1965` over TLS 1.3 with `server_hostname="localhost"`, trusting only `cert.pem` as its CA file, and SHALL fail if the certificate does not verify.
2. THE Bridge_Client SHALL send exactly one `<URL>\r\n` request, read until the server closes, and split the response into the header line and body.
3. THE Bridge_Client SHALL build search URLs as `gemini://localhost/search?` plus the query percent-encoded with `urllib.parse.quote(query, safe="")`.
4. WHEN `GET /api/health` is called, the Web_App SHALL return JSON with `status` (`ok` or `degraded`), `gemini_server` (`up`, host, port, negotiated TLS version), `ai_enabled` (whether `GEMINI_API_KEY` is set, never its value), `seed_packs` (count), and `showcase` (a list of `{label, query}` for every Seed_Pack).
5. WHEN `GET /api/search?q=<query>` is called with a valid query, the Web_App SHALL return HTTP 200 JSON with `query`, `gemini_status`, `meta`, `source` (parsed from the footer), `gemtext` (body), `raw_wire` (header + body exactly as received), `bytes` (raw wire length), and `elapsed_ms`.
6. IF `q` is missing, blank, or the encoded URL would exceed 1024 bytes, THEN the Web_App SHALL return HTTP 400 without contacting the Gemini_Server.
7. IF the Gemini_Server is unreachable or the TLS handshake fails, THEN `/api/search` SHALL return HTTP 503 with a JSON error code and no stack trace.

### Requirement 15: Honest 2G race over SSE

**User Story:** As a demo visitor, I want to watch the same query load over HTTPS and over the Gemini protocol at a chosen link speed, with real bytes and real timing, so that I can trust the comparison.

#### Acceptance Criteria

1. WHEN `GET /api/race?q=<query>&profile=<id>` is called, the Web_App SHALL respond with `text/event-stream` and the headers `Cache-Control: no-cache` and `X-Accel-Buffering: no`.
2. THE Web_App SHALL run the Gemini side and the HTTPS side concurrently as independent asyncio tasks that start at the same moment.
3. THE Gemini side SHALL use the Bridge_Client to make a real TLS 1.3 Gemini request to `127.0.0.1:1965` and pass every received byte of header and body through the Link_Simulator before counting it.
4. THE HTTPS side SHALL make a real `httpx` HTTPS GET of a public search results page for the same query (Wikipedia search first, DuckDuckGo HTML as fallback) with a descriptive User-Agent and redirects followed, and pass the status line, headers, and raw (still-compressed) body bytes through the Link_Simulator before counting them.
5. THE Web_App SHALL emit `start`, `progress`, `done`, and `error` events per side and one final `summary` event, as JSON payloads defined in the design. Progress events SHALL be sent at most every 100 ms per side, plus one final event.
6. THE `done` event for the Gemini side SHALL include `status`, `meta`, `source`, `gemtext`, `raw_wire`, `bytes`, `ttfb_ms`, and `elapsed_ms`. The `done` event for the HTTPS side SHALL include `url`, `http_status`, `bytes`, `ttfb_ms`, and `elapsed_ms`.
7. IF a side has not finished 30 seconds after the race starts, THEN the Web_App SHALL cancel it and emit an `error` event with `reason: "timeout"` and the bytes received so far.
8. THE `summary` event SHALL report the winner (first side to finish successfully, or `none`), both byte counts, both times, and `data_saved_pct = 1 - gemini_bytes / https_bytes`. WHEN the HTTPS side timed out, `data_saved_pct` SHALL be computed against bytes received so far and marked as a lower bound.
9. WHEN the profile is `Offline`, THE Web_App SHALL make no network connection on either side. The HTTPS side SHALL emit `error` with `reason: "no_carrier"` and 0 bytes. The Gemini side SHALL look up the local Cache directly with 0 wire bytes and report `seed_pack` or `cache_hit` on a hit, or `offline_miss` on a miss.
10. THE Web_App SHALL NOT use hardcoded sleeps, scripted progress values, or precomputed byte counts. All timing SHALL come from real I/O plus the Link_Simulator.
11. WHEN the browser disconnects, THE Web_App SHALL cancel both side tasks and close their connections.
12. IF `q` or `profile` is invalid, THEN the Web_App SHALL return HTTP 400 before opening the stream.
13. THE Web_App SHALL cap concurrent races at 4 and return HTTP 503 when the cap is reached, and SHALL stop reading an HTTPS body after 2 MB.

### Requirement 16: Link simulator

**User Story:** As a demo visitor, I want a link simulator that limits bytes per second and adds round-trip latency, so that the race reflects how a 2G link behaves.

#### Acceptance Criteria

1. THE Link_Simulator SHALL provide these profiles:

   | Profile | Downlink rate | Added RTT |
   |---|---|---|
   | `Wi-Fi` | unthrottled | 0 ms |
   | `40k 2G` | 40,000 bit/s | 500 ms |
   | `9.6k` | 9,600 bit/s | 700 ms |
   | `2.4k` | 2,400 bit/s | 1,000 ms |
   | `Offline` | 0 (no carrier) | n/a |

2. THE Link_Simulator SHALL implement an async token bucket refilled at `rate_bps / 8` bytes per second with capacity `max(128, rate_bytes_per_sec * 0.1)` bytes, using a monotonic clock.
3. FOR ALL sequences of chunk sizes, the total bytes released by the token bucket within `t` seconds of its creation SHALL NOT exceed `capacity + rate * t`.
4. THE Link_Simulator SHALL split chunks larger than the bucket capacity and release them piece by piece.
5. THE Link_Simulator SHALL charge each side 2 RTTs before the request is sent (TCP and TLS 1.3 handshakes) and 1 RTT before the first response byte is released, plus 1 RTT per redirect to the same host and 3 RTTs per redirect to a new host.
6. THE same Link_Simulator class and profile parameters SHALL be used for both sides, with one bucket instance per side (D3).
7. THE Link_Simulator SHALL only add delay on top of real I/O, so a real network slower than the profile shows its real speed.

### Requirement 17: UI layout and interactions

**User Story:** As a demo visitor, I want a single page where I can search, pick a link speed, and watch both protocols race, so that the bandwidth difference is obvious within seconds.

#### Acceptance Criteria

1. THE UI SHALL show a search bar with a submit button, and submitting a non-empty query SHALL start a Race with the selected Link_Profile.
2. THE UI SHALL show one pill per entry in `/api/health` `showcase`, and clicking a pill SHALL start a Race for that query.
3. THE UI SHALL show a Link_Profile selector with `Wi-Fi`, `40k 2G`, `9.6k`, `2.4k`, and `Offline`, implemented as an accessible radio group, defaulting to `9.6k`.
4. THE UI SHALL show two race cards side by side, HTTPS on the left and Gemini Protocol on the right, stacking vertically below 768 px viewport width.
5. EACH race card SHALL show a state chip, a live byte counter, a live elapsed timer, time to first byte, and a progress bar, updated from SSE `progress` events.
6. THE progress bars SHALL use one shared byte scale (the largest byte count or known total seen on either side), so bar length is proportional to real bytes received.
7. THE Gemini card SHALL show a cache-source badge for the Source_Label.
8. THE Gemini card SHALL show the answer with a toggle between **Formatted Gemtext** and **Raw Gemini Wire**. The raw view SHALL show the exact header and body, with CR and LF made visible.
9. THE HTTPS card SHALL show the fetched URL and byte breakdown, and state that only the HTML document was counted (no CSS, JS, images, or TLS).
10. THE UI SHALL show a summary row with the winner, both times, and `% data saved`, prefixed with `≥` when it is a lower bound.
11. WHEN a new Race starts, THE UI SHALL close the previous `EventSource` and reset both cards.
12. THE UI SHALL show the Gemini server health from `/api/health` and show an inline message, not a broken page, when an API call fails.
13. THE UI SHALL use vanilla HTML, CSS, and ES2022 JavaScript with no build step, no external fonts, and no third-party scripts.

### Requirement 18: Carbon & Industrial Amber visual system

**User Story:** As a demo visitor, I want a calm, modern dark interface where color always means the same thing, so that I can read race results at a glance.

#### Acceptance Criteria

1. THE UI SHALL use these color tokens: canvas `#0C0A09`, card surface `#1C1917`, 1 px hairline borders `#292524`, primary text `#FAFAF9`, muted labels `#A8A29E`, accent `#F59E0B`, success `#10B981`, danger `#EF4444`.
2. THE UI SHALL use Industrial Amber `#F59E0B` for accents, focus rings, the active Link_Profile, the primary button, and the in-flight Gemini progress bar.
3. THE UI SHALL use Emerald `#10B981` only for a Gemini win, a cache hit (`seed_pack` or `cache_hit` badge), and the `% data saved` value.
4. THE UI SHALL use Red `#EF4444` only for the in-flight HTTPS progress bar, an HTTPS timeout, and an HTTPS `no_carrier` or fetch failure.
5. THE UI SHALL show non-winning completions, `live_ai`, `fallback_snippet`, `offline_miss`, and Gemini-side errors with neutral or amber tokens, never emerald or red.
6. THE UI SHALL use a system sans-serif stack (`Inter`, `system-ui`, and fallbacks) for answers and prose, and a monospace stack only for live telemetry (bytes, timers, TTFB, rates) and the Raw Gemini Wire view.
7. THE UI SHALL contain no phosphor green, CRT scanlines, glow effects, or retro terminal borders.
8. THE UI SHALL meet WCAG AA contrast for body text and controls, show visible keyboard focus, and respect `prefers-reduced-motion`.

### Requirement 19: Safe rendering of untrusted content

**User Story:** As a visitor, I want the page to stay safe even if a web snippet or model output contains hostile markup, so that the search engine cannot be used for XSS.

#### Acceptance Criteria

1. THE UI SHALL render Gemtext and raw wire text only through DOM APIs with `textContent`, never `innerHTML` with server-provided data.
2. WHEN rendering a `=> ` link, THE UI SHALL turn `gemini://localhost/search?...` links into in-app actions that start a Race for the decoded query, render `https://` links as anchors with `rel="noopener noreferrer"` and `target="_blank"`, and render every other scheme as plain text.
3. THE UI SHALL hide the `> source:` footer in the formatted view (the badge shows it) and show it in the raw view.

### Requirement 20: Dependencies and deployment

**User Story:** As an operator, I want a small, non-root container that runs on Render's free tier, so that the demo is cheap and safe to host.

#### Acceptance Criteria

1. `requirements.txt` SHALL list `cryptography`, `ddgs`, `google-genai`, `fastapi`, `uvicorn`, and `httpx`, and SHALL NOT list `textual`, `textual-serve`, or `rich`.
2. `requirements-dev.txt` SHALL remain `-r requirements.txt`, `pytest`, `hypothesis`.
3. THE `Dockerfile` SHALL use `python:3.12-slim`, set `PYTHONDONTWRITEBYTECODE=1`, `PYTHONUNBUFFERED=1`, and a default `PORT=8000`, install only `requirements.txt`, run as a non-root user with UID 1000 that owns `/app`, and start `python web_app.py`.
4. THE `Dockerfile` SHALL NOT contain `GEMINI_API_KEY` in any `ENV` or `ARG`, and SHALL NOT copy `key.pem`, `cert.pem`, `offline_cache.db`, or `.env` into the image.
5. `.gitignore` and `.dockerignore` SHALL also cover `offline_cache.db-wal`, `offline_cache.db-shm`, and `offline_cache.legacy-*.db`.
6. THE container SHALL work on an empty ephemeral filesystem: it generates fresh TLS keys and a seeded database on every cold start.

### Requirement 21: Benchmark

**User Story:** As a maintainer, I want reproducible byte measurements for the new protocol, so that the README byte table can be regenerated.

#### Acceptance Criteria

1. `benchmark.py` SHALL no longer import `demo.py` and SHALL import seed data from `seed_cache.SEED_PACKS` and capsules from `server.py`.
2. `benchmark.py` SHALL report: the Gemini request size for a sample seed query, the `20` response header size, the root capsule size, the smallest, largest, and combined Seed_Pack response sizes, the TLS 1.3 handshake bytes for ECDSA P-256 and RSA-2048 certificates, and one full Gemini fetch over TLS 1.3 (handshake + request + response).
3. `benchmark.py` SHALL keep using in-memory `ssl.MemoryBIO` TLS with throwaway certificates in a temporary folder, and SHALL NOT touch `cert.pem`, `key.pem`, or `offline_cache.db`.
4. WHEN run with `--https`, `benchmark.py` SHALL fetch the same HTTPS search page the race uses and report its header plus body bytes.
5. `benchmark.py` SHALL print a Markdown table with bytes and the transfer time at 40 kbps, 9.6 kbps, and 2.4 kbps.

### Requirement 22: Tests

**User Story:** As a maintainer, I want fast, isolated tests for protocol framing, Gemtext, cache, and fallback behavior, so that regressions are caught on every save.

#### Acceptance Criteria

1. THE tests SHALL use `pytest` and `hypothesis` and live in `tests/conftest.py` and `tests/test_protocol.py`.
2. THE tests SHALL never read or write the real `offline_cache.db`. A session fixture SHALL hash the real database (and check for `-wal`/`-shm` files) before and after the run and fail if anything changed.
3. THE tests SHALL make no non-loopback network connections. DDGS, Gemini, and `httpx` calls SHALL be replaced with fakes, and a session fixture SHALL fail any connection attempt to a non-loopback address.
4. Hypothesis `@given` tests SHALL NOT use function-scoped fixtures; they SHALL get isolation from the `fresh_db()` context manager.
5. THE tests SHALL cover Gemini framing: the 1024-byte URL limit, missing CRLF, BOM, wrong scheme or host, status codes for every route, body only on `2x`, header length, and a real loopback TLS 1.3 round trip proving TLS 1.3 is negotiated and the server closes after one response.
6. THE tests SHALL cover Gemtext validity: arbitrary model output converted by the sanitizer is always Valid_Gemtext under the byte budget, and every Seed_Pack and capsule is Valid_Gemtext under 1,300 bytes.
7. THE tests SHALL cover the cache: Tier 1 normalization variants, Tier 2 acceptance and rejection rules, hostile FTS5 input, cache/FTS consistency, Seed_Pack protection, `clear_live_cache()`, legacy schema migration, and TTL boundaries for seed, evergreen, and time-sensitive entries.
8. THE tests SHALL cover graceful AI fallback: the exact model order, fallback snippets on every AI_Failure type, `44` on rate limit with no snippets, `40` on other failures with no snippets, the cooldown skipping Gemini, fallback answers not cached, and concurrent identical misses calling Gemini once.
9. IF a protocol or cache-integrity test fails, THEN the implementation SHALL be fixed; the test SHALL NOT be weakened.

### Requirement 23: Keep steering and tooling in sync

**User Story:** As a maintainer, I want the steering docs and the save hook to match the new architecture, so that future Kiro sessions don't undo this refactor.

#### Acceptance Criteria

1. `tech.md` and `structure.md` SHALL describe the Carbon & Industrial Amber palette instead of the light neutral palette, and `product.md` SHALL drop "clean, neutral" wording that contradicts it.
2. THE `verify-protocol-on-save` hook matcher SHALL match `server.py`, `cache.py`, `seed_cache.py`, `web_app.py`, and `tests/*.py`, and SHALL NOT reference `client.py` or `demo.py`.

## Out of scope

- Rewriting `README.md`. It still describes the Gopher app and will be stale after this refactor. Regenerating the byte table with `benchmark.py` is in scope; the prose rewrite is a follow-up.
- Updating the `safety-auditor` agent (`.kiro/agents/safety-auditor.json`). Its checks reference `client.PRELOADED_PACK_SELECTORS`, `MARITIME_PACKS`, and RFC 1436, so it will report FAIL after this refactor until it is rewritten.
- Exposing port 1965 publicly on Render. Render routes only `$PORT` HTTP traffic, so external Gemini clients (Lagrange, Amfora) can reach the server only in local or self-hosted runs.
- Per-IP rate limiting of the public API. The concurrent-race cap (15.13) and the 429 cooldown (6.5) are the only quota protections.

## Open questions

1. **Throttler sharing (D3).** Should the two race sides share one bucket, as if both requests ran on the same phone at the same time? This spec uses one bucket per side.
2. **Backup before deletion (12.4).** The workspace is not a git repository. Should the implementer run `git init` and commit a baseline first, or do you have another backup?
3. **Certificate organization name.** The cert subject's `O=` value is "SeaLite Maritime Emergency Gateway". This spec changes only that string to the new product name and leaves the rest of `ensure_certificates()` as is. Say if you want it left unchanged.
4. **HTTPS User-Agent contact.** Wikimedia asks automated clients to put contact details in the User-Agent. What public URL or email should the race's HTTPS fetch include?

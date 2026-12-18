# SeaLite

**Live browser demo (Render):** [https://sealite-1.onrender.com](https://sealite-1.onrender.com/) (Free tier spins down after 15 minutes of inactivity; first visit takes ~30-60 seconds to wake up.)

SeaLite is an ultra-low-bandwidth maritime emergency information terminal. It brings back the 1991 Gopher protocol (RFC 1436), runs it over TLS 1.3, and adds short AI summaries plus a verified offline survival library.

> **Why a retro CRT console?** The 1990s phosphor-green marine radio terminal look is deliberate. SeaLite revives a 1991 protocol, so the interface looks like the bridge instrument that protocol would have run on, and it stays readable on a dark wheelhouse. See [Design philosophy](#design-philosophy-retro-marine-crt-console).

Kiroween 2026 category: **Resurrection**.

## Contents

1. [The problem](#the-problem)
2. [Why Gopher](#why-gopher)
3. [Architecture and tech stack](#architecture-and-tech-stack)
4. [How it works](#how-it-works)
5. [How Kiro was used](#how-kiro-was-used)
6. [Quick start](#quick-start)
7. [Browser demo (Docker)](#browser-demo-docker)
8. [Tests](#tests)
9. [Safety and honest limits](#safety-and-honest-limits)

## The problem

A fishing boat in the Bay of Bengal may have only a 2G signal, or none at all. The single search page measured below is 95.9 KB of HTML and headers, before any CSS, scripts, or images. At 2G GSM speed (9.6 kbps) that takes about 80 seconds, and the connection often times out first.

SeaLite answers with a plain-text reply of 480 characters or less, and falls back to 15 source-cited survival guides stored on the device when there is no signal.

## Why Gopher

Gopher is a text-only protocol from 1991 that the web displaced. Its limits are the reason it fits this problem.

| | Gopher (RFC 1436) | Standard HTTPS page | Custom HTTP API |
|---|---|---|---|
| Request | Selector + CRLF (50 B in the benchmark) | Request line + headers | Request line + headers |
| Response headers | **None.** The reply is text, then `.` on its own line | Status line + headers on every response | Status line + headers on every response |
| What the protocol can carry | Text lines and menus only | HTML, CSS, JS, images, fonts | Anything, including large JSON |
| Who enforces small size | The protocol | Nobody | The API author, by discipline |

**Why this matters on a bad link**
- **0-byte headers.** A Gopher response has no header block. The first byte on the wire after TLS is content.
- **One packet for the answer.** A live AI answer is capped at 480 ASCII characters. With the 5-byte terminator, TLS 1.3 record overhead (about 22 B), and TCP/IPv4 headers (40 B), that is about 547 B, below the 576-byte IPv4 reassembly minimum. This is arithmetic, not a packet capture.
- **Minimalism enforced by the protocol.** A custom HTTP API can also be kept small, but nothing stops it from growing. Gopher has no markup, scripts, or images to grow into.

**What Gopher lacked, and what SeaLite adds**

| Historical flaw | SeaLite's fix |
|---|---|
| No encryption or authentication | TLS 1.3 only (`minimum_version = TLSv1_3`). The client trusts the server's pinned `cert.pem` only. |
| Heavy certificates | ECDSA P-256 cert. The handshake is 3,866 B, versus 4,448 B for RSA-2048 (582 B less). |
| No usable search or discovery | SQLite FTS5 full-text search over the local cache, plus a web search and AI summary on the server. |
| No offline story | A local cache with 15 verified packs works with no network. |

What this does not claim: a full encrypted fetch is 4,645 B because of the TLS handshake. It does not fit in one packet. Only the application answer does.

## Architecture and tech stack

```
  +----------------------------+          TLS 1.3 (ECDSA P-256)         +-------------------------+
  |  client.py  (Textual TUI)  |  "/ask <query>\r\n"  ----------------> |  server.py  :7070       |
  |                            |  <--------------  text + "\r\n.\r\n"   |  RFC 1436 menus/router  |
  |  F1 Gopher menu            |                                        |      |            |     |
  |  F2 Verified packs  -------+--+                                     |      v            v     |
  |  F3 Offline cache          |  |                                     |  DDGS web     Gemini    |
  |  F4 Demo race vs HTTPS     |  |                                     |  search (3)   summary   |
  +-------------+--------------+  |                                     |               <=480 ch  |
                |  no carrier?    |  served locally, never overwritten  +-------------------------+
                v                 v
  +------------------------------------------------------+
  |  offline_cache.db  (SQLite + FTS5)                   |
  |  15 verified_pack rows  <- seed_cache.py (IMO, SOLAS,|
  |  COLREGs, USCG, ICG, AHA, WHO, Red Cross)            |
  |  live_cache rows        <- successful AI answers     |
  +------------------------------------------------------+
```

| Layer | Technology | Role |
|---|---|---|
| Protocol | RFC 1436 Gopher | Menus, selectors, `\r\n.\r\n` terminator |
| Transport | TLS 1.3, ECDSA P-256 (`cryptography`, stdlib `ssl`) | Encryption; the server auto-generates a self-signed cert on first run |
| Web search | `ddgs` | Top 3 DuckDuckGo results for a query |
| Summarizer | `google-genai` (Gemini) | Compresses results to 480 characters or less |
| Local store | SQLite FTS5 (stdlib `sqlite3`) | Offline cache and full-text search |
| Client UI | Textual | Terminal UI with F1 to F4 screens |
| Tests | pytest + Hypothesis | Protocol checks and safety properties |
| Browser demo | textual-serve in a Docker sandbox | Serves the same terminal UI to a browser |

### Design philosophy: retro marine CRT console

SeaLite uses a 1990s phosphor-green CRT marine radio terminal look in Textual instead of a modern web dashboard. This is a design decision, not nostalgia.

- **Purposeful resurrection.** The 1991 RFC 1436 Gopher revival is paired with a shipboard CRT bridge instrument look: `#39ff14` phosphor text on `#071a07` dark CRT glass, rounded tube borders, simulated serial baud-rate printing, and carrier-loss static when the link drops and the client fails over to the local cache.
- **Bridge ergonomics and zero bloat.** High-contrast phosphor green on a dark background helps preserve night vision in a vessel wheelhouse. Every emergency view (F1 to F4) is one keystroke away. The browser demo streams small terminal frames through `textual-serve` instead of megabytes of web assets.

The palette and effects are defined in the `SeaLiteApp.CSS` string and the serial-print helper in `client.py`. They change presentation only and do not affect payloads or safety logic.
## How it works

### 1. The 480-character ASCII answer pipeline

`server.py` handles each query in three steps:

1. **Search.** `DDGS(timeout=5).text(query, max_results=3)` returns up to 3 title and snippet pairs. If search fails, the server tells the model to use verified emergency knowledge only.
2. **Summarize.** The prompt asks Gemini for plain ASCII, no markdown, hard facts only (temperatures, winds, alerts, frequencies, numbered steps), and under 480 characters. If a query asks for local weather without a place, the model must ask for a location.
3. **Enforce.** The code, not the prompt, does the final cleanup. It removes non-ASCII characters (`encode("ascii", errors="ignore")`), cuts at 480 characters on a word boundary, and appends `\r\n.\r\n`.

The "no URLs" rule is in the prompt only. The code enforces ASCII and length, not URL removal.

Error replies (`ERROR:` and `AI Error:`) are never saved to the cache.

### 2. Safety-hardened offline lookup and verified packs

`search_offline_cache()` in `client.py` has three tiers. It stops at the first tier that matches.

| Tier | Method | Trust |
|---|---|---|
| 1 | Case-insensitive exact selector match. `verified_pack` rows win over live rows. | Highest |
| 2 | FTS5 `AND` over meaningful keywords (stop words removed, up to 6 keywords) | High |
| 3 | FTS5 `OR` (up to 8 keywords), then a score check. A candidate needs at least 2 overlapping keywords, or 1 high-signal term such as `mayday`, `vhf`, `cpr`, or `1554`. Verified packs get a score bonus. | Guarded |

If no tier passes, SeaLite returns **NO VERIFIED OFFLINE MATCH** with VHF Ch 16 / DSC Ch 70 and Indian Coast Guard 1554. It does not guess.

Protections on the 15 verified packs:
- Verified selectors are answered from the local database even when the server is online.
- `save_to_cache()` refuses to overwrite a verified selector. The check is case-insensitive through `is_verified_selector()`, so `/ASK Mayday ...` cannot shadow a pack.
- "Clear Live Cache" (Ctrl+X) deletes only non-verified rows.
- `seed_cache.MARITIME_PACKS` and `client.PRELOADED_PACK_SELECTORS` must match exactly. A test enforces this.

Hypothesis property tests (P1 to P6) cover these rules. See [Tests](#tests).

### 3. F4 Demo Race

The race puts a SeaLite Gopher fetch next to a normal HTTPS page fetch at a chosen link speed.

**Both sides do a real fetch first.**
- The Gopher side sends a real TLS 1.3 request to the local server. It counts the plain-text body bytes.
- The HTTPS side fetches a real page (Wikipedia search, with DuckDuckGo HTML as fallback). It counts the header bytes (an estimate: name + value + 4 per header) plus the raw HTML body. It requires at least 5,000 B, or it tries the next source.

**Then the transfer is paced, not throttled on the network.** Each side releases its bytes at `bits_per_second / 8` bytes per second, and the progress bar follows that clock. This makes the result deterministic and independent of your real connection.

| Profile | Rate | Behavior |
|---|---|---|
| Wi-Fi / 4G | Unthrottled | Shows the real elapsed time |
| 2G GPRS | 40 kbps | Paced |
| 2G GSM | 9.6 kbps | Paced |
| Ultra-Low | 2.4 kbps | Paced |
| Offline | 0 | Gopher side answers from the local FTS5 cache with 0 network bytes. The HTTPS side fails with "no carrier". |

**10-second timeout.** On paced profiles, if a transfer is not finished after 10 s (`DEMO_TIMEOUT_SEC`), it stops and shows TIMEOUT with the bytes received so far. For the benchmark page (95,891 B), that means timeout at 40 kbps (19.2 s needed), 9.6 kbps (79.9 s), and 2.4 kbps (319.6 s). A 480-byte answer needs 0.1 s, 0.4 s, and 1.6 s on the same links.

**What the race compares.** Both sides count application-layer bytes. TLS overhead is excluded on both sides. SeaLite's own handshake cost is in the table below.

**Live speed probe.** The UI shows a measured link speed. It downloads 50,000 bytes from `https://speed.cloudflare.com/__down` with a 4 s timeout and reports `bytes * 8 / elapsed`. The time includes connection setup, so it reads low on very fast links. If the request fails, it shows `0.0 kbps (OFFLINE)`. The probe is informational. It does not change the pacing.

### 4. Bytes on the wire

The table is the verbatim output of `python benchmark.py --https`. TLS rows come from an in-memory TLS 1.3 handshake using `ssl.MemoryBIO` with throwaway certificates, so no sockets are involved. The 2G column is pure transfer time (bytes x 8 / 9600) and ignores latency.

| Item | Bytes | 2G GSM (9.6 kbps) | Method |
|---|---:|---:|---|
| RFC 1436 request (selector + CRLF) | 50 | 0.04 s | `/ask mayday pan-pan securite vhf radio procedure\r\n` |
| RFC 1436 root menu (`/`) | 307 | 0.26 s | `len(server.ROOT_MENU)` |
| Verified pack payload (smallest) | 609 | 0.51 s | 15 packs in `seed_cache.py` |
| Verified pack payload (largest) | 760 | 0.63 s | 15 packs in `seed_cache.py` |
| All 15 verified packs combined | 10,105 | 8.42 s | sum of payloads |
| TLS 1.3 handshake, ECDSA P-256 cert | 3,866 | 3.22 s | in-memory `ssl.MemoryBIO`, both directions |
| Full MAYDAY fetch over TLS 1.3, ECDSA P-256 | 4,645 | 3.87 s | handshake + request + encrypted response |
| TLS 1.3 handshake, RSA-2048 cert | 4,448 | 3.71 s | in-memory `ssl.MemoryBIO`, both directions |
| Full MAYDAY fetch over TLS 1.3, RSA-2048 | 5,227 | 4.36 s | handshake + request + encrypted response |
| SQLite FTS5 offline lookup (network) | 0 | 0.00 s | local only; `offline_cache.db` file size 77,824 B |
| HTTPS search page (headers + raw HTML) | 95,891 | 79.91 s | `https://en.wikipedia.org/w/index.php?search=IMD+cyclone+alert+Bay+of+Bengal`, excludes TLS, CSS, JS, images |

_Generated by `python benchmark.py --https` on Python 3.15.2, OpenSSL 3.5.9 29 Sep 2026. HTTPS row fetched 2026-12-01._

A complete encrypted MAYDAY answer over ECDSA TLS 1.3 is 4,645 B, about 1/20 of the HTML alone for one search page. Offline, the same guide costs 0 network bytes. The 480-character limit applies to live AI answers. The verified packs are 609 to 760 B because they are served locally. The HTTPS row depends on the live page and varies between runs, so run `python benchmark.py --https` to reproduce.

## How Kiro was used

The project keeps its Kiro configuration in git under `.kiro/`.

### Steering (`.kiro/steering/`)

Three files (`product.md`, `structure.md`, `tech.md`) loaded into every session. They act as guard rails:
- **Safety principles are written down.** Weak offline matches must return the "NO VERIFIED OFFLINE MATCH" message, verified packs are never overwritten by live AI output, and responses stay small, plain ASCII, and link-free.
- **Fixed facts stay fixed.** The Gemini model IDs and their order must not be "corrected". Secrets such as `GEMINI_API_KEY` and `key.pem` stay out of code, the Dockerfile, and logs.
- **Conventions are explicit.** Case-insensitive `is_verified_selector()` instead of raw set checks, parameterized SQL, and a rule that tests never touch the real `offline_cache.db`.
- **Sync rules.** Pack selectors, port 7070, and cert names are duplicated across files, so the steering lists what to change together.

### Specs (`.kiro/specs/sealite-kiroween-submission/`)

`requirements.md`, `design.md`, and `tasks.md` drove the final build with numbered acceptance criteria and global constraints (GC-1 to GC-5):
- `demo.py`: one-command launcher (seed if needed, start server, wait for readiness, run the TUI, always stop the server).
- `benchmark.py`: reproducible byte measurements.
- `tests/`: the protocol checks and Hypothesis safety properties P1 to P6. The tests were written first, so later tasks were checked by them.
- `web_demo.py`, `Dockerfile`, `.dockerignore`: the browser sandbox.
- A case-variant hardening task (P6), where a failing property test led to a code fix in `save_to_cache()` and the exact-match query.

### Hooks (`.kiro/hooks/`)

`verify-protocol-on-save` runs `python -m pytest -v` after any save of `server.py`, `client.py`, `seed_cache.py`, `demo.py`, or `tests/*.py`. It is a plain shell command with no agent prompt, so it is deterministic and cannot edit code or weaken safety rules. A failing safety property shows up right after the edit that caused it.

### Custom Agents (`.kiro/agents/`)

`safety-auditor` is a read-only project agent. It has the `read` and `shell` tools only, and it is pre-loaded with `.kiro/steering/product.md` and `.kiro/steering/tech.md`. It is used for pre-submission audits:
- running `python -m pytest -v`
- verifying 1-to-1 sync across all 15 offline packs
- confirming that `git ls-files` tracks `.kiro/` without leaking keys or local cache files

It reports findings and never edits files.

## Quick start

Requires Python 3.10+.

```bash
pip install -r requirements.txt
export GEMINI_API_KEY=...        # PowerShell: $env:GEMINI_API_KEY="..."  (optional: offline packs work without it)

python demo.py                   # seed DB, start server, open the terminal UI
python -m pytest -v              # needs: pip install -r requirements-dev.txt
python benchmark.py --https      # regenerate the byte table (needs network)
```

`demo.py` does the following:
- seeds `offline_cache.db` on first run
- starts the TLS server quietly in the background (logging to `server.log`)
- waits for port 7070
- opens the terminal UI

Press **Ctrl+Q** to quit, and the server stops with it.

Keys:
- **F1**: Gopher menu
- **F2**: verified packs
- **F3**: offline cache
- **F4**: demo race against HTTPS at simulated link speeds
- **Ctrl+X**: clear the live cache

## Browser demo (Docker)

```bash
docker build -t sealite .
docker run --rm -p 7860:7860 -e GEMINI_API_KEY sealite
# open http://localhost:7860
```

`web_demo.py` serves the same terminal UI through `textual-serve`. To run it without Docker, use `pip install textual-serve`, then `python web_demo.py`. It reads two settings:
- `PORT`: the HTTP port (default 7860).
- `PUBLIC_URL`: the public address when the demo runs behind a host such as `https://<your-render-service>.onrender.com` or `https://<name>.hf.space`. Browsers use it to open the websocket.

Things to know about public deployments:
- Each container generates its own TLS key, and the `.dockerignore` keeps local keys and caches out of the image. Pass the API key only at runtime.
- Every visitor spends the host's Gemini quota.
- All sessions share one cache, so "Clear Live Cache" affects everyone.

## Tests

```bash
pip install -r requirements-dev.txt
python -m pytest -v
```

`tests/test_protocol.py` checks the following:
- RFC 1436 framing: CRLF line endings, 4 tab-separated fields per menu line, and the `.` terminator.
- Verified packs: every pack is ASCII, terminated correctly, and matched 1-to-1 with the client's list.
- Hypothesis property tests, each proving that:
  - **P1:** hostile input (Unicode, quotes, and FTS5 operators) never breaks the SQLite FTS5 search
  - **P2:** unrelated queries never false-match a survival guide
  - **P3:** verified packs can't be overwritten
  - **P4:** server errors are never cached
  - **P5:** clearing the cache always keeps all 15 verified packs
  - **P6:** mixed-case selectors can't shadow verified packs

Every test runs on a temporary database. The suite fails if the real `offline_cache.db` changes. Tests use no network.

## Safety and honest limits

SeaLite is a demonstration and does not replace official distress procedures. In an emergency, use **VHF Ch 16 (156.8 MHz) / DSC Ch 70**, or call the **Indian Coast Guard SAR line on 1554**.

How the app handles reliability:
- **Verified packs:** cite their sources and are served locally.
- **Live and cached AI answers:** marked VERIFY. They are model summaries of web snippets and can be wrong.
- **Weak offline matches:** SeaLite won't guess, and shows the distress contacts instead.

Limits to know about:
- Live answers need the server to reach the internet and a valid `GEMINI_API_KEY`. The offline packs need neither.
- The one-packet claim is calculated, not captured. A full encrypted fetch is 4,645 B.
- The F4 race paces real fetches on a clock. It is not a packet-level network throttle.
- The client connects to `127.0.0.1` and pins the server's self-signed `cert.pem`. This is a demo setup, not a production trust model.
- The Docker image is built and running live on Render (textual-serve serving client.py over TLS 1.3 Gopher); free-tier container files reset on idle spin-down and automatically re-seed offline_cache.db and fresh TLS keys on wake-up.

## License

MIT, see [LICENSE](LICENSE).

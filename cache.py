"""SQLite + FTS5 cache for the Gemini 2G search engine.

This is the only module that issues SQL against ``offline_cache.db``. It owns the
schema, query normalization, the two-tier lookup, the TTL rules, write locking,
and the Gemtext helpers that ``save_to_cache`` needs for validation.

Stored payloads never contain the ``> source:`` footer. The server appends the
footer at response time (``with_footer``), so the same row is reported as
``seed_pack`` or ``cache_hit`` depending on how it was found.
"""

from __future__ import annotations

import datetime
import hashlib
import html
import os
import re
import sqlite3
import threading
import time
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

ROOT = Path(__file__).resolve().parent
DB_PATH = str(ROOT / "offline_cache.db")  # read at call time; tests monkeypatch this

SEED_PACK = "seed_pack"
LIVE_CACHE = "live_cache"
SOURCE_TYPES = (SEED_PACK, LIVE_CACHE)

EVERGREEN_TTL = 30 * 24 * 3600  # 2,592,000 s
TIME_SENSITIVE_TTL = 15 * 60  # 900 s
# Exclusive upper bound on response body bytes, footer included. 1,300 B body + ~31 B
# Gemini header + ~22 B TLS 1.3 record overhead is ~1,353 B: one 1,460 B TCP segment.
GEMTEXT_BYTE_LIMIT = 1300
TIER2_MIN_JACCARD = 0.6
TIER2_CANDIDATES = 10
# Tier 2 precision gates (see _tier2_term_problem and lookup_cache).
TIER2_MIN_SHARED_TERMS = 2  # significant terms shared by query and candidate
# Self-normalized BM25: score(query -> row) / score(row's own keywords -> row).
# Same row and corpus statistics on both sides, so this is the IDF-weighted share
# of the row's terms that the query matched, independent of corpus size.
TIER2_MIN_BM25_RATIO = 0.6
_BM25_WEIGHTS = "0.0, 1.0, 0.0"  # cache_fts columns: query_key, normalized_query, payload

STOP_WORDS = frozenset({
    "a", "an", "the", "is", "are", "was", "were", "be", "been", "being", "am",
    "do", "does", "did", "doing", "done", "have", "has", "had", "having",
    "i", "me", "my", "mine", "we", "us", "our", "ours", "you", "your", "yours",
    "he", "him", "his", "she", "her", "hers", "it", "its", "they", "them", "their",
    "this", "that", "these", "those", "there", "here",
    "what", "which", "who", "whom", "whose", "when", "where", "why", "how",
    "of", "in", "on", "at", "to", "for", "from", "by", "with", "about", "into",
    "onto", "as", "and", "or", "but", "if", "then", "so", "than", "also",
    "can", "could", "should", "would", "will", "shall", "may", "might", "must",
    "please", "tell", "explain", "define", "definition", "meaning", "mean", "means",
    "describe", "give", "show", "some", "any", "much", "many", "very", "just",
    "really", "ok", "okay", "hey", "hi", "hello",
})
NEGATIONS = frozenset({"not", "no", "without", "never"})

TIME_SENSITIVE_TERMS = frozenset({
    "today", "tonight", "tomorrow", "yesterday", "now", "current", "currently",
    "latest", "live", "breaking", "news", "headlines", "weather", "forecast",
    "score", "scores", "stock", "stocks", "price", "prices", "traffic",
    "election", "elections", "trending", "upcoming", "schedule",
})
TIME_SENSITIVE_PHRASES = (
    "this week", "this month", "this year", "right now", "exchange rate", "box office",
)

_NON_WORD_RE = re.compile(r"[\W_]+")
_YEAR_RE = re.compile(r"^[0-9]{4}$")

_WRITE_LOCK = threading.RLock()


# ---------------------------------------------------------------------------
# Normalization, keywords, TTL classification
# ---------------------------------------------------------------------------

def normalize_query(query: str) -> str:
    """NFKC, case fold, replace every non-word run with one space, strip.

    NFKC is applied again after case folding so the result is idempotent
    (``normalize_query(normalize_query(q)) == normalize_query(q)``).
    """
    text = unicodedata.normalize("NFKC", str(query))
    text = unicodedata.normalize("NFKC", text.casefold())
    return _NON_WORD_RE.sub(" ", text).strip()


def query_key(query: str) -> str:
    return hashlib.sha256(normalize_query(query).encode("utf-8")).hexdigest()


def keywords(query: str) -> list[str]:
    """Ordered, de-duplicated tokens minus stop words. Negations are always kept."""
    out: list[str] = []
    seen: set[str] = set()
    for token in normalize_query(query).split():
        if token in seen:
            continue
        if token not in NEGATIONS:
            if token in STOP_WORDS:
                continue
            if len(token) < 2 and not token.isdigit():
                continue
        seen.add(token)
        out.append(token)
    return out


def is_time_sensitive(query: str, *, year: int | None = None) -> bool:
    normalized = normalize_query(query)
    tokens = normalized.split()
    if any(token in TIME_SENSITIVE_TERMS for token in tokens):
        return True
    padded = f" {normalized} "
    if any(f" {phrase} " in padded for phrase in TIME_SENSITIVE_PHRASES):
        return True
    if year is None:
        year = datetime.datetime.now(datetime.timezone.utc).year
    return any(_YEAR_RE.match(token) and int(token) >= year for token in tokens)


def classify_ttl(query: str, *, year: int | None = None) -> float:
    return float(TIME_SENSITIVE_TTL if is_time_sensitive(query, year=year) else EVERGREEN_TTL)


# ---------------------------------------------------------------------------
# Gemtext helpers (imported by server.py and seed_cache.py)
# ---------------------------------------------------------------------------

FOOTER_PREFIX = "> source: "
FOOTER_TERMINATOR = "\r\n"  # the response body ends with CRLF after the footer line
SEARCH_LABELS = ("seed_pack", "cache_hit", "live_ai", "fallback_snippet")
MAX_FOOTER_BYTES = len(
    ("\n" + FOOTER_PREFIX + "fallback_snippet" + FOOTER_TERMINATOR).encode("utf-8")
)  # 29

_TAG_RE = re.compile(
    r"<(?:/?[A-Za-z][A-Za-z0-9:-]*(?:\s[^<>]*)?/?|!--.*?--|![A-Za-z][^<>]*)>",
    re.DOTALL,
)
_SCRIPT_STYLE_RE = re.compile(r"<(script|style)\b.*?</\1\s*>", re.IGNORECASE | re.DOTALL)
_SCRIPT_OPEN_RE = re.compile(r"<(?=\s*script)", re.IGNORECASE)
_SCRIPT_TEXT_RE = re.compile(r"<\s*script", re.IGNORECASE)
_HEADING_OK_RE = re.compile(r"^#{1,3} \S")
_LINK_OK_RE = re.compile(r"^=> \S")
_MD_BULLET_RE = re.compile(r"^(?:[-+\u2022\u00b7]|\d+[.)])\s")
_MD_BULLET_CONVERT_RE = re.compile(r"^(?:[-+\u2022\u00b7]|\d+[.)])\s+(.*)$")
_INDENTED_MARKER_RE = re.compile(r"^\s+(?:[*>#]|=>|[-+\u2022\u00b7]\s|\d+[.)]\s)")
_LINE_SEPARATORS = {"\u2028": "\n", "\u2029": "\n", "\ufeff": ""}


def _is_bad_char(ch: str, *, allow_tab: bool = True) -> bool:
    if ch == "\t":
        return not allow_tab
    return unicodedata.category(ch) in ("Cc", "Cs")


def _is_footer_line(line: str) -> bool:
    return line.strip().casefold().startswith("> source:")


# Reserved for the server's hardcoded emergency line, added at response time only.
NOTICE_PREFIX = "> emergency:"


def _is_notice_line(line: str) -> bool:
    return line.strip().casefold().startswith(NOTICE_PREFIX)


def _is_reserved_line(line: str) -> bool:
    """Lines only the server may write: the source footer and the emergency notice."""
    return _is_footer_line(line) or _is_notice_line(line)


def strip_notice_lines(body: str) -> str:
    """Drop every ``> Emergency:`` line (model output or a legacy cached row)."""
    return "\n".join(line for line in body.split("\n") if not _is_notice_line(line))


def validate_gemtext(text: str) -> list[str]:
    """Return the list of Gemtext rule violations. An empty list means valid."""
    if not isinstance(text, str):
        return ["not a string"]
    problems: list[str] = []
    in_pre = False
    for number, line in enumerate(text.split("\n"), start=1):
        if line.endswith("\r"):
            line = line[:-1]  # CRLF line ending is allowed in a Gemtext body
        if "\r" in line:
            problems.append(f"line {number}: bare CR")
        if any(unicodedata.category(ch) == "Cs" for ch in line):
            problems.append(f"line {number}: lone surrogate")
        if _SCRIPT_TEXT_RE.search(line):
            problems.append(f"line {number}: <script")
        if line.startswith("```"):
            in_pre = not in_pre
            continue
        if in_pre:
            continue
        if any(_is_bad_char(ch) for ch in line if ch != "\r"):
            problems.append(f"line {number}: control character")
        if _TAG_RE.search(line):
            problems.append(f"line {number}: HTML tag")
        if "**" in line or "__" in line:
            problems.append(f"line {number}: Markdown emphasis")
        if _INDENTED_MARKER_RE.match(line):
            problems.append(f"line {number}: indented line marker")
        elif line.startswith("#"):
            if not _HEADING_OK_RE.match(line):
                problems.append(f"line {number}: malformed heading")
        elif line.startswith("=>"):
            if not _LINK_OK_RE.match(line):
                problems.append(f"line {number}: malformed link")
        elif line.startswith("*"):
            if not line.startswith("* ") or not line[2:].strip():
                problems.append(f"line {number}: malformed bullet")
        elif line.startswith(">"):
            if not line.startswith("> "):
                problems.append(f"line {number}: malformed quote")
        elif _MD_BULLET_RE.match(line):
            problems.append(f"line {number}: non-Gemtext bullet")
    if in_pre:
        problems.append("unbalanced preformatted fence")
    return problems


def _strip_markup(text: str) -> str:
    """Remove tags, '<script' openers, emphasis, and backticks until nothing changes."""
    while True:
        before = text
        text = _TAG_RE.sub("", text)
        text = _SCRIPT_OPEN_RE.sub("", text)
        text = text.replace("**", "").replace("__", "").replace("`", "")
        if text == before:
            return text


def _neutralize_script(text: str) -> str:
    while True:
        before = text
        text = _SCRIPT_OPEN_RE.sub("", text)
        if text == before:
            return text


def _remove_control(text: str) -> str:
    for src, dst in _LINE_SEPARATORS.items():
        text = text.replace(src, dst)
    return "".join(ch for ch in text if ch in "\n\t" or not _is_bad_char(ch))


def _clean_line(line: str) -> str:
    """Turn one non-preformatted line into a valid Gemtext line (possibly empty)."""
    s = _strip_markup(line.replace("\t", " ")).strip()
    if not s:
        return ""
    if s.startswith("#"):
        m = re.match(r"^(#+)\s*(.*)$", s)
        level = min(len(m.group(1)), 3)
        rest = m.group(2).strip()
        return f"{'#' * level} {rest}" if rest else ""
    if s.startswith("=>"):
        rest = s[2:].strip()
        return f"=> {rest}" if rest else ""
    if s.startswith(">"):
        rest = s[1:].strip()
        return f"> {rest}" if rest else ""
    m = _MD_BULLET_CONVERT_RE.match(s)
    if m:
        rest = m.group(1).strip()
        return f"* {rest}" if rest else ""
    if s.startswith("*"):
        rest = s[1:].strip()
        return f"* {rest}" if rest else ""
    return s


def _cut_utf8(text: str, max_bytes: int) -> str:
    """Longest prefix of ``text`` that encodes to at most ``max_bytes`` bytes."""
    if max_bytes <= 0:
        return ""
    return text.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore")


TITLE_MAX_BYTES = 120  # a long query must not eat the whole answer budget


def _clean_title(title: str) -> str:
    title = _remove_control(html.unescape(str(title)))
    title = _strip_markup(" ".join(title.split()))
    title = title.lstrip("#").strip()
    if len(title.encode("utf-8")) > TITLE_MAX_BYTES:
        title = _cut_utf8(title, TITLE_MAX_BYTES - 3).rstrip() + "\u2026"
    return title or "Answer"


def to_gemtext(raw: str, *, title: str, max_bytes: int) -> str:
    """Convert model output (Markdown, HTML, anything) to Valid_Gemtext under ``max_bytes``.

    ``max_bytes`` is exclusive: the UTF-8 encoding of the result is always shorter.
    Lines starting with the reserved ``> source:`` footer or ``> Emergency:`` notice
    prefixes are dropped, so model output can never spoof either one.
    """
    text = str(raw).replace("\r\n", "\n").replace("\r", "\n")
    text = _SCRIPT_STYLE_RE.sub("", text)
    text = _TAG_RE.sub("", text)
    text = html.unescape(text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _remove_control(text)

    lines: list[str] = []
    in_pre = False
    for line in text.split("\n"):
        if line.strip().startswith("```"):
            lines.append("```")
            in_pre = not in_pre
            continue
        if in_pre:
            if not _is_reserved_line(line):
                lines.append(_neutralize_script(line))
            continue
        cleaned = _clean_line(line)
        if _is_reserved_line(cleaned):
            continue
        lines.append(cleaned)
    if in_pre:
        lines.append("```")

    # Collapse runs of blank lines outside preformatted blocks; trim the ends.
    collapsed: list[str] = []
    in_pre = False
    for line in lines:
        if line == "```":
            in_pre = not in_pre
        elif not in_pre and line == "" and (not collapsed or collapsed[-1] == ""):
            continue
        collapsed.append(line)
    while collapsed and collapsed[-1] == "":
        collapsed.pop()

    # Cap headings by UTF-8 bytes so one giant heading can't push every fact out.
    in_pre = False
    for i, line in enumerate(collapsed):
        if line == "```":
            in_pre = not in_pre
        elif not in_pre and line.startswith("#"):
            marks, _, text = line.partition(" ")
            if len(text.encode("utf-8")) > TITLE_MAX_BYTES:
                collapsed[i] = f"{marks} {_cut_utf8(text, TITLE_MAX_BYTES - 3).rstrip()}\u2026"

    first = next((line for line in collapsed if line), "")
    if not first.startswith("# "):
        collapsed = [f"# {_clean_title(title)}"] + collapsed

    return _truncate_lines(collapsed, max_bytes)


_SENTENCE_END_RE = re.compile(r"[.!?\u3002\uff01\uff1f](?=\s|$)")
MIN_CUT_BYTES = 16  # a shorter fragment of a line is not worth sending


def _sentence_prefix(line: str, max_bytes: int, prefix: int) -> str | None:
    """Longest prefix of ``line`` that ends a sentence and fits ``max_bytes``, or None."""
    room = _cut_utf8(line, max_bytes)
    ends = [m.end() for m in _SENTENCE_END_RE.finditer(room) if m.end() > prefix]
    return room[: ends[-1]] if ends else None


def _word_prefix(line: str, max_bytes: int, prefix: int) -> str | None:
    """UTF-8-safe cut of ``line`` to ``max_bytes`` - 3, on a word boundary when possible, + "…"."""
    cut = _cut_utf8(line, max_bytes - 3)
    head = cut.rsplit(" ", 1)[0] if " " in cut[prefix:] else cut
    if len(head) >= max(prefix + 1, len(cut) // 2):
        cut = head
    cut = cut.rstrip()
    return cut + "\u2026" if len(cut) > prefix else None


def _truncate_lines(lines: list[str], max_bytes: int) -> str:
    """Keep whole lines while they fit under ``max_bytes`` (exclusive).

    The first line that does not fit is trimmed back to its last complete sentence.
    Only when that is impossible and the line is the first content line (dropping it
    would leave a heading-only answer) or is longer than the whole budget on its own,
    it is cut on a word boundary (or a UTF-8 character boundary) and marked with "…".
    Otherwise the answer simply ends after the last complete line, so a warning is
    never chopped mid-word. Links, headings, fences, and preformatted lines are never cut.
    """
    out: list[str] = []
    size = 0
    in_pre = False
    for line in lines:
        add = len(line.encode("utf-8")) + (1 if out else 0)
        new_pre = in_pre != (line == "```")
        reserve = 4 if new_pre else 0  # room for a closing "\n```"
        if size + add + reserve >= max_bytes:
            cuttable = out and not in_pre and line != "```" and not line.startswith(("#", "=>"))
            avail = max_bytes - 1 - size - 1  # exclusive limit, then the joining newline
            prefix = 2 if line.startswith(("* ", "> ")) else 0
            if cuttable and avail - prefix >= MIN_CUT_BYTES:
                cut = _sentence_prefix(line, avail, prefix)
                has_content = any(o.strip() and not o.startswith("#") for o in out)
                over_whole_budget = len(line.encode("utf-8")) >= max_bytes
                if cut is None and (not has_content or over_whole_budget):
                    cut = _word_prefix(line, avail, prefix)
                if cut is not None and len(cut.strip()) > prefix:
                    out.append(cut.rstrip())
            break
        out.append(line)
        size += add
        in_pre = new_pre
    if not out:
        # The heading alone is over budget: cut it on a UTF-8 character boundary.
        heading = _cut_utf8(lines[0], max_bytes - 1).rstrip()
        if len(heading) < 3:
            heading = "# " + "Answer"[: max(1, max_bytes - 3)]
        return heading
    if in_pre:
        out.append("```")
    else:
        while out and out[-1] == "":
            out.pop()
    return "\n".join(out)


def with_footer(body: str, label: str) -> str:
    """``body`` + ``\\n> source: <label>\\r\\n``. The CRLF counts toward the byte limit."""
    if label not in SEARCH_LABELS:
        raise ValueError(f"unknown source label: {label!r}")
    return body.rstrip("\r\n") + "\n" + FOOTER_PREFIX + label + FOOTER_TERMINATOR


def notice_reserve(notice: str | None) -> int:
    """UTF-8 bytes a notice line adds above the footer (its newline included)."""
    return len(("\n" + notice).encode("utf-8")) if notice else 0


def render_answer(body: str, label: str, notice: str | None = None) -> str:
    """Assemble a search response body, guaranteed under ``GEMTEXT_BYTE_LIMIT`` UTF-8 bytes.

    Layout: ``body`` / ``notice`` (optional, e.g. the emergency line) / ``> source:``
    footer + CRLF. Any ``> Emergency:`` line already in ``body`` (a legacy cached row)
    is removed first, so a notice appears exactly once. If the result would be too
    long, the bytes of the footer and the notice are reserved first and only ``body``
    is re-cut (line/sentence-aware), so neither reserved line is ever clipped.
    """
    if notice is not None and ("\n" in notice or "\r" in notice or not _is_notice_line(notice)):
        raise ValueError("notice must be one '> Emergency:' line")
    body = strip_notice_lines(str(body).rstrip("\r\n")).rstrip("\n")
    tail = "\n" + notice if notice else ""
    text = with_footer(body + tail, label)
    if len(text.encode("utf-8")) < GEMTEXT_BYTE_LIMIT:
        return text
    budget = GEMTEXT_BYTE_LIMIT - MAX_FOOTER_BYTES - notice_reserve(notice)
    trimmed = to_gemtext(body, title=_first_heading(body) or "Answer", max_bytes=budget)
    return with_footer(trimmed + tail, label)


def split_footer(body: str) -> tuple[str, str | None]:
    """Split off the ``> source:`` footer line (with or without its trailing CRLF)."""
    if body.endswith(FOOTER_TERMINATOR):
        stripped = body[: -len(FOOTER_TERMINATOR)]
        head, label = split_footer(stripped)
        return (head, label) if label is not None else (body, None)
    head, sep, last = body.rpartition("\n")
    candidate = last if sep else body
    if candidate.startswith(FOOTER_PREFIX):
        return (head if sep else ""), candidate[len(FOOTER_PREFIX):].strip()
    return body, None


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class CacheHit:
    payload: str
    source_type: str
    matched_query: str
    tier: int
    saved_at: float
    source_ref: str


@dataclass(frozen=True)
class CacheEntry:
    query_key: str
    normalized_query: str
    source_type: str
    source_ref: str
    saved_at: float
    ttl_seconds: float | None
    payload_bytes: int
    title: str  # text of the payload's first "# " heading, or ""


def _resolve(db_path: str | None) -> str:
    return str(db_path) if db_path is not None else str(DB_PATH)


@contextmanager
def _connect(db_path: str | None, *, write: bool = False) -> Iterator[sqlite3.Connection]:
    """Open a connection, run one transaction (commit or roll back), always close."""
    path = _resolve(db_path)
    lock = _WRITE_LOCK if write else None
    if lock is not None:
        lock.acquire()
    try:
        conn = sqlite3.connect(path, timeout=10, isolation_level=None)
        try:
            conn.execute("PRAGMA busy_timeout = 10000")
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")
        finally:
            conn.close()
    finally:
        if lock is not None:
            lock.release()


def _legacy_target(path: Path) -> Path:
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    target = path.with_name(f"{path.stem}.legacy-{stamp}{path.suffix}")
    counter = 1
    while target.exists():
        target = path.with_name(f"{path.stem}.legacy-{stamp}-{counter}{path.suffix}")
        counter += 1
    return target


def _move_legacy_db(path: Path) -> Path:
    target = _legacy_target(path)
    os.replace(path, target)
    for suffix in ("-wal", "-shm"):
        side = Path(str(path) + suffix)
        if side.exists():
            os.replace(side, Path(str(target) + suffix))
    print(f"[*] Legacy or unreadable cache found; moved {path.name} to {target.name}", flush=True)
    return target


def init_cache(db_path: str | None = None) -> None:
    path = Path(_resolve(db_path))
    with _WRITE_LOCK:
        if path.exists():
            conn = sqlite3.connect(str(path), timeout=10)
            try:
                columns = [row[1] for row in conn.execute("PRAGMA table_info(cache)")]
            except sqlite3.DatabaseError:
                columns = None  # not a database (corrupt or truncated file)
            finally:
                conn.close()
            if columns is None or (columns and "query_key" not in columns):
                _move_legacy_db(path)

        conn = sqlite3.connect(str(path), timeout=10, isolation_level=None)
        try:
            conn.execute("PRAGMA busy_timeout = 10000")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS cache (
                    query_key        TEXT PRIMARY KEY,
                    normalized_query TEXT NOT NULL,
                    payload          TEXT NOT NULL,
                    saved_at         REAL NOT NULL,
                    ttl_seconds      REAL,
                    source_type      TEXT NOT NULL,
                    source_ref       TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_cache_source ON cache(source_type)")
            conn.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS cache_fts "
                "USING fts5(query_key UNINDEXED, normalized_query, payload)"
            )
            conn.execute("COMMIT")
        finally:
            conn.close()
        removed = prune_expired(db_path=str(path))
        if removed:
            print(f"[*] Pruned {removed} expired cache row(s).", flush=True)


def _payload_problem(payload: str) -> str | None:
    if not isinstance(payload, str) or not payload.strip():
        return "empty payload"
    problems = validate_gemtext(payload)
    if problems:
        return problems[0]
    if len(payload.encode("utf-8")) + MAX_FOOTER_BYTES >= GEMTEXT_BYTE_LIMIT:
        return f"payload leaves no room for the footer under {GEMTEXT_BYTE_LIMIT} bytes"
    if any(_is_footer_line(line) for line in payload.split("\n")):
        return "payload contains a '> source:' footer line; footers are added at response time"
    if any(_is_notice_line(line) for line in payload.split("\n")):
        return "payload contains a '> Emergency:' line; it is added at response time"
    return None


def save_to_cache(
    query: str,
    payload: str,
    *,
    source_type: str = LIVE_CACHE,
    source_ref: str = "",
    ttl_seconds: float | None = None,
    now: float | None = None,
    db_path: str | None = None,
) -> bool:
    """Upsert one row and its FTS row in a single transaction. Returns False if refused."""
    if source_type not in SOURCE_TYPES:
        return False
    normalized = normalize_query(query)
    if not normalized or _payload_problem(payload) is not None:
        return False
    key = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    saved_at = time.time() if now is None else float(now)
    if source_type == SEED_PACK:
        ttl: float | None = None
    else:
        ttl = float(ttl_seconds) if ttl_seconds is not None else classify_ttl(query)
    ref = "".join(ch for ch in str(source_ref) if not _is_bad_char(ch))

    try:
        with _connect(db_path, write=True) as conn:
            row = conn.execute(
                "SELECT source_type FROM cache WHERE query_key = ?", (key,)
            ).fetchone()
            if row is not None and row[0] == SEED_PACK and source_type == LIVE_CACHE:
                return False
            conn.execute(
                """
                INSERT INTO cache (query_key, normalized_query, payload, saved_at,
                                   ttl_seconds, source_type, source_ref)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(query_key) DO UPDATE SET
                    normalized_query = excluded.normalized_query,
                    payload = excluded.payload,
                    saved_at = excluded.saved_at,
                    ttl_seconds = excluded.ttl_seconds,
                    source_type = excluded.source_type,
                    source_ref = excluded.source_ref
                """,
                (key, normalized, payload, saved_at, ttl, source_type, ref),
            )
            conn.execute("DELETE FROM cache_fts WHERE query_key = ?", (key,))
            conn.execute(
                "INSERT INTO cache_fts (query_key, normalized_query, payload) VALUES (?, ?, ?)",
                (key, normalized, payload),
            )
        if now is None:
            _count_write_and_maybe_prune(_resolve(db_path))
        return True
    except sqlite3.Error as exc:
        print(f"[cache] save skipped ({type(exc).__name__}: {exc})", flush=True)
        return False


_ROW_COLUMNS = "c.query_key, c.normalized_query, c.payload, c.saved_at, c.ttl_seconds, c.source_type, c.source_ref"


def _is_fresh(source_type: str, saved_at: float, ttl_seconds: float | None, now: float) -> bool:
    if source_type == SEED_PACK:
        return True
    return ttl_seconds is not None and now < saved_at + ttl_seconds


def _digits(tokens: set[str]) -> set[str]:
    return {t for t in tokens if t.isdigit()}


def _tier2_term_problem(q_set: set[str], c_set: set[str]) -> str | None:
    """Why a candidate's keywords are too far from the query's for Tier 2, or None.

    A wrong-topic answer is worse than a live call, so the rules are strict:

    * at least ``TIER2_MIN_SHARED_TERMS`` significant terms in common;
    * no substitution: if each side has a term the other lacks ("napoleon army
      height" vs "napoleon army size"), the question is a different one;
    * the query adds no significant term: every non-stopword in the query must be in
      the cached query, so context such as "heart attack ... in the forest" never
      gets the generic "heart attack" answer (stopword/reordered variants still hit);
    * Jaccard similarity of the keyword sets at least ``TIER2_MIN_JACCARD``.
    """
    shared = q_set & c_set
    if len(shared) < TIER2_MIN_SHARED_TERMS:
        return "too few shared terms"
    q_extra, c_extra = q_set - c_set, c_set - q_set
    if q_extra and c_extra:
        return "substituted term"
    if q_extra:
        return "query adds terms the cached answer does not cover"
    if len(shared) / len(q_set | c_set) < TIER2_MIN_JACCARD:
        return "low Jaccard similarity"
    return None


def _bm25_ratio(conn: sqlite3.Connection, row_key: str, score: float, c_set: set[str]) -> float:
    """``score`` (query vs row) divided by the row's own best BM25 score, in [0, 1].

    FTS5 ``bm25()`` is negative (more negative = better) and its scale depends on the
    corpus (IDF is clamped to 1e-6 for terms in over half the rows), so an absolute
    threshold would accept or reject the same pair depending on what else is cached.
    Dividing by the row's self-score cancels the scale: the result is the IDF-weighted
    share of the row's terms the query matched. Returns 0.0 if it can't be computed.
    """
    expr = fts_match_expression(sorted(c_set))
    if expr is None or score is None or score >= 0:
        return 0.0
    row = conn.execute(
        f"SELECT bm25(cache_fts, {_BM25_WEIGHTS}) FROM cache_fts "
        "WHERE cache_fts MATCH ? AND query_key = ?",
        (expr, row_key),
    ).fetchone()
    if row is None or row[0] is None or row[0] >= 0:
        return 0.0
    return min(1.0, float(score) / float(row[0]))


def fts_match_expression(terms: list[str]) -> str | None:
    """FTS5 MATCH string for ``terms`` (normally ``keywords()`` output), or None.

    Each term becomes a double-quoted FTS5 string with quotes and NULs removed, so
    operators such as AND/OR/NOT/NEAR, ``*``, ``^``, ``:``, ``-`` and parentheses are
    matched as plain text and can't cause an FTS5 syntax error. The string is still
    passed as a bound ``?`` parameter.
    """
    cleaned = [str(t).replace('"', "").replace("\x00", "") for t in terms]
    cleaned = [t for t in cleaned if t.strip()]
    if not cleaned:
        return None
    return "normalized_query : (" + " OR ".join(f'"{t}"' for t in cleaned) + ")"


def lookup_cache(
    query: str, *, now: float | None = None, db_path: str | None = None
) -> CacheHit | None:
    """Tier 1 exact normalized match, then Tier 2 guarded FTS5 match. Never raises."""
    try:
        normalized = normalize_query(query)
        if not normalized:
            return None
        path = _resolve(db_path)
        if not os.path.exists(path):
            return None
        current = time.time() if now is None else float(now)
        key = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
        q_keywords = keywords(normalized)

        with _connect(path) as conn:
            row = conn.execute(
                f"SELECT {_ROW_COLUMNS} FROM cache c WHERE c.query_key = ?", (key,)
            ).fetchone()
            if row is not None and _is_fresh(row[5], row[3], row[4], current):
                return CacheHit(row[2], row[5], row[1], 1, row[3], row[6])
            if len(q_keywords) < 2:
                return None
            match = fts_match_expression(q_keywords)
            if match is None:
                return None
            try:
                # Expired rows and the query's own row are filtered in SQL, so they
                # can't fill the LIMIT and hide a fresh candidate.
                candidates = conn.execute(
                    f"SELECT {_ROW_COLUMNS}, bm25(cache_fts, {_BM25_WEIGHTS}) AS score "
                    "FROM cache_fts f JOIN cache c "
                    "ON c.query_key = f.query_key WHERE cache_fts MATCH ? "
                    "AND c.query_key != ? "
                    "AND (c.source_type = ? OR (c.ttl_seconds IS NOT NULL "
                    "AND ? < c.saved_at + c.ttl_seconds)) "
                    "ORDER BY score LIMIT ?",
                    (match, key, SEED_PACK, current, TIER2_CANDIDATES),
                ).fetchall()
            except sqlite3.OperationalError:
                return None

            q_set = set(q_keywords)
            q_time = is_time_sensitive(normalized)
            best: tuple[tuple[float, float, bool, float], tuple] | None = None
            for cand in candidates:
                if cand[0] == key or not _is_fresh(cand[5], cand[3], cand[4], current):
                    continue
                c_set = set(keywords(cand[1]))
                if _tier2_term_problem(q_set, c_set) is not None:
                    continue
                if _digits(q_set) != _digits(c_set):
                    continue
                if (q_set & NEGATIONS) != (c_set & NEGATIONS):
                    continue
                if is_time_sensitive(cand[1]) != q_time:
                    continue
                ratio = _bm25_ratio(conn, cand[0], cand[7], c_set)
                if ratio < TIER2_MIN_BM25_RATIO:
                    continue
                jaccard = len(q_set & c_set) / len(q_set | c_set)
                rank = (jaccard, ratio, cand[5] == SEED_PACK, cand[3])
                if best is None or rank > best[0]:
                    best = (rank, cand)
        if best is None:
            return None
        cand = best[1]
        return CacheHit(cand[2], cand[5], cand[1], 2, cand[3], cand[6])
    except (sqlite3.Error, ValueError, UnicodeError) as exc:
        print(f"[cache] lookup skipped ({type(exc).__name__}: {exc})", flush=True)
        return None


PRUNE_EVERY_WRITES = 50
_writes_since_prune: dict[str, int] = {}


def _count_write_and_maybe_prune(path: str) -> None:
    """Prune once every ``PRUNE_EVERY_WRITES`` real-clock writes to the same file.

    Runs inline on the writing thread (no background thread). Only writes stamped
    with the real clock count, so rows saved with a synthetic ``now`` are judged
    by the same clock that stamped them.
    """
    with _WRITE_LOCK:
        count = _writes_since_prune.get(path, 0) + 1
        if count < PRUNE_EVERY_WRITES:
            _writes_since_prune[path] = count
            return
        _writes_since_prune[path] = 0
    prune_expired(db_path=path)


_EXPIRED_WHERE = "source_type != ? AND (ttl_seconds IS NULL OR saved_at + ttl_seconds <= ?)"


def prune_expired(*, now: float | None = None, db_path: str | None = None) -> int:
    """Delete expired non-seed rows (expires_at = saved_at + ttl_seconds <= now).

    Matches ``_is_fresh``: a row is fresh only while ``now < saved_at + ttl``, and a
    non-seed row with no TTL is never fresh. Seed packs are never deleted. The FTS5
    rows go in the same transaction (there are no triggers), so ``cache`` and
    ``cache_fts`` stay consistent. Returns the number of cache rows deleted.
    """
    path = _resolve(db_path)
    if not os.path.exists(path):
        return 0
    current = time.time() if now is None else float(now)
    try:
        with _connect(path, write=True) as conn:
            conn.execute(
                f"DELETE FROM cache_fts WHERE query_key IN "
                f"(SELECT query_key FROM cache WHERE {_EXPIRED_WHERE})",
                (SEED_PACK, current),
            )
            return conn.execute(f"DELETE FROM cache WHERE {_EXPIRED_WHERE}", (SEED_PACK, current)).rowcount
    except sqlite3.Error as exc:
        print(f"[cache] prune skipped ({type(exc).__name__}: {exc})", flush=True)
        return 0


def clear_live_cache(db_path: str | None = None) -> int:
    with _connect(db_path, write=True) as conn:
        conn.execute(
            "DELETE FROM cache_fts WHERE query_key IN "
            "(SELECT query_key FROM cache WHERE source_type = ?)",
            (LIVE_CACHE,),
        )
        cur = conn.execute("DELETE FROM cache WHERE source_type = ?", (LIVE_CACHE,))
        return cur.rowcount


def _first_heading(payload: str) -> str:
    for line in payload.split("\n"):
        if line.startswith("# "):
            return line[2:].strip()
    return ""


def get_cached_entries(
    source_type: str | None = None, *, db_path: str | None = None
) -> list[CacheEntry]:
    """List rows in insertion order (rowid), optionally filtered by ``source_type``."""
    path = _resolve(db_path)
    if not os.path.exists(path):
        return []
    sql = (
        "SELECT query_key, normalized_query, source_type, source_ref, saved_at, "
        "ttl_seconds, payload FROM cache"
    )
    params: tuple = ()
    if source_type is not None:
        sql += " WHERE source_type = ?"
        params = (source_type,)
    sql += " ORDER BY rowid"
    with _connect(path) as conn:
        rows = conn.execute(sql, params).fetchall()
    return [
        CacheEntry(r[0], r[1], r[2], r[3], r[4], r[5], len(r[6].encode("utf-8")), _first_heading(r[6]))
        for r in rows
    ]


def count_seed_packs(db_path: str | None = None) -> int:
    path = _resolve(db_path)
    if not os.path.exists(path):
        return 0
    with _connect(path) as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM cache WHERE source_type = ?", (SEED_PACK,)
        ).fetchone()[0]

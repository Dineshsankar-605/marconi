"""Regression tests for the latency / wire-accounting / framing / Tier 2 / benchmark upgrade.

No live network: Gemini is a fake ``genai.Client``, HTTPS is ``httpx.MockTransport``,
and every cache test runs on an isolated copy of the seeded DB (``fresh_db``).
"""

from __future__ import annotations

import asyncio
import gzip
import json
import sqlite3
import sys
import unicodedata
import zlib
from urllib.parse import quote

import httpx
import pytest
from fastapi.testclient import TestClient
from google.genai import types
from hypothesis import given
from hypothesis import strategies as st

import benchmark
import cache
import server
import web_app

GOOD_AI_TEXT = "# Answer\n* A short fact.\n* Another fact."
VOCAB_A = ["river", "mountain", "quantum", "engine", "garden", "violin", "copper", "glacier"]
VOCAB_B = ["falcon", "marble", "nickel", "prism", "quartz", "rubber", "timber", "velvet"]


def search(query: str) -> server.GeminiResponse:
    return server.route_request(f"gemini://localhost/search?{quote(query, safe='')}\r\n".encode())


# ===========================================================================
# 1. AI generation config (fake client, no live API)
# ===========================================================================

class FakeModels:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls: list[dict] = []

    def generate_content(self, *, model, contents, config=None):
        self.calls.append({"model": model, "contents": contents, "config": config})
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return type("Resp", (), {"text": outcome})()


class FakeAPIError(Exception):
    def __init__(self, code: int, message: str = "error"):
        super().__init__(f"{code} {message}")
        self.code = code


def install_fake_client(monkeypatch, outcomes):
    models = FakeModels(outcomes)
    created: list[dict] = []

    class FakeClient:
        def __init__(self, **kwargs):
            created.append(kwargs)
            self.models = models

    monkeypatch.setattr(server.genai, "Client", FakeClient)
    return models, created


def test_generation_config_is_tight_and_low_latency():
    config = server.generation_config()
    assert 340 <= config.max_output_tokens <= 360
    assert config.thinking_config.thinking_level == types.ThinkingLevel.MINIMAL
    assert not config.thinking_config.include_thoughts
    assert config.thinking_config.thinking_budget is None  # never sent together with a level
    assert server.generation_config(thinking=False).thinking_config is None


def test_fastest_model_first_and_chain_unchanged():
    assert server.GEMINI_MODELS == ("gemini-3.5-flash-lite", "gemini-3.8-flash", "gemini-3.6-flash")
    assert "flash-lite" in server.GEMINI_MODELS[0]


def test_call_gemini_sends_config_timeout_and_no_sdk_retries(monkeypatch):
    models, created = install_fake_client(monkeypatch, ["# Hi\n* fact"])
    assert server.call_gemini("gemini-3.5-flash-lite", "prompt", "k") == "# Hi\n* fact"
    (call,) = models.calls
    assert call["model"] == "gemini-3.5-flash-lite" and call["contents"] == "prompt"
    assert call["config"].max_output_tokens == server.MAX_OUTPUT_TOKENS
    assert call["config"].thinking_config.thinking_level == types.ThinkingLevel.MINIMAL
    options = created[0]["http_options"]
    assert options.timeout == server.MODEL_TIMEOUT_MS
    assert options.retry_options.attempts == 1


def test_call_gemini_retries_once_without_thinking_on_400(monkeypatch):
    models, _ = install_fake_client(monkeypatch, [FakeAPIError(400, "thinking_level not supported"), "# A\n* b"])
    assert server.call_gemini("m", "p", "k") == "# A\n* b"
    assert [c["config"].thinking_config is None for c in models.calls] == [False, True]
    assert all(c["config"].max_output_tokens == server.MAX_OUTPUT_TOKENS for c in models.calls)

    models, _ = install_fake_client(monkeypatch, [FakeAPIError(400), FakeAPIError(400)])
    with pytest.raises(FakeAPIError):
        server.call_gemini("m", "p", "k")
    assert len(models.calls) == 2  # exactly one retry, then the chain moves on


@pytest.mark.parametrize("error", [FakeAPIError(429, "RESOURCE_EXHAUSTED"), FakeAPIError(503), TimeoutError()])
def test_call_gemini_does_not_retry_other_errors(monkeypatch, error):
    models, _ = install_fake_client(monkeypatch, [error, "unused"])
    with pytest.raises(type(error)):
        server.call_gemini("m", "p", "k")
    assert len(models.calls) == 1


def test_config_rejection_on_every_model_still_degrades_gracefully(fresh_db, monkeypatch):
    install_fake_client(monkeypatch, [FakeAPIError(400)] * 6)
    monkeypatch.setattr(server, "web_search", lambda q: [{"title": "T", "body": "Useful fact."}])
    monkeypatch.setattr(server, "_cooldown_until", 0.0)
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    with fresh_db():
        resp = search("river glacier")
    assert resp.status == 20 and resp.source == "fallback_snippet"


# ===========================================================================
# 2. Gemini framing: trailing CRLF inside the 1,300-byte UTF-8 ceiling
# ===========================================================================

MULTIBYTE = ["\u00e9", "\u65e5", "\U0001f30d", "a\u0301", "\u0928\u092e", "x"]
long_text = st.lists(st.sampled_from(MULTIBYTE + [" ", "\n", "* ", "# ", "> "]), min_size=1, max_size=1500).map("".join)


@given(raw=long_text, label=st.sampled_from(cache.SEARCH_LABELS))
def test_footer_crlf_counts_inside_byte_limit(raw, label):
    body = cache.to_gemtext(raw, title="t", max_bytes=server.BODY_BUDGET)
    text = cache.render_answer(body, label)
    data = text.encode("utf-8")
    assert len(data) < cache.GEMTEXT_BYTE_LIMIT
    assert data.endswith(f"\n> source: {label}\r\n".encode())
    data.decode("utf-8", errors="strict")
    assert cache.validate_gemtext(text) == []
    assert cache.split_footer(text) == (body, label)


# One byte more than a body may have with the longest footer: it must be re-cut, not sent.
OVER_LIMIT_BODY_BYTES = cache.GEMTEXT_BYTE_LIMIT - cache.MAX_FOOTER_BYTES + 1  # 1272


def legacy_body(unit: str) -> str:
    head = "# Legacy\n* "
    body = head + unit * ((OVER_LIMIT_BODY_BYTES - len(head.encode())) // len(unit.encode()))
    body += "x" * (OVER_LIMIT_BODY_BYTES - len(body.encode()))
    assert len(body.encode()) == OVER_LIMIT_BODY_BYTES
    return body


@pytest.mark.parametrize("unit", ["\u00e9", "\u65e5", "\U0001f30d"])
def test_legacy_payload_at_old_limit_is_recut_not_split(unit):
    body = legacy_body(unit)
    text = cache.render_answer(body, "fallback_snippet")
    data = text.encode("utf-8")
    assert len(data) < cache.GEMTEXT_BYTE_LIMIT and data.endswith(b"\r\n")
    data.decode("utf-8", errors="strict")
    assert cache.validate_gemtext(text) == []
    assert text.startswith("# Legacy\n* " + unit)


def test_legacy_oversized_row_is_served_under_limit(fresh_db, monkeypatch):
    with fresh_db() as path:
        body = legacy_body("\u65e5")
        conn = sqlite3.connect(str(path))
        try:
            key = cache.query_key("river glacier")
            conn.execute("INSERT INTO cache VALUES (?, ?, ?, ?, ?, ?, ?)",
                         (key, "river glacier", body, 1.0, None, cache.SEED_PACK, "legacy"))
            conn.execute("INSERT INTO cache_fts VALUES (?, ?, ?)", (key, "river glacier", body))
            conn.commit()
        finally:
            conn.close()
        wire = search("river glacier").to_bytes()
    assert wire.startswith(b"20 text/gemini; charset=utf-8\r\n")
    body_bytes = wire.split(b"\r\n", 1)[1]
    assert len(body_bytes) < cache.GEMTEXT_BYTE_LIMIT and body_bytes.endswith(b"\n> source: seed_pack\r\n")
    body_bytes.decode("utf-8", errors="strict")


def test_every_search_label_ends_with_crlf_and_stores_raw_gemtext(fresh_db, fake_backend):
    with fresh_db() as path, fake_backend(snippets=[{"title": "T", "body": "B"}],
                                         gemini={server.GEMINI_MODELS[0]: GOOD_AI_TEXT}) as fb:
        seed = search("Why is the sky blue?")
        live = search("river glacier lantern")
        hit = search("river glacier lantern")
        fb.gemini = {}
        fallback = search("copper violin")
        conn = sqlite3.connect(str(path))
        try:
            payloads = [r[0] for r in conn.execute("SELECT payload FROM cache")]
        finally:
            conn.close()
    for resp, label in ((seed, "seed_pack"), (live, "live_ai"), (hit, "cache_hit"), (fallback, "fallback_snippet")):
        wire = resp.to_bytes()
        assert wire.endswith(f"\n> source: {label}\r\n".encode()), label
        assert len(resp.body) < cache.GEMTEXT_BYTE_LIMIT
    assert GOOD_AI_TEXT in payloads
    assert all("> source:" not in p and not p.endswith("\r\n") for p in payloads)


def test_footer_with_crlf_is_refused_by_storage(fresh_db):
    with fresh_db():
        assert cache.save_to_cache("river glacier", "# t\n* ok\n> source: live_ai\r\n") is False
        assert cache.save_to_cache("river glacier", "# t\n* ok\r\n> source: cache_hit") is False
        assert cache.lookup_cache("river glacier") is None


# ===========================================================================
# 3. Query normalization and Tier 2 precision
# ===========================================================================

@pytest.mark.parametrize("variant", [
    "napoleon height", "  Napoleon   HEIGHT?? ", "napoleon height.", "NAPOLEON\theight!",
    "napoleon height ?", "Napoleon\u3000Height\u3002", "napoleon\n\nheight...",
])
def test_formatting_variants_hit_tier1(fresh_db, variant):
    with fresh_db():
        assert cache.save_to_cache("Napoleon height?", "# Napoleon height\n* 1.69 m", now=1.0)
        hit = cache.lookup_cache(variant, now=2.0)
    assert hit is not None and hit.tier == 1 and hit.matched_query == "napoleon height"
    assert cache.normalize_query(variant) == "napoleon height"


@pytest.mark.parametrize("cached, probe", [
    ("napoleon army size", "napoleon height"),
    ("napoleon height", "napoleon army size"),
    ("napoleon army size", "napoleon army height"),  # substitution
    ("battle waterloo napoleon army size", "battle waterloo napoleon army height"),  # long substitution
    ("napoleon height", "napoleon height army"),  # 2-term cache extended by a new topic word
    ("mars distance sun", "mars distance earth"),
    ("python list sort", "python list"),  # rarity: see the BM25 ratio test below
])
def test_near_miss_queries_never_hit_wrong_topic(fresh_db, cached, probe):
    with fresh_db():
        assert cache.save_to_cache(cached, f"# {cached}\n* answer", now=1.0)
        if cached == "python list sort":  # make "python"/"list" common, "sort" rare
            for i in range(12):
                assert cache.save_to_cache(f"python list w{i}x", f"# p{i}\n* x", now=1.0)
        hit = cache.lookup_cache(probe, now=2.0)
    assert hit is None or hit.matched_query != cache.normalize_query(cached), (probe, hit)


def test_near_miss_goes_to_live_ai(fresh_db, fake_backend):
    with fresh_db(), fake_backend(gemini={server.GEMINI_MODELS[0]: GOOD_AI_TEXT}) as fb:
        assert cache.save_to_cache("napoleon army size", "# Army\n* 600,000 in 1812")
        resp = search("napoleon height")
    assert resp.source == "live_ai" and fb.gemini_calls == [server.GEMINI_MODELS[0]]
    assert "600,000" not in resp.body.decode()


def test_close_variants_still_hit_tier2(fresh_db):
    with fresh_db():
        assert cache.save_to_cache("napoleon army size", "# Army\n* big", now=1.0)
        assert cache.save_to_cache("river glacier lantern", "# R\n* x", now=1.0)
        reorder = cache.lookup_cache("size of napoleon army", now=2.0)  # same keyword set, Tier 2
        subset = cache.lookup_cache("napoleon army", now=2.0)
        extended = cache.lookup_cache("river glacier lantern walnut", now=2.0)
    assert reorder is not None and reorder.matched_query == "napoleon army size"
    assert subset is not None and subset.tier == 2 and subset.matched_query == "napoleon army size"
    assert extended is None  # "walnut" is new context the cached answer does not cover


def test_bm25_ratio_rejects_matches_carried_by_common_terms(fresh_db):
    with fresh_db():
        assert cache.save_to_cache("napoleon army size", "# Army\n* big", now=1.0)
        alone = cache.lookup_cache("napoleon army", now=2.0)
        for i in range(12):  # "napoleon" and "army" now appear in most rows
            assert cache.save_to_cache(f"napoleon army w{i}x", f"# N{i}\n* x", now=1.0)
        crowded = cache.lookup_cache("napoleon army", now=2.0)
    assert alone is not None and alone.matched_query == "napoleon army size"
    assert crowded is None  # every candidate's distinguishing term is unmatched and rare


@pytest.mark.parametrize("q, c, problem", [
    ({"a", "b"}, {"a", "c"}, "too few shared terms"),
    ({"a", "b", "c"}, {"a", "b", "d"}, "substituted term"),
    ({"a", "b", "x"}, {"a", "b"}, "query adds terms the cached answer does not cover"),
    ({"a", "b", "c", "x", "y"}, {"a", "b", "c"}, "query adds terms the cached answer does not cover"),
    ({"a", "b"}, {"a", "b", "c", "d"}, "low Jaccard similarity"),
    ({"a", "b", "c", "x"}, {"a", "b", "c"}, "query adds terms the cached answer does not cover"),
    ({"a", "b"}, {"a", "b", "c"}, None),
])
def test_tier2_term_rules(q, c, problem):
    assert cache._tier2_term_problem(q, c) == problem


@given(
    words=st.lists(st.sampled_from(VOCAB_A), min_size=2, max_size=6, unique=True),
    index=st.integers(0, 5),
    replacement=st.sampled_from(VOCAB_B),
)
def test_substituted_term_never_matches(fresh_db, words, index, replacement):
    cached = " ".join(words)
    probe_words = list(words)
    probe_words[index % len(words)] = replacement
    with fresh_db():
        assert cache.save_to_cache(cached, f"# {cached}\n* answer", now=1.0)
        hit = cache.lookup_cache(" ".join(probe_words), now=2.0)
    assert hit is None or hit.matched_query != cached


@given(words=st.lists(st.sampled_from(VOCAB_A), min_size=1, max_size=5, unique=True),
       data=st.data())
def test_normalization_variants_are_idempotent_and_equal(words, data):
    base = " ".join(words)
    pad = data.draw(st.sampled_from(["", " ", "\t", "  \n"]))
    sep = data.draw(st.sampled_from([" ", "  ", "\t", " \u3000 "]))
    tail = data.draw(st.sampled_from(["", "?", ".", "??", "!?", " .", "\u3002"]))
    variant = pad + sep.join(w.upper() if data.draw(st.booleans()) else w for w in words) + tail + pad
    assert cache.normalize_query(variant) == base
    assert cache.normalize_query(cache.normalize_query(variant)) == base


# ===========================================================================
# 4. HTTPS wire-byte accounting and html_preview (mocked transport)
# ===========================================================================

HTML = (
    "<!DOCTYPE html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
    "<title>Search results \u2014 Wikipedia</title>"
    "<script>window.RLQ=[];(function(){var a=1;})();</script>"
    "<link rel=\"stylesheet\" href=\"/w/load.php?modules=site.styles\">"
    "<style>.mw-body{margin:0}</style></head><body>"
    + "<div class=\"result\">\u65e5\u672c result text</div>\n" * 400
    + "</body></html>"
).encode("utf-8")


def streamed(body: bytes, chunk: int = 700):
    async def gen():
        for i in range(0, len(body), chunk):
            yield body[i:i + chunk]

    return gen()


class _Progress:
    def __init__(self):
        self.bytes, self.total, self.phase = 0, None, "waiting"

    def update(self, *, bytes_=None, phase=None, force=False):
        if bytes_ is not None:
            self.bytes = bytes_


def fetch(handler, url="https://en.wikipedia.org/w/index.php?search=sky"):
    seen: list[httpx.Request] = []

    def recording(request):
        seen.append(request)
        return handler(request)

    async def run():
        async with web_app._new_http_client(httpx.MockTransport(recording)) as http:
            link = web_app.LinkSimulator(web_app.PROFILES["wifi"])
            return await web_app._fetch_https_once(http, url, link, _Progress(), 0.0, first=True)

    return asyncio.run(run()), seen


def deflate_raw(data: bytes) -> bytes:
    c = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    return c.compress(data) + c.flush()


@pytest.mark.parametrize("encoding, encode", [
    ("gzip", gzip.compress),
    ("deflate", zlib.compress),
    ("deflate", deflate_raw),
])
def test_compressed_wire_bytes_are_counted_not_decoded_size(encoding, encode):
    wire = encode(HTML)
    info, seen = fetch(lambda r: httpx.Response(
        200, content=streamed(wire), headers={"content-type": "text/html", "content-encoding": encoding}))
    assert seen[0].headers["accept-encoding"] == "gzip, deflate"
    assert info["content_encoding"] == encoding
    assert info["wire_body_bytes"] == info["body_bytes"] == len(wire) < len(HTML)
    assert info["decompressed_bytes"] == len(HTML)
    assert info["decompressed_capped"] is False
    assert info["wire_headers_bytes"] == info["header_bytes"] > 0
    assert info["bytes"] == info["wire_headers_bytes"] + info["wire_body_bytes"]
    assert info["html_preview"] == HTML[:450].decode("utf-8", errors="ignore")
    assert info["html_preview"].startswith("<!DOCTYPE html>") and "<script>" in info["html_preview"]


def test_identity_and_undecodable_encodings():
    info, _ = fetch(lambda r: httpx.Response(200, content=streamed(HTML)))
    assert info["content_encoding"] == "identity" and info["decompressed_bytes"] is None
    assert info["wire_body_bytes"] == len(HTML) and info["html_preview"].startswith("<!DOCTYPE")

    opaque = b"\x8b\x0b\x80" + bytes(range(256)) * 4
    info, _ = fetch(lambda r: httpx.Response(200, content=streamed(opaque), headers={"content-encoding": "br"}))
    assert info["content_encoding"] == "br" and info["wire_body_bytes"] == len(opaque)
    assert info["decompressed_bytes"] is None and info["html_preview"] is None

    info, _ = fetch(lambda r: httpx.Response(200, content=streamed(b"not gzip at all" * 10),
                                             headers={"content-encoding": "gzip"}))
    assert info["wire_body_bytes"] == 150 and info["html_preview"] is None and info["decompressed_bytes"] is None


def test_decompression_bomb_is_bounded(monkeypatch):
    monkeypatch.setattr(web_app, "MAX_DECOMPRESSED_BYTES", 100_000)
    bomb = gzip.compress(b"<p>" + b"\0" * 20_000_000)
    info, _ = fetch(lambda r: httpx.Response(200, content=streamed(bomb, 4096), headers={"content-encoding": "gzip"}))
    assert info["wire_body_bytes"] == len(bomb)  # still the full compressed size
    assert info["decompressed_capped"] is True
    assert 100_000 <= info["decompressed_bytes"] < 100_000 + web_app.INFLATE_STEP
    assert info["html_preview"] == "<p>"  # NULs stripped


def test_redirect_to_article_vs_search_shell():
    def handler(request):
        if request.url.path == "/w/index.php":
            return httpx.Response(302, headers={"location": "/wiki/Rayleigh_scattering"}, content=streamed(b"moved"))
        return httpx.Response(200, content=streamed(HTML))

    article, _ = fetch(handler)
    assert article["final_url"] == article["url"] == "https://en.wikipedia.org/wiki/Rayleigh_scattering"
    assert article["redirect_count"] == article["redirects"] == 1
    assert article["is_search_page"] is False
    assert article["wire_body_bytes"] == len(b"moved") + len(HTML)  # every hop counts
    assert article["html_preview"].startswith("<!DOCTYPE")  # final response only

    shell, _ = fetch(lambda r: httpx.Response(200, content=streamed(HTML)))
    assert shell["is_search_page"] is True and shell["redirect_count"] == 0


@pytest.mark.parametrize("url, expected", [
    ("https://en.wikipedia.org/w/index.php?search=sky", True),
    ("https://en.wikipedia.org/wiki/Special:Search?search=sky", True),
    ("https://en.wikipedia.org/wiki/Special%3ASearch?search=sky", True),
    ("https://en.wikipedia.org/wiki/Sky", False),
    ("https://en.m.wikipedia.org/wiki/Napoleon", False),
    ("https://html.duckduckgo.com/html/?q=sky", True),
    ("https://example.com/", False),
])
def test_is_search_results_page(url, expected):
    assert web_app.is_search_results_page(url) is expected


@given(raw=st.binary(max_size=2000))
def test_preview_is_strictly_truncated_and_inert(raw):
    out = web_app.sanitize_preview(raw)
    assert len(out.encode("utf-8")) <= web_app.HTML_PREVIEW_BYTES
    assert all(ch in "\n\t" or unicodedata.category(ch) not in ("Cc", "Cf", "Cs") for ch in out)
    assert "\r" not in out


@pytest.mark.parametrize("unit", ["\u00e9", "\u65e5", "\U0001f30d"])
def test_preview_never_splits_multibyte_characters(unit):
    raw = ("<p>" + unit * 400).encode("utf-8")
    out = web_app.sanitize_preview(raw)
    size = len(out.encode("utf-8"))
    assert size <= 450 and size > 450 - len(unit.encode())
    assert out == "<p>" + unit * ((450 - 3) // len(unit.encode()))
    assert web_app.sanitize_preview("a\r\nb\rc\x00d\x1b[31m\u202ee".encode()) == "a\nb\ncd[31me"


def test_race_done_event_carries_wire_telemetry(fresh_db, monkeypatch):
    async def fake_gemini(url, **kwargs):
        raw = b"20 text/gemini; charset=utf-8\r\n# A\n* b\n> source: seed_pack\r\n"
        return web_app.GeminiResult(20, server.GEMTEXT_MIME, raw.split(b"\r\n", 1)[1], raw, "TLSv1.3", 1.0, 1.0)

    wire = gzip.compress(HTML)
    monkeypatch.setattr(web_app, "gemini_fetch", fake_gemini)
    monkeypatch.setattr(web_app.app.state, "http", web_app._new_http_client(httpx.MockTransport(
        lambda r: httpx.Response(200, content=streamed(wire), headers={"content-encoding": "gzip"}))), raising=False)
    with fresh_db(), TestClient(web_app.app).stream(
            "GET", "/api/race", params={"q": "why is the sky blue", "profile": "wifi"}) as resp:
        text = resp.read().decode()
    events = [(b.split("\n")[0][7:], json.loads(b.split("\n")[1][6:])) for b in text.split("\n\n") if b.strip()]
    https = next(d for n, d in events if n == "done" and d["side"] == "https")
    for field in ("url", "http_status", "header_bytes", "body_bytes", "bytes", "redirects", "ttfb_ms", "truncated"):
        assert field in https, field  # backwards-compatible fields kept
    assert https["wire_body_bytes"] == len(wire) and https["decompressed_bytes"] == len(HTML)
    assert https["content_encoding"] == "gzip" and https["is_search_page"] is True
    assert https["final_url"] == https["url"] and https["redirect_count"] == 0
    assert len(https["html_preview"].encode()) <= 450
    assert events[-1][1]["https_bytes"] == https["bytes"]


# ===========================================================================
# 5. Benchmark: protocol overhead vs payload size
# ===========================================================================

def test_plain_https_exchange_carries_identical_body():
    body = "# Sky\n* Rayleigh \u65e5\n> source: seed_pack\r\n".encode()
    request, response = benchmark.plain_https_exchange("why is the sky blue", body)
    assert request.startswith(b"GET /search?q=why%20is%20the%20sky%20blue HTTP/1.1\r\nHost: localhost\r\n")
    assert request.endswith(b"\r\n\r\n")
    head, sep, rest = response.partition(b"\r\n\r\n")
    assert sep and rest == body
    assert head.startswith(b"HTTP/1.1 200 OK\r\n")
    assert f"Content-Length: {len(body)}".encode() in head
    assert b"Content-Type: text/plain; charset=utf-8" in head


def test_protocol_vs_payload_lines():
    lines = benchmark.protocol_vs_payload_lines(2000, 3000, 900, 90_900)
    text = "\n".join(lines)
    assert "1,000 B (33%) saved by the protocol alone" in text
    assert "90,000 B (99%) saved by the minimal Gemtext payload" in text
    offline = "\n".join(benchmark.protocol_vs_payload_lines(2000, 3000, 900, None))
    assert "run with `--https`" in offline


def test_benchmark_offline_run_prints_reference_row(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["benchmark.py"])
    assert benchmark.main() == 0
    out = capsys.readouterr().out
    rows = {line.split(" | ")[0].lstrip("| "): line for line in out.splitlines() if line.startswith("| ")}
    gemini = int(rows["Full Gemini fetch over TLS 1.3, ECDSA P-256"].split(" | ")[1].replace(",", ""))
    same = next(v for k, v in rows.items() if k.startswith("HTTPS fetch of the same"))
    https_same = int(same.split(" | ")[1].replace(",", ""))
    assert https_same > gemini
    assert "saved by the protocol alone" in out
    assert "Seed pack response (smallest)" in out  # existing rows still printed

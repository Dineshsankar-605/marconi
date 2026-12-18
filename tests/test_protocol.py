"""Protocol and safety tests for SeaLite (RFC 1436 menus, verified packs, offline cache)."""

import re
import socket
import sqlite3
import string

import pytest
from hypothesis import given
from hypothesis import strategies as st

import client
import seed_cache
import server

TERMINATOR = "\r\n.\r\n"
ERROR_PREFIXES = ("ERROR:", "AI Error:")
NO_MATCH = "NO VERIFIED OFFLINE MATCH"
PRELOADED = sorted(client.PRELOADED_PACK_SELECTORS)
PRELOADED_LOWER = {s.lower() for s in PRELOADED}
TOKEN_RE = re.compile(r"[a-z0-9]+")


# ---------- helpers ----------
def cache_rows(path) -> dict[str, tuple[str, str, str]]:
    conn = sqlite3.connect(path)
    try:
        rows = conn.execute("SELECT selector, payload, source_type, source_ref FROM cache").fetchall()
    finally:
        conn.close()
    return {sel: (payload, st_, ref) for sel, payload, st_, ref in rows}


def fts_rows(path) -> list[tuple[str, str]]:
    conn = sqlite3.connect(path)
    try:
        return sorted(conn.execute("SELECT selector, payload FROM cache_fts").fetchall())
    finally:
        conn.close()


def verified_snapshot(path):
    rows = cache_rows(path)
    verified = {s: r for s, r in rows.items() if r[1] == "verified_pack"}
    fts = [r for r in fts_rows(path) if r[0] in verified]
    return verified, fts


# ---------- strategies ----------
FTS_NOISE = [
    "AND", "OR", "NOT", "NEAR", "NEAR(", "*", '"', "'", "(", ")", ":", "^", "-", "+",
    "/ask", ";", "--", "%", "\\", "\x00", "{", "}", "selector:", "payload:", "''", '""',
]

PACK_VOCAB = set(client.HIGH_SIGNAL_TERMS)
for _sel, _ref, _payload in seed_cache.MARITIME_PACKS:
    PACK_VOCAB.update(TOKEN_RE.findall(f"{_sel} {_payload}".lower()))

hostile_text = st.lists(
    st.one_of(
        st.text(),
        st.sampled_from(FTS_NOISE),
        st.sampled_from(sorted(client.HIGH_SIGNAL_TERMS)),
    ),
    max_size=12,
).map(" ".join)

# Noise that contributes no keyword overlapping the pack vocabulary (e.g. "NOT" -> "not" is in "DO NOT").
SAFE_NOISE = [n for n in FTS_NOISE if not set(client._extract_keywords(n)) & PACK_VOCAB]
non_ascii_noise = st.text(
    alphabet=st.characters(min_codepoint=128, exclude_categories=("Cs",)), min_size=1, max_size=6
).filter(lambda s: not TOKEN_RE.search(s.lower()))
unrelated_token = st.text(alphabet=string.ascii_lowercase + string.digits, min_size=2, max_size=12).filter(
    lambda t: t not in PACK_VOCAB
)
unrelated_query = st.tuples(
    st.sampled_from(["", "/ask "]),
    st.lists(
        st.one_of(unrelated_token, unrelated_token.map(str.upper), st.sampled_from(SAFE_NOISE), non_ascii_noise),
        min_size=1,
        max_size=10,
    ),
).map(lambda t: t[0] + " ".join(t[1]))

error_payload = st.tuples(
    st.text(alphabet=" \t\r\n", max_size=3),
    st.sampled_from(ERROR_PREFIXES),
    st.text(),
).map("".join)

ok_payload = st.text().filter(lambda p: not p.lstrip().startswith(ERROR_PREFIXES))
live_selector = st.text(min_size=1).map(lambda t: "/ask " + t).filter(lambda s: s.lower() not in PRELOADED_LOWER)


@st.composite
def case_variant(draw):
    original = draw(st.sampled_from(PRELOADED))
    flips = draw(st.lists(st.booleans(), min_size=len(original), max_size=len(original)))
    variant = "".join(c.upper() if f else c for c, f in zip(original, flips))
    if variant == original:
        variant = original.upper()
    return original, variant


# ---------- verified packs (Req 2.4-2.6) ----------
@pytest.mark.parametrize("selector,source_ref,payload", seed_cache.MARITIME_PACKS, ids=lambda v: str(v)[:40])
def test_pack_payload_is_ascii_and_terminated(selector, source_ref, payload):
    assert payload.isascii(), selector
    assert payload.endswith(TERMINATOR), selector


def test_pack_selectors_match_preloaded_one_to_one():
    pack_selectors = [sel for sel, _, _ in seed_cache.MARITIME_PACKS]
    assert len(pack_selectors) == len(set(pack_selectors)) == 15
    assert set(pack_selectors) == client.PRELOADED_PACK_SELECTORS
    assert len(client.PRELOADED_PACK_SELECTORS) == 15


# ---------- RFC 1436 responses (Req 2.7-2.9) ----------
@pytest.mark.parametrize("selector", ["/ping", "/", "/water"])
def test_route_request_is_crlf_terminated(selector):
    response = server.route_request(selector)
    assert response.endswith(TERMINATOR)
    assert "\n" not in response.replace("\r\n", ""), "bare LF found"
    assert "\r" not in response.replace("\r\n", ""), "bare CR found"


@pytest.mark.parametrize("selector", ["/", "/water"])
def test_menu_lines_have_four_tab_fields(selector):
    lines = server.route_request(selector).split("\r\n")
    assert lines[-2:] == [".", ""]
    for line in lines[:-2]:
        fields = line.split("\t")
        assert len(fields) == 4, line
        assert line[0] in "i01", line
        assert fields[3] == "7070", line


def test_water_menu_points_at_verified_packs():
    for line in server.route_request("/water").split("\r\n")[:-2]:
        if line.startswith("0"):
            assert line.split("\t")[1] in client.PRELOADED_PACK_SELECTORS, line


# ---------- property-based safety (Req 2.10-2.14, 5.x) ----------
@given(query=hostile_text)
def test_p1_hostile_input_never_breaks_fts5(readonly_db, query):
    keywords = client._extract_keywords(query)
    assert all(re.fullmatch(r"[a-z0-9]{2,}", k) and k not in client.STOP_WORDS for k in keywords)
    result = client.search_offline_cache(query)
    assert len(result) == 4 and isinstance(result[1], bool)


@given(query=unrelated_query)
def test_p2_unrelated_query_never_false_matches(readonly_db, query):
    payload, found, matched, source_type = client.search_offline_cache(query)
    assert found is False
    assert matched == ""
    assert source_type == "none"
    assert NO_MATCH in payload


@given(selector=st.sampled_from(PRELOADED), payload=st.text())
def test_p3_save_never_overwrites_verified_pack(fresh_db, selector, payload):
    with fresh_db() as path:
        before = cache_rows(path)
        client.save_to_cache(selector, payload)
        assert cache_rows(path) == before


@given(selector=st.one_of(live_selector, st.sampled_from(PRELOADED)), payload=error_payload)
def test_p4_server_errors_are_never_cached(fresh_db, selector, payload):
    with fresh_db() as path:
        before_cache, before_fts = cache_rows(path), fts_rows(path)
        client.save_to_cache(selector, payload)
        assert cache_rows(path) == before_cache
        assert fts_rows(path) == before_fts


@given(entries=st.lists(st.tuples(live_selector, ok_payload), max_size=8, unique_by=lambda e: e[0]))
def test_p5_clear_live_cache_keeps_verified_packs(fresh_db, entries):
    with fresh_db() as path:
        verified_before = verified_snapshot(path)
        for selector, payload in entries:
            client.save_to_cache(selector, payload)
        live_count = sum(1 for r in cache_rows(path).values() if r[1] != "verified_pack")
        assert live_count == len(entries)

        assert client.clear_live_cache() == live_count
        rows = cache_rows(path)
        assert all(r[1] == "verified_pack" for r in rows.values())
        assert len(rows) == 15
        assert verified_snapshot(path) == verified_before


@given(pair=case_variant(), payload=ok_payload)
def test_p6_case_variants_cannot_shadow_verified_packs(fresh_db, monkeypatch_session_net, pair, payload):
    original, variant = pair
    with fresh_db() as path:
        before = cache_rows(path)
        client.save_to_cache(variant, payload)
        assert cache_rows(path) == before, "case-variant selector was cached next to a verified pack"

        for query in (original, variant):
            body, found, _, source_type = client.search_offline_cache(query)
            assert found and source_type == "verified_pack"
            assert body == before[original][0]

        body, is_online, _, source_type = client.SeaLiteApp._tls_request(None, variant)
        assert is_online is False and source_type == "verified_pack"
        assert body == before[original][0]


@pytest.fixture(scope="module")
def monkeypatch_session_net():
    """Fail loudly if any test tries to open a network connection."""

    def _blocked(*args, **kwargs):
        raise AssertionError("network access attempted during tests")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(socket, "create_connection", _blocked)
        yield

def test_repeat_query_is_served_from_sqlite_without_calling_server(fresh_db):
    """Second identical /ask must come from SQLite, not the server (and so not Gemini)."""
    selector = "/ask what is the boiling point of seawater"
    answer = "Seawater boils near 100 C. VERIFY with official guides.\r\n.\r\n"
    calls = []

    def _fake_connect(*args, **kwargs):
        calls.append(args)
        raise OSError("server unreachable in test")

    with fresh_db() as path:
        client.save_to_cache(selector, answer)  # what a successful first live answer does
        assert cache_rows(path)[selector][0] == answer

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(socket, "create_connection", _fake_connect)

            for variant in (selector, selector.upper()):
                body, is_online, matched, source_type = client.SeaLiteApp._tls_request(None, variant)
                assert (body, source_type, matched.lower()) == (answer, "live_cache", selector)
                assert is_online is True
            assert calls == [], "cached query still contacted the server"

            # F4 Offline (0k) path reads the same row
            body, found, _, source_type = client.search_offline_cache(selector)
            assert found and source_type == "live_cache" and body == answer

            # An explicit refresh bypasses the cache and does contact the server
            client.SeaLiteApp._tls_request(None, selector, force_refresh=True)
            assert len(calls) == 1

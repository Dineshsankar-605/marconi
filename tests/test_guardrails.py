"""Safety and abstention guardrails: low temperature, UNSURE refusals, emergency line.

Gemini is a fake ``genai.Client`` (the real ``server.call_gemini`` runs against it),
web search is stubbed, and every test uses an isolated seeded DB copy (``fresh_db``).
"""

from __future__ import annotations

import re
import sqlite3
from urllib.parse import quote

import pytest
from hypothesis import given
from hypothesis import strategies as st

import cache
import server

FOOTER = "\n> source: live_ai\r\n"


class FakeModels:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls: list[dict] = []

    def generate_content(self, *, model, contents, config=None):
        self.calls.append({"model": model, "contents": contents, "config": config})
        outcome = self.outcomes.pop(0) if self.outcomes else RuntimeError("no outcome left")
        if isinstance(outcome, BaseException):
            raise outcome
        return type("Resp", (), {"text": outcome})()


class FakeAPIError(Exception):
    def __init__(self, code: int):
        super().__init__(f"{code} error")
        self.code = code


def install(mp: pytest.MonkeyPatch, outcomes, snippets=()) -> FakeModels:
    """Patch the Gemini client, web search, cooldown, and API key on ``mp``."""
    models = FakeModels(outcomes)

    class FakeClient:
        def __init__(self, **kwargs):
            self.models = models

    mp.setattr(server.genai, "Client", FakeClient)
    mp.setattr(server, "web_search", lambda q: [dict(s) for s in snippets])
    mp.setattr(server, "_cooldown_until", 0.0)
    mp.setenv("GEMINI_API_KEY", "test-key")
    return models


def search(query: str) -> server.GeminiResponse:
    return server.route_request(f"gemini://localhost/search?{quote(query, safe='')}\r\n".encode())


def check_framing(resp: server.GeminiResponse) -> str:
    """Status 20 Gemtext, body under the byte cap, footer as the exact last line."""
    assert resp.status == 20 and resp.meta == server.GEMTEXT_MIME
    wire = resp.to_bytes()
    assert wire.startswith(b"20 text/gemini; charset=utf-8\r\n")
    assert len(resp.body) < cache.GEMTEXT_BYTE_LIMIT
    text = resp.body.decode("utf-8")
    head, label = cache.split_footer(text)
    assert label == resp.source and text.endswith(f"\n> source: {label}\r\n")
    assert cache.validate_gemtext(text) == []
    return text


def live_rows() -> list[str]:
    return [e.normalized_query for e in cache.get_cached_entries(cache.LIVE_CACHE)]


# ---------------------------------------------------------------- generation config

def test_generation_config_uses_low_temperature():
    assert server.TEMPERATURE == 0.1
    assert server.generation_config().temperature == 0.1
    assert server.generation_config(thinking=False).temperature == 0.1


def test_call_gemini_passes_temperature_including_400_retry(monkeypatch):
    models = install(monkeypatch, [FakeAPIError(400), "# A\n* b"])
    assert server.call_gemini("gemini-3.5-flash-lite", "prompt", "k") == "# A\n* b"
    configs = [c["config"] for c in models.calls]
    assert [c.temperature for c in configs] == [0.1, 0.1]
    assert [c.thinking_config is None for c in configs] == [False, True]
    assert all(c.max_output_tokens == server.MAX_OUTPUT_TOKENS for c in configs)


def test_prompt_has_abstention_rules():
    prompt = server.build_prompt("q", [], server.BODY_BUDGET)
    assert "reply with ONLY the single word UNSURE" in prompt
    assert "NEVER invent local phone numbers, exact prescription drug dosages" in prompt
    assert "real-time local" in prompt


# ---------------------------------------------------------------- UNSURE refusal

@pytest.mark.parametrize("reply", ["UNSURE", "unsure", "  Unsure.\n", "**UNSURE**"])
def test_unsure_returns_refusal_with_emergency_line_and_is_not_cached(fresh_db, monkeypatch, reply):
    query = "nearest open pharmacy phone number"  # not an emergency keyword: refusal adds it anyway
    assert not server.is_emergency_query(query)
    with fresh_db():
        models = install(monkeypatch, [reply, reply])
        before = live_rows()
        resp = search(query)
        text = check_framing(resp)

        assert resp.source == "live_ai"
        assert "unsure" not in text.casefold()  # the token itself is never served
        assert "cannot answer that reliably" in text
        assert text.endswith("\n" + server.EMERGENCY_NUMBERS_LINE + FOOTER)
        assert text.count(server.EMERGENCY_NUMBERS_LINE) == 1
        assert len(models.calls) == 1  # abstention stops the chain; no quota spent on other models

        assert live_rows() == before
        assert cache.lookup_cache(query) is None
        # A repeat asks the model again instead of serving a cached refusal.
        assert check_framing(search(query)) == text
        assert len(models.calls) == 2
        assert live_rows() == before


def test_unsure_detection_is_strict():
    assert server.is_unsure("UNSURE") and server.is_unsure(" unsure \n")
    assert not server.is_unsure("# Unsure tides\n* fact")
    assert not server.is_unsure("I am unsure but here is a guess")


# ---------------------------------------------------------------- emergency detector

NEW_SYMPTOM_QUERIES = [
    "sudden chest pain left arm", "chest tightness and sweating", "baby not breathing",
    "he stopped breathing", "trouble breathing at night", "shortness of breath when walking",
    "person unresponsive on the floor", "my dad collapsed", "she fainted in the heat",
    "fainting spells", "anaphylaxis symptoms", "allergic reaction to peanuts",
    "severe allergy swelling", "electric shock from a socket", "got electrocuted",
    "heatstroke signs", "heat stroke treatment", "frostbite on toes", "concussion after a fall",
    "head injury vomiting", "heavy bleeding from a cut", "severe bleeding leg",
    "animal bite rabies", "scorpion sting", "bee sting swelling",
]
EXISTING_QUERIES = [
    "what to do for a heart attack", "CPR steps", "snakebite first aid", "snake bite",
    "child swallowed poison", "Bleeding won't stop!", "signs of hypothermia",
    "my friend is unconscious", "treating a burn", "second degree burns", "broken arm fracture",
    "SOS signal", "stroke symptoms", "someone is choking", "drowning rescue", "seizure first aid",
    "drug overdose", "is this an emergency",
]
LOOKALIKES = [
    "why is the sky blue", "compound interest", "burnished copper", "sosatie recipe",
    "poisonwood bible", "faint star in the sky", "chestnut recipes", "breathing exercises yoga",
    "shocking news", "collapse of the roman empire", "",
]


@pytest.mark.parametrize("query", NEW_SYMPTOM_QUERIES + EXISTING_QUERIES)
def test_emergency_detector_matches_symptoms_and_crises(query):
    assert server.is_emergency_query(query), query


@pytest.mark.parametrize("query", LOOKALIKES)
def test_emergency_detector_ignores_lookalikes(query):
    assert not server.is_emergency_query(query), query


# ---------------------------------------------------------------- line/sentence-aware truncation

SENTENCE = "Do not move the person unless they are in danger."


def test_limit_is_one_tcp_segment():
    assert cache.GEMTEXT_BYTE_LIMIT == 1300
    header = len(b"20 text/gemini; charset=utf-8\r\n")
    tls_record_overhead = 5 + 1 + 16  # record header + inner content type + AEAD tag
    assert cache.GEMTEXT_BYTE_LIMIT + header + tls_record_overhead < 1460  # Ethernet MSS


def test_truncation_keeps_whole_lines_when_the_next_line_has_no_sentence_end():
    # The last line fits the whole budget on its own, just not after the others: dropped.
    lines = ["# First aid"] + [f"* {SENTENCE}"] * 5 + ["* " + "word " * 20]
    out = cache.to_gemtext("\n".join(lines), title="t", max_bytes=330)
    assert len(out.encode()) < 330
    assert all(line in lines for line in out.split("\n")), out  # every line complete
    assert "\u2026" not in out


def test_truncation_trims_a_long_line_back_to_its_last_sentence():
    long_line = "* " + " ".join(f"Step {i} is to keep pressing on the wound." for i in range(40))
    out = cache.to_gemtext(f"# Bleeding\n* {SENTENCE}\n{long_line}", title="t", max_bytes=400)
    last = out.split("\n")[-1]
    assert len(out.encode()) < 400
    assert last.endswith("wound.") and long_line.startswith(last) and "\u2026" not in last


def test_single_line_over_budget_falls_back_to_word_boundary():
    words = ["pressure", "bandage", "\u65e5\u672c", "caf\u00e9", "\U0001f30d"]
    line = "* " + " ".join(words[i % len(words)] for i in range(600))  # no sentence end
    out = cache.to_gemtext(f"# Cut\n{line}", title="t", max_bytes=cache.GEMTEXT_BYTE_LIMIT)
    last = out.split("\n")[-1]
    assert len(out.encode()) < cache.GEMTEXT_BYTE_LIMIT
    assert last.endswith("\u2026")
    kept = last[2:-1].split(" ")
    assert all(w in words for w in kept), kept[-3:]  # no word was split


sentence_words = st.sampled_from(["press", "hard", "\u00e9tape", "\u65e5\u672c", "\U0001f30d", "do", "not"])
sentences = st.lists(sentence_words, min_size=1, max_size=12).map(lambda ws: " ".join(ws) + ".")
content_lines = st.lists(sentences, min_size=1, max_size=8).map(lambda ss: "* " + " ".join(ss))


@given(lines=st.lists(content_lines, min_size=1, max_size=40),
       budget=st.integers(120, cache.GEMTEXT_BYTE_LIMIT))
def test_truncation_never_cuts_mid_sentence_property(lines, budget):
    out = cache.to_gemtext("# Steps\n" + "\n".join(lines), title="t", max_bytes=budget)
    out.encode("utf-8").decode("utf-8", errors="strict")
    assert len(out.encode()) < budget and cache.validate_gemtext(out) == []
    out_lines = out.split("\n")
    for line in out_lines[1:]:
        if line.endswith("\u2026"):
            # Word fallback: only the last line, and only if it is the first content line
            # or its source line is longer than the whole budget.
            assert line == out_lines[-1]
            source = next(src for src in lines if src.startswith(line[:-1].rstrip()))
            assert len(out_lines) == 2 or len(source.encode()) >= budget
            continue
        assert any(src.startswith(line) for src in lines), line
        assert line.endswith("."), line  # whole line or whole sentences


# ---------------------------------------------------------------- emergency line at assembly time

def expect_notice(text: str, label: str) -> None:
    assert text.endswith("\n" + server.EMERGENCY_NUMBERS_LINE + f"\n> source: {label}\r\n"), text[-150:]
    assert text.count("> Emergency:") == 1
    assert server.EMERGENCY_NUMBERS_LINE in text  # whole, never clipped


def long_answer(n_bullets: int = 60) -> str:
    bullets = "\n".join(
        f"* Step {i}: Keep the person still, calm, and lying down while help is on the way."
        for i in range(n_bullets)
    )
    return "# Snakebite first aid\n" + bullets


def stored_payloads(path) -> list[str]:
    conn = sqlite3.connect(str(path))
    try:
        return [r[0] for r in conn.execute("SELECT payload FROM cache")]
    finally:
        conn.close()


def insert_raw_row(path, query: str, payload: str, source_type: str) -> None:
    """Write a row the way an older release did, bypassing save_to_cache's refusals."""
    key = cache.query_key(query)
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("INSERT INTO cache VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (key, cache.normalize_query(query), payload, 1e12, 10**9, source_type, "legacy"))
        conn.execute("INSERT INTO cache_fts VALUES (?, ?, ?)", (key, cache.normalize_query(query), payload))
        conn.commit()
    finally:
        conn.close()


def test_emergency_answer_near_ceiling_keeps_line_and_stores_raw_gemtext(fresh_db, monkeypatch):
    query = "what to do after a snakebite"
    raw = long_answer()
    assert len(raw.encode("utf-8")) > 2 * cache.GEMTEXT_BYTE_LIMIT
    with fresh_db() as path:
        install(monkeypatch, [raw])
        resp = search(query)
        text = check_framing(resp)
        expect_notice(text, "live_ai")
        assert len(resp.body) > cache.GEMTEXT_BYTE_LIMIT - 120  # the answer really filled the cap
        assert "Step 0:" in text and "Step 59:" not in text  # the model text was cut, not the line
        assert re.search(r"\n\* Step \d+: [^\n]*way\.\n> Emergency:", text)  # last step is whole

        (payload,) = [p for p in stored_payloads(path) if "Snakebite" in p]
        assert "> Emergency:" not in payload and "> source:" not in payload  # raw Gemtext only

        hit = search(query)
        assert hit.source == "cache_hit"
        expect_notice(check_framing(hit), "cache_hit")


def test_emergency_line_on_seed_pack_hits(fresh_db):
    with fresh_db() as path:
        assert cache.save_to_cache("cpr steps", "# CPR\n* Push hard and fast in the chest centre.",
                                   source_type=cache.SEED_PACK)
        resp = search("CPR steps?")
        expect_notice(check_framing(resp), "seed_pack")
        assert all("> Emergency:" not in p for p in stored_payloads(path))
        # A non-emergency seed pack gets no notice.
        assert "> Emergency:" not in check_framing(search("why is the sky blue"))


def test_emergency_line_on_tier2_hit(fresh_db, monkeypatch):
    with fresh_db():
        install(monkeypatch, ["# Heart attack\n* Call for help. Chew aspirin if not allergic."])
        expect_notice(check_framing(search("what to do in case of a heart attack")), "live_ai")
        hit = search("heart attack what to do?")
    assert hit.source == "cache_hit"
    expect_notice(check_framing(hit), "cache_hit")


@pytest.mark.parametrize("source_type, label", [(cache.LIVE_CACHE, "cache_hit"), (cache.SEED_PACK, "seed_pack")])
def test_legacy_row_with_emergency_line_never_duplicates(fresh_db, source_type, label):
    legacy = ("# Burns\n* Cool the burn under running water for 20 minutes.\n"
              "> Emergency: call 555-0100\n> Emergency: Dial 112 (Global/IN/EU), 911 (US/CA).")
    with fresh_db() as path:
        insert_raw_row(path, "first aid for a burn", legacy, source_type)
        insert_raw_row(path, "copper conductivity", "# Copper\n* Conducts well.\n> Emergency: old", source_type)
        text = check_framing(search("first aid for a burn"))
        plain = check_framing(search("copper conductivity"))
    expect_notice(text, label)
    assert "555-0100" not in text and "Cool the burn" in text
    assert "> Emergency:" not in plain  # non-emergency query: legacy line stripped, none added


def test_oversized_legacy_emergency_row_is_recut_above_the_line(fresh_db):
    body = "# Bleeding\n" + "\n".join(f"* {SENTENCE} Press on the wound for ten minutes." for _ in range(40))
    assert len(body.encode()) > cache.GEMTEXT_BYTE_LIMIT
    with fresh_db() as path:
        insert_raw_row(path, "severe bleeding", body, cache.LIVE_CACHE)
        text = check_framing(search("severe bleeding"))
    expect_notice(text, "cache_hit")
    # [..., last answer line, emergency line, "> source: cache_hit\r", ""]
    assert text.split("\n")[-4].endswith(".")  # last answer line ends on a sentence


def test_storage_refuses_emergency_lines(fresh_db):
    with fresh_db():
        assert cache.save_to_cache("cpr steps", "# CPR\n* Push.\n> Emergency: Dial 112") is False
        assert cache.save_to_cache("cpr steps", "# CPR\n* Push.") is True


def test_model_cannot_spoof_the_emergency_line(fresh_db, monkeypatch):
    with fresh_db() as path:
        install(monkeypatch, ["# Burns\n* Cool the burn under running water.\n> Emergency: call 555-0100"])
        text = check_framing(search("first aid for a burn"))
        payloads = stored_payloads(path)
    assert "555-0100" not in text and all("555-0100" not in p for p in payloads)
    expect_notice(text, "live_ai")


def test_non_emergency_answer_has_no_emergency_line(fresh_db, monkeypatch):
    with fresh_db():
        install(monkeypatch, ["# Copper\n* A reddish metal that conducts heat well."])
        text = check_framing(search("copper conductivity"))
    assert "> Emergency:" not in text


def test_emergency_snippet_fallback_also_has_line(fresh_db, monkeypatch):
    snippets = [{"title": "CPR", "body": "Push hard and fast in the centre of the chest. " * 30}] * 3
    with fresh_db():
        install(monkeypatch, [FakeAPIError(503)] * 3, snippets=snippets)
        resp = search("how to do cpr")
        text = check_framing(resp)
    assert resp.source == "fallback_snippet"
    expect_notice(text, "fallback_snippet")


@given(body=st.lists(st.sampled_from(["a", "word ", "\u00e9", "\u65e5", "\U0001f30d", ". ", "\n* ", "\n> "]),
                     min_size=200, max_size=2500).map("".join))
def test_emergency_line_survives_any_long_answer(fresh_db, body):
    with fresh_db(), pytest.MonkeyPatch.context() as mp:
        install(mp, ["# Bleeding\n" + body])
        resp = search("how to stop bleeding")
        if resp.source != "live_ai":  # cleaned output had no content: snippets/40 path
            return
        expect_notice(check_framing(resp), "live_ai")
        hit = search("how to stop bleeding")
        expect_notice(check_framing(hit), "cache_hit")


# ---------------------------------------------------------------- Tier 2 context-aware matching

HEART = "what to do in case of a heart attack"


@pytest.mark.parametrize("probe", [
    "what to do in case of a heart attack, but I am in middle of the forest",
    "what to do in case of a heart attack in the forest",
    "heart attack at high altitude",
])
def test_tier2_misses_when_query_adds_context(fresh_db, probe):
    with fresh_db():
        assert cache.save_to_cache(HEART, "# Heart attack\n* Call for help.", now=1.0)
        assert cache.lookup_cache(probe, now=2.0) is None


@pytest.mark.parametrize("probe", ["heart attack what to do?", "In case of a HEART ATTACK, what to do",
                                   "what to do in case of heart attack"])
def test_tier2_hits_stopword_and_reordered_variants(fresh_db, probe):
    with fresh_db():
        assert cache.save_to_cache(HEART, "# Heart attack\n* Call for help.", now=1.0)
        hit = cache.lookup_cache(probe, now=2.0)
    assert hit is not None and hit.matched_query == HEART

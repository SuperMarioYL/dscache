"""Tests for the reorder-suggestion logic and the wrapper pass-through."""

from __future__ import annotations

from dscache.profiler import profile
from dscache.reorder import no_bust_note, suggest_reorder, worst_bust
from dscache.wrapper import wrap


def _busted_ledger():
    return [
        {"request_id": "r1", "prompt_tokens": 1000, "cached_tokens": 950,
         "miss_tokens": 50, "prefix_sample": "system:stable\nuser:a"},
        {"request_id": "r2", "prompt_tokens": 1000, "cached_tokens": 20,
         "miss_tokens": 980, "prefix_sample": "system:CHANGED\nuser:a"},
    ]


def test_worst_bust_identifies_the_miss():
    entries = profile(_busted_ledger())
    target = worst_bust(entries)
    assert target is not None
    assert target.request_id == "r2"


def test_suggest_reorder_returns_concrete_message():
    entries = profile(_busted_ledger())
    suggestion = suggest_reorder(entries)
    assert suggestion is not None
    assert suggestion.request_id == "r2"
    assert suggestion.busted_against == "r1"
    assert "r1" in suggestion.message
    assert suggestion.wasted > 0


def test_suggest_reorder_none_when_stable():
    stable = [
        {"request_id": "r1", "prompt_tokens": 1000, "cached_tokens": 950,
         "miss_tokens": 50, "prefix_sample": "system:stable\nuser:a"},
        {"request_id": "r2", "prompt_tokens": 1000, "cached_tokens": 950,
         "miss_tokens": 50, "prefix_sample": "system:stable\nuser:a"},
    ]
    assert suggest_reorder(profile(stable)) is None


# --- wrapper pass-through ---------------------------------------------------


class _FakeUsage:
    prompt_tokens = 1000
    prompt_cache_hit_tokens = 900
    prompt_cache_miss_tokens = 100


class _FakeResponse:
    id = "chatcmpl-xyz"
    model = "deepseek-chat"
    usage = _FakeUsage()


class _FakeCompletions:
    def __init__(self):
        self.calls = 0

    def create(self, **kwargs):
        self.calls += 1
        return _FakeResponse()


class _FakeChat:
    def __init__(self):
        self.completions = _FakeCompletions()


class _FakeClient:
    def __init__(self):
        self.chat = _FakeChat()
        self.api_key = "sk-test"


def test_wrap_is_transparent_and_logs(tmp_path):
    ledger = tmp_path / "ledger.jsonl"
    client = _FakeClient()
    wrapped = wrap(client, ledger_path=ledger)

    # Pass-through: arbitrary attributes still reach the underlying client.
    assert wrapped.api_key == "sk-test"

    resp = wrapped.chat.completions.create(
        model="deepseek-chat",
        messages=[{"role": "system", "content": "stable prefix"}],
    )
    assert resp.id == "chatcmpl-xyz"  # original response returned unchanged
    assert client.chat.completions.calls == 1

    entries = profile(_load(ledger))
    assert len(entries) == 1
    assert entries[0].cached_tokens == 900
    assert entries[0].miss_tokens == 100


def test_wrap_never_breaks_caller_when_usage_missing(tmp_path):
    ledger = tmp_path / "ledger.jsonl"

    class _NoUsageResponse:
        id = "chatcmpl-nousage"
        model = "deepseek-chat"
        usage = None

    class _NoUsageCompletions:
        def create(self, **kwargs):
            return _NoUsageResponse()

    class _NoUsageChat:
        completions = _NoUsageCompletions()

    class _NoUsageClient:
        chat = _NoUsageChat()

    wrapped = wrap(_NoUsageClient(), ledger_path=ledger)
    resp = wrapped.chat.completions.create(messages=[{"role": "user", "content": "hi"}])
    # The call still succeeds even though cache fields are absent.
    assert resp.id == "chatcmpl-nousage"
    entries = profile(_load(ledger))
    assert entries[0].cached_tokens is None


def _load(path):
    import json

    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


# --- fix-suggest-fabricates-stable-on-no-bust -------------------------------


def test_no_bust_note_cold_start_miss_is_not_stable():
    # fix-suggest-fabricates-stable-on-no-bust: a cold-start all-MISS run
    # wastes money but has no prior stable prefix to bust against, so
    # suggest_reorder returns None. The old cli unconditionally printed "your
    # prefix is stable" — fabricated (the prefix never cached) and contradicting
    # the same run's headline ("wasted ¥ ... cold start"). no_bust_note must
    # NOT claim stability here.
    records = [
        {"request_id": "r1", "prompt_tokens": 1000, "cached_tokens": 20,
         "miss_tokens": 980, "prefix_sample": "system:a\nuser:b"},
    ]
    entries = profile(records)
    assert suggest_reorder(entries) is None  # no bust to suggest for
    note, stable = no_bust_note(entries)
    assert stable is False
    assert "your prefix is stable" not in note
    assert "cold start" in note.lower()
    assert "wasted" in note.lower()


def test_no_bust_note_all_unknown_is_not_stable():
    # A run dscache could not judge at all (all-UNKNOWN) must not claim
    # "your prefix is stable" — there is no evidence of stability. The honest
    # "could not judge" note surfaces instead.
    records = [
        {"request_id": f"r{i}", "prompt_tokens": 4000} for i in range(3)
    ]
    entries = profile(records)
    assert suggest_reorder(entries) is None
    note, stable = no_bust_note(entries)
    assert stable is False
    assert "your prefix is stable" not in note
    assert "could not judge" in note.lower() or "cache-hit/miss" in note.lower()


def test_no_bust_note_zero_waste_run_is_stable():
    # A genuinely stable run (judged HITs, zero miss tokens, zero waste, zero
    # busts) is the ONE case where "your prefix is stable" is honest — keep it.
    records = [
        {"request_id": "r1", "prompt_tokens": 1000, "cached_tokens": 1000,
         "miss_tokens": 0, "prefix_sample": "system:stable\nuser:a"},
        {"request_id": "r2", "prompt_tokens": 1000, "cached_tokens": 1000,
         "miss_tokens": 0, "prefix_sample": "system:stable\nuser:a"},
    ]
    entries = profile(records)
    assert suggest_reorder(entries) is None
    note, stable = no_bust_note(entries)
    assert stable is True
    assert "your prefix is stable" in note


def test_no_bust_note_warm_run_with_cache_hits_is_not_cold_start():
    # fix-cold-start-mislabels-warm-stable-run: no_bust_note's `wasted > 0`
    # branch hard-coded the cold-start explanation, but a warm, bust-free run
    # with real cache hits (each HIT keeping its uncached tail) also has
    # wasted > 0 — the old note fabricated "cold start" and advised "re-run
    # after a cache hit" the run had already done, contradicting the same
    # run's HIT table.
    records = [
        {"request_id": "r1", "prompt_tokens": 4200, "cached_tokens": 0,
         "miss_tokens": 4200, "prefix_sample": "system:agent\nuser:one"},
        {"request_id": "r2", "prompt_tokens": 4200, "cached_tokens": 4120,
         "miss_tokens": 80, "prefix_sample": "system:agent\nuser:one\nuser:two"},
        {"request_id": "r3", "prompt_tokens": 4200, "cached_tokens": 4140,
         "miss_tokens": 60, "prefix_sample": "system:agent\nuser:one\nuser:three"},
    ]
    entries = profile(records)
    assert suggest_reorder(entries) is None  # no bust to suggest for
    note, stable = no_bust_note(entries)
    # The waste is real (not genuinely stable), but it is NOT a cold start.
    assert stable is False
    assert "cold start" not in note.lower()
    assert "re-run after a cache hit" not in note.lower()
    assert "wasted" in note.lower()


# --- fix-suggest-claims-divergence-on-identical-sample -----------------------


def test_suggest_does_not_claim_divergence_when_sample_is_identical():
    # v0.2.0's fix-same-fingerprint-miss-not-busted deliberately flags a bust
    # when a MISS repeats a prior sampled prefix (the sample is only a lower
    # bound on DeepSeek's real cache key). The suggestion's lead sentence used
    # to hard-code "its leading prompt span diverged" for every bust, while the
    # attribution printed directly beneath it said "PREFIX STABLE: client prefix
    # matches req r1 byte-for-byte" for exactly this case.
    records = [
        {"request_id": "r1", "prompt_tokens": 1000, "cached_tokens": 980,
         "miss_tokens": 20, "prefix_sample": "system:stable\nuser:a"},
        {"request_id": "r2", "prompt_tokens": 1000, "cached_tokens": 20,
         "miss_tokens": 980, "prefix_sample": "system:stable\nuser:a"},
    ]
    suggestion = suggest_reorder(profile(records))
    assert suggestion is not None
    assert suggestion.busted_against == "r1"
    assert suggestion.attribution is not None
    assert suggestion.attribution.segment is None
    # No fabricated client-side divergence (the generic whole-head pin advice
    # is kept; it no longer claims the sample diverged).
    assert "diverged" not in suggestion.message
    # The honest explanation is present.
    assert "byte-identical" in suggestion.message
    assert "server-side" in suggestion.message.lower()


def test_suggest_reports_missing_reference_sample_instead_of_byte_identical():
    # A HIT with no prefix sample can still become `busted_against` (it
    # advanced last_request_id). A later new-prefix MISS then has a reference
    # with no sample at all — the suggestion must say the diff is unavailable,
    # not claim the heads matched byte-for-byte.
    records = [
        {"request_id": "r1", "prompt_tokens": 1000, "cached_tokens": 980,
         "miss_tokens": 20},
        {"request_id": "r2", "prompt_tokens": 1000, "cached_tokens": 20,
         "miss_tokens": 980, "prefix_sample": "system:new\nuser:a"},
    ]
    suggestion = suggest_reorder(profile(records))
    assert suggestion is not None
    assert suggestion.busted_against == "r1"
    assert "diverged" not in suggestion.message
    assert "byte-identical" not in suggestion.message
    assert "no prefix sample" in suggestion.message

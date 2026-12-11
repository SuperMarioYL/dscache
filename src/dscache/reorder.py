"""Prefix-reorder suggestions (m2 milestone — stub for v0.1).

Given a profiled ledger with bust events (``busted_against`` links set by
:func:`dscache.profiler.profile`), :func:`suggest_reorder` returns a concrete,
human-readable suggestion for the *worst* bust — the reorder that would have
kept the cached prefix span byte-stable. It never auto-applies: dscache suggests,
it never mutates the request in-flight (an explicit non-goal in the plan).

m1 ships this as a minimal, honest stub: it identifies the worst bust and points
at it. The full stable-span maximizer lands in m2 (``m2_reorder_suggest``).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Optional, Sequence

from .attribute import SegmentAttribution, attribute_bust
from .profiler import CacheLedgerEntry, Tier
from .report import _headline_numbers


@dataclass
class ReorderSuggestion:
    """A suggested fix for one prefix-bust event."""

    request_id: str
    busted_against: Optional[str]
    wasted: Decimal
    message: str
    #: Segment-level attribution naming the first diverging prompt segment
    #: against the most-recent-HIT reference (feat-segment-level-bust-attribution).
    #: ``None`` only when the busted request's prefix sample was unavailable.
    attribution: Optional[SegmentAttribution] = None


def worst_bust(entries: Sequence[CacheLedgerEntry]) -> Optional[CacheLedgerEntry]:
    """Return the busted entry that wasted the most money, if any."""
    busted = [e for e in entries if e.busted_against is not None]
    if not busted:
        return None
    return max(busted, key=lambda e: e.wasted)


def _pin_clause(attribution: SegmentAttribution, busted_against: Optional[str]) -> str:
    """Build the actionable 'Pin X' clause for a bust with a LOCATED divergence.

    Names the ACTUAL diverging segment the attribution computed (e.g.
    ``user (segment[2])`` / ``tools[1]``) so the user fixes the segment that
    diverged, not a generic ``system prompt and tool list`` that misleads when the
    bust is in a user message or a specific tool (fix
    fix-suggest-reorder-names-diverging-segment). Callers must only use this when
    ``attribution.segment`` is not None — with no located segment there is nothing
    to pin (see :func:`_no_pin_clause`).
    """
    ref = busted_against or "the prior cached request"
    tail = (
        " (move any per-call dynamic content, e.g. timestamps, below the "
        "stable prefix) to recover the cache discount."
    )
    return f"Pin {attribution.segment} to the exact byte order used in {ref}{tail}"


def _no_pin_clause(busted_against: Optional[str]) -> str:
    """The honest action clause when the sample shows NO client-side divergence.

    Telling the user to pin the system prompt and tool list to "the exact byte
    order used in <ref>" is self-contradictory when the attribution just said the
    sampled prefix ALREADY matches that reference: pinning to the byte order you
    already have cannot change anything (fix
    fix-pin-advice-when-sample-identical). The miss is server-side eviction or a
    divergence past the sampled span, which dscache can neither attribute nor fix
    from the client; say so instead of prescribing a no-op.
    """
    ref = busted_against or "the prior cached request"
    return (
        f"No client-side change can recover this miss: the sampled prefix already "
        f"matches {ref}, so there is nothing to pin."
    )


def suggest_reorder(entries: Sequence[CacheLedgerEntry]) -> Optional[ReorderSuggestion]:
    """Produce a reorder suggestion for the worst bust in the ledger.

    Returns ``None`` when no bust was detected (every request held the cached
    prefix, or there isn't enough signal yet).
    """
    target = worst_bust(entries)
    if target is None:
        return None

    tier_note = {
        Tier.MISS: "completely missed the cache",
        Tier.PARTIAL: "only partially hit the cache",
    }.get(target.tier, "diverged from the cached prefix")

    # Segment-level attribution: diff the busted request head against its
    # most-recent-HIT reference and name the FIRST diverging segment
    # (feat-segment-level-bust-attribution). Detect-only — never mutates.
    reference = _entry_by_id(entries, target.busted_against)
    reference_sample = reference._prefix_sample if reference is not None else None
    attribution = attribute_bust(
        target._prefix_sample, reference_sample, target.busted_against
    )

    # The lead sentence must agree with the attribution printed beneath it.
    # A bust is flagged whenever a MISS/PARTIAL repeats a prior sampled prefix
    # (the sample is only a LOWER BOUND on DeepSeek's real cache key, see
    # profiler.profile), so `segment is None` does NOT mean "no bust": it means
    # the two samples are byte-identical (or a sample is missing). Claiming
    # "its leading prompt span diverged" unconditionally — as the pre-v0.11.0
    # message did — contradicts the very next line ("PREFIX STABLE: client
    # prefix matches req X byte-for-byte") for exactly the collided-sample case
    # (fix fix-suggest-claims-divergence-on-identical-sample).
    if attribution.segment is not None:
        lead = (
            f"Request {target.request_id} {tier_note} — its leading prompt span "
            f"diverged from request {target.busted_against}. "
            f"{_pin_clause(attribution, target.busted_against)}"
        )
    elif target._prefix_sample and reference_sample:
        lead = (
            f"Request {target.request_id} {tier_note} — its sampled leading "
            f"prefix is byte-identical to request {target.busted_against}, so "
            f"dscache sees no client-side divergence in the sample: the miss is "
            f"server-side eviction or a divergence beyond the sampled span, and "
            f"no specific segment can be named. "
            f"{_no_pin_clause(target.busted_against)}"
        )
    else:
        missing = (
            "this request"
            if not target._prefix_sample
            else f"its reference {target.busted_against}"
        )
        lead = (
            f"Request {target.request_id} {tier_note} — dscache has no prefix "
            f"sample for {missing}, so it cannot diff the two heads; the bust "
            f"is detected from the reported cache tiers alone."
        )

    message = f"{lead}\n{attribution.message}"

    return ReorderSuggestion(
        request_id=target.request_id,
        busted_against=target.busted_against,
        wasted=target.wasted,
        message=message,
        attribution=attribution,
    )


def no_bust_note(entries: Sequence[CacheLedgerEntry]) -> tuple[str, bool]:
    """Context-aware message for when no prefix-bust was detected.

    :func:`suggest_reorder` returns ``None`` whenever no entry has
    ``busted_against`` set, but "no bust" and "your prefix is stable" are
    different claims. The second is fabricated when dscache has no evidence of
    stability — an all-UNKNOWN run (DeepSeek never reported the cache split, so
    dscache cannot judge hit/miss for any request) or a run that wasted money
    with no client-side bust (the v0.6.0/v0.7.0 cold-start fixes correctly
    suppressed the phantom bust, so suggest_reorder is ``None`` even though
    money was wasted — and the money headline honestly says so). And "wasted
    with no bust" itself splits in two: a TRUE cold start (no HIT/PARTIAL
    entries — nothing ever cached) keeps the cold-start explanation, while a
    warm run with cache hits held its prefix and must not be told "cold start"
    or advised to re-run after a cache hit it already had (fix
    fix-cold-start-mislabels-warm-stable-run). Branch on the judged-requests
    state via the same :func:`_headline_numbers` the money headline uses, so
    ``dscache suggest`` never contradicts ``dscache report`` for the same
    ledger.

    Returns
    -------
    (message, is_genuinely_stable)
        ``is_genuinely_stable`` is ``True`` only when the run has judged
        requests with zero waste and zero busts — the one case where "your
        prefix is stable" is honest.
    """
    nums = _headline_numbers(entries)
    if nums["total_ideal"] == 0:
        return (
            "No client-side prefix-bust detected — but dscache could not judge "
            "any request (DeepSeek did not report cache-hit/miss fields). Wrap "
            "your client with dscache.wrap(client) and re-run after DeepSeek "
            "surfaces the cache split to see HIT/PARTIAL/MISS.",
            False,
        )
    if nums["wasted"] > 0:
        # "Wasted > 0 with no bust" is broader than cold start: cost_ideal is
        # the all-cached counterfactual, so ANY uncached token produces waste —
        # including a HIT-tier request's uncached tail (DeepSeek's split is
        # essentially never 100% on real agent loops). Branch on whether the
        # run actually established a cached prefix: a TRUE cold start (no
        # HIT/PARTIAL entries) keeps the cold-start explanation, while a warm
        # run with cache hits held its prefix — telling it to "re-run after a
        # cache hit" fabricates a state the run already reached and contradicts
        # the run's own HIT table (fix fix-cold-start-mislabels-warm-stable-run).
        has_cached = any(e.tier in (Tier.HIT, Tier.PARTIAL) for e in entries)
        if has_cached:
            return (
                f"No client-side prefix-bust detected — the prefix held stable "
                f"on this run's cached requests. ¥{nums['wasted']:.4f} wasted "
                f"is the uncached tokens of {nums['wasting']} request(s), not "
                f"a bust.",
                False,
            )
        return (
            f"No client-side prefix-bust detected against a prior stable prefix "
            f"(cold start) — but this run wasted ¥{nums['wasted']:.4f}. Re-run "
            f"after a cache hit so dscache can attribute busts.",
            False,
        )
    return ("No cache-bust detected — your prefix is stable.", True)


def _entry_by_id(
    entries: Sequence[CacheLedgerEntry], request_id: Optional[str]
) -> Optional[CacheLedgerEntry]:
    """Look up a profiled entry by its request_id, if present."""
    if request_id is None:
        return None
    for e in entries:
        if e.request_id == request_id:
            return e
    return None

"""Core primitive: the per-request cache-tier ledger entry + prefix fingerprint.

A :class:`CacheLedgerEntry` is the atom dscache reasons about. The reusable
verb lives in :func:`profile`: given a sequence of raw ledger records, derive
each request's cache tier, compute a rolling prefix fingerprint, price the call
at DeepSeek's two-tier cache pricing, and (m2) detect prefix-bust events.

DeepSeek's chat-completions ``usage`` object is documented to expose
``prompt_cache_hit_tokens`` and ``prompt_cache_miss_tokens``. These fields are
UNVERIFIED on the build machine (no API key), so every reader here degrades
gracefully: a missing field is treated as ``None`` and the entry is tagged
``UNKNOWN`` rather than crashing the run.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional


class Tier(str, Enum):
    """Cache-discount tier derived from the cached/prompt token ratio."""

    HIT = "HIT"
    PARTIAL = "PARTIAL"
    MISS = "MISS"
    #: Returned when DeepSeek did not surface the cache usage fields at all.
    UNKNOWN = "UNKNOWN"


# DeepSeek two-tier context-cache input pricing, in CNY per 1M tokens.
# Source: DeepSeek API pricing (deepseek-chat standard input).
# These are the documented public list prices; override via price_* args if the
# provider changes them. Output tokens are not part of the cache-discount story
# and are intentionally excluded from the dscache money model.
DEEPSEEK_CACHE_HIT_PRICE_PER_1M = Decimal("0.5")
DEEPSEEK_CACHE_MISS_PRICE_PER_1M = Decimal("2.0")

# Tier thresholds on the cached/prompt ratio.
HIT_THRESHOLD = 0.90
MISS_THRESHOLD = 0.10

# Length (in characters) of the leading prompt span we fingerprint for stability.
PREFIX_SPAN_CHARS = 2048


@dataclass
class CacheLedgerEntry:
    """One profiled request — the dscache primitive.

    ``cached_tokens`` / ``miss_tokens`` come straight from DeepSeek ``usage``;
    either may be ``None`` when the provider omitted them (handled defensively).
    """

    request_id: str
    prompt_tokens: int
    cached_tokens: Optional[int]
    miss_tokens: Optional[int]
    tier: Tier = Tier.UNKNOWN
    prefix_fingerprint: Optional[str] = None
    busted_against: Optional[str] = None
    cost_actual: Decimal = Decimal("0")
    cost_ideal: Decimal = Decimal("0")
    model: str = "deepseek-chat"
    timestamp: Optional[float] = None
    # Raw prefix sample retained only in-memory for reorder analysis; never
    # serialized verbatim to keep the ledger small and prompt-content-free.
    _prefix_sample: Optional[str] = field(default=None, repr=False, compare=False)

    @property
    def wasted(self) -> Decimal:
        """Money lost on this request versus the all-cached ideal."""
        return self.cost_actual - self.cost_ideal

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("_prefix_sample", None)
        d["tier"] = self.tier.value
        d["cost_actual"] = str(self.cost_actual)
        d["cost_ideal"] = str(self.cost_ideal)
        return d


def derive_tier(prompt_tokens: int, cached_tokens: Optional[int]) -> Tier:
    """Classify a request by its cached/prompt ratio.

    Defensive: if ``cached_tokens`` is unknown or the prompt is empty we cannot
    judge the discount tier, so we return :attr:`Tier.UNKNOWN`.
    """
    if cached_tokens is None or prompt_tokens <= 0:
        return Tier.UNKNOWN
    ratio = cached_tokens / prompt_tokens
    if ratio >= HIT_THRESHOLD:
        return Tier.HIT
    if ratio <= MISS_THRESHOLD:
        return Tier.MISS
    return Tier.PARTIAL


def fingerprint_prefix(prefix_text: Optional[str], span: int = PREFIX_SPAN_CHARS) -> Optional[str]:
    """Rolling hash of the leading stable span of a prompt.

    Two requests that share a byte-identical leading ``span`` share a
    fingerprint — that is exactly the prefix DeepSeek can serve from cache.
    Returns ``None`` when no prefix text was captured.
    """
    if not prefix_text:
        return None
    head = prefix_text[:span].encode("utf-8")
    return hashlib.sha256(head).hexdigest()[:16]


def price_request(
    cached_tokens: Optional[int],
    miss_tokens: Optional[int],
    prompt_tokens: int,
    *,
    hit_price_per_1m: Decimal = DEEPSEEK_CACHE_HIT_PRICE_PER_1M,
    miss_price_per_1m: Decimal = DEEPSEEK_CACHE_MISS_PRICE_PER_1M,
) -> tuple[Decimal, Decimal]:
    """Return ``(cost_actual, cost_ideal)`` for one request, in CNY.

    ``cost_actual`` prices the cached tokens at the discounted rate, the miss
    tokens at the full (cache-miss) rate, and any *unaccounted split gap*
    (``prompt_tokens − cached − miss``) at the miss rate too. DeepSeek documents
    ``prompt_tokens == cached + miss`` but providers surface inconsistent splits
    in practice; when ``cached + miss < prompt_tokens`` the gap is real prompt
    that the provider simply didn't tag as either cached or miss, so pricing it
    at zero would let a MISS render *cheaper than ideal* (negative waste).
    Pricing the gap at the miss rate keeps ``cost_actual ≥ cost_ideal`` always
    (fix fix-cost-actual-drops-split-gap-tokens); the consistent-split case
    (gap=0) is unchanged. ``cost_ideal`` is the counterfactual where the
    *entire* prompt had stayed in the cached tier (a byte-stable prefix). The
    gap between them is the money a prefix-bust costs.

    Degrades gracefully: when the cache split is unknown we fall back to pricing
    the whole prompt at the miss rate for ``cost_actual`` and at the hit rate for
    ``cost_ideal`` — a conservative but non-crashing estimate.
    """
    hit_rate = hit_price_per_1m / Decimal(1_000_000)
    miss_rate = miss_price_per_1m / Decimal(1_000_000)

    if cached_tokens is None or miss_tokens is None:
        actual = Decimal(prompt_tokens) * miss_rate
        ideal = Decimal(prompt_tokens) * hit_rate
        return _q(actual), _q(ideal)

    # The provider's reported split is often inconsistent: cached + miss <
    # prompt_tokens (system tokens not counted in the cache fields, rounding,
    # mid-stream truncation). The v0.3.0 cost_ideal fix (below) raised the ideal
    # to the full prompt_tokens*hit, but left cost_actual pricing ONLY cached+miss
    # — so the unaccounted gap (prompt−cached−miss) was free and a MISS could
    # render NEGATIVE waste (reproduced wasted=−0.000045 on cached=10/miss=100/
    # prompt=500), which then subtracted from the headline's total wasted ¥.
    # Price that gap at the miss rate inside cost_actual so cost_actual ≥
    # cost_ideal always and a MISS never shows negative waste; the
    # consistent-split case (gap=0) is unchanged
    # (fix fix-cost-actual-drops-split-gap-tokens).
    gap = max(prompt_tokens - cached_tokens - miss_tokens, 0)
    actual = (
        Decimal(cached_tokens) * hit_rate
        + Decimal(miss_tokens) * miss_rate
        + Decimal(gap) * miss_rate
    )
    # cost_ideal is the counterfactual where the ENTIRE prompt had stayed in
    # the cached tier — that is `prompt_tokens * hit_rate`, NOT
    # `(cached_tokens + miss_tokens) * hit_rate`. See above for why basing the
    # ideal on the split sum fabricates phantom wasted ¥ on the headline
    # (fix fix-cost-ideal-uses-prompt-tokens-not-split-sum).
    ideal = Decimal(prompt_tokens) * hit_rate
    return _q(actual), _q(ideal)


def _q(value: Decimal) -> Decimal:
    """Quantize a CNY amount to 6 decimal places (sub-fen precision)."""
    return value.quantize(Decimal("0.000001"))


def _coerce_int(value: Any) -> Optional[int]:
    """Best-effort int coercion that never raises on bad provider data."""
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def entry_from_record(record: dict[str, Any]) -> CacheLedgerEntry:
    """Build a (pre-profiled) ledger entry from one raw ledger record.

    A raw record is what :mod:`dscache.wrapper` writes to ``ledger.jsonl``.
    Unknown / malformed fields degrade to ``None`` rather than raising.
    """
    prompt_tokens = _coerce_int(record.get("prompt_tokens")) or 0
    cached_tokens = _coerce_int(record.get("cached_tokens"))
    miss_tokens = _coerce_int(record.get("miss_tokens"))

    # If only one side of the split is present, infer the other from the total.
    if cached_tokens is not None and miss_tokens is None and prompt_tokens:
        miss_tokens = max(prompt_tokens - cached_tokens, 0)
    if miss_tokens is not None and cached_tokens is None and prompt_tokens:
        cached_tokens = max(prompt_tokens - miss_tokens, 0)

    prefix_sample = record.get("prefix_sample")

    return CacheLedgerEntry(
        request_id=str(record.get("request_id", "")),
        prompt_tokens=prompt_tokens,
        cached_tokens=cached_tokens,
        miss_tokens=miss_tokens,
        model=str(record.get("model", "deepseek-chat")),
        timestamp=record.get("timestamp"),
        # A non-string sample (a hand-edited or foreign-tool ledger) would make
        # fingerprint_prefix slice/encode a non-text value and crash the whole
        # report; treat it like an absent sample (fix
        # fix-malformed-ledger-line-aborts-report).
        _prefix_sample=prefix_sample if isinstance(prefix_sample, str) else None,
    )


def profile(records: Iterable[dict[str, Any]]) -> list[CacheLedgerEntry]:
    """The reusable verb: turn raw ledger records into profiled entries.

    For each record we derive the tier, fingerprint the prefix, price the call,
    and (m1-light, full detection lands in m2) tag the prior cached request whose
    stable prefix it should have matched. m2's :mod:`dscache.reorder` consumes
    the ``busted_against`` links to compute concrete reorder suggestions.
    """
    entries: list[CacheLedgerEntry] = []
    # Map of fingerprint -> request_id of the first request that established it
    # as a cacheable prefix (only HIT/PARTIAL register as owners — a MISS never
    # cached, so it must not own a "stable" prefix; see fix-bust-reference-quality).
    seen_prefixes: dict[str, str] = {}
    # Every previously-seen fingerprint regardless of tier (HIT/PARTIAL/MISS).
    # Used to tell a GENUINELY new prefix from a REPEAT of a prior request's
    # exact prefix (including a prior MISS): a repeat same-fingerprint
    # MISS/PARTIAL is a server-side eviction, not a client-side bust — the
    # client prefix did not diverge (the two samples are byte-identical), so
    # the honesty caveat says dscache must not count it as a bust (fix
    # fix-identical-prefix-miss-false-bust).
    seen_any_prefix: set[str] = set()
    last_request_id: Optional[str] = None
    # request_id of the most recent request that actually HIT the cache. A bust
    # should be attributed to the prefix it *should* have reused — the last known
    # stable prefix — not merely the immediately preceding request, which may
    # itself be unstable. Falls back to last_request_id when no HIT exists yet.
    last_hit_request_id: Optional[str] = None

    for record in records:
        entry = entry_from_record(record)
        entry.tier = derive_tier(entry.prompt_tokens, entry.cached_tokens)
        entry.prefix_fingerprint = fingerprint_prefix(entry._prefix_sample)
        entry.cost_actual, entry.cost_ideal = price_request(
            entry.cached_tokens, entry.miss_tokens, entry.prompt_tokens
        )
        # UNKNOWN tier = DeepSeek omitted the cache-split fields, so we cannot
        # judge hit vs miss. price_request still emits a defensive
        # miss-vs-hit gap; counting that gap as "wasted" fabricates phantom money
        # on data we admit we cannot judge (fix
        # fix-unknown-tier-fabricates-wasted-money). Collapse ideal onto actual
        # so these requests contribute zero waste to the headline.
        if entry.tier is Tier.UNKNOWN:
            entry.cost_ideal = entry.cost_actual

        # Prefer the most-recent-HIT as the bust reference (fix
        # fix-busted-against-wrong-reference-request); fall back to the immediate
        # neighbor only when no stable prior prefix has been seen.
        bust_reference = last_hit_request_id or last_request_id

        fp = entry.prefix_fingerprint
        if fp is not None:
            if fp in seen_prefixes:
                # The sampled 2048-char head collides with a prior request's. The
                # sample is only a LOWER BOUND on DeepSeek's real cache key, not
                # the key itself — so a genuine MISS/PARTIAL here is still a bust,
                # even though the fingerprint matched (fix
                # fix-same-fingerprint-miss-not-busted). Attribute it to the
                # fingerprint's owner (the request that established this prefix).
                if entry.tier in (Tier.MISS, Tier.PARTIAL):
                    entry.busted_against = seen_prefixes[fp]
            else:
                # Not owned by a prior HIT/PARTIAL. Two sub-cases:
                # (a) The fingerprint IS in seen_any_prefix — a prior request
                #     (including a prior MISS) already sent this EXACT prefix.
                #     A repeat same-fingerprint MISS/PARTIAL is a server-side
                #     eviction, NOT a client-side bust: the client prefix did
                #     not diverge (the two samples are byte-identical), so the
                #     honesty caveat says dscache must not count it as a bust
                #     and must not pin it to bust_reference. The previous code
                #     fell back to bust_reference here, which could land on a
                #     prior MISS (no prior HIT exists) and inflate the central
                #     "busted N×" headline with a phantom bust for exactly the
                #     server-side-eviction case dscache cannot attribute (fix
                #     fix-identical-prefix-miss-false-bust).
                # (b) The fingerprint is genuinely NEW (never seen in any
                #     tier). Only then do we fall back to bust_reference: a
                #     new prefix that still MISS/PARTIAL'd genuinely diverged
                #     from the last stable prefix.
                if fp not in seen_any_prefix:
                    if bust_reference is not None and entry.tier in (Tier.MISS, Tier.PARTIAL):
                        entry.busted_against = bust_reference
                # Register the owner of this fingerprint ONLY when the request
                # actually cached (HIT or PARTIAL). A MISS never established a
                # cacheable prefix, so registering it as the owner would make a
                # later same-fingerprint MISS bust against an UNSTABLE reference
                # — the exact failure fix-bust-reference-quality closes. A MISS
                # is simply not recorded, so a later colliding MISS falls through
                # to the seen_any_prefix check above (and is suppressed as a
                # server-side eviction) instead.
                if entry.tier in (Tier.HIT, Tier.PARTIAL):
                    seen_prefixes[fp] = entry.request_id
            # Track every previously-seen fingerprint regardless of tier, so a
            # LATER request with the same prefix is recognized as a repeat
            # (server-side eviction) rather than a genuinely-new bust.
            seen_any_prefix.add(fp)

        entries.append(entry)
        # Only advance last_request_id for entries that actually CACHED
        # (HIT/PARTIAL). A MISS never established a cacheable prefix, so it must
        # not become the bust_reference fallback — otherwise, with no prior HIT,
        # a later genuinely-new-prefix MISS/PARTIAL busts against a never-cached
        # reference, inflating the central "busted N×" headline on cold-start
        # all-MISS runs (the sub-case the v0.6.0 fix-identical-prefix-miss-false-bust
        # left open: that fix's comment said the fallback should be the "last stable
        # prefix" but still advanced last_request_id for a MISS — fix
        # fix-new-prefix-miss-busts-against-prior-miss). UNKNOWN entries are also
        # skipped — one whose cache split DeepSeek never reported would attribute a
        # bust to a request we admit we cannot judge (fix-bust-reference-quality).
        if entry.tier in (Tier.HIT, Tier.PARTIAL):
            last_request_id = entry.request_id
        if entry.tier is Tier.HIT:
            last_hit_request_id = entry.request_id

    return entries


def load_ledger(path: str | Path) -> list[dict[str, Any]]:
    """Read raw ledger records from a JSONL file.

    Malformed lines are skipped (defensive against a partially-written ledger
    from an interrupted agent run) rather than aborting the whole report. A line
    that parses as JSON but is not an object (``null``, a list, a bare scalar)
    is skipped the same way — ``profile``/``entry_from_record`` reason about
    mappings, so passing one through would crash the report on a single bad
    line (fix fix-malformed-ledger-line-aborts-report).
    """
    p = Path(path)
    if not p.exists():
        return []
    records: list[dict[str, Any]] = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _iter_profiled(path: str | Path) -> Iterator[CacheLedgerEntry]:
    yield from profile(load_ledger(path))

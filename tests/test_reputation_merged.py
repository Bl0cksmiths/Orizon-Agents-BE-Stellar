"""Merged reputation reads: the legacy ledger and ledger v3 under one cache key (S2-33).

Once REPUTATION_LEDGER_V3 is set, an agent's score is the sum of both ledgers'
decayed evidence (R-05 declined: plain sums). The merged state is the one key
`_read_rep`, `_stale_info` and `invalidate_rep` know (OD-E13); the frozen
legacy side is kept longer, in its own bounded LRU. A legacy read that fails is
judged by OD-E25: absent is zero, an RPC error serves the last legacy value
stored, and with none stored the read fails. A v3 failure always fails it.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from app.config import settings
from app.services import reputation_svc
from app.services.reputation_svc import STROOPS_PER_USDC
from app.stellar import cache
from app.stellar import client as sc

LEGACY = "CLEGACYLEDGER"
V3 = "CV3LEDGER"
AGENT = "translator"

W = STROOPS_PER_USDC
LEGACY_STATE = {"sum_w": 8000 * 4 * W, "weight": 4 * W, "count": 6, "disputed": 1}
V3_STATE = {"sum_w": 6000 * 2 * W, "weight": 2 * W, "count": 2, "disputed": 1}


class _Chain:
    """rep_state per ledger: a state, None (nothing stored) or an exception."""

    def __init__(self) -> None:
        self.answers: dict[str, object] = {LEGACY: LEGACY_STATE, V3: V3_STATE}
        self.calls: list[str] = []

    def simulate_read(self, contract_id, function_name, args, *, load_source=True):
        assert function_name == "rep_state"
        assert args == [AGENT]
        assert load_source is False
        self.calls.append(contract_id)
        answer = self.answers[contract_id]
        if isinstance(answer, BaseException):
            raise answer
        return answer


@pytest.fixture
def chain(monkeypatch):
    fake = _Chain()
    monkeypatch.setattr(settings, "reputation_enabled", True)
    monkeypatch.setattr(settings, "stellar_reputation_ledger", LEGACY)
    monkeypatch.setattr(settings, "reputation_ledger_v3", V3)
    monkeypatch.setattr(sc, "contract_ids", lambda: SimpleNamespace(reputation_ledger=LEGACY))
    monkeypatch.setattr(sc, "sym", lambda s: s)
    monkeypatch.setattr(sc, "simulate_read", fake.simulate_read)
    cache.clear()
    reputation_svc.reset_v3_evidence()
    reputation_svc.reset_legacy_cache()
    yield fake
    cache.clear()
    reputation_svc.reset_v3_evidence()
    reputation_svc.reset_legacy_cache()


def _read() -> tuple[reputation_svc.RepInfo, str | None]:
    return asyncio.run(reputation_svc._read_rep(AGENT))


def _expire(key: str) -> None:
    """Age a stored entry past its TTL, keeping it as the last value stored."""
    _expiry, value = cache._store[key]
    cache._store[key] = (time.monotonic() - 1.0, value)


def _expire_legacy() -> None:
    """Age the stored legacy entry past its TTL, keeping it as the last value read."""
    entry = reputation_svc._legacy_stored(AGENT)
    assert entry is not None
    entry.expiry = time.monotonic() - 1.0


def _expire_failure(key: str) -> None:
    cache._failures.pop(key, None)


def test_merge_sums_decayed_states(chain):
    info, failure = _read()
    assert failure is None
    assert info.source == "onchain"
    assert (info.weight, info.count, info.disputed) == (6 * W, 8, 2)
    assert info.avg_bps == (8000 * 4 + 6000 * 2) // 6
    assert info.smoothed_bps == reputation_svc.smoothed_bps(8000 * 4 * W + 6000 * 2 * W, 6 * W)
    assert info.dispute_rate_bps == 2 * 10_000 // 8
    assert sorted(chain.calls) == sorted([LEGACY, V3])
    # One merged key is what the read path knows; the legacy side sits inside it.
    assert cache.last_stored(reputation_svc._rep_cache_key(AGENT)).value == {
        "sum_w": 8000 * 4 * W + 6000 * 2 * W,
        "weight": 6 * W,
        "count": 8,
        "disputed": 2,
    }
    assert reputation_svc._legacy_stored(AGENT).value == LEGACY_STATE


def test_v3_unset_reads_legacy_only_with_short_ttl(chain, monkeypatch):
    monkeypatch.setattr(settings, "reputation_ledger_v3", "")
    info, failure = _read()
    assert failure is None
    assert (info.weight, info.count) == (4 * W, 6)
    assert chain.calls == [LEGACY]
    assert reputation_svc._legacy_stored(AGENT) is None
    stored = cache.last_stored(reputation_svc._rep_cache_key(AGENT))
    assert stored.expiry - time.monotonic() <= settings.reputation_read_ttl_seconds


def test_a_legacy_ledger_holding_nothing_reads_as_zero(chain):
    chain.answers[LEGACY] = None
    info, failure = _read()
    assert failure is None
    assert (info.weight, info.count, info.disputed) == (2 * W, 2, 1)


def test_a_v3_ledger_holding_nothing_is_a_failed_read(chain):
    chain.answers[V3] = None
    info, failure = _read()
    assert failure is not None
    assert info.degraded and info.source == "prior"


def test_both_empty_is_the_prior_not_a_degradation(chain):
    chain.answers[LEGACY] = None
    chain.answers[V3] = dict.fromkeys(("sum_w", "weight", "count", "disputed"), 0)
    info, failure = _read()
    assert failure is None
    assert info.source == "prior" and not info.degraded


def test_one_ledger_failing_is_a_failed_read_served_stale(chain):
    _read()
    _expire(reputation_svc._rep_cache_key(AGENT))
    chain.answers[V3] = RuntimeError("rpc down")
    info, failure = _read()
    assert failure == "RuntimeError: rpc down"
    assert info.stale and not info.degraded
    # The stale row is the last MERGED state, never one ledger alone.
    assert (info.weight, info.count) == (6 * W, 8)


def test_a_legacy_rpc_error_serves_the_last_legacy_value_at_any_age(chain):
    _read()
    _expire(reputation_svc._rep_cache_key(AGENT))
    _expire_legacy()
    chain.answers[LEGACY] = RuntimeError("rpc down")
    chain.answers[V3] = {**V3_STATE, "count": 3}
    info, failure = _read()
    assert failure is None
    assert not info.stale
    assert (info.weight, info.count) == (6 * W, 9)


def test_a_legacy_rpc_error_with_nothing_stored_is_a_failed_read(chain):
    chain.answers[LEGACY] = RuntimeError("rpc down")
    info, failure = _read()
    assert failure == "RuntimeError: rpc down"
    assert info.degraded


def test_a_legacy_error_after_a_legacy_rating_is_a_failed_read(chain):
    """A superseded legacy value predates a rating; serving it as current
    would hide the rating from the routing floor."""
    _read()
    reputation_svc._supersede_legacy(AGENT)
    _expire(reputation_svc._rep_cache_key(AGENT))
    chain.answers[LEGACY] = RuntimeError("rpc down")
    info, failure = _read()
    assert failure == "RuntimeError: rpc down"
    assert info.stale


@pytest.mark.parametrize("side", [LEGACY, V3])
def test_merged_state_out_of_range_refused(chain, side):
    chain.answers[side] = {"sum_w": 0, "weight": -1, "count": 0, "disputed": 0}
    info, failure = _read()
    assert failure is not None and "negative" in failure
    assert info.degraded


def test_merge_states_checks_the_sum():
    big = {"sum_w": 10_000 * W, "weight": W, "count": 1, "disputed": 0}
    assert reputation_svc._merge_states(big, big)["weight"] == 2 * W
    with pytest.raises(TypeError):
        reputation_svc._merge_states(None, big)


def test_legacy_write_drops_the_long_cache(chain):
    _read()
    reputation_svc.invalidate_rep(AGENT)
    assert reputation_svc._legacy_stored(AGENT).superseded
    assert cache.last_stored(reputation_svc._rep_cache_key(AGENT)).superseded


def test_a_v3_write_keeps_the_legacy_cache(chain):
    _read()
    reputation_svc.invalidate_rep(AGENT, ledger="v3")
    assert not reputation_svc._legacy_stored(AGENT).superseded
    assert cache.last_stored(reputation_svc._rep_cache_key(AGENT)).superseded
    chain.calls.clear()
    info, failure = _read()
    assert failure is None and info.count == 8
    assert chain.calls == [V3]


def test_invalidate_keeps_superseded_and_refreshes(chain):
    """D-3: the post-rating read still starts at once after a v3 rating."""

    async def scenario() -> reputation_svc.RepInfo | None:
        await reputation_svc._read_rep(AGENT)
        chain.answers[V3] = {**V3_STATE, "count": 3}
        chain.calls.clear()
        reputation_svc.invalidate_rep(AGENT, ledger="v3")
        assert cache.last_stored(reputation_svc._rep_cache_key(AGENT)).superseded
        await asyncio.wait(list(reputation_svc._refreshes.values()))
        stored = cache.last_stored(reputation_svc._rep_cache_key(AGENT))
        assert not stored.superseded
        return reputation_svc._info_from_state(AGENT, stored.value)

    info = asyncio.run(scenario())
    assert info is not None and info.count == 9
    assert chain.calls == [V3]


def test_legacy_cached_for_an_hour_v3_for_ttl(chain):
    _read()
    now = time.monotonic()
    legacy = reputation_svc._legacy_stored(AGENT)
    merged = cache.last_stored(reputation_svc._rep_cache_key(AGENT))
    assert legacy.expiry - now == pytest.approx(settings.reputation_legacy_read_ttl_seconds, abs=5)
    assert merged.expiry - now == pytest.approx(settings.reputation_read_ttl_seconds, abs=5)
    # Past the merged TTL only ledger v3 is read again.
    _expire(reputation_svc._rep_cache_key(AGENT))
    chain.calls.clear()
    _read()
    assert chain.calls == [V3]


def test_no_v3_evidence_costs_no_rpc(chain):
    """OD-S33-A: once seeded, an agent no ledger v3 event names is read on the
    legacy ledger alone, by the same OD-E25 rule."""
    reputation_svc.seed_v3_evidence({"someone-else"})
    info, failure = _read()
    assert failure is None
    assert (info.weight, info.count) == (4 * W, 6)
    assert chain.calls == [LEGACY]


def test_an_unseeded_process_reads_both_ledgers(chain):
    _read()
    assert sorted(chain.calls) == sorted([LEGACY, V3])


def test_evidence_seeded_or_noted_brings_the_v3_read_back(chain):
    reputation_svc.seed_v3_evidence([AGENT])
    _read()
    assert sorted(chain.calls) == sorted([LEGACY, V3])
    reputation_svc.reset_v3_evidence()
    reputation_svc.seed_v3_evidence([])
    reputation_svc.note_v3_evidence(AGENT)
    _expire(reputation_svc._rep_cache_key(AGENT))
    chain.calls.clear()
    _read()
    assert chain.calls == [V3]


def test_our_own_v3_rating_marks_the_agent(chain):
    reputation_svc.seed_v3_evidence([])
    _read()
    assert chain.calls == [LEGACY]
    reputation_svc.invalidate_rep(AGENT, ledger="v3")
    chain.calls.clear()
    info, _failure = _read()
    assert chain.calls == [V3]
    assert info.count == 8

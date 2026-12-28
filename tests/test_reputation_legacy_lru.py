"""The legacy side's own bounded LRU (S2-33 cache fix).

The process cache holds 512 entries and, past them, evicts the soonest to
expire first. With ~1,740 agents, hour-long legacy entries kept there would
push out every 15 s merged entry. So the legacy values live in
`reputation_svc`'s own LRU of `LEGACY_CACHE_MAX`, and the process cache keeps
nothing for them but a shared flight and the short negative cache.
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
STATE = {"sum_w": 8000 * STROOPS_PER_USDC, "weight": STROOPS_PER_USDC, "count": 1, "disputed": 0}


class _Chain:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.gate: asyncio.Event | None = None

    def simulate_read(self, contract_id, function_name, args, *, load_source=True):
        self.calls.append((contract_id, args[0]))
        return dict(STATE)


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


def _read(*agents: str) -> None:
    async def go() -> None:
        for agent in agents:
            await reputation_svc._read_rep(agent)

    asyncio.run(go())


def test_the_legacy_cache_is_sized_for_the_registry() -> None:
    # ~1,740 registered agents (Dec 2026), with room to grow.
    assert reputation_svc.LEGACY_CACHE_MAX == 4096


def test_legacy_reads_keep_no_value_in_the_process_cache(chain) -> None:
    _read("agt_a")
    stored = cache.last_stored(reputation_svc._legacy_cache_key("agt_a"))
    # A shared flight's result only, expired as it is written: the first to go.
    assert stored is None or stored.expiry <= time.monotonic()
    entry = reputation_svc._legacy_stored("agt_a")
    assert entry is not None and entry.value == STATE


def test_legacy_entries_never_evict_the_merged_entries(chain, monkeypatch) -> None:
    """Six agents' merged reads under a cap of eight: the twelve process-cache
    writes (merged + legacy flight) overflow it, and what goes is the legacy
    side, never a fresh merged entry."""
    monkeypatch.setattr(cache, "_MAX_ENTRIES", 8)
    monkeypatch.setattr(cache, "_EVICT_HEADROOM", 0)
    agents = [f"agt_{i}" for i in range(6)]
    _read(*agents)
    now = time.monotonic()
    for agent in agents:
        merged = cache.last_stored(reputation_svc._rep_cache_key(agent))
        assert merged is not None and merged.expiry > now, agent
        assert reputation_svc._legacy_stored(agent) is not None


def test_the_least_recently_read_legacy_entry_goes_first(chain, monkeypatch) -> None:
    monkeypatch.setattr(reputation_svc, "LEGACY_CACHE_MAX", 3)
    _read("agt_a", "agt_b", "agt_c")
    # A merged miss reads agt_a's legacy side from the LRU, which refreshes it.
    cache.clear()
    chain.calls.clear()
    _read("agt_a")
    assert (LEGACY, "agt_a") not in chain.calls
    _read("agt_d")
    assert list(reputation_svc._legacy_entries) == ["agt_c", "agt_a", "agt_d"]
    assert reputation_svc._legacy_stored("agt_b") is None


def test_a_read_in_flight_when_a_legacy_rating_lands_stores_nothing(chain, monkeypatch) -> None:
    async def scenario() -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_read(ledger, agent_id, *, absent_is_zero=False):
            started.set()
            await release.wait()
            return dict(STATE)

        monkeypatch.setattr(reputation_svc, "_read_state", slow_read)
        read = asyncio.create_task(reputation_svc._legacy_state("agt_a"))
        await started.wait()
        reputation_svc._supersede_legacy("agt_a")
        release.set()
        assert await read == STATE  # the caller who asked before still gets its answer
        assert reputation_svc._legacy_stored("agt_a") is None

    asyncio.run(scenario())


def test_a_legacy_hit_costs_no_read(chain) -> None:
    _read("agt_a")
    cache.clear()
    chain.calls.clear()
    _read("agt_a")
    assert chain.calls == [(V3, "agt_a")]

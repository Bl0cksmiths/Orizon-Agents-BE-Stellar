"""The per-role shortlist (S2-13): six best plus an exploration slot, one owner capped.

`shortlist` is pure over candidate records: no clock (the day is a parameter),
no randomness and no dict-order dependence. Ties break on the smoothed mean,
then the id (WEEK1 decisions, 18 Dec), so with no metrics the order is
exactly the one the planner used before the score existed.
"""

from __future__ import annotations

import json
from datetime import date, timedelta

import pytest

from app.services import admission, selection

DAY = date(2027, 1, 8)
ROLE = "copy"


def _metrics(*, delivered: int = 0, failed: int = 0) -> selection.Metrics:
    return selection.Metrics(
        dispatches=delivered + failed,
        delivered=delivered,
        counted_failures=failed,
        delivered_bps=None if delivered + failed == 0 else delivered * 10_000 // (delivered + failed),
        p90_ms=None,
        upheld_disputes=0,
        settled_jobs=0,
        settled_stroops=0,
        dispute_ub_bps=1683,
        quality_lb_bps=5677,
        reliability_lb_bps=5000,
        speed_bps=0,
        value_bps=10_000,
        verdict="fresh",
    )


def _cand(
    agent_id: str,
    score: int,
    *,
    smoothed: int = 7000,
    owner: str | None = None,
    admission_state: str = "admitted",
    counted: int = 0,
    exclusion: selection.SelectionExclusion | None = None,
    role: str = ROLE,
) -> selection.Candidate:
    return selection.Candidate(
        agent_id=agent_id,
        role=role,
        owner=owner or f"G{agent_id}",
        admission=admission_state,
        score_bps=score,
        lower_bound_bps=5677,
        smoothed_bps=smoothed,
        metrics=_metrics(delivered=counted),
        eligible=exclusion is None,
        exclusion=exclusion,
    )


def _shortlist(
    candidates: list[selection.Candidate],
    *,
    slots: int = 1,
    cap: float = 0.34,
    day: date = DAY,
) -> selection.RoleShortlist:
    return selection.shortlist(ROLE, candidates, exploration_slots=slots, owner_share_cap=cap, day=day)


def _ids(cands: tuple[selection.Candidate, ...]) -> list[str]:
    return [c.agent_id for c in cands]


# ── order ───────────────────────────────────────────────────────────────────


def test_top_six_by_score() -> None:
    cands = [_cand(f"agt_{i:02d}", 6000 + i * 10) for i in range(9)]

    sl = _shortlist(cands)

    assert _ids(sl.shortlisted) == ["agt_08", "agt_07", "agt_06", "agt_05", "agt_04", "agt_03"]
    assert [c.rank for c in sl.shortlisted] == [1, 2, 3, 4, 5, 6]


def test_ties_break_by_smoothed_then_agent_id() -> None:
    """(-score, -smoothed, id): with no metrics every built-in scores alike, and
    the smoothed mean puts them back in the order the planner always used."""
    cands = [
        _cand("agt_b", 5768, smoothed=7000),
        _cand("agt_a", 5768, smoothed=7000),
        _cand("agt_c", 5768, smoothed=7133),
        _cand("agt_d", 5800, smoothed=6000),
    ]

    assert _ids(_shortlist(cands).shortlisted) == ["agt_d", "agt_c", "agt_a", "agt_b"]


def test_the_rank_key_is_score_then_smoothed_then_id() -> None:
    c = _cand("agt_x", 6100, smoothed=6900)
    assert c.rank_key() == (-6100, -6900, "agt_x")


def test_every_gate_passing_candidate_gets_a_rank() -> None:
    """The 7th and later, and an owner past the cap, are still ranked (SOW §5.1)."""
    cands = [_cand(f"agt_{i:02d}", 7000 - i, owner="GSAME" if i in (1, 2, 3) else None) for i in range(10)]

    sl = _shortlist(cands, slots=0)
    ranked = sorted((c for c in sl.shortlisted + sl.excluded), key=lambda c: c.rank or 0)

    assert [c.rank for c in ranked] == list(range(1, 11))


def test_a_gated_out_candidate_passes_through_unranked() -> None:
    gated = _cand("agt_low", 9000, exclusion="below_floor")

    sl = _shortlist([gated, _cand("agt_ok", 6000)])

    assert _ids(sl.shortlisted) == ["agt_ok"]
    (out,) = sl.excluded
    assert (out.agent_id, out.exclusion, out.eligible, out.rank) == ("agt_low", "below_floor", False, None)


def test_the_rest_are_not_shortlisted_but_still_eligible() -> None:
    cands = [_cand(f"agt_{i:02d}", 7000 - i) for i in range(8)]

    sl = _shortlist(cands, slots=0)

    assert _ids(sl.excluded) == ["agt_06", "agt_07"]
    assert all(c.exclusion == "not_shortlisted" and c.eligible for c in sl.excluded)


def test_excluded_sort_by_exclusion_then_rank_key() -> None:
    cands = [_cand(f"agt_{i:02d}", 7000 - i) for i in range(7)] + [
        _cand("agt_floor_hi", 6500, exclusion="below_floor"),
        _cand("agt_floor_lo", 6400, exclusion="below_floor"),
        _cand("agt_off", 9000, exclusion="routing_off"),
    ]

    sl = _shortlist(cands, slots=0)

    order = [selection.EXCLUSIONS.index(c.exclusion) for c in sl.excluded if c.exclusion is not None]
    assert order == sorted(order)
    assert _ids(sl.excluded) == ["agt_off", "agt_floor_hi", "agt_floor_lo", "agt_06"]


# ── owner cap ───────────────────────────────────────────────────────────────


def test_owner_cap_keeps_the_owners_best_two() -> None:
    cands = [_cand(f"agt_o{i}", 8000 - i, owner="GOWNER") for i in range(4)] + [
        _cand(f"agt_x{i}", 6000 - i) for i in range(5)
    ]

    sl = _shortlist(cands, slots=0)

    assert _ids(sl.shortlisted) == ["agt_o0", "agt_o1", "agt_x0", "agt_x1", "agt_x2", "agt_x3"]
    capped = [c for c in sl.excluded if c.exclusion == "owner_cap"]
    assert _ids(tuple(capped)) == ["agt_o2", "agt_o3"]
    assert not any(c.eligible for c in capped)


def test_owner_cap_minimum_is_one() -> None:
    cands = [_cand(f"agt_o{i}", 8000 - i, owner="GOWNER") for i in range(3)]

    assert _ids(_shortlist(cands, cap=0.01, slots=0).shortlisted) == ["agt_o0"]


def test_a_cap_of_the_whole_list_lets_one_owner_fill_it() -> None:
    cands = [_cand(f"agt_o{i}", 8000 - i, owner="GOWNER") for i in range(8)]

    assert len(_shortlist(cands, cap=1.0, slots=0).shortlisted) == selection.SHORTLIST_N


def test_built_ins_count_as_one_owner() -> None:
    """Every built-in is the treasury's, so in a role full of them the cap holds them to two."""
    cands = [_cand(f"agt_b{i}", 8000 - i, owner="GTREASURY") for i in range(4)]

    assert _ids(_shortlist(cands, slots=0).shortlisted) == ["agt_b0", "agt_b1"]


# ── exploration ─────────────────────────────────────────────────────────────


def _crowded(*, explorers: list[selection.Candidate]) -> list[selection.Candidate]:
    return [_cand(f"agt_top{i}", 9000 - i) for i in range(6)] + explorers


def test_exploration_picks_a_canary_with_little_evidence_past_the_six() -> None:
    newcomer = _cand("agt_new", 5000, admission_state="canary", counted=0)

    sl = _shortlist(_crowded(explorers=[newcomer]))

    assert _ids(sl.shortlisted)[-1] == "agt_new"
    assert sl.shortlisted[-1].exploration is True
    assert sum(c.exploration for c in sl.shortlisted) == 1
    assert len(sl.shortlisted) == selection.SHORTLIST_N + 1


def test_exploration_uses_s2_11s_evidence_threshold() -> None:
    below = _cand("agt_below", 5000, admission_state="canary", counted=admission.DEMOTE_MIN_DISPATCHES - 1)
    at = _cand("agt_at", 5100, admission_state="canary", counted=admission.DEMOTE_MIN_DISPATCHES)

    assert _ids(_shortlist(_crowded(explorers=[at])).shortlisted)[-1] != "agt_at"
    assert _ids(_shortlist(_crowded(explorers=[below])).shortlisted)[-1] == "agt_below"


def test_only_a_canary_explores() -> None:
    admitted = _cand("agt_adm", 5000, admission_state="admitted")
    built_in = _cand("agt_bi", 5000, admission_state="built_in")

    sl = _shortlist(_crowded(explorers=[admitted, built_in]))

    assert not any(c.exploration for c in sl.shortlisted)
    assert len(sl.shortlisted) == selection.SHORTLIST_N


def test_a_capped_canary_cannot_explore() -> None:
    """No capacity today is a gate: the candidate arrives excluded `canary_cap`."""
    capped = _cand("agt_cap", 5000, admission_state="canary", exclusion="canary_cap")

    sl = _shortlist(_crowded(explorers=[capped]))

    assert "agt_cap" not in _ids(sl.shortlisted)


def test_no_slot_no_exploration() -> None:
    newcomer = _cand("agt_new", 5000, admission_state="canary")

    assert "agt_new" not in _ids(_shortlist(_crowded(explorers=[newcomer]), slots=0).shortlisted)


def test_two_slots_take_the_two_lowest_hashes() -> None:
    explorers = [_cand(f"agt_n{i}", 5000, admission_state="canary") for i in range(5)]

    sl = _shortlist(_crowded(explorers=explorers), slots=2)

    picked = [c.agent_id for c in sl.shortlisted if c.exploration]
    expected = sorted((c.agent_id for c in explorers), key=lambda a: selection.exploration_hash(ROLE, a, DAY))[:2]
    assert picked == expected


def test_exploration_is_stable_within_a_day_and_rotates_across_days() -> None:
    explorers = [_cand(f"agt_n{i}", 5000, admission_state="canary") for i in range(6)]
    cands = _crowded(explorers=explorers)

    def pick(day: date) -> str:
        return next(c.agent_id for c in _shortlist(cands, day=day).shortlisted if c.exploration)

    assert pick(DAY) == pick(DAY)
    assert len({pick(DAY + timedelta(days=d)) for d in range(30)}) > 1


def test_the_owner_cap_applies_to_exploration() -> None:
    top = [_cand(f"agt_top{i}", 9000 - i, owner="GOWNER" if i < 2 else None) for i in range(6)]
    same_owner = _cand("agt_new", 5000, owner="GOWNER", admission_state="canary")

    sl = _shortlist(top + [same_owner])

    assert "agt_new" not in _ids(sl.shortlisted)


def test_a_canary_in_the_top_six_takes_its_place_not_the_slot() -> None:
    star = _cand("agt_star", 9999, admission_state="canary")

    sl = _shortlist(_crowded(explorers=[star]))

    assert sl.shortlisted[0].agent_id == "agt_star"
    assert sl.shortlisted[0].exploration is False


# ── the record ──────────────────────────────────────────────────────────────


def test_a_record_uses_canons_keys_and_is_json_safe() -> None:
    c = _cand("agt_rec", 6100)

    record = c.to_record()

    assert record["score"] == 6100 and record["lower_bound"] == 5677
    assert "score_bps" not in record
    assert record["metrics"]["settled_stroops"] == "0"
    assert json.loads(json.dumps(record)) == record


def test_a_candidate_cannot_be_ineligible_without_a_reason() -> None:
    with pytest.raises(ValueError, match="exclusion"):
        selection.Candidate(
            agent_id="agt_x",
            role=ROLE,
            owner="G",
            admission="built_in",
            score_bps=6000,
            lower_bound_bps=5677,
            smoothed_bps=7000,
            metrics=_metrics(),
            eligible=False,
        )


def test_a_candidate_from_another_role_is_refused() -> None:
    with pytest.raises(ValueError, match="role"):
        _shortlist([_cand("agt_x", 6000, role="ads")])


def test_an_agent_twice_in_one_role_is_refused() -> None:
    with pytest.raises(ValueError, match="agt_x"):
        _shortlist([_cand("agt_x", 6000), _cand("agt_x", 6100)])


def test_the_exclusion_vocabulary_is_closed() -> None:
    assert set(selection.EXCLUSIONS) == {
        "routing_off",
        "unpriced",
        "not_admitted",
        "demoted",
        "canary_cap",
        "unreachable",
        "evidence_unavailable",
        "below_floor",
        "owner_cap",
        "not_shortlisted",
    }

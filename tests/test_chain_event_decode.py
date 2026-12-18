"""Decoding escrow and ledger events into the rows `chain_events` stores (S2-12).

Every event is read through the real SDK on a scripted wire (`rpc_wire`), so
the page model runs exactly as in production. The `charged` events are the
recorded testnet page (`get_events_v2_p30.json`, built-in agents only). Every
other shape is synthetic and built with `scval`, its payer a fixed-seed key
generated here: the repo is public, so no real outside wallet ever goes in.

What the rows must hold:
  - bytes as lowercase hex, addresses as strkeys, i128 amounts as exact ints;
  - the RPC event id verbatim (`UNIQUE(contract, event_id)`, R-14);
  - the contract's KIND, so the ledger's ("v3","disputed",agent) and the
    escrow's are never confused (R-15);
  - the agent an event names, where its kind and name say there is one.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest
from rpc_wire import WireServer, events_page, recorded, wire_event
from stellar_sdk import Keypair, StrKey, scval
from stellar_sdk.soroban_rpc import EventInfo

from app.config import settings
from app.services import chain_ingest
from app.services.chain_ingest import ChainEventRow, Watched
from app.stellar import client as sc

PAGE = "get_events_v2_p30.json"
ESCROW_V2 = "CCNO5TENCK3EK532I3OZLZ63323FEEULPAKJ74CUP3JZK3XQINRQ5VC4"
LEDGER_V2 = "CDCSOBEVZUPQZV5GV4D6KYHZCLNGW2KXY74RUHSZ3EZUXF34DPW422ZT"
ESCROW_V3 = StrKey.encode_contract(bytes([3]) * 32)
LEDGER_V3 = StrKey.encode_contract(bytes([5]) * 32)

# Synthetic, never a real wallet: the public repo must not name an outside payer.
PAYER = Keypair.from_raw_ed25519_seed(bytes(range(32))).public_key
OWNER = Keypair.from_raw_ed25519_seed(bytes(range(1, 33))).public_key

TX = "ab" * 32
AUTH = bytes.fromhex("11" * 32)
JOB = bytes.fromhex("22" * 16)
HOLD = bytes.fromhex("33" * 32)
REASON = bytes.fromhex("44" * 32)

LOGGER = "app.services.chain_ingest"


@pytest.fixture(autouse=True)
def _fresh_warnings() -> None:
    chain_ingest.reset()


def _b64(v: Any) -> str:
    return str(v.to_xdr())


def _event(
    contract: str,
    topic: list[Any],
    value: Any,
    *,
    event_id: str = "0026620267430187008-0000000001",
    tx_hash: str = TX,
    ledger: int = 6_198_014,
) -> dict[str, Any]:
    return wire_event(
        ledger=ledger,
        contract_id=contract,
        event_id=event_id,
        topic=[_b64(t) for t in topic],
        value=_b64(value),
        tx_hash=tx_hash,
    )


def _read(monkeypatch: pytest.MonkeyPatch, result: dict[str, Any]) -> list[EventInfo]:
    """The events of `result`, parsed by the page reader the ingester uses."""
    server = WireServer(lambda method, params: result)
    monkeypatch.setattr(sc, "_server", lambda **kw: server)
    return list(sc.get_events_page(start_ledger=1, limit=1_000).events)


def _one(monkeypatch: pytest.MonkeyPatch, event: dict[str, Any]) -> EventInfo:
    page = events_page([event], latest=6_288_425, oldest=6_167_466, latest_close=1_797_465_779, oldest_close=1)
    (parsed,) = _read(monkeypatch, page)
    return parsed


def _decode(monkeypatch: pytest.MonkeyPatch, watched: Watched, event: dict[str, Any]) -> ChainEventRow | None:
    return chain_ingest.decode_event(watched, _one(monkeypatch, event))


# ── the recorded page ──────────────────────────────────────────────────────


def test_v2_charged_decodes_to_hex_ids_and_exact_amount(monkeypatch: pytest.MonkeyPatch) -> None:
    events = _read(monkeypatch, recorded(PAGE))

    row = chain_ingest.decode_event(Watched(ESCROW_V2, "escrow_v2"), events[0])

    assert row is not None
    assert (row.contract, row.kind, row.event_id) == (ESCROW_V2, "escrow_v2", "0026620267430187008-0000000001")
    assert row.ledger == 6_198_014
    assert row.tx_hash == "975e9765bda512cb25e565f8d6fee9efc4d23b381ef8325d763d012ddcabb61d"
    assert row.topic == ("charged", "agt_09l5")
    assert row.agent_id == "agt_09l5"
    assert row.name == "charged"
    receipt, auth, amount, job = row.data
    assert amount == 240_000 and isinstance(amount, int)
    assert job == "140a79f9ee5b495f6b0a4e68012320c8"
    assert all(isinstance(x, str) and x == x.lower() for x in (receipt, auth, job))
    assert row.at == 1_797_013_721.0  # 2026-12-11T18:28:41Z, the ledger's close time


def test_every_event_on_the_recorded_page_decodes(monkeypatch: pytest.MonkeyPatch) -> None:
    events = _read(monkeypatch, recorded(PAGE))

    rows = [chain_ingest.decode_event(Watched(ESCROW_V2, "escrow_v2"), e) for e in events]

    assert len(rows) == 16 and all(r is not None for r in rows)
    assert len({r.event_id for r in rows if r is not None}) == 16


def test_a_row_is_json_safe_and_round_trips_exactly(monkeypatch: pytest.MonkeyPatch) -> None:
    (event, *_) = _read(monkeypatch, recorded(PAGE))
    row = chain_ingest.decode_event(Watched(ESCROW_V2, "escrow_v2"), event)

    assert row is not None
    assert json.loads(json.dumps(row.data)) == row.data


# ── synthetic v2 shapes ────────────────────────────────────────────────────


def test_v2_authd_carries_the_payer_strkey(monkeypatch: pytest.MonkeyPatch) -> None:
    event = _event(
        ESCROW_V2,
        [sc.sym("authd"), sc.sym("pln_27654eba")],
        scval.to_vec([scval.to_bytes(AUTH), sc.addr(PAYER), sc.i128(4_800_000)]),
    )

    row = _decode(monkeypatch, Watched(ESCROW_V2, "escrow_v2"), event)

    assert row is not None
    assert row.topic == ("authd", "pln_27654eba")
    assert row.data == [AUTH.hex(), PAYER, 4_800_000]
    assert row.agent_id is None  # the label is a plan's, not an agent's


def test_v2_settled_decodes(monkeypatch: pytest.MonkeyPatch) -> None:
    event = _event(
        ESCROW_V2,
        [sc.sym("settled")],
        scval.to_vec([scval.to_bytes(AUTH), scval.to_bytes(JOB), sc.i128(360_000), sc.i128(40_000)]),
    )

    row = _decode(monkeypatch, Watched(ESCROW_V2, "escrow_v2"), event)

    assert row is not None
    assert (row.name, row.agent_id) == ("settled", None)
    assert row.data == [AUTH.hex(), JOB.hex(), 360_000, 40_000]


def test_ledger_rated_keeps_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    event = _event(
        LEDGER_V2,
        [sc.sym("rated"), sc.sym("agt_09l5")],
        scval.to_vec([sc.u32(10), sc.i128(1_200_000), scval.to_bytes(JOB), sc.sym("dispute")]),
    )

    row = _decode(monkeypatch, Watched(LEDGER_V2, "ledger_v2"), event)

    assert row is not None
    assert (row.kind, row.name, row.agent_id) == ("ledger_v2", "rated", "agt_09l5")
    assert row.data == [10, 1_200_000, JOB.hex(), "dispute"]


# ── v3 (decoded generically; the signals that read them are S2-30/S2-33's) ──


@pytest.mark.parametrize(
    ("name", "value"),
    [
        (
            "held",
            [
                scval.to_bytes(HOLD),
                scval.to_bytes(AUTH),
                scval.to_bytes(JOB),
                sc.addr(OWNER),
                sc.addr(PAYER),
                sc.i128(1_200_000),
                sc.u64(1_797_148_800),
            ],
        ),
        ("released", [scval.to_bytes(HOLD), sc.addr(OWNER), sc.i128(1_200_000)]),
        ("resolved", [scval.to_bytes(HOLD), sc.i128(1_200_000), sc.i128(0), scval.to_bytes(REASON)]),
        ("disputed", [scval.to_bytes(HOLD), sc.addr(PAYER), scval.to_bytes(REASON)]),
    ],
)
def test_v3_held_released_resolved_disputed_decode(
    monkeypatch: pytest.MonkeyPatch, name: str, value: list[Any]
) -> None:
    event = _event(ESCROW_V3, [sc.sym("v3"), sc.sym(name), sc.sym("agt_op1")], scval.to_vec(value))

    row = _decode(monkeypatch, Watched(ESCROW_V3, "escrow_v3"), event)

    assert row is not None
    assert (row.topic, row.name, row.agent_id) == (("v3", name, "agt_op1"), name, "agt_op1")
    assert row.data[0] == HOLD.hex()
    assert all(isinstance(x, int | str) for x in row.data)


def test_v3_authd_names_no_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    event = _event(
        ESCROW_V3,
        [sc.sym("v3"), sc.sym("authd"), sc.sym("pln_3fa9c2d1")],
        scval.to_vec([scval.to_bytes(AUTH), sc.addr(PAYER), sc.i128(4_800_000), sc.u64(1_797_148_800)]),
    )

    row = _decode(monkeypatch, Watched(ESCROW_V3, "escrow_v3_usdc"), event)

    assert row is not None
    assert (row.kind, row.name, row.agent_id) == ("escrow_v3_usdc", "authd", None)


def test_same_topics_on_ledger_and_escrow_decode_by_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    """R-15: both contracts emit ("v3","disputed",agent). Only the kind, taken
    from the contract that was watched, tells the two rows apart."""
    topic = [sc.sym("v3"), sc.sym("disputed"), sc.sym("agt_op1")]
    on_escrow = _event(ESCROW_V3, topic, scval.to_vec([scval.to_bytes(HOLD), sc.addr(PAYER), scval.to_bytes(REASON)]))
    on_ledger = _event(LEDGER_V3, topic, scval.to_vec([scval.to_bytes(HOLD), scval.to_bytes(JOB), sc.addr(PAYER)]))

    escrow_row = _decode(monkeypatch, Watched(ESCROW_V3, "escrow_v3"), on_escrow)
    ledger_row = _decode(monkeypatch, Watched(LEDGER_V3, "ledger_v3"), on_ledger)

    assert escrow_row is not None and ledger_row is not None
    assert escrow_row.topic == ledger_row.topic
    assert (escrow_row.kind, ledger_row.kind) == ("escrow_v3", "ledger_v3")
    assert escrow_row.agent_id == ledger_row.agent_id == "agt_op1"


def test_ledger_v3_rated_names_its_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    event = _event(
        LEDGER_V3,
        [sc.sym("v3"), sc.sym("rated"), sc.sym("agt_op1")],
        scval.to_vec(
            [
                scval.to_bytes(HOLD),
                scval.to_bytes(JOB),
                sc.addr(PAYER),
                sc.u32(90),
                sc.i128(1_200_000),
                sc.sym("buyer"),
            ]
        ),
    )

    row = _decode(monkeypatch, Watched(LEDGER_V3, "ledger_v3"), event)

    assert row is not None
    assert (row.name, row.agent_id) == ("rated", "agt_op1")
    assert row.data[2] == PAYER


# ── values ─────────────────────────────────────────────────────────────────


def test_i128_above_2_pow_63_is_exact(monkeypatch: pytest.MonkeyPatch) -> None:
    huge = 2**100 + 7
    event = _event(
        ESCROW_V2,
        [sc.sym("charged"), sc.sym("agt_09l5")],
        scval.to_vec([scval.to_bytes(HOLD), scval.to_bytes(AUTH), sc.i128(huge), scval.to_bytes(JOB)]),
    )

    row = _decode(monkeypatch, Watched(ESCROW_V2, "escrow_v2"), event)

    assert row is not None
    assert row.data[2] == huge
    assert json.loads(json.dumps(row.data))[2] == huge  # never through a float


def test_a_map_and_nested_values_become_json(monkeypatch: pytest.MonkeyPatch) -> None:
    value = scval.to_map(
        {
            sc.sym("payer"): sc.addr(PAYER),
            sc.sym("ok"): scval.to_bool(True),
            sc.sym("none"): scval.to_void(),
            sc.sym("ids"): scval.to_vec([scval.to_bytes(b"\x01\x02")]),
        }
    )
    event = _event(ESCROW_V2, [sc.sym("settler")], value)

    row = _decode(monkeypatch, Watched(ESCROW_V2, "escrow_v2"), event)

    assert row is not None
    assert row.data == {"payer": PAYER, "ok": True, "none": None, "ids": ["0102"]}


def test_a_nul_character_never_reaches_a_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """Postgres refuses U+0000 in JSONB and TEXT, and a refused insert would
    hold the whole page back on every tick. `authorize` is permissionless, so
    a stranger chooses its strings; the row keeps them with the NUL replaced."""
    event = _event(ESCROW_V2, [sc.sym("settler")], scval.to_vec([scval.to_string("a\x00b")]))

    row = _decode(monkeypatch, Watched(ESCROW_V2, "escrow_v2"), event)

    assert row is not None
    assert row.data == ["a�b"]


# ── what is skipped, and said once ─────────────────────────────────────────


def test_non_hash_tx_is_skipped_and_logged_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    value = scval.to_vec([scval.to_bytes(AUTH), scval.to_bytes(JOB), sc.i128(1), sc.i128(0)])
    bad = [_event(ESCROW_V2, [sc.sym("settled")], value, tx_hash=h, event_id=f"x-{h}") for h in ("", "zz", "ab" * 31)]
    page = events_page(bad, latest=10, oldest=1, latest_close=2, oldest_close=1)
    events = _read(monkeypatch, page)

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        rows = [chain_ingest.decode_event(Watched(ESCROW_V2, "escrow_v2"), e) for e in events]

    assert rows == [None, None, None]
    warnings = [r for r in caplog.records if r.name == LOGGER and r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "tx_hash" in warnings[0].getMessage()


def test_a_topic_that_is_not_text_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    event = _event(ESCROW_V2, [sc.sym("charged"), sc.i128(5)], scval.to_vec([]))

    assert _decode(monkeypatch, Watched(ESCROW_V2, "escrow_v2"), event) is None


def test_an_event_from_another_contract_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    event = _event(LEDGER_V2, [sc.sym("rated"), sc.sym("agt_09l5")], scval.to_vec([]))

    assert _decode(monkeypatch, Watched(ESCROW_V2, "escrow_v2"), event) is None


def test_unreadable_xdr_is_skipped_and_logged_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    broken = [
        {**_event(ESCROW_V2, [sc.sym("settled")], scval.to_vec([])), "value": "!!not-xdr!!", "id": f"x-{i}"}
        for i in range(2)
    ]
    events = _read(monkeypatch, events_page(broken, latest=10, oldest=1, latest_close=2, oldest_close=1))

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        rows = [chain_ingest.decode_event(Watched(ESCROW_V2, "escrow_v2"), e) for e in events]

    assert rows == [None, None]
    assert len([r for r in caplog.records if r.name == LOGGER and r.levelno == logging.WARNING]) == 1


# ── which contracts are watched ────────────────────────────────────────────


def test_watched_contracts_follow_the_configured_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "stellar_payment_escrow", f" {ESCROW_V2} ")
    monkeypatch.setattr(settings, "stellar_reputation_ledger", LEDGER_V2)
    monkeypatch.setattr(settings, "escrow_v3_contract", "")
    monkeypatch.setattr(settings, "escrow_v3_usdc_contract", ESCROW_V3)
    monkeypatch.setattr(settings, "reputation_ledger_v3", "")

    assert chain_ingest.watched_contracts() == (
        Watched(ESCROW_V2, "escrow_v2"),
        Watched(LEDGER_V2, "ledger_v2"),
        Watched(ESCROW_V3, "escrow_v3_usdc"),
    )


def test_nothing_is_watched_when_no_id_is_set(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "stellar_payment_escrow",
        "stellar_reputation_ledger",
        "escrow_v3_contract",
        "escrow_v3_usdc_contract",
        "reputation_ledger_v3",
    ):
        monkeypatch.setattr(settings, name, "")

    assert chain_ingest.watched_contracts() == ()


def test_an_id_set_twice_is_watched_once_under_its_first_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    """The settings refuse this at boot; a test or a patched setting can still
    reach it, and one contract must never get two cursors."""
    monkeypatch.setattr(settings, "stellar_payment_escrow", ESCROW_V2)
    monkeypatch.setattr(settings, "stellar_reputation_ledger", "")
    monkeypatch.setattr(settings, "escrow_v3_contract", ESCROW_V2)
    monkeypatch.setattr(settings, "escrow_v3_usdc_contract", "")
    monkeypatch.setattr(settings, "reputation_ledger_v3", "")

    assert chain_ingest.watched_contracts() == (Watched(ESCROW_V2, "escrow_v2"),)

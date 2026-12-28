"""The forged-rating probe (`scripts/forged_rating_probe.py`, S2-33 step 15, D-14).

The probe borrows the honest payer's simulated footprint so a stranger's
`rate` lands on chain and fails there with `ReceiptMismatch` (#21). Pinned
here, offline: the forged envelope's source and rater are the forger, its
footprint and resource fee are the honest simulation's (plus the margin), its
one auth entry is the source account's own; the pre-flight default sends
nothing; `--send` prints the hash before it sends; refusals come before any
read. The RPC is a fake; nothing touches a network, and the probe is never run
against testnet here.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from stellar_sdk import Account, Keypair, Network, StrKey, scval
from stellar_sdk import xdr as stellar_xdr

from scripts import forged_rating_probe as probe

PAYER = Keypair.random().public_key
FORGER = Keypair.random()
LEDGER = StrKey.encode_contract(bytes(range(32)))
ESCROW = StrKey.encode_contract(bytes(range(32, 64)))
HOLD = "ab" * 32
MIN_RESOURCE_FEE = 50_000


def _footprint() -> str:
    key = stellar_xdr.LedgerKey(
        type=stellar_xdr.LedgerEntryType.CONTRACT_DATA,
        contract_data=stellar_xdr.LedgerKeyContractData(
            contract=stellar_xdr.SCAddress.from_xdr(scval.to_address(ESCROW).address.to_xdr()),
            key=scval.to_symbol("Hold"),
            durability=stellar_xdr.ContractDataDurability.PERSISTENT,
        ),
    )
    data = stellar_xdr.SorobanTransactionData(
        ext=stellar_xdr.SorobanTransactionDataExt(0),
        resources=stellar_xdr.SorobanResources(
            footprint=stellar_xdr.LedgerFootprint(read_only=[key], read_write=[]),
            instructions=stellar_xdr.Uint32(1_000_000),
            disk_read_bytes=stellar_xdr.Uint32(2_000),
            write_bytes=stellar_xdr.Uint32(0),
        ),
        resource_fee=stellar_xdr.Int64(MIN_RESOURCE_FEE),
    )
    return data.to_xdr()


class FakeRpc:
    def __init__(self, *, honest_error: str | None = None, send: str = "PENDING", outcome: str = "FAILED") -> None:
        self.honest_error = honest_error
        self.send_status = send
        self.outcomes = ["NOT_FOUND", outcome]
        self.simulated: list[Any] = []
        self.sent: list[Any] = []
        self.events: list[str] = []

    def load_account(self, account_id: str) -> Account:
        return Account(account_id, 100)

    def simulate_transaction(self, envelope: Any) -> Any:
        self.simulated.append(envelope)
        if envelope.transaction.source.account_id == PAYER:
            if self.honest_error:
                return SimpleNamespace(error=self.honest_error, transaction_data=None, min_resource_fee=None)
            return SimpleNamespace(error=None, transaction_data=_footprint(), min_resource_fee=MIN_RESOURCE_FEE)
        return SimpleNamespace(error="HostError: Error(Contract, #21)", transaction_data=None)

    def send_transaction(self, envelope: Any) -> Any:
        self.events.append("send")
        self.sent.append(envelope)
        return SimpleNamespace(status=SimpleNamespace(value=self.send_status), hash=envelope.hash_hex())

    def get_transaction(self, tx_hash: str) -> Any:
        return SimpleNamespace(status=SimpleNamespace(value=self.outcomes.pop(0)), ledger=7)


def _run(rpc: FakeRpc, *extra: str, secret: str | None = None, capsys=None) -> tuple[int, list[dict[str, Any]]]:
    argv = ["--ledger", LEDGER, "--escrow", ESCROW, "--hold-id", HOLD, "--payer", PAYER, *extra]
    env = {"FORGER_SECRET": FORGER.secret if secret is None else secret}
    code = probe.run(argv, lambda _url: rpc, env)
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    return code, lines


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(probe.time, "sleep", lambda _s: None)


def test_preflight_builds_the_forged_call_and_sends_nothing(capsys) -> None:
    rpc = FakeRpc()
    code, lines = _run(rpc, capsys=capsys)
    assert code == 0
    assert rpc.sent == []
    assert lines[-1]["status"] == "PREFLIGHT" and lines[-1]["sent"] is False
    assert FORGER.secret not in json.dumps(lines)


def test_the_forged_envelope_is_the_forgers_call_on_the_honest_footprint() -> None:
    rpc = FakeRpc()
    sim = probe.honest_footprint(rpc, ledger=LEDGER, escrow=ESCROW, hold_id_hex=HOLD, payer=PAYER, rating=20)
    forged = probe.build_forged(rpc, sim, ledger=LEDGER, escrow=ESCROW, hold_id_hex=HOLD, forger=FORGER, rating=20)
    tx = forged.transaction
    assert tx.source.account_id == FORGER.public_key
    op = tx.operations[0]
    call = op.host_function.invoke_contract
    assert call.function_name.sc_symbol == b"rate"
    assert scval.from_address(call.args[0]).address == FORGER.public_key
    assert scval.from_address(call.args[1]).address == ESCROW
    assert scval.from_bytes(call.args[2]).hex() == HOLD
    assert scval.from_uint32(call.args[3]) == 20
    # The honest simulation's footprint, with the resource fee plus the margin.
    honest = stellar_xdr.SorobanTransactionData.from_xdr(_footprint())
    assert tx.soroban_data.resources.footprint == honest.resources.footprint
    resource_fee = int(MIN_RESOURCE_FEE * (1 + probe.RESOURCE_FEE_MARGIN))
    assert tx.soroban_data.resource_fee.int64 == resource_fee
    assert tx.fee == probe.BASE_FEE + resource_fee
    # One auth entry: the source account's own, for its root `rate`.
    (auth,) = op.auth
    assert auth.credentials.type == stellar_xdr.SorobanCredentialsType.SOROBAN_CREDENTIALS_SOURCE_ACCOUNT
    assert auth.root_invocation.function.contract_fn.function_name.sc_symbol == b"rate"
    assert auth.root_invocation.function.contract_fn.args == call.args
    # Signed by the forger, for testnet.
    assert len(forged.signatures) == 1
    assert FORGER.verify(forged.hash(), forged.signatures[0].signature) is None
    assert forged.network_passphrase == Network.TESTNET_NETWORK_PASSPHRASE


def test_send_prints_the_hash_before_sending_and_reports_the_failure(capsys) -> None:
    rpc = FakeRpc()
    code, lines = _run(rpc, "--send", capsys=capsys)
    assert code == 0
    sent_hash = rpc.sent[0].hash_hex()
    assert lines[0] == {"sent": sent_hash}
    assert lines[-1]["status"] == "FAILED" and lines[-1]["hash"] == sent_hash
    assert lines[-1]["ledger_refusal"] == "HostError: Error(Contract, #21)"


def test_a_refused_send_is_evidenced_by_the_ledgers_refusal(capsys) -> None:
    code, lines = _run(FakeRpc(send="ERROR"), "--send", capsys=capsys)
    assert code == 0
    assert lines[-1]["status"] == "SEND_REFUSED"
    assert "#21)" in lines[-1]["ledger_refusal"]


@pytest.mark.parametrize("outcome", ["SUCCESS", "NOT_FOUND"])
def test_a_forged_rating_that_did_not_fail_is_exit_1(capsys, outcome) -> None:
    rpc = FakeRpc(outcome=outcome)
    rpc.outcomes = [outcome] * (probe.POLL_ATTEMPTS + 1)
    code, lines = _run(rpc, "--send", capsys=capsys)
    assert code == 1
    assert lines[-1]["status"] == ("SUCCESS" if outcome == "SUCCESS" else "UNCONFIRMED")


def test_no_footprint_to_borrow_is_refused_before_any_send(capsys) -> None:
    rpc = FakeRpc(honest_error="HostError: Error(Contract, #22)")
    code, lines = _run(rpc, "--send", capsys=capsys)
    assert code == 2 and rpc.sent == []
    assert "does not simulate" in lines[-1]["refused"]


@pytest.mark.parametrize(
    ("extra", "secret", "why"),
    [
        (["--network-passphrase", Network.PUBLIC_NETWORK_PASSPHRASE], None, "testnet only"),
        (["--hold-id", "AB" * 32], None, "64 lowercase hex"),
        (["--ledger", PAYER], None, "--ledger"),
        (["--payer", ESCROW], None, "--payer"),
        (["--rating", "101"], None, "--rating"),
        ([], "", "FORGER_SECRET is unset"),
        ([], "not-a-seed", "not a Stellar secret"),
    ],
)
def test_refusals_come_before_any_read(capsys, extra, secret, why) -> None:
    class NoRpc:
        def __getattr__(self, name: str) -> Any:  # pragma: no cover - must never be reached
            raise AssertionError("read before refusing")

    argv = ["--ledger", LEDGER, "--escrow", ESCROW, "--hold-id", HOLD, "--payer", PAYER, *extra]
    env = {"FORGER_SECRET": FORGER.secret if secret is None else secret}
    assert probe.run(argv, lambda _url: NoRpc(), env) == 2  # type: ignore[arg-type,return-value]
    assert why in json.loads(capsys.readouterr().out)["refused"]


def test_the_payer_cannot_be_the_forger(capsys) -> None:
    payer = Keypair.random()
    argv = ["--ledger", LEDGER, "--escrow", ESCROW, "--hold-id", HOLD, "--payer", payer.public_key]
    assert probe.run(argv, lambda _url: FakeRpc(), {"FORGER_SECRET": payer.secret}) == 2
    assert "not forged" in json.loads(capsys.readouterr().out)["refused"]

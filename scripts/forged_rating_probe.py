#!/usr/bin/env python3
"""Force a forged ledger v3 rating on chain, so it fails there with a hash (S2-33, D-14, OD-S32-E).

    # pre-flight (the default): simulate, build and sign, send nothing:
    FORGER_SECRET=S… python scripts/forged_rating_probe.py \\
        --ledger C…LEDGER_V3 --escrow C…ESCROW_V3 --hold-id <64 hex> --payer G…REAL_PAYER

    # QA, on testnet only: send it and print the failed transaction's hash:
    FORGER_SECRET=S… python scripts/forged_rating_probe.py … --send

The evidence it produces: a `rate` from a wallet that did NOT pay for the hold,
recorded on chain as a failed transaction with the ledger's own refusal,
`Error(Contract, #21)` (`ReceiptMismatch`). A failing simulation sends
nothing and returns no footprint, and `sendTransaction` does not re-simulate,
so the forged call borrows the honest one's:

  1. Simulates `rate(payer, escrow, hold, rating)` with the real payer as the
     source. It succeeds and returns the footprint, a superset of what the
     forged call touches (the receipt check fails before any write).
  2. Builds `rate(forger, escrow, hold, rating)` with the forger as the
     source, that footprint, a source-account auth entry for the forger's own
     root call, and the simulated resource fee plus `RESOURCE_FEE_MARGIN`.
  3. Signs with FORGER_SECRET. With `--send` it submits, prints the hash at
     once, and polls the outcome. If the RPC refuses the send instead, it
     simulates the forged call and prints the refusal the ledger gives.

It costs the forger one fee and touches no agent's score. Refuses any network
but testnet, a forger that is the payer, and a malformed hold id, before it
reads anything. Reads are read-only RPC calls; the one send is `--send`'s.
The forger's secret is read from the environment and never printed.

Exit codes: 0 the forged rating failed on chain (or, without `--send`, the
pre-flight built it); 1 it did not fail as expected (it landed, or the outcome
is unknown); 2 refused before sending anything.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections.abc import Callable, Sequence
from typing import Any, Protocol

from stellar_sdk import Address, Keypair, Network, StrKey, TransactionBuilder, TransactionEnvelope, scval
from stellar_sdk import xdr as stellar_xdr

DEFAULT_RPC_URL = "https://soroban-testnet.stellar.org"
BASE_FEE = 100
# The forged call reads what the honest one reads and fails before any write,
# so the honest resource fee covers it; the margin absorbs ledger drift
# between the simulation and the send.
RESOURCE_FEE_MARGIN = 0.2
POLL_SECONDS = 2.0
POLL_ATTEMPTS = 15
EXPECTED_CODE = 21  # ReputationLedger v3 `ReceiptMismatch`

_HOLD_ID = re.compile(r"[0-9a-f]{64}")


class Refused(Exception):
    """A refusal before anything was sent (exit 2)."""


class Rpc(Protocol):
    def load_account(self, account_id: str) -> Any: ...
    def simulate_transaction(self, transaction_envelope: TransactionEnvelope) -> Any: ...
    def send_transaction(self, transaction_envelope: TransactionEnvelope) -> Any: ...
    def get_transaction(self, transaction_hash: str) -> Any: ...


def _args(rater: str, escrow: str, hold_id_hex: str, rating: int) -> list[stellar_xdr.SCVal]:
    return [
        scval.to_address(rater),
        scval.to_address(escrow),
        scval.to_bytes(bytes.fromhex(hold_id_hex)),
        scval.to_uint32(rating),
    ]


def _rate_tx(account: Any, ledger: str, args: list[stellar_xdr.SCVal], auth: list[Any] | None = None) -> Any:
    return (
        TransactionBuilder(account, Network.TESTNET_NETWORK_PASSPHRASE, base_fee=BASE_FEE)
        .append_invoke_contract_function_op(ledger, "rate", args, auth=auth)
        .set_timeout(120)
    )


def source_account_auth(ledger: str, args: list[stellar_xdr.SCVal]) -> stellar_xdr.SorobanAuthorizationEntry:
    """The forger's own authorization of its root `rate` call, by the transaction's source account."""
    return stellar_xdr.SorobanAuthorizationEntry(
        credentials=stellar_xdr.SorobanCredentials(
            type=stellar_xdr.SorobanCredentialsType.SOROBAN_CREDENTIALS_SOURCE_ACCOUNT
        ),
        root_invocation=stellar_xdr.SorobanAuthorizedInvocation(
            function=stellar_xdr.SorobanAuthorizedFunction(
                type=stellar_xdr.SorobanAuthorizedFunctionType.SOROBAN_AUTHORIZED_FUNCTION_TYPE_CONTRACT_FN,
                contract_fn=stellar_xdr.InvokeContractArgs(
                    contract_address=Address(ledger).to_xdr_sc_address(),
                    function_name=stellar_xdr.SCSymbol(b"rate"),
                    args=args,
                ),
            ),
            sub_invocations=[],
        ),
    )


def honest_footprint(rpc: Rpc, *, ledger: str, escrow: str, hold_id_hex: str, payer: str, rating: int) -> Any:
    """Step 1: the honest call's simulation, which carries the footprint and the resource fee."""
    honest = _rate_tx(rpc.load_account(payer), ledger, _args(payer, escrow, hold_id_hex, rating)).build()
    sim = rpc.simulate_transaction(honest)
    if getattr(sim, "error", None) or not getattr(sim, "transaction_data", None):
        raise Refused(f"the honest rate does not simulate, so there is no footprint to borrow: {sim.error}")
    return sim


def build_forged(
    rpc: Rpc, sim: Any, *, ledger: str, escrow: str, hold_id_hex: str, forger: Keypair, rating: int
) -> TransactionEnvelope:
    """Step 2 and the signature: the forger's `rate`, on the honest footprint, signed."""
    args = _args(forger.public_key, escrow, hold_id_hex, rating)
    data = stellar_xdr.SorobanTransactionData.from_xdr(sim.transaction_data)
    resource_fee = int(int(sim.min_resource_fee) * (1 + RESOURCE_FEE_MARGIN))
    data.resource_fee = stellar_xdr.Int64(resource_fee)
    forged = (
        _rate_tx(rpc.load_account(forger.public_key), ledger, args, auth=[source_account_auth(ledger, args)])
        .set_soroban_data(data)
        .build()
    )
    forged.transaction.fee = BASE_FEE + resource_fee
    forged.sign(forger)
    return forged


def _status(answer: Any) -> str:
    status = getattr(answer, "status", None)
    return str(getattr(status, "value", status))


def send_and_watch(rpc: Rpc, forged: TransactionEnvelope) -> dict[str, Any]:
    """Step 3: send, print the hash at once, poll the outcome."""
    tx_hash = forged.hash_hex()
    print(json.dumps({"sent": tx_hash}), flush=True)
    sent = rpc.send_transaction(forged)
    if _status(sent) == "ERROR":
        return {"hash": tx_hash, "status": "SEND_REFUSED"}
    for _ in range(POLL_ATTEMPTS):
        got = rpc.get_transaction(tx_hash)
        status = _status(got)
        if status != "NOT_FOUND":
            return {"hash": tx_hash, "status": status, "ledger": getattr(got, "ledger", None)}
        time.sleep(POLL_SECONDS)
    return {"hash": tx_hash, "status": "UNCONFIRMED"}


def ledger_refusal(rpc: Rpc, forged: TransactionEnvelope) -> str | None:
    """The forged call's simulation error: the ledger's own refusal, e.g. `Error(Contract, #21)`."""
    error = getattr(rpc.simulate_transaction(forged), "error", None)
    return None if error is None else str(error)


def _refuse_early(args: argparse.Namespace, forger_secret: str | None) -> Keypair:
    if args.network_passphrase != Network.TESTNET_NETWORK_PASSPHRASE:
        raise Refused("testnet only: this probe sends a failing transaction on purpose")
    for name in ("ledger", "escrow"):
        if not StrKey.is_valid_contract(getattr(args, name)):
            raise Refused(f"--{name} is not a C… contract id")
    if not StrKey.is_valid_ed25519_public_key(args.payer):
        raise Refused("--payer is not a G… account")
    if not _HOLD_ID.fullmatch(args.hold_id):
        raise Refused("--hold-id is 64 lowercase hex")
    if not 0 <= args.rating <= 100:
        raise Refused("--rating is 0 to 100")
    if not forger_secret:
        raise Refused("FORGER_SECRET is unset: a throwaway funded testnet account signs the forged call")
    try:
        forger = Keypair.from_secret(forger_secret)
    except Exception:
        raise Refused("FORGER_SECRET is not a Stellar secret seed") from None
    if forger.public_key == args.payer:
        raise Refused("the forger is the payer: that rating is not forged")
    return forger


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--ledger", required=True, help="ReputationLedger v3 contract id")
    parser.add_argument("--escrow", required=True, help="the escrow v3 contract holding the receipt")
    parser.add_argument("--hold-id", required=True, help="the hold id, 64 lowercase hex")
    parser.add_argument("--payer", required=True, help="the wallet that really paid for the hold")
    parser.add_argument("--rating", type=int, default=20)
    parser.add_argument("--rpc-url", default=os.environ.get("STELLAR_RPC_URL", DEFAULT_RPC_URL))
    parser.add_argument(
        "--network-passphrase",
        default=os.environ.get("STELLAR_NETWORK_PASSPHRASE", Network.TESTNET_NETWORK_PASSPHRASE),
    )
    parser.add_argument("--send", action="store_true", help="send it (testnet); the default sends nothing")
    return parser


def run(argv: Sequence[str] | None, rpc_factory: Callable[[str], Rpc], environ: dict[str, str]) -> int:
    args = _parser().parse_args(argv)
    try:
        forger = _refuse_early(args, environ.get("FORGER_SECRET"))
        rpc = rpc_factory(args.rpc_url)
        common = {"ledger": args.ledger, "escrow": args.escrow, "hold_id_hex": args.hold_id, "rating": args.rating}
        sim = honest_footprint(rpc, payer=args.payer, **common)
    except Refused as e:
        print(json.dumps({"refused": str(e)}))
        return 2
    forged = build_forged(rpc, sim, forger=forger, **common)
    summary: dict[str, Any] = {"forger": forger.public_key, "hash": forged.hash_hex(), "fee": forged.transaction.fee}
    if not args.send:
        print(json.dumps({**summary, "status": "PREFLIGHT", "sent": False}))
        return 0
    outcome = send_and_watch(rpc, forged)
    if outcome["status"] in ("FAILED", "SEND_REFUSED"):
        outcome["ledger_refusal"] = ledger_refusal(rpc, forged)
    print(json.dumps({**summary, **outcome}))
    return 0 if refused_as_expected(outcome) else 1


def refused_as_expected(outcome: dict[str, Any]) -> bool:
    """A FAILED transaction on chain; or, when the RPC would not take it, the ledger's own #21 in simulation."""
    if outcome["status"] == "FAILED":
        return True
    refusal = outcome.get("ledger_refusal") or ""
    return outcome["status"] == "SEND_REFUSED" and f"#{EXPECTED_CODE})" in refusal


def main(argv: Sequence[str] | None = None) -> int:
    from stellar_sdk import SorobanServer

    return run(argv, SorobanServer, dict(os.environ))


if __name__ == "__main__":
    sys.exit(main())

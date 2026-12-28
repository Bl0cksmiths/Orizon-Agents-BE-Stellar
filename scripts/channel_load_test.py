#!/usr/bin/env python3
"""Concurrent submission load test for the channel accounts (S2-22). Testnet only.

Sends concurrent backend-signed transactions the way the backend sends them,
and reports, as one JSON document on stdout, how many landed and how many
refusals reached a caller, with each transaction's outer hash, status,
latency, ledger, and the channel and inner sequence number read back from the
ledger after the run. Without `--send` it prints its plan and sends
nothing. Every run that sends is a To Push item: the owner approves it first,
and it runs in the owner's terminal, never on Render.

Runs (S2-22 review D-13; team wallets only):

    # the spike, first: one 1-stroop transfer through the pool, to see a fee
    # bump land before anything concurrent is sent.
    python scripts/channel_load_test.py --stage a --n 1 \\
        --keys-from-stellar-cli orizon-chan-1,orizon-chan-2,orizon-chan-3,orizon-chan-4 \\
        --fee-source-from-stellar-cli orizon-testnet-settler --send > load-spike.json

    # "before": 8 concurrent transfers from ONE team account (orizon-chan-4),
    # the way every backend-signed call went before channel accounts; shows the
    # collisions. Never the platform account: its live settles would queue
    # behind these.
    python scripts/channel_load_test.py --mode legacy --n 8 \\
        --legacy-source-from-stellar-cli orizon-chan-4 --send > load-before.json

    # stage A: 24 concurrent 1-stroop transfers platform -> load sink, each from
    # a channel account inside a fee bump the platform pays.
    python scripts/channel_load_test.py --stage a --n 24 \\
        --keys-from-stellar-cli orizon-chan-1,orizon-chan-2,orizon-chan-3,orizon-chan-4 \\
        --fee-source-from-stellar-cli orizon-testnet-settler --send > load-stage-a.json

    # stage C: two processes at once on the same 4 channels, 8 transfers each;
    # proves two processes never collide (expect switches_total > 0). Each
    # process adds its index to the amount (1 and 2 stroops), so the two never
    # build byte-identical transactions on one channel and sequence.
    python scripts/channel_load_test.py --stage a --n 8 --processes 2 \\
        --keys-from-stellar-cli orizon-chan-1,orizon-chan-2,orizon-chan-3,orizon-chan-4 \\
        --fee-source-from-stellar-cli orizon-testnet-settler --send > load-stage-c.json

    # stage B: 16 authorizations by the team payer, then 16 concurrent escrow v3
    # (XLM) settles of 100 stroops to the smoke agent, each held for the window.
    python scripts/channel_load_test.py --stage b --n 16 --escrow C… \\
        --payer-from-stellar-cli orizon-usdc-payer \\
        --keys-from-stellar-cli orizon-chan-1,orizon-chan-2,orizon-chan-3,orizon-chan-4 \\
        --fee-source-from-stellar-cli orizon-testnet-settler --send > load-stage-b.json

Keys. `--…-from-stellar-cli` runs `stellar keys secret <identity>` and keeps
the value in this process's memory: it is never printed, logged or written,
and no `.env` file is read for it. Without those flags the process's own
STELLAR_SIGNING_KEY and CHANNEL_ACCOUNT_SECRETS are used. The keys go into
this process's settings only, so the backend's own submit path is what runs.
Stage C's processes each read the identities themselves.

Safe only while Render has no channel secrets (S2-22 OD-S22-2 a): two
processes on one channel never fail a caller, but a load test racing the live
backend would slow its settles. After the secrets are on Render, do not
re-run this on those channels.

Stage B leaves its holds open for the escrow's window; the report lists their
ids for the release afterwards (`smoke_escrow_v3.sh release`).

Refused: any network but testnet; the legacy run on the platform account or on
an account that is not in app/data/team_wallets.json.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

# Make `python scripts/channel_load_test.py` work from the repo root: put the
# repo root on sys.path so the `app` package resolves without PYTHONPATH.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from stellar_sdk import Asset, FeeBumpTransactionEnvelope, Keypair, Network, TransactionBuilder, scval  # noqa: E402
from stellar_sdk import xdr as stellar_xdr  # noqa: E402

from app.config import settings  # noqa: E402
from app.stellar import channels  # noqa: E402
from app.stellar import client as sc  # noqa: E402

REGISTER = Path(__file__).resolve().parent.parent / "app" / "data" / "team_wallets.json"
SINK_ROLE = "load-test sink"
SIGNING_KEY_ROLE = "signing key"
SMOKE_AGENT = "s2_v3_smoke"
AUTH_LABEL = "s2_22_load"
AUTH_LIFETIME_SECONDS = 3600
STAGE_AMOUNTS = {"a": 1, "b": 100}


class Refused(SystemExit):
    """A run this script will not make; the message says why. Exits 2."""

    def __init__(self, message: str) -> None:
        super().__init__(2)
        self.message = message


# ── keys ────────────────────────────────────────────────────────────────


def stellar_cli_secret(identity: str) -> str:
    """The S… secret of a stellar-cli identity, from `stellar keys secret`. Never echoed."""
    try:
        out = subprocess.run(
            ["stellar", "keys", "secret", identity], capture_output=True, text=True, check=True, timeout=30
        )
    except (OSError, subprocess.SubprocessError):
        # The CLI's own output is not repeated: on some failures it is the value.
        raise Refused(f"stellar-cli could not give the secret of identity {identity!r}") from None
    secret = out.stdout.strip()
    try:
        Keypair.from_secret(secret)
    except Exception:
        raise Refused(f"identity {identity!r} did not give an S… secret (value withheld)") from None
    return secret


@dataclass
class Keys:
    """Who signs what in one run: public keys are reported, secrets never are."""

    fee_source: Keypair | None = None
    channels: list[Keypair] = field(default_factory=list)
    legacy_source: Keypair | None = None
    payer: Keypair | None = None


def load_keys(args: argparse.Namespace) -> Keys:
    keys = Keys()
    if args.fee_source_from_stellar_cli:
        keys.fee_source = Keypair.from_secret(stellar_cli_secret(args.fee_source_from_stellar_cli))
    if args.keys_from_stellar_cli:
        names = [name.strip() for name in args.keys_from_stellar_cli.split(",") if name.strip()]
        keys.channels = [Keypair.from_secret(stellar_cli_secret(name)) for name in names]
    if args.legacy_source_from_stellar_cli:
        keys.legacy_source = Keypair.from_secret(stellar_cli_secret(args.legacy_source_from_stellar_cli))
    if args.payer_from_stellar_cli:
        keys.payer = Keypair.from_secret(stellar_cli_secret(args.payer_from_stellar_cli))
    return keys


def install_keys(keys: Keys, mode: str) -> None:
    """Point this process's settings at the run's keys, in memory only.

    Pool runs: the fee source is the signing key and the channels are the
    pool. Legacy runs: the one team account is the signing key and there is
    no pool, which is how every backend-signed call was sent before S2-22.
    """
    if mode == "legacy":
        assert keys.legacy_source is not None
        settings.stellar_signing_key = keys.legacy_source.secret
        settings.channel_account_secrets = ""
    else:
        if keys.fee_source is not None:
            settings.stellar_signing_key = keys.fee_source.secret
        if keys.channels:
            settings.channel_account_secrets = ",".join(kp.secret for kp in keys.channels)
    sc._signer_keypair.cache_clear()


# ── guards ──────────────────────────────────────────────────────────────


def register() -> dict[str, str]:
    return {w["address"]: w["role"] for w in json.loads(REGISTER.read_text())["wallets"]}


def require_testnet() -> None:
    if settings.is_mainnet() or sc.network_passphrase() != Network.TESTNET_NETWORK_PASSPHRASE:
        raise Refused("this load test runs on testnet only; STELLAR_NETWORK_PASSPHRASE is not testnet's")


def require_legacy_source(keys: Keys, wallets: dict[str, str]) -> Keypair:
    """The legacy run's one account: a team account that no live backend signs with."""
    source = keys.legacy_source
    if source is None:
        raise Refused("--mode legacy needs --legacy-source-from-stellar-cli (a team account, not the platform)")
    role = wallets.get(source.public_key)
    if role is None:
        raise Refused(f"{source.public_key} is not in app/data/team_wallets.json")
    platform = {address for address, r in wallets.items() if SIGNING_KEY_ROLE in r.lower()}
    if keys.fee_source is not None:
        platform.add(keys.fee_source.public_key)
    if source.public_key in platform:
        raise Refused(
            "the legacy run must not use the platform signing key: the live backend's settles would queue behind it"
        )
    return source


def default_sink(wallets: dict[str, str]) -> str:
    sinks = [address for address, role in wallets.items() if role.lower().startswith(SINK_ROLE)]
    if len(sinks) != 1:
        raise Refused("app/data/team_wallets.json must hold exactly one load-test sink; pass --sink")
    return sinks[0]


# ── escrow v3 encoders (stage B) ────────────────────────────────────────


def v3_auth_id(payer: str, client_nonce: bytes) -> bytes:
    """`auth_id` as escrow v3 derives it: sha256(ScVal::Address(payer) XDR || client_nonce)."""
    return hashlib.sha256(scval.to_address(payer).to_xdr_bytes() + client_nonce).digest()


def v3_hold_id(auth_id: bytes, index: int) -> bytes:
    """`hold_id` as escrow v3 derives it: sha256(auth_id || index as u32 big-endian)."""
    return hashlib.sha256(auth_id + index.to_bytes(4, "big")).digest()


def v3_authorize_args(payer: str, client_nonce: bytes, amount: int, expires_at: int) -> list[Any]:
    """`authorize(payer, client_nonce: BytesN<16>, label: Symbol, max_amount: i128, expires_at: u64)`."""
    assert len(client_nonce) == 16
    return [
        scval.to_address(payer),
        scval.to_bytes(client_nonce),
        scval.to_symbol(AUTH_LABEL),
        scval.to_int128(amount),
        scval.to_uint64(expires_at),
    ]


def v3_settle_args(settler: str, auth_id: bytes, job_id: bytes, agent_id: str, amount: int) -> list[Any]:
    """`settle(caller, auth_id: BytesN<32>, job_id: BytesN<16>, payouts: Vec<Payout>)`, one payout."""
    assert len(auth_id) == 32 and len(job_id) == 16
    return [
        scval.to_address(settler),
        scval.to_bytes(auth_id),
        scval.to_bytes(job_id),
        sc.payouts_vec([sc.Payout(agent_id=agent_id, amount=amount)]),
    ]


# ── one run ─────────────────────────────────────────────────────────────


@dataclass
class Outcome:
    """One transaction's result, as its caller saw it."""

    index: int
    status: str  # SUCCESS, FAILED, timeout, or "refused"/"error" when it raised
    latency_s: float
    hash: str | None = None
    code: str | None = None  # the refusal's result code, when it raised
    error: str | None = None
    ledger: int | None = None
    # Read back from the ledger after the run: the account that supplied the
    # sequence number (a channel inside a fee bump) and that number.
    channel: str | None = None
    inner_seq: int | None = None


def refusal_code(message: str) -> str:
    """The result code a refusal carries: `submit failed: <TransactionResult XDR>`.

    `TRY_AGAIN_LATER` carries no result (`None`). A fee bump's inner code is
    added after a slash (`txFEE_BUMP_INNER_FAILED/txBAD_SEQ`). Anything that
    is not a send refusal is `other`.
    """
    prefix = "submit failed: "
    if prefix not in message:
        return "other"
    payload = message.split(prefix, 1)[1].strip()
    if payload in ("", "None"):
        return "TRY_AGAIN_LATER"
    try:
        result = stellar_xdr.TransactionResult.from_xdr(payload).result
    except Exception:
        return "other"
    code = result.code.name
    if result.code == stellar_xdr.TransactionResultCode.txFEE_BUMP_INNER_FAILED and result.inner_result_pair:
        code += "/" + result.inner_result_pair.result.result.code.name
    return code


async def timed(index: int, call: Callable[[], Awaitable[dict[str, Any]]]) -> Outcome:
    started = time.monotonic()
    try:
        answer = await call()
    except sc.ContractError as e:
        return Outcome(index, "refused", round(time.monotonic() - started, 3), code=f"contract#{e.code}", error=str(e))
    except sc.InFlightError as e:
        return Outcome(index, "error", round(time.monotonic() - started, 3), hash=e.tx_hash, error=str(e))
    except Exception as e:
        return Outcome(
            index, "refused", round(time.monotonic() - started, 3), code=refusal_code(str(e)), error=f"{e}"[:200]
        )
    return Outcome(
        index,
        str(answer.get("status")),
        round(time.monotonic() - started, 3),
        hash=answer.get("hash"),
        ledger=answer.get("ledger"),
    )


def _sequence_source(envelope_xdr: str) -> tuple[str, int]:
    """(source, sequence) of the transaction that supplied the sequence number:
    a fee bump's inner transaction, or the transaction itself."""
    envelope = TransactionBuilder.from_xdr(envelope_xdr, sc.network_passphrase())
    if isinstance(envelope, FeeBumpTransactionEnvelope):
        inner = envelope.transaction.inner_transaction_envelope.transaction
        return inner.source.account_id, inner.sequence
    return envelope.transaction.source.account_id, envelope.transaction.sequence


async def describe(outcomes: Sequence[Outcome]) -> None:
    """Fill each landed transaction's channel and inner sequence from the ledger.

    One read-only `getTransaction` per hash, after the run, so the reads never
    compete with the sends. A transaction the ledger cannot describe keeps
    its row without them.
    """

    async def one(outcome: Outcome) -> None:
        if outcome.hash is None or outcome.status not in ("SUCCESS", "FAILED"):
            return
        try:
            found = await asyncio.to_thread(sc.get_transaction, outcome.hash)
            if found.envelope_xdr:
                outcome.channel, outcome.inner_seq = _sequence_source(found.envelope_xdr)
        except Exception as e:
            print(f"could not read back {outcome.hash}: {type(e).__name__}", file=sys.stderr)

    await asyncio.gather(*(one(o) for o in outcomes))


def summarize(outcomes: Sequence[Outcome]) -> dict[str, Any]:
    codes = Counter(o.code for o in outcomes if o.code)
    return {
        "n": len(outcomes),
        "success": sum(o.status == "SUCCESS" for o in outcomes),
        "failed": sum(o.status != "SUCCESS" for o in outcomes),
        "bad_seq_surfaced": sum(n for code, n in codes.items() if "txBAD_SEQ" in code),
        "refusals": dict(sorted(codes.items())),
        "max_latency_s": max((o.latency_s for o in outcomes), default=0.0),
    }


def pool_counters() -> dict[str, Any]:
    snap = channels.snapshot()
    return {
        "mode": snap["mode"],
        "pool_size": snap["size"],
        "resyncs": snap["resyncs_total"],
        "switches": snap["switches_total"],
    }


async def wait_until(start_at: float | None) -> None:
    if start_at is not None:
        await asyncio.sleep(max(0.0, start_at - time.time()))


async def run_legacy(source: Keypair, sink: str, n: int, amount: int, start_at: float | None) -> dict[str, Any]:
    """`n` transfers sent at once from one account, as before S2-22: no lease, no pool."""
    sac = Asset.native().contract_id(sc.network_passphrase())
    args = [scval.to_address(source.public_key), scval.to_address(sink), scval.to_int128(amount)]

    async def one() -> dict[str, Any]:
        tx_hash = await asyncio.to_thread(sc._send_server_signed, sac, "transfer", args)
        return await sc._poll_final(tx_hash, sc._finalize_invoke)

    await wait_until(start_at)
    outcomes = await asyncio.gather(*(timed(i, one) for i in range(n)))
    await describe(outcomes)
    return {
        "mode": "legacy",
        "source": source.public_key,
        "sink": sink,
        "contract": sac,
        **summarize(outcomes),
        "resyncs": 0,
        "switches": 0,
        "transactions": [asdict(o) for o in outcomes],
    }


async def run_stage_a(
    platform: str, sink: str, n: int, amount: int, start_at: float | None, process_index: int
) -> dict[str, Any]:
    """`n` transfers platform -> sink at once, through the backend's own submit path.

    Each transfer moves `amount` plus this process's index, so stage C's
    processes never build byte-identical transactions on one channel and
    sequence: that would be one transaction, answered DUPLICATE to the second
    sender, where stage C sets out to show two colliding on the channel.
    """
    amount += process_index
    sac = Asset.native().contract_id(sc.network_passphrase())
    args = [scval.to_address(platform), scval.to_address(sink), scval.to_int128(amount)]
    await wait_until(start_at)
    outcomes = await asyncio.gather(
        *(timed(i, lambda: sc.invoke_with_server_key_async(sac, "transfer", args)) for i in range(n))
    )
    await describe(outcomes)
    return {
        "stage": "a",
        "platform": platform,
        "sink": sink,
        "contract": sac,
        "amount": amount,
        "process_index": process_index,
        **summarize(outcomes),
        **pool_counters(),
        "transactions": [asdict(o) for o in outcomes],
    }


async def run_stage_b(platform: str, payer: Keypair, escrow: str, agent_id: str, n: int, amount: int) -> dict[str, Any]:
    """`n` authorizations by `payer`, then `n` settles at once, each one held payout."""
    nonces = [os.urandom(16) for _ in range(n)]
    expires_at = int(time.time()) + AUTH_LIFETIME_SECONDS

    def authorize(nonce: bytes) -> Callable[[], Awaitable[dict[str, Any]]]:
        args = v3_authorize_args(payer.public_key, nonce, amount, expires_at)
        return lambda: channels.invoke(escrow, "authorize", args, auth_signer=payer)

    authorized = await asyncio.gather(*(timed(i, authorize(nonce)) for i, nonce in enumerate(nonces)))
    auth_ids = {o.index: v3_auth_id(payer.public_key, nonces[o.index]) for o in authorized if o.status == "SUCCESS"}

    def settle(auth_id: bytes) -> Callable[[], Awaitable[dict[str, Any]]]:
        args = v3_settle_args(platform, auth_id, os.urandom(16), agent_id, amount)
        return lambda: sc.invoke_with_server_key_async(escrow, "settle", args)

    settled = await asyncio.gather(*(timed(i, settle(auth_id)) for i, auth_id in auth_ids.items()))
    await describe([*authorized, *settled])
    holds = [v3_hold_id(auth_ids[o.index], 0).hex() for o in settled if o.status == "SUCCESS"]
    return {
        "stage": "b",
        "platform": platform,
        "payer": payer.public_key,
        "escrow": escrow,
        "agent_id": agent_id,
        **summarize(settled),
        **pool_counters(),
        "authorizations": summarize(authorized),
        "holds_to_release": holds,
        "transactions": [asdict(o) for o in settled],
        "authorize_transactions": [asdict(o) for o in authorized],
    }


# ── stage C: processes at once ──────────────────────────────────────────


def child_argv(argv: Sequence[str], start_at: float, index: int) -> list[str]:
    """This run's own arguments for one child: no `--processes`, one shared
    start time, and the child's own index, which stage A adds to its amount."""
    out: list[str] = []
    skip = False
    for arg in argv:
        if skip:
            skip = False
            continue
        if arg == "--processes":
            skip = True
            continue
        if arg.startswith("--processes="):
            continue
        out.append(arg)
    return [
        sys.executable,
        str(Path(__file__).resolve()),
        *out,
        "--start-at",
        f"{start_at:.3f}",
        "--process-index",
        str(index),
    ]


def spawn(argv: list[str]) -> subprocess.Popen[str]:
    return subprocess.Popen(argv, stdout=subprocess.PIPE, text=True)


def run_processes(argv: Sequence[str], processes: int, lead_seconds: float) -> dict[str, Any]:
    """Run this stage in `processes` processes started together; merge their reports."""
    start_at = time.time() + lead_seconds
    children = [spawn(child_argv(argv, start_at, index)) for index in range(processes)]
    reports: list[dict[str, Any]] = []
    for child in children:
        out, _ = child.communicate()
        try:
            reports.append(json.loads(out))
        except json.JSONDecodeError:
            reports.append({"error": f"process exited {child.returncode} without a report"})
    keys = ("n", "success", "failed", "bad_seq_surfaced", "resyncs", "switches")
    totals = {key: sum(int(r.get(key, 0)) for r in reports) for key in keys}
    incomplete = sum("error" in report for report in reports)
    refusals: Counter[str] = Counter()
    for report in reports:
        refusals.update(report.get("refusals", {}))
    return {
        "stage": "c",
        "processes": processes,
        "incomplete": incomplete,
        **totals,
        "switches_total": totals["switches"],
        "refusals": dict(sorted(refusals.items())),
        "reports": reports,
    }


# ── entry point ─────────────────────────────────────────────────────────


def parse(argv: Sequence[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Concurrent submission load test (S2-22). Testnet only.")
    p.add_argument("--mode", choices=("pool", "legacy"), default="pool")
    p.add_argument("--stage", choices=("a", "b"), default="a", help="a: SAC transfers; b: escrow v3 settles")
    p.add_argument("--n", type=int, default=24, help="transactions sent at once (per process)")
    p.add_argument("--processes", type=int, default=1, help="stage C: this many processes at once")
    p.add_argument("--amount", type=int, help="stroops per transaction (default: 1 for a, 100 for b)")
    p.add_argument("--sink", help="stage A / legacy recipient (default: the register's load-test sink)")
    p.add_argument("--escrow", default=settings.escrow_v3_contract, help="stage B: escrow v3 (XLM) contract id")
    p.add_argument("--agent", default=SMOKE_AGENT, help="stage B: the payout's agent id")
    p.add_argument("--keys-from-stellar-cli", help="comma-separated stellar-cli identities of the channels")
    p.add_argument("--fee-source-from-stellar-cli", help="stellar-cli identity of the platform key")
    p.add_argument("--legacy-source-from-stellar-cli", help="legacy run: the one team account to send from")
    p.add_argument("--payer-from-stellar-cli", help="stage B: stellar-cli identity of the payer")
    p.add_argument("--start-at", type=float, help=argparse.SUPPRESS)
    p.add_argument("--process-index", type=int, default=0, help=argparse.SUPPRESS)
    p.add_argument("--lead-seconds", type=float, default=15.0, help="stage C: time for the processes to start")
    p.add_argument("--send", action="store_true", help="send for real; without it, print the plan only")
    p.add_argument("--json", action="store_true", help="accepted for the runbook's commands; the report is always JSON")
    args = p.parse_args(argv)
    if args.n < 1 or args.processes < 1:
        p.error("--n and --processes must be at least 1")
    if args.processes > 1 and (args.mode != "pool" or args.stage != "a"):
        p.error("--processes is for stage A in pool mode (stage C)")
    return args


async def run(args: argparse.Namespace, keys: Keys, wallets: dict[str, str]) -> dict[str, Any]:
    amount = args.amount if args.amount is not None else STAGE_AMOUNTS[args.stage]
    if args.mode == "legacy":
        source = require_legacy_source(keys, wallets)
        return await run_legacy(source, args.sink or default_sink(wallets), args.n, amount, args.start_at)
    pool = channels.get_pool()
    if pool.mode != "pool":
        raise Refused("pool mode needs channel accounts: pass --keys-from-stellar-cli or set CHANNEL_ACCOUNT_SECRETS")
    platform = sc.signer_public_key()
    if args.stage == "a":
        return await run_stage_a(
            platform, args.sink or default_sink(wallets), args.n, amount, args.start_at, args.process_index
        )
    if keys.payer is None:
        raise Refused("stage B needs --payer-from-stellar-cli")
    if not args.escrow:
        raise Refused("stage B needs --escrow (the escrow v3 XLM contract id) or ESCROW_V3_CONTRACT")
    return await run_stage_b(platform, keys.payer, args.escrow, args.agent, args.n, amount)


def plan(args: argparse.Namespace, keys: Keys) -> dict[str, Any]:
    """What a run would send, by public key only."""
    return {
        "plan": True,
        "mode": args.mode,
        "stage": "c" if args.processes > 1 else args.stage,
        "n": args.n,
        "processes": args.processes,
        "network_passphrase": sc.network_passphrase(),
        "fee_source": keys.fee_source.public_key if keys.fee_source else None,
        "channels": [kp.public_key for kp in keys.channels],
        "legacy_source": keys.legacy_source.public_key if keys.legacy_source else None,
        "payer": keys.payer.public_key if keys.payer else None,
        "note": "nothing sent; add --send once the run is approved",
    }


def main(argv: Sequence[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    args = parse(argv)
    try:
        require_testnet()
        wallets = register()
        if args.processes > 1:
            if not args.send:
                print(json.dumps(plan(args, load_keys(args)), indent=2))
                return 0
            report = run_processes(argv, args.processes, args.lead_seconds)
        else:
            keys = load_keys(args)
            if args.mode == "legacy":
                require_legacy_source(keys, wallets)
            if not args.send:
                print(json.dumps(plan(args, keys), indent=2))
                return 0
            install_keys(keys, args.mode)
            report = asyncio.run(run(args, keys, wallets))
    except Refused as refused:
        print(f"refused: {refused.message}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2))
    # A stage C process that gave no report is a failed run however its peers did.
    return 0 if report.get("failed", 1) == 0 and not report.get("incomplete") else 1


if __name__ == "__main__":
    sys.exit(main())

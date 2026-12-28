"""The load test's modes, guards and report (`scripts/channel_load_test.py`, S2-22).

Fakes only: stellar-cli, the submit path and the child processes are all
stand-ins, nothing reaches a network and nothing is signed for real. The keys
are throwaway random keypairs.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
from typing import Any

import pytest
from stellar_sdk import Keypair, Network, scval
from stellar_sdk import xdr as stellar_xdr

from app.config import settings
from app.stellar import channels
from app.stellar import client as sc
from scripts import channel_load_test as load

WALLETS = load.register()
SINK = load.default_sink(WALLETS)
PLATFORM_ROW = next(address for address, role in WALLETS.items() if role.startswith("production signing key"))
NATIVE_SAC = "CDLZFC3SYJYDZT7K67VZ75HPJVIEUVNIXF47ZG2FB2RMQQVU2HHGCYSC"


def _result_xdr(code: stellar_xdr.TransactionResultCode, inner: stellar_xdr.TransactionResultCode | None = None) -> str:
    """A refused send's TransactionResult, as the RPC returns it."""
    if inner is None:
        result = stellar_xdr.TransactionResultResult(code=code)
    else:
        inner_result = stellar_xdr.InnerTransactionResult(
            fee_charged=stellar_xdr.Int64(100),
            result=stellar_xdr.InnerTransactionResultResult(code=inner),
            ext=stellar_xdr.InnerTransactionResultExt(0),
        )
        pair = stellar_xdr.InnerTransactionResultPair(
            transaction_hash=stellar_xdr.Hash(b"\x00" * 32), result=inner_result
        )
        result = stellar_xdr.TransactionResultResult(code=code, inner_result_pair=pair)
    return stellar_xdr.TransactionResult(
        fee_charged=stellar_xdr.Int64(100), result=result, ext=stellar_xdr.TransactionResultExt(0)
    ).to_xdr()


class _StellarCli:
    """`stellar keys secret <identity>`: identities map to throwaway keypairs."""

    def __init__(self, **identities: Keypair) -> None:
        self.identities = identities
        self.asked: list[str] = []

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert argv[:3] == ["stellar", "keys", "secret"]
        assert kwargs.get("capture_output") is True
        name = argv[3]
        self.asked.append(name)
        if name not in self.identities:
            raise subprocess.CalledProcessError(1, argv, output="", stderr="no such identity")
        return subprocess.CompletedProcess(argv, 0, stdout=self.identities[name].secret + "\n", stderr="")


@pytest.fixture(autouse=True)
def _no_ledger(monkeypatch: pytest.MonkeyPatch) -> None:
    """The report's read-back never reaches a network here; a test that wants
    it answered fakes `get_transaction` itself."""

    def offline(tx_hash: str) -> sc.LedgerTransaction:
        raise ConnectionError("no network in tests")

    monkeypatch.setattr(sc, "get_transaction", offline)


@pytest.fixture
def cli(monkeypatch: pytest.MonkeyPatch) -> _StellarCli:
    fake = _StellarCli(
        **{f"chan-{n}": Keypair.random() for n in range(1, 5)},
        settler=Keypair.random(),
        legacy=Keypair.random(),
        payer=Keypair.random(),
    )
    monkeypatch.setattr(load.subprocess, "run", fake)
    return fake


@pytest.fixture
def no_signing_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """The run's keys land in the settings; this puts them back after the test."""
    monkeypatch.setattr(settings, "stellar_signing_key", "")
    monkeypatch.setattr(settings, "channel_account_secrets", "")


@pytest.fixture
def legacy_in_register(monkeypatch: pytest.MonkeyPatch, cli: _StellarCli) -> None:
    """The fake legacy identity is a team account, like orizon-chan-4."""
    wallets = {**WALLETS, cli.identities["legacy"].public_key: "channel account 4 (test stand-in)"}
    monkeypatch.setattr(load, "register", lambda: wallets)


POOL_KEYS = ["--keys-from-stellar-cli", "chan-1,chan-2,chan-3,chan-4", "--fee-source-from-stellar-cli", "settler"]


def _secrets(cli: _StellarCli) -> list[str]:
    return [kp.secret for kp in cli.identities.values()]


# ── guards ──────────────────────────────────────────────────────────────


def test_mainnet_is_refused_before_any_key_is_read(monkeypatch, cli, capsys) -> None:
    monkeypatch.setattr(settings, "stellar_network_passphrase", Network.PUBLIC_NETWORK_PASSPHRASE)

    code = load.main(["--stage", "a", *POOL_KEYS, "--send"])

    assert code == 2
    assert "testnet only" in capsys.readouterr().err
    assert cli.asked == []


def test_the_legacy_run_refuses_the_platform_signing_key(monkeypatch, cli, no_signing_key, capsys) -> None:
    """The fee source's own identity given as the legacy source, even when it
    is registered: the live backend signs with it."""
    settler = cli.identities["settler"].public_key
    monkeypatch.setattr(load, "register", lambda: {**WALLETS, settler: "channel account 4 (test stand-in)"})

    code = load.main(["--mode", "legacy", "--legacy-source-from-stellar-cli", "settler", *POOL_KEYS[2:], "--send"])

    assert code == 2
    assert "must not use the platform signing key" in capsys.readouterr().err
    assert settings.stellar_signing_key == ""


def test_the_legacy_run_refuses_the_registered_platform_account(monkeypatch, capsys) -> None:
    platform = Keypair.random()
    wallets = {**WALLETS, platform.public_key: "production signing key (scorer, sealer, v2 settler)"}
    monkeypatch.setattr(load.subprocess, "run", _StellarCli(platform=platform))
    monkeypatch.setattr(load, "register", lambda: wallets)

    code = load.main(["--mode", "legacy", "--legacy-source-from-stellar-cli", "platform", "--send"])

    assert code == 2
    assert "must not use the platform signing key" in capsys.readouterr().err
    assert PLATFORM_ROW in WALLETS  # the real register names the platform account this way


def test_the_legacy_run_refuses_an_account_outside_the_register(cli, capsys) -> None:
    code = load.main(["--mode", "legacy", "--legacy-source-from-stellar-cli", "legacy", "--send"])

    assert code == 2
    assert "not in app/data/team_wallets.json" in capsys.readouterr().err


def test_an_identity_that_gives_no_secret_is_refused_without_echoing_it(monkeypatch, capsys) -> None:
    def junk(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 0, stdout="SNOTASECRETBUTCLOSE\n", stderr="")

    monkeypatch.setattr(load.subprocess, "run", junk)

    code = load.main(["--fee-source-from-stellar-cli", "settler", "--send"])

    out, err = capsys.readouterr()
    assert code == 2
    assert "value withheld" in err
    assert "SNOTASECRETBUTCLOSE" not in out + err


def test_without_send_only_the_plan_is_printed(monkeypatch, cli, no_signing_key, capsys) -> None:
    def no_send(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("sent without --send")

    monkeypatch.setattr(sc, "invoke_with_server_key_async", no_send)

    code = load.main(["--stage", "a", *POOL_KEYS])

    out, err = capsys.readouterr()
    assert code == 0
    plan = json.loads(out)
    assert plan["plan"] is True
    assert plan["channels"] == [cli.identities[f"chan-{n}"].public_key for n in range(1, 5)]
    assert plan["fee_source"] == cli.identities["settler"].public_key
    assert not any(secret in out + err for secret in _secrets(cli))
    assert settings.stellar_signing_key == ""


def test_stage_a_needs_channel_accounts(cli, no_signing_key, capsys) -> None:
    code = load.main(["--stage", "a", "--fee-source-from-stellar-cli", "settler", "--send"])

    assert code == 2
    assert "pool mode needs channel accounts" in capsys.readouterr().err


# ── stage A ─────────────────────────────────────────────────────────────


class _Submit:
    """`invoke_with_server_key_async`, scripted: each call takes the next answer."""

    def __init__(self, answers: list[dict[str, Any] | BaseException]) -> None:
        self.answers = answers
        self.calls: list[tuple[str, str, list[Any]]] = []

    async def __call__(self, contract_id: str, function_name: str, args: list[Any]) -> dict[str, Any]:
        self.calls.append((contract_id, function_name, args))
        answer = self.answers[len(self.calls) - 1]
        await asyncio.sleep(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer


def _ok(n: int) -> dict[str, Any]:
    return {"hash": f"{n:064x}", "status": "SUCCESS", "ledger": 1, "result": None}


def test_stage_a_sends_n_transfers_from_the_platform_to_the_sink(monkeypatch, cli, no_signing_key, capsys) -> None:
    submit = _Submit([_ok(n) for n in range(24)])
    monkeypatch.setattr(sc, "invoke_with_server_key_async", submit)

    code = load.main(["--stage", "a", "--n", "24", *POOL_KEYS, "--send"])

    out, err = capsys.readouterr()
    report = json.loads(out)
    platform = cli.identities["settler"].public_key
    assert code == 0
    assert len(submit.calls) == 24
    expected = [scval.to_address(platform), scval.to_address(SINK), scval.to_int128(1)]
    assert all(call == (NATIVE_SAC, "transfer", expected) for call in submit.calls)
    assert (report["stage"], report["n"], report["success"], report["failed"]) == ("a", 24, 24, 0)
    assert (report["mode"], report["pool_size"], report["bad_seq_surfaced"]) == ("pool", 4, 0)
    assert report["platform"] == platform
    assert len(report["transactions"]) == 24
    assert not any(secret in out + err for secret in _secrets(cli))


def test_a_stage_c_process_sends_its_own_amount(monkeypatch, cli, no_signing_key, capsys) -> None:
    """Two processes sending the same transfer can build byte-identical
    transactions on one channel and sequence: one transaction, answered
    DUPLICATE to the second sender, not the collision stage C exists to show
    (Week 2's 15/16). Each process adds its index to the amount instead."""
    submit = _Submit([_ok(n) for n in range(2)])
    monkeypatch.setattr(sc, "invoke_with_server_key_async", submit)

    code = load.main(["--stage", "a", "--n", "2", "--process-index", "1", *POOL_KEYS, "--send"])

    report = json.loads(capsys.readouterr().out)
    platform = cli.identities["settler"].public_key
    expected = [scval.to_address(platform), scval.to_address(SINK), scval.to_int128(2)]
    assert code == 0
    assert submit.calls == [(NATIVE_SAC, "transfer", expected)] * 2
    assert (report["amount"], report["process_index"]) == (2, 1)


def _fee_bumped(channel: Keypair, sequence: int, fee_source: str) -> tuple[str, str]:
    """A channel's transfer inside a fee bump: (outer hash, envelope XDR)."""
    from stellar_sdk import Account, TransactionBuilder

    inner = (
        TransactionBuilder(Account(channel.public_key, sequence - 1), Network.TESTNET_NETWORK_PASSPHRASE, 100)
        .append_invoke_contract_function_op(NATIVE_SAC, "transfer", [scval.to_int128(1)], source=fee_source)
        .set_timeout(30)
        .build()
    )
    bumped = TransactionBuilder.build_fee_bump_transaction(fee_source, 100, inner, Network.TESTNET_NETWORK_PASSPHRASE)
    return bumped.hash_hex(), bumped.to_xdr()


def test_each_transaction_reports_its_channel_and_inner_sequence(monkeypatch, cli, no_signing_key, capsys) -> None:
    """Read back from the ledger after the run (one getTransaction per hash),
    so the report shows which channel carried each transfer."""
    platform = cli.identities["settler"].public_key
    sent = [_fee_bumped(cli.identities[f"chan-{n % 4 + 1}"], 500 + n, platform) for n in range(4)]
    answers = {h: {"hash": h, "status": "SUCCESS", "ledger": 77, "result": None} for h, _ in sent}
    monkeypatch.setattr(sc, "invoke_with_server_key_async", _Submit(list(answers.values())))
    envelopes = dict(sent)

    def on_ledger(tx_hash: str) -> sc.LedgerTransaction:
        return sc.LedgerTransaction(
            tx_hash=tx_hash,
            status="SUCCESS",
            latest_ledger=78,
            latest_ledger_close_time=0,
            oldest_ledger=1,
            oldest_ledger_close_time=0,
            ledger=77,
            envelope_xdr=envelopes[tx_hash],
        )

    monkeypatch.setattr(sc, "get_transaction", on_ledger)

    code = load.main(["--stage", "a", "--n", "4", *POOL_KEYS, "--send", "--json"])

    report = json.loads(capsys.readouterr().out)
    assert code == 0
    rows = sorted(report["transactions"], key=lambda row: row["inner_seq"])
    assert [(row["channel"], row["inner_seq"], row["ledger"]) for row in rows] == [
        (cli.identities[f"chan-{n % 4 + 1}"].public_key, 500 + n, 77) for n in range(4)
    ]


def test_a_transaction_the_ledger_cannot_describe_keeps_its_row(monkeypatch, cli, no_signing_key, capsys) -> None:
    monkeypatch.setattr(sc, "invoke_with_server_key_async", _Submit([_ok(1)]))

    def unreachable(tx_hash: str) -> sc.LedgerTransaction:
        raise ConnectionError("rpc down")

    monkeypatch.setattr(sc, "get_transaction", unreachable)

    code = load.main(["--stage", "a", "--n", "1", *POOL_KEYS, "--send"])

    [row] = json.loads(capsys.readouterr().out)["transactions"]
    assert code == 0
    assert (row["status"], row["channel"], row["inner_seq"]) == ("SUCCESS", None, None)


def test_the_report_counts_bad_seq_reaching_a_caller_resyncs_and_switches(
    monkeypatch, cli, no_signing_key, capsys
) -> None:
    bad_seq = sc.NotSubmittedError(f"submit failed: {_result_xdr(stellar_xdr.TransactionResultCode.txBAD_SEQ)}")
    inner_bad_seq = sc.NotSubmittedError(
        "submit failed: "
        + _result_xdr(
            stellar_xdr.TransactionResultCode.txFEE_BUMP_INNER_FAILED, stellar_xdr.TransactionResultCode.txBAD_SEQ
        )
    )
    busy = channels.ChannelBusyError("no channel account came free within 90 s")
    submit = _Submit([_ok(0), bad_seq, inner_bad_seq, sc.NotSubmittedError("submit failed: None"), busy])
    monkeypatch.setattr(sc, "invoke_with_server_key_async", submit)
    real_snapshot = channels.snapshot

    def counted() -> dict[str, Any]:
        return {**real_snapshot(), "resyncs_total": 3, "switches_total": 2}

    monkeypatch.setattr(channels, "snapshot", counted)

    code = load.main(["--stage", "a", "--n", "5", *POOL_KEYS, "--send"])

    report = json.loads(capsys.readouterr().out)
    assert code == 1
    assert (report["success"], report["failed"]) == (1, 4)
    assert report["bad_seq_surfaced"] == 2
    assert report["refusals"] == {
        "TRY_AGAIN_LATER": 1,
        "other": 1,
        "txBAD_SEQ": 1,
        "txFEE_BUMP_INNER_FAILED/txBAD_SEQ": 1,
    }
    assert (report["resyncs"], report["switches"]) == (3, 2)


# ── legacy ("before") ───────────────────────────────────────────────────


def test_the_legacy_run_sends_at_once_from_the_one_team_account(
    monkeypatch, cli, no_signing_key, legacy_in_register, capsys
) -> None:
    legacy = cli.identities["legacy"]
    sent: list[tuple[str, str, list[Any], str]] = []

    def send(contract_id: str, function_name: str, args: list[Any]) -> str:
        sent.append((contract_id, function_name, args, sc.signer_public_key()))
        if len(sent) > 1:
            raise sc.NotSubmittedError("submit failed: None")
        return "ab" * 32

    async def poll(tx_hash: str, finalize: Any) -> dict[str, Any]:
        return {"hash": tx_hash, "status": "SUCCESS"}

    def no_pool(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the legacy run must not go through the pool")

    monkeypatch.setattr(sc, "_send_server_signed", send)
    monkeypatch.setattr(sc, "_poll_final", poll)
    monkeypatch.setattr(sc, "invoke_with_server_key_async", no_pool)

    code = load.main(["--mode", "legacy", "--n", "8", "--legacy-source-from-stellar-cli", "legacy", "--send"])

    out, err = capsys.readouterr()
    report = json.loads(out)
    assert code == 1
    assert len(sent) == 8
    expected = [scval.to_address(legacy.public_key), scval.to_address(SINK), scval.to_int128(1)]
    assert all(s == (NATIVE_SAC, "transfer", expected, legacy.public_key) for s in sent)
    assert (report["mode"], report["source"], report["success"]) == ("legacy", legacy.public_key, 1)
    assert report["refusals"] == {"TRY_AGAIN_LATER": 7}
    assert legacy.secret not in out + err


# ── stage B ─────────────────────────────────────────────────────────────


def test_the_v3_ids_match_the_contract_s_derivation() -> None:
    payer = Keypair.random().public_key
    nonce = bytes(range(16))
    # sha256(ScVal::Address(payer) XDR || client_nonce): the XDR of a
    # G-address ScVal is its 4-byte ScVal tag, 4-byte ScAddress tag, 4-byte
    # key tag and the 32-byte key.
    raw = Keypair.from_public_key(payer).raw_public_key()
    pre = (18).to_bytes(4, "big") + (0).to_bytes(4, "big") + (0).to_bytes(4, "big") + raw + nonce
    assert load.v3_auth_id(payer, nonce) == hashlib.sha256(pre).digest()
    auth_id = bytes(range(32))
    assert load.v3_hold_id(auth_id, 0) == hashlib.sha256(auth_id + b"\x00\x00\x00\x00").digest()
    assert load.v3_hold_id(auth_id, 2) == hashlib.sha256(auth_id + b"\x00\x00\x00\x02").digest()


def test_the_v3_arguments_have_the_contract_s_shapes() -> None:
    payer, settler = Keypair.random().public_key, Keypair.random().public_key
    nonce, job = b"\x01" * 16, b"\x02" * 16
    auth_id = load.v3_auth_id(payer, nonce)

    authorize = load.v3_authorize_args(payer, nonce, 100, 1_900_000_000)
    settle = load.v3_settle_args(settler, auth_id, job, "s2_v3_smoke", 100)

    assert [scval.from_address(authorize[0]).address, scval.from_bytes(authorize[1])] == [payer, nonce]
    assert scval.from_symbol(authorize[2]) == load.AUTH_LABEL
    assert (scval.from_int128(authorize[3]), scval.from_uint64(authorize[4])) == (100, 1_900_000_000)
    assert scval.from_address(settle[0]).address == settler
    assert (scval.from_bytes(settle[1]), scval.from_bytes(settle[2])) == (auth_id, job)
    [payout] = settle[3].vec.sc_vec
    entries = {scval.from_symbol(e.key): e.val for e in payout.map.sc_map}
    assert list(entries) == ["agent_id", "amount"]
    assert (scval.from_symbol(entries["agent_id"]), scval.from_int128(entries["amount"])) == ("s2_v3_smoke", 100)


def test_stage_b_authorizes_as_the_payer_then_settles_at_once(monkeypatch, cli, no_signing_key, capsys) -> None:
    escrow = "C" + "B" * 55
    payer = cli.identities["payer"]
    authorized: list[tuple[str, str, list[Any], str]] = []

    async def invoke(contract_id: str, function_name: str, args: list[Any], *, auth_signer: Any = None) -> Any:
        authorized.append((contract_id, function_name, args, auth_signer.public_key))
        return _ok(len(authorized))

    submit = _Submit([_ok(100 + n) for n in range(3)])
    monkeypatch.setattr(channels, "invoke", invoke)
    monkeypatch.setattr(sc, "invoke_with_server_key_async", submit)

    code = load.main(
        ["--stage", "b", "--n", "3", "--escrow", escrow, "--payer-from-stellar-cli", "payer", *POOL_KEYS, "--send"]
    )

    out, err = capsys.readouterr()
    report = json.loads(out)
    platform = cli.identities["settler"].public_key
    assert code == 0
    assert [(c, f, signer) for c, f, _, signer in authorized] == [(escrow, "authorize", payer.public_key)] * 3
    nonces = [scval.from_bytes(args[1]) for _, _, args, _ in authorized]
    assert len(set(nonces)) == 3
    assert [(c, f) for c, f, _ in submit.calls] == [(escrow, "settle")] * 3
    settled_auth_ids = [scval.from_bytes(args[1]) for _, _, args in submit.calls]
    assert sorted(settled_auth_ids) == sorted(load.v3_auth_id(payer.public_key, nonce) for nonce in nonces)
    assert all(scval.from_address(args[0]).address == platform for _, _, args in submit.calls)
    assert (report["stage"], report["success"], report["authorizations"]["success"]) == ("b", 3, 3)
    assert sorted(report["holds_to_release"]) == sorted(load.v3_hold_id(a, 0).hex() for a in settled_auth_ids)
    assert not any(secret in out + err for secret in _secrets(cli))


def test_stage_b_needs_the_escrow_and_the_payer(cli, no_signing_key, capsys) -> None:
    assert load.main(["--stage", "b", "--escrow", "C" + "B" * 55, *POOL_KEYS, "--send"]) == 2
    assert "--payer-from-stellar-cli" in capsys.readouterr().err
    assert load.main(["--stage", "b", "--escrow", "", "--payer-from-stellar-cli", "payer", *POOL_KEYS, "--send"]) == 2
    assert "--escrow" in capsys.readouterr().err


# ── stage C ─────────────────────────────────────────────────────────────


class _Child:
    def __init__(self, report: dict[str, Any]) -> None:
        self.report = report
        self.returncode = 0

    def communicate(self) -> tuple[str, None]:
        return json.dumps(self.report), None


def _without_index(argv: list[str]) -> list[str]:
    at = argv.index("--process-index")
    return argv[:at] + argv[at + 2 :]


def test_stage_c_starts_the_processes_together_and_merges_their_reports(monkeypatch, cli, capsys) -> None:
    spawned: list[list[str]] = []
    reports = [
        {"n": 8, "success": 8, "failed": 0, "bad_seq_surfaced": 0, "resyncs": 1, "switches": 2, "refusals": {}},
        {"n": 8, "success": 8, "failed": 0, "bad_seq_surfaced": 0, "resyncs": 0, "switches": 3, "refusals": {}},
    ]

    def spawn(argv: list[str]) -> _Child:
        spawned.append(argv)
        return _Child(reports[len(spawned) - 1])

    monkeypatch.setattr(load, "spawn", spawn)

    code = load.main(["--stage", "a", "--n", "8", "--processes", "2", *POOL_KEYS, "--send"])

    report = json.loads(capsys.readouterr().out)
    assert code == 0
    assert len(spawned) == 2
    # The same run in each, but each with its own index, so the two never
    # build byte-identical transfers (test_a_stage_c_process_sends_its_own_amount).
    assert [argv[argv.index("--process-index") + 1] for argv in spawned] == ["0", "1"]
    assert [_without_index(argv) for argv in spawned] == [_without_index(spawned[0])] * 2
    child = spawned[0]
    assert "--processes" not in child
    assert child[child.index("--keys-from-stellar-cli") + 1] == "chan-1,chan-2,chan-3,chan-4"
    assert "--start-at" in child and "--send" in child
    # The parent reads no key: each process reads its own from stellar-cli.
    assert cli.asked == []
    assert (report["stage"], report["processes"], report["n"], report["success"]) == ("c", 2, 16, 16)
    assert (report["switches_total"], report["resyncs"], report["bad_seq_surfaced"]) == (5, 1, 0)


def test_a_child_process_without_a_report_fails_the_run(monkeypatch, cli, capsys) -> None:
    class Broken:
        returncode = 2

        def communicate(self) -> tuple[str, None]:
            return "", None

    monkeypatch.setattr(load, "spawn", lambda argv: Broken())

    code = load.main(["--stage", "a", "--n", "8", "--processes", "2", *POOL_KEYS, "--send"])

    report = json.loads(capsys.readouterr().out)
    assert code == 1
    assert (report["n"], report["incomplete"]) == (0, 2)
    assert [r["error"] for r in report["reports"]] == ["process exited 2 without a report"] * 2


def test_processes_are_for_stage_a_in_pool_mode_only() -> None:
    with pytest.raises(SystemExit):
        load.parse(["--mode", "legacy", "--processes", "2"])
    with pytest.raises(SystemExit):
        load.parse(["--stage", "b", "--processes", "2"])

"""The read-only channel account check (`scripts/check_channel_accounts.py`, S2-22).

A fake Horizon answers `GET /accounts/{id}`; nothing reaches a network and
nothing is signed. The check never prints a secret, whichever way it is given
its accounts.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from stellar_sdk import Keypair

from app.config import settings
from scripts import check_channel_accounts as check

REGISTER = check.load_register()
CHANNELS = [address for address, role in REGISTER.items() if role.startswith("channel account")]
ARBITER = next(address for address, role in REGISTER.items() if "arbiter" in role)


def _record(public_key: str, *, balance: str = "10000.0000000", signers: list[dict[str, Any]] | None = None) -> dict:
    return {
        "id": public_key,
        "sequence": "123",
        "balances": [{"asset_type": "native", "balance": balance}],
        "signers": signers if signers is not None else [{"key": public_key, "weight": 1, "type": "ed25519_public_key"}],
    }


class _Horizon:
    def __init__(self, records: dict[str, dict[str, Any]]) -> None:
        self.records = records
        self.asked: list[str] = []

    def client(self) -> httpx.Client:
        def answer(request: httpx.Request) -> httpx.Response:
            assert request.method == "GET", "the check only reads"
            account = request.url.path.rsplit("/", 1)[-1]
            self.asked.append(account)
            record = self.records.get(account)
            return httpx.Response(200, json=record) if record else httpx.Response(404, json={"status": 404})

        return httpx.Client(transport=httpx.MockTransport(answer))


def _run(capsys: pytest.CaptureFixture[str], horizon: _Horizon, argv: list[str]) -> tuple[int, str]:
    code = check.main(argv, client=horizon.client())
    return code, capsys.readouterr().out


def test_the_registered_channels_pass(capsys) -> None:
    horizon = _Horizon({pub: _record(pub) for pub in CHANNELS})

    code, out = _run(capsys, horizon, [arg for pub in CHANNELS for arg in ("--pub", pub)])

    assert len(CHANNELS) == 4
    assert code == 0
    assert horizon.asked == CHANNELS
    assert "FAIL" not in out
    assert "VERDICT: PASS" in out


def test_a_missing_account_fails(capsys) -> None:
    horizon = _Horizon({pub: _record(pub) for pub in CHANNELS[1:]})

    code, out = _run(capsys, horizon, ["--pub", CHANNELS[0], "--pub", CHANNELS[1]])

    assert code == 1
    assert "[FAIL] exists: not on the ledger" in out


def test_an_extra_signer_fails(capsys) -> None:
    pub = CHANNELS[0]
    signers = [{"key": pub, "weight": 1}, {"key": Keypair.random().public_key, "weight": 1}]
    horizon = _Horizon({pub: _record(pub, signers=signers)})

    code, out = _run(capsys, horizon, ["--pub", pub])

    assert code == 1
    assert "[FAIL] no_other_signers: 1 other signer(s)" in out


def test_a_master_key_with_no_weight_fails(capsys) -> None:
    pub = CHANNELS[0]
    horizon = _Horizon({pub: _record(pub, signers=[{"key": pub, "weight": 0}])})

    code, out = _run(capsys, horizon, ["--pub", pub])

    assert code == 1
    assert "[FAIL] master_weight: master key weight 0" in out


def test_a_balance_under_the_reserve_fails(capsys) -> None:
    pub = CHANNELS[0]
    horizon = _Horizon({pub: _record(pub, balance="0.9999999")})

    code, out = _run(capsys, horizon, ["--pub", pub])

    assert code == 1
    assert "[FAIL] balance: 0.9999999 XLM" in out


def test_an_account_not_in_the_register_fails(capsys) -> None:
    stranger = Keypair.random().public_key
    horizon = _Horizon({stranger: _record(stranger)})

    code, out = _run(capsys, horizon, ["--pub", stranger])

    assert code == 1
    assert "[FAIL] registered: not in app/data/team_wallets.json" in out


def test_a_registered_account_that_is_not_a_channel_fails(capsys) -> None:
    horizon = _Horizon({ARBITER: _record(ARBITER)})

    code, out = _run(capsys, horizon, ["--pub", ARBITER])

    assert code == 1
    assert "[FAIL] registered: team register role: escrow v3 arbiter" in out
    assert "[FAIL] separate: is the arbiter" in out


def test_a_channel_that_is_the_signing_key_fails(monkeypatch, capsys) -> None:
    platform = Keypair.random()
    monkeypatch.setattr(settings, "stellar_signing_key", platform.secret)
    horizon = _Horizon({platform.public_key: _record(platform.public_key)})

    code, out = _run(capsys, horizon, ["--pub", platform.public_key])

    assert code == 1
    assert "[FAIL] separate: is the STELLAR_SIGNING_KEY account" in out
    assert platform.secret not in out


def test_the_accounts_come_from_the_channel_secrets_and_no_secret_is_printed(monkeypatch, capsys) -> None:
    keys = [Keypair.random() for _ in range(2)]
    monkeypatch.setattr(settings, "channel_account_secrets", ",".join(kp.secret for kp in keys))
    horizon = _Horizon({kp.public_key: _record(kp.public_key) for kp in keys})

    code, out = _run(capsys, horizon, [])

    assert horizon.asked == [kp.public_key for kp in keys]
    # Not registered, so they fail; the point is what was printed.
    assert code == 1
    for kp in keys:
        assert kp.public_key in out
        assert kp.secret not in out


def test_a_malformed_channel_secret_is_refused_without_echoing_it(monkeypatch, capsys) -> None:
    bad = "SNOTAREALSEEDBUTSHAPEDLIKEONE0000000000000000000000000000"
    monkeypatch.setattr(settings, "channel_account_secrets", bad)

    code, out = _run(capsys, _Horizon({}), [])

    assert code == 1
    assert bad not in out
    assert "value withheld" in out


def test_no_accounts_at_all_is_a_failure(capsys) -> None:
    code, out = _run(capsys, _Horizon({}), [])

    assert code == 1
    assert "No channel accounts" in out


def test_an_unreachable_horizon_fails_the_account(capsys) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("horizon down")

    code = check.main(["--pub", CHANNELS[0]], client=httpx.Client(transport=httpx.MockTransport(refuse)))
    out = capsys.readouterr().out

    assert code == 1
    assert "Horizon unreachable (ConnectError)" in out
    assert "[FAIL] exists: Horizon answered 0" in out

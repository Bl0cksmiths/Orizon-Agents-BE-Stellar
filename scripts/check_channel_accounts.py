#!/usr/bin/env python3
"""Check the channel accounts against the ledger and the team register. Read-only (S2-22).

    # the accounts named on the command line:
    python scripts/check_channel_accounts.py --pub GARJ…GOPL --pub GCCB…VG6E

    # or the accounts CHANNEL_ACCOUNT_SECRETS in this environment names:
    python scripts/check_channel_accounts.py

The four channels (`orizon-chan-1…4`) were created by Friendbot in Week 0 and
registered in app/data/team_wallets.json before the Day 1 freeze, so nothing
here creates, funds or changes an account: it reads each one from Horizon
(`GET /accounts/{id}`) and checks that the pool can use it.

  - it exists on the ledger;
  - its master key has weight 1 and it has no other signer, so only its own
    secret can sign for it;
  - it holds at least 1 XLM (the two base reserves; a channel pays no fees);
  - it is registered in the team register as a channel account;
  - it is not the signing key, the dispatch signer or the arbiter, each of
    which is a sequence source in use of its own.

Public keys only: secrets from CHANNEL_ACCOUNT_SECRETS are turned into their
public keys in memory and never printed. Prints one PASS/FAIL line per check;
exits 1 when any check fails. Nothing is signed or sent.
"""

from __future__ import annotations

import argparse
import json
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

# Make `python scripts/check_channel_accounts.py` work from the repo root: put
# the repo root on sys.path so the `app` package resolves without PYTHONPATH.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402  (after the sys.path bootstrap above)
from stellar_sdk import Keypair, StrKey  # noqa: E402

from app.config import _public_key_of, settings  # noqa: E402
from app.evidence import Check, all_passed  # noqa: E402

TESTNET_HORIZON = "https://horizon-testnet.stellar.org"
REGISTER = Path(__file__).resolve().parent.parent / "app" / "data" / "team_wallets.json"
MIN_BALANCE_XLM = Decimal("1")
CHANNEL_ROLE_PREFIX = "channel account"


def load_register(path: Path = REGISTER) -> dict[str, str]:
    """The team register as {address: role}."""
    return {w["address"]: w["role"] for w in json.loads(path.read_text())["wallets"]}


def channel_keys(pubs: list[str]) -> list[str]:
    """The accounts to check: `pubs`, or the public keys of CHANNEL_ACCOUNT_SECRETS."""
    if pubs:
        return pubs
    return [Keypair.from_secret(secret).public_key for secret in settings.channel_secret_list()]


def reserved_keys(register: dict[str, str]) -> dict[str, str]:
    """{address: what it is} for every key a channel must not be."""
    reserved = {address: "the arbiter" for address, role in register.items() if "arbiter" in role.lower()}
    for name, secret in (
        ("STELLAR_SIGNING_KEY", settings.stellar_signing_key),
        ("ORIZON_DISPATCH_SIGNING_KEY", settings.orizon_dispatch_signing_key),
    ):
        public = _public_key_of(secret)
        if public is not None:
            reserved[public] = f"the {name} account"
    return reserved


def _native_balance(account: dict[str, Any]) -> Decimal | None:
    for balance in account.get("balances", []):
        if balance.get("asset_type") == "native":
            try:
                return Decimal(balance["balance"])
            except (KeyError, InvalidOperation):
                return None
    return None


def check_account(
    public_key: str,
    account: dict[str, Any] | None,
    *,
    register: dict[str, str],
    reserved: dict[str, str],
    horizon_status: int = 200,
) -> list[Check]:
    """Every check on one account, from what Horizon answered for it (None: no record)."""
    checks: list[Check] = []
    if not StrKey.is_valid_ed25519_public_key(public_key):
        return [Check("address", False, "not a G… public key")]
    role = register.get(public_key)
    checks.append(
        Check(
            "registered",
            role is not None and role.lower().startswith(CHANNEL_ROLE_PREFIX),
            f"team register role: {role}" if role is not None else "not in app/data/team_wallets.json",
        )
    )
    clash = reserved.get(public_key)
    checks.append(Check("separate", clash is None, f"is {clash}" if clash else "not a key in other use"))
    if account is None:
        reason = "not on the ledger" if horizon_status == 404 else f"Horizon answered {horizon_status}"
        checks.append(Check("exists", False, reason))
        return checks
    checks.append(Check("exists", True, f"sequence {account.get('sequence')}"))
    signers = account.get("signers", [])
    master = [s for s in signers if s.get("key") == public_key]
    master_weight = master[0].get("weight") if master else 0
    checks.append(Check("master_weight", master_weight == 1, f"master key weight {master_weight}"))
    others = [s for s in signers if s.get("key") != public_key]
    checks.append(Check("no_other_signers", not others, f"{len(others)} other signer(s)"))
    balance = _native_balance(account)
    checks.append(
        Check(
            "balance",
            balance is not None and balance >= MIN_BALANCE_XLM,
            f"{balance} XLM" if balance is not None else "no native balance",
        )
    )
    return checks


def fetch_account(client: httpx.Client, horizon: str, public_key: str) -> tuple[dict[str, Any] | None, int]:
    """Horizon's account record and its status; the record is None unless 200."""
    response = client.get(f"{horizon.rstrip('/')}/accounts/{public_key}")
    return (response.json() if response.status_code == 200 else None), response.status_code


def main(argv: list[str] | None = None, *, client: httpx.Client | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check the channel accounts, read-only (S2-22).")
    parser.add_argument("--pub", action="append", default=[], help="a channel's G… public key (repeatable)")
    parser.add_argument("--horizon", default=TESTNET_HORIZON, help=f"Horizon base URL (default {TESTNET_HORIZON})")
    args = parser.parse_args(argv)

    try:
        keys = channel_keys(args.pub)
    except Exception:
        # The SDK's message would quote the value it refused.
        print("CHANNEL_ACCOUNT_SECRETS holds an entry that is not an S… secret (value withheld)")
        return 1
    if not keys:
        print("No channel accounts: pass --pub, or set CHANNEL_ACCOUNT_SECRETS")
        return 1
    register = load_register()
    reserved = reserved_keys(register)

    every: list[Check] = []
    with client or httpx.Client(timeout=20.0, follow_redirects=True) as http:
        for public_key in keys:
            try:
                account, status = fetch_account(http, args.horizon, public_key)
            except httpx.HTTPError as e:
                account, status = None, 0
                print(f"\n{public_key}: Horizon unreachable ({type(e).__name__})")
            checks = check_account(public_key, account, register=register, reserved=reserved, horizon_status=status)
            print(f"\n{public_key}")
            for check in checks:
                print(f"  [{'PASS' if check.ok else 'FAIL'}] {check.name}: {check.detail}")
            every.extend(checks)

    ok = all_passed(every)
    print(f"\nVERDICT: {'PASS - every channel is usable' if ok else 'FAIL - see the checks above'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

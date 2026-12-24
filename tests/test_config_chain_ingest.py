"""The chain ingest flag and the v3 contract ids (S2-12).

The ingester is off unless `CHAIN_INGEST_ENABLED` says otherwise, so the
hermetic suite and every local run stay offline. The three v3 ids are empty
until S2-21 and S2-32 deploy those contracts; the ingester watches whichever
are set, and each one becomes its own cursor and its own `kind` on every stored
event. A typo there would quietly watch nothing, and an id repeated from
another slot would store that contract's events under the wrong kind, so both
refuse to boot. The message names the variable, never the value.

The USDC escrow holds Circle's testnet USDC, so its id comes with the token's
SAC (`STELLAR_USDC_SAC`, S2-21): an escrow id without the token it holds is a
half-configured rollout, and boot refuses it. The SAC is a token, not a watched
contract, so it takes no slot of its own.

Constructed with `_env_file=None` so the local .env can never leak in.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from stellar_sdk import Keypair, StrKey

from app.config import ConfigurationError, Settings, _load_settings

V3_FIELDS = ("escrow_v3_contract", "escrow_v3_usdc_contract", "reputation_ledger_v3")


def _settings(**overrides: object) -> Settings:
    return Settings(_env_file=None, **overrides)


def _contract(seed: int) -> str:
    """A well-formed contract strkey that names no deployed contract."""
    return StrKey.encode_contract(bytes([seed]) * 32)


# The token the USDC escrow holds, set beside it wherever the escrow is.
USDC_SAC = _contract(42)


def test_the_ingester_is_off_and_watches_no_v3_contract_by_default() -> None:
    s = _settings()

    assert s.chain_ingest_enabled is False
    assert (s.escrow_v3_contract, s.escrow_v3_usdc_contract, s.reputation_ledger_v3) == ("", "", "")
    assert s.stellar_usdc_sac == ""


def test_the_flag_reads_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CHAIN_INGEST_ENABLED", "true")

    assert _settings().chain_ingest_enabled is True


@pytest.mark.parametrize("field", V3_FIELDS)
def test_a_v3_contract_id_is_accepted(field: str) -> None:
    contract = _contract(7)

    assert getattr(_settings(**{field: contract}, stellar_usdc_sac=USDC_SAC), field) == contract


@pytest.mark.parametrize("field", V3_FIELDS)
def test_surrounding_whitespace_around_a_v3_id_is_tolerated(field: str) -> None:
    """A dashboard value pasted with a trailing space still names the contract;
    the ingester strips it the same way."""
    _settings(**{field: f"  {_contract(7)} "}, stellar_usdc_sac=USDC_SAC)


@pytest.mark.parametrize("field", V3_FIELDS)
@pytest.mark.parametrize(
    "bad",
    [
        pytest.param(Keypair.random().public_key, id="an_account_not_a_contract"),
        pytest.param("not-a-contract", id="not_a_strkey"),
        pytest.param("C" + "A" * 55, id="a_bad_checksum"),
        pytest.param(StrKey.encode_contract(bytes(32))[:-1], id="truncated"),
    ],
)
def test_anything_but_a_contract_strkey_refuses_to_boot(field: str, bad: str) -> None:
    with pytest.raises(ValidationError, match=field.upper()):
        _settings(**{field: bad})

    # The boot path names the variable and never echoes the value.
    with pytest.raises(ConfigurationError) as caught:
        _load_settings(_env_file=None, **{field: bad})
    message = str(caught.value)
    assert field.upper() in message
    assert bad not in message


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("escrow_v3_contract", "escrow_v3_usdc_contract"),
        ("escrow_v3_contract", "reputation_ledger_v3"),
        ("escrow_v3_usdc_contract", "reputation_ledger_v3"),
        ("stellar_payment_escrow", "escrow_v3_contract"),
        ("stellar_reputation_ledger", "reputation_ledger_v3"),
    ],
)
def test_one_contract_id_in_two_slots_refuses_to_boot(first: str, second: str) -> None:
    """Every watched id is one kind of contract. The same id in two slots would
    file one contract's events under whichever kind was read first."""
    contract = _contract(9)

    with pytest.raises(ValidationError, match=second.upper()):
        _settings(**{first: contract, second: contract}, stellar_usdc_sac=USDC_SAC)


def test_the_three_v3_ids_together_are_accepted() -> None:
    s = _settings(
        stellar_payment_escrow=_contract(1),
        stellar_reputation_ledger=_contract(2),
        escrow_v3_contract=_contract(3),
        escrow_v3_usdc_contract=_contract(4),
        reputation_ledger_v3=_contract(5),
        stellar_usdc_sac=USDC_SAC,
    )

    assert s.reputation_ledger_v3 == _contract(5)
    assert s.stellar_usdc_sac == USDC_SAC


def test_the_usdc_sac_is_accepted_alone_and_padded() -> None:
    """The token may be configured ahead of the escrow that holds it."""
    assert _settings(stellar_usdc_sac=USDC_SAC).stellar_usdc_sac == USDC_SAC
    _settings(stellar_usdc_sac=f" {USDC_SAC}  ")


@pytest.mark.parametrize(
    "bad",
    [
        pytest.param(Keypair.random().public_key, id="an_account_not_a_contract"),
        pytest.param("USDC:GBBD47IF6LWK7P7MDEVSCWR7DPUWV3NY3DTQEVFL4NAT4AQH3ZLLFLA5", id="the_asset_not_its_sac"),
        pytest.param("C" + "A" * 55, id="a_bad_checksum"),
        pytest.param(StrKey.encode_contract(bytes(32))[:-1], id="truncated"),
    ],
)
def test_a_usdc_sac_that_is_not_a_contract_strkey_refuses_to_boot(bad: str) -> None:
    with pytest.raises(ValidationError, match="STELLAR_USDC_SAC"):
        _settings(stellar_usdc_sac=bad)

    with pytest.raises(ConfigurationError) as caught:
        _load_settings(_env_file=None, stellar_usdc_sac=bad)
    message = str(caught.value)
    assert "STELLAR_USDC_SAC" in message
    assert bad not in message


@pytest.mark.parametrize("sac", ["", "   "])
def test_the_usdc_escrow_without_its_sac_refuses_to_boot(sac: str) -> None:
    """Set together or not at all (R-03): an escrow id with no token beside it
    is a rollout half-applied in the dashboard."""
    escrow = _contract(4)

    with pytest.raises(ValidationError, match="ESCROW_V3_USDC_CONTRACT needs STELLAR_USDC_SAC"):
        _settings(escrow_v3_usdc_contract=escrow, stellar_usdc_sac=sac)

    with pytest.raises(ConfigurationError) as caught:
        _load_settings(_env_file=None, escrow_v3_usdc_contract=escrow, stellar_usdc_sac=sac)
    message = str(caught.value)
    assert "STELLAR_USDC_SAC" in message
    assert escrow not in message


def test_the_usdc_sac_takes_no_watched_slot() -> None:
    """A deployment settling in USDC names the same SAC as its asset; that is
    one token in two roles, not one contract watched twice."""
    s = _settings(stellar_asset_sac=USDC_SAC, stellar_usdc_sac=USDC_SAC, escrow_v3_usdc_contract=_contract(4))

    assert s.stellar_usdc_sac == s.stellar_asset_sac == USDC_SAC

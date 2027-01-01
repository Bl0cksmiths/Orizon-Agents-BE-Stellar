"""Tests for the contract-address drift check (story 3.07).

Almost every assertion here runs against pure functions over text. That is the
point of splitting "parse and compare" from "find files and exit": the failure
modes that actually matter — an id that drifted, an id that vanished, a
canonical map that is not there at all — are cheap enough to cover exhaustively
when none of them needs a filesystem staged first.
"""

from __future__ import annotations

import json
import time
from collections.abc import Mapping
from pathlib import Path

import pytest

from scripts.check_contract_drift import (
    _YAML_VALUE,
    BASE,
    CONTRACTS_BY_NETWORK,
    ENV_KEY,
    MISSING,
    V3,
    DriftCheckError,
    NetworkMap,
    candidate_dirs,
    compare,
    find_contracts_dir,
    load_sources,
    main,
    parse_canonical,
    parse_env_example,
    parse_render_yaml,
)

TESTNET_IDS: dict[str, str] = {
    name: f"C{name.upper().replace('_', '')}TESTNET" for name in CONTRACTS_BY_NETWORK["testnet"]
}
MAINNET_IDS: dict[str, str] = {
    name: f"C{name.upper().replace('_', '')}MAINNET" for name in CONTRACTS_BY_NETWORK["mainnet"]
}


def _sources() -> dict[str, NetworkMap]:
    """Three sources that all agree — the shape the repo is in today.

    `render.yaml` names only mainnet because that is all it configures; the
    check must treat that silence as correct rather than as a gap.
    """
    return {
        "canonical": {"testnet": dict(TESTNET_IDS), "mainnet": dict(MAINNET_IDS)},
        ".env.example": {"testnet": dict(TESTNET_IDS), "mainnet": dict(MAINNET_IDS)},
        "render.yaml": {"mainnet": dict(MAINNET_IDS)},
    }


def _env_example(live: tuple[str, Mapping[str, str]], commented: tuple[str, Mapping[str, str]]) -> str:
    """Render an env file the way .env.example is written: one network's ids
    live, the other's commented out, each block labelled by its own
    STELLAR_NETWORK line. Each id is written under its env name, which for
    the v3 settings carries no STELLAR_ prefix."""
    lines = ["# Stellar", f"STELLAR_NETWORK={live[0]}"]
    lines += [f"{ENV_KEY[name]}={value}" for name, value in live[1].items()]
    lines += ["", "# Uncomment to switch networks", f"# STELLAR_NETWORK={commented[0]}"]
    lines += [f"# {ENV_KEY[name]}={value}" for name, value in commented[1].items()]
    return "\n".join(lines) + "\n"


def _render_yaml(ids: Mapping[str, str], network: str = "mainnet") -> str:
    lines = [
        "services:",
        "  - type: web",
        "    envVars:",
        # A secret carries `sync: false` and no value — the scanner has to walk
        # past it without pairing the next value with this key.
        "      - key: STELLAR_SIGNING_KEY",
        "        sync: false",
        "      - key: STELLAR_NETWORK",
        f"        value: {network}",
        "      - key: STELLAR_NETWORK_PASSPHRASE",
        '        value: "Public Global Stellar Network ; September 2015"',
    ]
    for name, value in ids.items():
        lines += [f"      - key: {ENV_KEY[name]}", f"        value: {value}"]
    return "\n".join(lines) + "\n"


# Escrow v1's testnet id, which the book keeps under `payment_escrow` as history
# once `make deploy-escrow-v2` records v2 beside it.
TESTNET_ESCROW_V1 = "CPAYMENTESCROWV1TESTNET"


def _canonical_json(network: str, ids: Mapping[str, str]) -> str:
    # Shaped like the real address book, extra keys and all, so the parser is
    # exercised against a map it has to pick five values out of. On testnet the
    # escrow the app uses is v2, recorded beside v1 the way the deploy script
    # writes it: v2 under `payment_escrow_v2`, v1 left under `payment_escrow`.
    book: dict[str, str] = {"network": network, "admin": "GADMIN", "asset": "native", **ids}
    if network == "testnet" and "payment_escrow" in ids:
        book["payment_escrow_v2"] = book["payment_escrow"]
        book["payment_escrow"] = TESTNET_ESCROW_V1
    return json.dumps(book, indent=2)


# ── comparison ───────────────────────────────────────────────────────────────


def test_sources_that_agree_pass_on_both_networks() -> None:
    report = compare(_sources())

    assert report.ok
    assert report.drifts == ()
    assert report.unverified == ()
    assert set(report.checked) == {"testnet", "mainnet"}
    body = "\n".join(report.lines())
    assert "PASS" in body
    assert "[OK]   testnet: all 8 contract ids agree" in body
    assert "[OK]   mainnet: all 5 contract ids agree" in body


def test_one_id_drifting_on_testnet_fails_and_names_the_contract() -> None:
    sources = _sources()
    sources[".env.example"]["testnet"]["reputation_ledger"] = "CSTALEREPUTATIONLEDGER"

    report = compare(sources)

    assert not report.ok
    assert [(d.network, d.contract) for d in report.drifts] == [("testnet", "reputation_ledger")]


def test_the_failure_message_carries_both_values_and_both_source_names() -> None:
    sources = _sources()
    sources[".env.example"]["testnet"]["reputation_ledger"] = "CSTALEREPUTATIONLEDGER"

    line = compare(sources).drifts[0].describe()

    # "Drift detected" would not be actionable. The line has to say which id, on
    # which network, per source, with the values that disagree.
    assert "reputation_ledger" in line
    assert "canonical=CREPUTATIONLEDGERTESTNET" in line
    assert ".env.example=CSTALEREPUTATIONLEDGER" in line
    assert line.startswith("testnet ")


def test_one_id_drifting_on_mainnet_fails_too() -> None:
    # The ticket's history is a testnet id, but mainnet is where orizons.xyz
    # points — a check that only covered testnet would leave this armed.
    sources = _sources()
    sources["render.yaml"]["mainnet"]["payment_escrow"] = "CWRONGESCROW"

    report = compare(sources)

    assert not report.ok
    drift = report.drifts[0]
    assert (drift.network, drift.contract) == ("mainnet", "payment_escrow")
    assert drift.values["canonical"] == MAINNET_IDS["payment_escrow"]
    assert drift.values["render.yaml"] == "CWRONGESCROW"


def test_a_contract_missing_from_one_source_is_drift_not_silence() -> None:
    sources = _sources()
    del sources["render.yaml"]["mainnet"]["attestation_registry"]

    report = compare(sources)

    assert not report.ok
    drift = report.drifts[0]
    assert (drift.network, drift.contract) == ("mainnet", "attestation_registry")
    assert drift.values["render.yaml"] == MISSING
    assert MISSING in drift.describe()


def test_a_contract_missing_from_every_source_is_still_drift() -> None:
    # Unanimous absence is the worst case, not the safe one: nothing verified
    # the id, and agreeing on nothing is not agreement.
    sources = _sources()
    for networks in sources.values():
        networks.get("testnet", {}).pop("asset_sac", None)

    report = compare(sources)

    assert not report.ok
    assert [(d.network, d.contract) for d in report.drifts] == [("testnet", "asset_sac")]


def test_a_network_only_one_source_describes_is_reported_unverified() -> None:
    sources = _sources()
    del sources[".env.example"]["mainnet"]
    del sources["render.yaml"]["mainnet"]

    report = compare(sources)

    assert not report.ok
    assert [u.network for u in report.unverified] == ["mainnet"]
    assert "nothing to compare it against" in "\n".join(report.lines())


def test_a_network_no_source_describes_is_reported_unverified() -> None:
    report = compare({"canonical": {"testnet": dict(TESTNET_IDS)}, ".env.example": {"testnet": dict(TESTNET_IDS)}})

    assert not report.ok
    assert [u.network for u in report.unverified] == ["mainnet"]
    assert "no source at all" in "\n".join(report.lines())


def test_each_network_is_held_to_its_own_contract_set() -> None:
    # Testnet carries escrow v3 (one instance per asset) and the USDC SAC;
    # mainnet has neither, and render.yaml is its v1 blueprint.
    assert CONTRACTS_BY_NETWORK == {"testnet": BASE + V3, "mainnet": BASE}
    assert V3 == ("payment_escrow_v3_xlm", "payment_escrow_v3_usdc", "usdc_sac", "reputation_ledger_v3")


def test_testnet_v3_missing_from_env_is_drift() -> None:
    sources = _sources()
    del sources[".env.example"]["testnet"]["payment_escrow_v3_usdc"]

    report = compare(sources)

    assert [(d.network, d.contract) for d in report.drifts] == [("testnet", "payment_escrow_v3_usdc")]
    assert report.drifts[0].values[".env.example"] == MISSING


def test_an_empty_v3_env_line_is_drift() -> None:
    # `.env.example` declares ESCROW_V3_CONTRACT= before the deploy; once the
    # book names the instance, an empty value is the unset default, not a match.
    text = _env_example(("testnet", {**TESTNET_IDS, "payment_escrow_v3_xlm": ""}), ("mainnet", MAINNET_IDS))
    sources = {**_sources(), ".env.example": parse_env_example(text)}

    report = compare(sources)

    assert [(d.network, d.contract) for d in report.drifts] == [("testnet", "payment_escrow_v3_xlm")]
    assert report.drifts[0].values[".env.example"] == ""


# ── parsing ──────────────────────────────────────────────────────────────────


def test_env_example_reads_the_live_and_commented_blocks_as_two_networks() -> None:
    parsed = parse_env_example(_env_example(("testnet", TESTNET_IDS), ("mainnet", MAINNET_IDS)))

    assert parsed == {"testnet": TESTNET_IDS, "mainnet": MAINNET_IDS}


def test_env_example_labels_blocks_by_their_own_network_line_not_by_position() -> None:
    # The file flips which block is live when the project switches networks; a
    # parser that assumed "the commented block is mainnet" would invert silently.
    parsed = parse_env_example(_env_example(("mainnet", MAINNET_IDS), ("testnet", TESTNET_IDS)))

    assert parsed == {"testnet": TESTNET_IDS, "mainnet": MAINNET_IDS}


def test_env_example_ignores_prose_that_merely_mentions_a_variable() -> None:
    text = _env_example(("testnet", TESTNET_IDS), ("mainnet", MAINNET_IDS))
    text += "# Backend's signing identity. In prod, set STELLAR_SIGNING_KEY\n"
    text += "# via host secrets. Same IDs live in STELLAR_ASSET_SAC notes.\n"

    assert parse_env_example(text) == {"testnet": TESTNET_IDS, "mainnet": MAINNET_IDS}


def test_testnet_v3_ids_read_from_unprefixed_env_names() -> None:
    text = (
        "STELLAR_NETWORK=testnet\n"
        "ESCROW_V3_CONTRACT=CXLM\n"
        "ESCROW_V3_USDC_CONTRACT=CUSDC\n"
        "STELLAR_USDC_SAC=CSAC\n"
        "REPUTATION_LEDGER_V3=CLEDGER\n"
    )

    assert parse_env_example(text) == {
        "testnet": {
            "payment_escrow_v3_xlm": "CXLM",
            "payment_escrow_v3_usdc": "CUSDC",
            "usdc_sac": "CSAC",
            "reputation_ledger_v3": "CLEDGER",
        }
    }


def test_commented_v3_line_is_not_read_as_testnet() -> None:
    # A v3 id left in the commented mainnet block belongs to mainnet, which
    # does not compare v3; testnet, which does, still lacks it.
    live = {name: value for name, value in TESTNET_IDS.items() if name != "payment_escrow_v3_xlm"}
    text = _env_example(("testnet", live), ("mainnet", MAINNET_IDS)) + "# ESCROW_V3_CONTRACT=CSTRAY\n"
    sources = {**_sources(), ".env.example": parse_env_example(text)}

    report = compare(sources)

    assert [(d.network, d.contract) for d in report.drifts] == [("testnet", "payment_escrow_v3_xlm")]
    assert report.drifts[0].values[".env.example"] == MISSING


def test_a_v3_key_set_twice_is_refused() -> None:
    # Declared empty by S2-12, then filled in a second line: the gate cannot
    # tell which one the app reads, so it does not run (main exits 2).
    text = _env_example(("testnet", TESTNET_IDS), ("mainnet", MAINNET_IDS)) + "ESCROW_V3_CONTRACT=\n"

    with pytest.raises(DriftCheckError, match="ESCROW_V3_CONTRACT twice"):
        parse_env_example(text)


def test_env_block_without_a_network_line_cannot_be_attributed() -> None:
    text = "\n".join(f"{ENV_KEY[name]}={value}" for name, value in TESTNET_IDS.items())

    with pytest.raises(DriftCheckError, match="STELLAR_NETWORK"):
        parse_env_example(text)


def test_a_key_set_twice_to_different_values_is_refused() -> None:
    text = _env_example(("testnet", TESTNET_IDS), ("mainnet", MAINNET_IDS))
    text += "STELLAR_AGENT_REGISTRY=CSOMETHINGELSE\n"

    with pytest.raises(DriftCheckError, match="twice"):
        parse_env_example(text)


def test_render_yaml_reads_values_and_walks_past_secrets() -> None:
    assert parse_render_yaml(_render_yaml(MAINNET_IDS)) == {"mainnet": MAINNET_IDS}


@pytest.mark.parametrize(
    ("line", "value"),
    [
        ("        value: CABC", "CABC"),
        ("value:CABC", "CABC"),
        ("  value: \t CABC \t ", "CABC"),
        ('        value: "Public Network ; 2015"', "Public Network ; 2015"),
        ("        value: 'mainnet'  ", "mainnet"),
        ("        value:", ""),
    ],
)
def test_render_yaml_value_lines_read_with_their_padding_stripped(line: str, value: str) -> None:
    text = f"      - key: STELLAR_NETWORK\n        value: mainnet\n      - key: STELLAR_AGENT_REGISTRY\n{line}\n"
    assert parse_render_yaml(text) == {"mainnet": {"agent_registry": value}}


@pytest.mark.parametrize("line", ["      - key: STELLAR_NETWORK", "        values: CABC", "        # value: CABC"])
def test_render_yaml_value_pattern_skips_lines_that_are_not_values(line: str) -> None:
    assert _YAML_VALUE.match(line) is None


def test_render_yaml_value_pattern_stays_linear_on_a_long_run_of_spaces() -> None:
    # The old `value:\s*(.*)$` backtracked quadratically here (~15 s at this size).
    started = time.perf_counter()
    assert _YAML_VALUE.match("value:" + " " * 100_000 + "\nx\ny") is None
    assert time.perf_counter() - started < 0.5


def test_canonical_json_is_read_by_its_declared_network() -> None:
    assert parse_canonical(_canonical_json("testnet", TESTNET_IDS), "canonical") == {"testnet": TESTNET_IDS}


def test_testnet_escrow_is_compared_against_payment_escrow_v2() -> None:
    book = parse_canonical(_canonical_json("testnet", TESTNET_IDS), "canonical")
    env = parse_env_example(_env_example(("testnet", TESTNET_IDS), ("mainnet", MAINNET_IDS)))

    assert book["testnet"]["payment_escrow"] == TESTNET_IDS["payment_escrow"]
    assert compare({"canonical": book, ".env.example": env, "render.yaml": {"mainnet": dict(MAINNET_IDS)}}).ok


def test_testnet_env_naming_v1_now_fails() -> None:
    # v1's `charge` can never settle (D-039): an env still naming it is the
    # drift this gate exists for, even though the book still lists v1's id.
    book = parse_canonical(_canonical_json("testnet", TESTNET_IDS), "canonical")
    stale = {**TESTNET_IDS, "payment_escrow": TESTNET_ESCROW_V1}
    env = parse_env_example(_env_example(("testnet", stale), ("mainnet", MAINNET_IDS)))

    report = compare({"canonical": book, ".env.example": env, "render.yaml": {"mainnet": dict(MAINNET_IDS)}})

    assert [(d.network, d.contract) for d in report.drifts] == [("testnet", "payment_escrow")]
    line = report.drifts[0].describe()
    assert f"canonical={TESTNET_IDS['payment_escrow']}" in line
    assert f".env.example={TESTNET_ESCROW_V1}" in line


def test_mainnet_needs_only_the_base_five() -> None:
    # Mainnet has no v2 or v3: its book's `payment_escrow` is the escrow, read
    # as written, and render.yaml (the mainnet v1 blueprint) names no more.
    book = parse_canonical(_canonical_json("mainnet", MAINNET_IDS), "canonical")
    blueprint = parse_render_yaml(_render_yaml(MAINNET_IDS))

    assert book == {"mainnet": MAINNET_IDS}
    report = compare({"canonical": book, "render.yaml": blueprint, ".env.example": {"mainnet": dict(MAINNET_IDS)}})
    assert report.checked["mainnet"] == ("canonical", "render.yaml", ".env.example")
    assert not [d for d in report.drifts if d.network == "mainnet"]


def test_canonical_json_without_a_network_key_is_refused() -> None:
    with pytest.raises(DriftCheckError, match="network"):
        parse_canonical('{"reputation_ledger": "CX"}', "canonical")


def test_canonical_json_that_is_not_json_is_refused() -> None:
    with pytest.raises(DriftCheckError, match="not valid JSON"):
        parse_canonical("network: testnet", "canonical")


def test_public_and_mainnet_name_the_same_network() -> None:
    # stellar-sdk says `public` where this repo says `mainnet`; folding them
    # keeps one chain from being compared against itself as two.
    assert parse_canonical(_canonical_json("public", MAINNET_IDS), "canonical") == {"mainnet": MAINNET_IDS}


def test_an_unknown_network_name_is_refused() -> None:
    canonical = _canonical_json("futurenet", MAINNET_IDS)
    with pytest.raises(DriftCheckError, match="unknown network"):
        parse_canonical(canonical, "canonical")


# ── finding the files ────────────────────────────────────────────────────────


def test_a_missing_canonical_map_is_a_failure_that_names_where_it_looked() -> None:
    with pytest.raises(DriftCheckError) as caught:
        find_contracts_dir([Path("/nowhere/one"), Path("/nowhere/two")])

    message = str(caught.value)
    assert "/nowhere/one" in message
    assert "/nowhere/two" in message
    # The check must say it did not run, not go quiet. Silently passing when the
    # canonical map is absent is the exact failure this story is about.
    assert "failure, not a skip" in message


def test_main_exits_two_when_the_canonical_map_is_absent(capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["/nowhere/at/all"])

    assert code == 2
    assert "CANNOT CHECK CONTRACT DRIFT" in capsys.readouterr().err


def test_an_explicit_path_is_never_silently_replaced_by_a_default() -> None:
    # Falling back from a path someone named would turn a typo into a green
    # check against some other clone.
    assert candidate_dirs(Path("/repo"), "/named/clone") == [Path("/named/clone")]


def test_default_candidates_include_the_ci_checkout_path() -> None:
    candidates = candidate_dirs(Path("/repo"), None)

    assert Path("/repo/contracts") in candidates
    assert len(candidates) > 1


def test_load_sources_wires_the_three_files_together(tmp_path: Path) -> None:
    repo_root = tmp_path / "backend"
    contracts_dir = tmp_path / "contracts"
    repo_root.mkdir()
    contracts_dir.mkdir()
    (contracts_dir / "addresses.json").write_text(_canonical_json("testnet", TESTNET_IDS))
    (contracts_dir / "addresses.mainnet.json").write_text(_canonical_json("mainnet", MAINNET_IDS))
    (repo_root / ".env.example").write_text(_env_example(("testnet", TESTNET_IDS), ("mainnet", MAINNET_IDS)))
    (repo_root / "render.yaml").write_text(_render_yaml(MAINNET_IDS))

    report = compare(load_sources(repo_root, contracts_dir))

    assert report.ok
    assert report.checked["mainnet"] == ("canonical", ".env.example", "render.yaml")


def test_a_canonical_file_holding_the_wrong_network_is_refused(tmp_path: Path) -> None:
    # Copying addresses.json over addresses.mainnet.json would otherwise make
    # mainnet agree with itself while pointing at testnet contracts.
    repo_root = tmp_path / "backend"
    contracts_dir = tmp_path / "contracts"
    repo_root.mkdir()
    contracts_dir.mkdir()
    (contracts_dir / "addresses.json").write_text(_canonical_json("testnet", TESTNET_IDS))
    (contracts_dir / "addresses.mainnet.json").write_text(_canonical_json("testnet", TESTNET_IDS))

    with pytest.raises(DriftCheckError, match="that file is the mainnet map"):
        load_sources(repo_root, contracts_dir)

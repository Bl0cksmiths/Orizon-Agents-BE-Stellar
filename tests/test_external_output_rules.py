"""The output rules on an external reply (S2-11): a deliverable, a size bound and a strict schema.

Three checks on top of the contract's allowlist (tests/test_external_contract.py):

* **no_deliverable** (OD-B3, S11-B) — a paid step's reply must deliver work:
  an artifact with at least one file or a `preview_html`, or a
  `critic_violations` list. A summary alone, a `preview_url` alone, a
  title-only or an empty artifact is refused: a failed step, unbilled and
  rated as any failed step is. Paid steps only: the admission probe still accepts a summary.
* **output_oversize** (S11-A) — the PARSED output, as UTF-8 compact JSON, may
  weigh at most 1 MiB + 64 KiB: the 1 MiB body cap plus room for the CSP the
  contract injects and its truncation notes. Never hit by an honest reply.
* **schema_violation** — the parsed output must fit the strict model of what
  the contract builds. A failure is our bug, not the operator's, so it is
  logged at ERROR with the field path, and the reply is still refused rather
  than forwarded.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.agents.workers import external_http as eh
from app.agents.workers.code_gen import MAX_ARTIFACT_CHARS
from app.agents.workers.external_contract import (
    MAX_FILES,
    MAX_PARSED_OUTPUT_BYTES,
    MAX_SUMMARY_CHARS,
    OUTPUT_RULES,
    ExternalOutputError,
    check_deliverable,
    check_output,
    delivers_work,
    output_size,
    parse_operator_output,
)

REFERENCE = Path(__file__).parent / "fixtures" / "reference_agent_reply.json"
ENDPOINT = "https://agent.example/run"


def _reference() -> dict[str, Any]:
    return json.loads(REFERENCE.read_bytes())


def _checked(raw: object) -> dict[str, Any]:
    output = parse_operator_output(raw)
    check_output(output)
    check_deliverable(output)
    return output


# ── the vocabulary ──────────────────────────────────────────────


def test_the_three_rules_are_in_the_vocabulary():
    assert {"no_deliverable", "output_oversize", "schema_violation"} <= OUTPUT_RULES


def test_the_parsed_cap_is_the_body_cap_plus_64_kib():
    assert MAX_PARSED_OUTPUT_BYTES == eh.MAX_RESPONSE_BYTES + 64 * 1024 == 1_048_576 + 65_536


# ── the reference agent ─────────────────────────────────────────


def test_the_reference_agents_reply_passes_every_rule():
    # Real bytes from the Example-Agent's build_response (855198e).
    output = _checked(_reference())

    assert output["artifact"]["files"][0]["path"] == "index.html"
    assert output["critic_violations"] == []


# ── no_deliverable ──────────────────────────────────────────────

_HTML = "<!doctype html><html><body>hi</body></html>"


@pytest.mark.parametrize(
    ("raw", "delivers"),
    [
        pytest.param(
            {"summary": "s", "artifact": {"files": [{"path": "a.html", "content": _HTML}]}}, True, id="a file"
        ),
        pytest.param({"summary": "s", "artifact": {"preview_html": _HTML}}, True, id="preview html"),
        pytest.param({"summary": "s", "artifact": {"preview_html": ""}}, True, id="an empty preview html is present"),
        pytest.param({"summary": "s", "critic_violations": []}, True, id="an empty violations list"),
        pytest.param({"summary": "s", "critic_violations": ["x"]}, True, id="a violations list"),
        pytest.param({"summary": "s"}, False, id="summary only"),
        pytest.param({"summary": "s", "preview_url": "https://p.example/x"}, False, id="preview url only"),
        pytest.param({"summary": "s", "artifact": {"title": "t"}}, False, id="title only"),
        pytest.param({"summary": "s", "artifact": {}}, False, id="empty artifact"),
        pytest.param({"summary": "s", "artifact": {"title": "t", "files": []}}, False, id="no files"),
        pytest.param({"summary": "s", "critic_notes": ["n"]}, False, id="notes only"),
        pytest.param({"summary": "s", "critic_violations": [1, 2]}, False, id="a malformed list is dropped"),
        pytest.param({"summary": "s", "artifact": {"files": [{"path": "a.html"}]}}, False, id="a file without content"),
    ],
)
def test_what_delivers_work(raw, delivers):
    output = parse_operator_output(raw)

    assert delivers_work(output) is delivers
    if delivers:
        check_deliverable(output)
    else:
        with pytest.raises(ExternalOutputError) as refused:
            check_deliverable(output)
        assert refused.value.rule == "no_deliverable"


# ── output_oversize ─────────────────────────────────────────────


def _files(text: str) -> list[dict[str, str]]:
    """`text` split into files the contract keeps whole."""
    step = MAX_ARTIFACT_CHARS // 2
    return [{"path": f"part{i}.txt", "content": text[i : i + step]} for i in range(0, len(text), step)][:MAX_FILES]


def test_a_714_kb_cjk_reply_passes():
    # 3 bytes a character in UTF-8: the parsed output weighs what the body did.
    text = "漢字仮名交じり文" * 29_750
    body = json.dumps({"summary": "report", "artifact": {"files": _files(text)}}, ensure_ascii=False).encode()
    assert 700_000 < len(body) < eh.MAX_RESPONSE_BYTES

    output = _checked(json.loads(body))

    assert 700_000 < output_size(output) <= MAX_PARSED_OUTPUT_BYTES


def test_a_960_kb_four_byte_reply_passes():
    # The worst honest case: 4 bytes a character, sent as \\u-escaped surrogate
    # pairs (12 bytes) or raw — either way under the cap once parsed.
    text = "😀" * 240_000
    body = json.dumps({"summary": "report", "artifact": {"files": _files(text)}}, ensure_ascii=False).encode()
    assert 950_000 < len(body) < eh.MAX_RESPONSE_BYTES

    output = _checked(json.loads(body))

    assert 950_000 < output_size(output) <= MAX_PARSED_OUTPUT_BYTES


def test_size_is_utf8_compact_json_and_survives_a_lone_surrogate():
    assert output_size({"summary": "é"}) == len('{"summary":"é"}'.encode())
    assert output_size({"summary": "\ud800"}) == len('{"summary":""}') + 3


def test_an_output_over_the_cap_is_refused():
    big = "x" * 100_000
    output = {
        "summary": "s",
        "artifact": {"files": [{"path": f"f{i}", "content": big} for i in range(12)]},
    }
    assert output_size(output) > MAX_PARSED_OUTPUT_BYTES

    with pytest.raises(ExternalOutputError) as refused:
        check_output(output)

    assert refused.value.rule == "output_oversize"


# ── schema_violation ────────────────────────────────────────────


@pytest.mark.parametrize(
    ("output", "path"),
    [
        pytest.param({"summary": "s", "extra": 1}, "extra", id="an unknown key"),
        pytest.param({"summary": 7}, "summary", id="a wrong type"),
        pytest.param({"summary": "x" * (MAX_SUMMARY_CHARS + 1)}, "summary", id="over the summary bound"),
        pytest.param({"summary": ""}, "summary", id="an empty summary"),
        pytest.param(
            {"summary": "s", "artifact": {"files": [{"path": "a"}]}}, "artifact.files.0.content", id="half a file"
        ),
        pytest.param({"summary": "s", "critic_notes": [1]}, "critic_notes.0", id="a non-string note"),
        pytest.param({"summary": "s", "source": "baked"}, "source", id="a self-awarded source"),
    ],
)
def test_an_output_outside_the_strict_model_is_refused_and_logged(output, path, caplog):
    with caplog.at_level(logging.ERROR, logger="app.agents.workers.external_contract"):
        with pytest.raises(ExternalOutputError) as refused:
            check_output(output)

    assert refused.value.rule == "schema_violation"
    assert f"field={path}" in caplog.text


@pytest.mark.parametrize(
    "raw",
    [
        {"summary": "s"},
        {"summary": "s", "artifact": {"title": "t", "files": [], "preview_html": ""}},
        {"summary": "s" * 5_000, "critic_notes": ["n" * 900] * 40, "critic_violations": []},
        {
            "summary": "s",
            "preview_url": "https://p.example/x",
            "artifact": {"files": [{"path": "p" * 400, "content": "c"}]},
        },
        {"summary": "s", "source": "baked", "dispatch_id": "abc", "anything": {"deep": [1, 2]}},
    ],
)
def test_whatever_the_contract_builds_fits_the_strict_model(raw):
    # The schema is an invariant on our own parser; it must never refuse an
    # honest reply the allowlist has already cleaned.
    check_output(parse_operator_output(raw))


def test_repeated_paths_keep_the_first_file():
    output = parse_operator_output(
        {
            "summary": "s",
            "artifact": {
                "files": [
                    {"path": "index.html", "content": "first"},
                    {"path": "index.html", "content": "second"},
                    {"path": "app.js", "content": "js"},
                ]
            },
        }
    )

    # The HTML file carries the injected CSP before its own bytes.
    files = output["artifact"]["files"]
    assert [f["path"] for f in files] == ["index.html", "app.js"]
    assert files[0]["content"].endswith("first")
    assert files[1]["content"] == "js"


# ── through the worker ──────────────────────────────────────────


def _worker(reply: Any) -> eh.ExternalHttpWorker:
    def answer(_request: httpx.Request) -> httpx.Response:
        if isinstance(reply, bytes):
            return httpx.Response(200, content=reply, headers={"content-type": "application/json"})
        return httpx.Response(200, json=reply)

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    return eh.ExternalHttpWorker("ext_rules1", "external.rules", ENDPOINT, client=client)


def _refusal(reply: Any) -> eh.ExternalDispatchError:
    with pytest.raises(eh.ExternalDispatchError) as refused:
        asyncio.run(_worker(reply).run("build it", "because"))
    return refused.value


def test_a_paid_summary_only_reply_is_an_invalid_response():
    refused = _refusal({"summary": "built it"})

    assert (refused.rule, refused.inner_rule) == ("invalid_response", "no_deliverable")
    assert ENDPOINT not in str(refused)


def test_the_reference_reply_runs_through_the_worker():
    output = asyncio.run(_worker(REFERENCE.read_bytes()).run("build it", "because"))

    assert output["source"] == "external"
    assert delivers_work(output)


def test_an_oversize_parsed_output_is_an_invalid_response(monkeypatch):
    from app.agents.workers import external_contract

    monkeypatch.setattr(external_contract, "MAX_PARSED_OUTPUT_BYTES", 300)

    refused = _refusal(_reference())

    assert (refused.rule, refused.inner_rule) == ("invalid_response", "output_oversize")


def test_a_schema_violation_is_an_invalid_response(monkeypatch):
    from app.agents.workers import external_contract

    real = external_contract.parse_operator_output

    def leaky(raw: object) -> dict[str, Any]:
        return {**real(raw), "leaked": True}

    monkeypatch.setattr(eh, "parse_operator_output", leaky)

    refused = _refusal(_reference())

    assert (refused.rule, refused.inner_rule) == ("invalid_response", "schema_violation")


def test_the_admission_probe_still_accepts_a_summary():
    # The probe proves an endpoint answers to the contract's shape; it buys no
    # work, so the deliverable rule is the paid path's alone.
    worker = _worker({"summary": "probe ok"})
    body = worker.build_envelope("probe", "probe", None, dispatch_id="d1", probe=True)

    output = asyncio.run(worker._dispatch(body, worker.base_headers("d1"), "d1"))

    assert output["summary"] == "probe ok"

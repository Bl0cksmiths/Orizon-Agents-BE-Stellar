"""Shared test setup — force a hermetic, offline configuration before the app
is imported so tests never touch OpenAI, PDAX, or the real signing key."""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from collections.abc import Iterator
from typing import Any

os.environ.setdefault("OPENAI_API_KEY", "sk-test")

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.llm.testing import fake_claude, fake_jev, llm_offline, spend_ledger  # noqa: F401 — the model layer's fixtures
from app.main import app
from app.stellar import client as _stellar_client


class _NoLiveRpc(RuntimeError):
    """Raised by the hermetic suite's Soroban server stand-in."""


def _no_live_rpc(*, submit: bool = False):
    raise _NoLiveRpc("hermetic suite: no live Soroban RPC — patch the call under test")


@pytest.fixture(autouse=True)
def hermetic_settings(monkeypatch: pytest.MonkeyPatch):
    """Neutralize anything secret/live that .env may have provided, and
    restore every setting mutated by a test.

    Through `monkeypatch`, which the suite's other fixtures and tests patch
    settings with too: one undo stack, unwound last in first out, so what the
    environment set comes back last whatever order the fixtures were set up
    in. Restored by hand after a yield instead, it came back too early
    whenever monkeypatch was set up first, and a test that patched one of
    these settings then left behind this fixture's blank, not the
    environment's value.
    """
    # Not blanked, but tests assign it directly; patching it to its own value
    # puts its restore on the same stack.
    monkeypatch.setattr(settings, "max_charge_usdc", settings.max_charge_usdc)
    monkeypatch.setattr(settings, "stellar_signing_key", "")
    # Channel accounts (S2-22): a developer .env that lists them would switch
    # every backend-signed submit in the suite into pool mode. Single mode is
    # the default; a test of the pool sets its own.
    monkeypatch.setattr(settings, "channel_account_secrets", "")
    monkeypatch.setattr(settings, "api_key", "")
    # Reads need a source address to build a simulation envelope, and the
    # default is "" — so without this the suite only passes on a machine whose
    # gitignored .env happens to supply one, and fails in CI with
    # "no source address; set STELLAR_ADMIN_ADDRESS". Pinning a known-valid
    # public key here keeps the suite hermetic; it is an identifier, not a
    # secret, and nothing in the suite reaches the network.
    monkeypatch.setattr(settings, "stellar_admin_address", "GA7AI5TAJEZA27I666DSJC4MUJYBEWUYNNZWPU7R2ONA7IZQVO6R5OQV")
    # A live ledger id in .env would make reputation reads hit testnet RPC —
    # tests must stay offline, so force the prior-fallback path.
    monkeypatch.setattr(settings, "stellar_reputation_ledger", "")
    # Same reasoning for the agent registry: a live id in .env would let the
    # 1.02 registry-sync loop (started by lifespan, which every TestClient
    # runs) fire real testnet RPC from inside the hermetic suite.
    monkeypatch.setattr(settings, "stellar_agent_registry", "")
    # The admission gate (S2-10) is off unless a test turns it on: with it on,
    # bind and unbind write admission rows and boot loads the mirror, which a
    # .env that happened to set ADMISSION_ENABLED would do inside every test.
    monkeypatch.setattr(settings, "admission_enabled", False)
    # The chain ingester (S2-12) watches the escrow id, which is NOT blanked
    # above (the escrow tests read it), so a developer .env with
    # CHAIN_INGEST_ENABLED=true would start it in every TestClient lifespan and
    # poll testnet from inside the suite. A test of the ingester turns it on.
    monkeypatch.setattr(settings, "chain_ingest_enabled", False)
    # The escrow v3 arbiter (S2-30) and its sweeper: a developer .env with
    # either would let a resolve sign, or the sweeper poll, inside the suite.
    monkeypatch.setattr(settings, "arbiter_signing_key", "")
    monkeypatch.setattr(settings, "release_sweeper_enabled", False)
    return settings


@pytest.fixture(autouse=True)
def no_live_rpc(monkeypatch):
    """Every Soroban call in the suite fails fast instead of reaching testnet.

    Blanking the ledger and registry ids above keeps the DEFAULT paths offline,
    but a test that arms a ledger id to reach the on-chain branch — and every
    background read lifespan starts (the ratings writer's scorer check, the
    reputation pre-warm) — would otherwise dial the real RPC whenever a test
    forgot to patch the one call it exercises. Such a test passes on a laptop
    with a network and on nothing else, and what it asserts is testnet's state
    that day. `_server` is the single constructor every read and write goes
    through, so replacing it here closes all of them; a test that means to
    drive the client patches `_server` (or the call above it) itself, which
    overrides this.
    """
    monkeypatch.setattr(_stellar_client, "_server", _no_live_rpc)


@pytest.fixture(autouse=True)
def fresh_channel_pool():
    """Every test starts with no channel pool (S2-22).

    The pool is module state built from the settings on first use, so without
    this one test's channels, leases and quarantines would carry into the next,
    and a pool built while a test had channel secrets set would outlive them.
    The signer's keypair is cleared with it: a single-mode pool lists the
    signing key's account on /readiness, and a keypair cached while one test
    had a signing key set would be listed in the next test's.
    """
    from app.stellar import channels
    from app.stellar import client as sc

    channels._reset_for_tests()
    sc._signer_keypair.cache_clear()
    yield
    channels._reset_for_tests()


@pytest.fixture(autouse=True)
def fresh_platform_verdicts():
    """Every test starts with no built-in agent verdicts (ADR 0016).

    Any registry pass over a configured registry records one for every
    built-in agent, and they live for the process like the mirror's other
    state, so without this the readiness probe would report the last such
    test's registry to the next.
    """
    from app.services import registry_sync

    registry_sync._platform.clear()
    registry_sync._platform_logged.clear()
    yield
    registry_sync._platform.clear()
    registry_sync._platform_logged.clear()


@pytest.fixture(autouse=True)
def fresh_planner_limiter(monkeypatch):
    """Every test starts with an empty per-client /decompose budget.

    The limiter is module-global and every TestClient shares one client key,
    so without this the suite's free-form decompose calls accumulate across
    tests and a test run late enough is answered 429 for work it never did.
    A test that exercises the limiter swaps in its own, which overrides this.
    """
    from app.routers import orchestrator as _orchestrator_router
    from app.security import KeyedRateLimiter

    monkeypatch.setattr(
        _orchestrator_router,
        "_planner_limiter",
        KeyedRateLimiter(lambda: settings.decompose_rate_limit_per_minute),
    )


@pytest.fixture(autouse=True)
def fresh_route_limits():
    """Every test starts with full per-route budgets (app/rate_limit.py).

    Same reason as the planner limiter above: the backend is module-global and
    every TestClient is one client, so without this the suite's writes would
    accumulate across tests until a late one is answered 429.
    """
    from app import rate_limit

    previous = rate_limit.get_backend()
    rate_limit.set_backend(rate_limit.InMemoryTokenBucket())
    yield
    rate_limit.set_backend(previous)


@pytest.fixture(autouse=True)
def isolated_snapshots(monkeypatch):
    """Every test starts with empty read snapshots and no keep-warm refresher.

    The snapshot cells behind the overview, the reputation batch and the
    adoption report live for the whole process, like the read cache, so one
    test's snapshot would otherwise be served to the next. And the refresher a
    TestClient's lifespan would start builds them in the background, behind
    whatever the test is counting. A test of the refresher enables it itself.
    """
    from app.services import snapshot_store, snapshots

    monkeypatch.setattr(snapshots, "KEEP_WARM_ENABLED", False)
    snapshots.reset_all()
    snapshot_store.forget_persisted()
    yield
    snapshots.reset_all()
    snapshot_store.forget_persisted()


@pytest.fixture(autouse=True)
def fresh_chain_ingest():
    """Every test starts with no chain ingester and no warnings remembered (S2-12).

    The process's ingester, its cursors and the events it has warned about
    live for the process, so one test's position would otherwise be the next
    test's /readiness. Each test that starts the loop gets its own.
    """
    from app.services import chain_ingest

    chain_ingest.reset()
    yield
    chain_ingest.reset()


@pytest.fixture(autouse=True)
def fresh_agent_metrics():
    """Every test starts with no queued outcome, no writer, no listener and no store (S2-12).

    The outcome queue and the in-memory store live for the process, so a
    test's dispatches would otherwise be the next test's metrics.
    """
    from app.services import agent_metrics

    agent_metrics.reset()
    yield
    agent_metrics.reset()


@pytest.fixture(autouse=True)
def fresh_admission():
    """Every test starts with no admission store, mirror, listeners or probe state (S2-10).

    All of it is module-global, like the snapshots above, so one test's
    admission rows, probe cooldowns or registered `on_probe_done` listeners
    would otherwise reach the next.
    """
    from app.services import admission

    admission.reset_all()
    yield
    admission.reset_all()


@pytest.fixture(autouse=True)
def fresh_manifests():
    """Every test starts with no manifest store and an empty mirror (S2-23).

    Both are module-global, so a manifest one test stored would otherwise
    place the next test's outside agent in its declared roles.
    """
    from app.services import manifest_store

    manifest_store.reset_all()
    yield
    manifest_store.reset_all()


@pytest.fixture(autouse=True)
def fresh_selection():
    """Every test starts with no cached quality verdict and no coverage reading (S2-13).

    Both are module-global, so a verdict one test's read cached would otherwise
    stand in for the next test's degraded read.
    """
    from app.services import selection

    selection.reset()
    yield
    selection.reset()


@pytest.fixture(autouse=True)
def fresh_selection_records():
    """Every test starts with no queued selection record, no writer, no store and no cached read (S2-24).

    The queue, the in-memory store and the two routes' caches live for the
    process, so one test's plans would otherwise be the next test's answers.
    """
    from app.routers import selection as selection_routes
    from app.services import selection_store

    selection_store.reset()
    selection_routes.clear_caches()
    yield
    selection_store.reset()
    selection_routes.clear_caches()


@pytest.fixture
def admitted_routing(monkeypatch: pytest.MonkeyPatch) -> None:
    """`ROUTING_MODE=admitted`, with every bound outside agent read as admitted (S2-24).

    Admission itself stays OFF. Turning it on would also switch on the
    execute gate's store reads, the canary caps and the decompose's admission
    wait, and would read every row-less outside agent as `bound` — so every
    suite that is not about admission would be testing admission instead.
    Patching the mirror's `routable_state` lets outside agents compete under
    the floor, the selection score and the reachability check, exactly as
    before the gate; the admission suites turn the gate on themselves.
    `monkeypatch.setattr` skips the boot validator that refuses this pair.
    """
    from app.config import settings
    from app.services import admission

    monkeypatch.setattr(settings, "routing_mode", "admitted")
    monkeypatch.setattr(admission, "routable_state", lambda agent_id: True)


@pytest.fixture
def pre_pipeline_routing(admitted_routing: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Routing policy as it stood before the agent-pipelines work.

    External operator agents compete on merit (`admitted_routing`), the
    seeded catalog's simulated workers count as real, and its Claude-only
    workers count as available on whatever provider the test runs. For suites whose
    subject is the floor, delisting, binding or reachability rules rather than
    the policy, so they keep testing those rules on the agents they were
    written against — and keep doing so once the simulated agents get real
    workers. tests/test_routing_policy.py covers the policy itself.
    """
    from app.agents.workers.mock import MockWorker

    monkeypatch.setattr(MockWorker, "real", True)
    from app.services import orchestrator_svc

    monkeypatch.setattr(orchestrator_svc, "claude_workers", lambda: True)


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


# ── real Postgres ─────────────────────────────────────────────────────────
#
# The dispute store's SQL is the money path's last line: the refund mutex, the
# compare-and-set on a verdict and the row lock every append queues on all live
# in it. A fake pool can only re-implement what the SQL is MEANT to do, so a
# test that runs against one checks the fake. The tests that request `pg_dsn`
# run the store's real statements against a real Postgres 16 instead.
#
# Where the database comes from, in order:
#
#   1. ORIZON_TEST_PG_DSN, when set. CI sets it to its postgres service. An
#      explicit DSN that cannot be reached FAILS every test that wanted it, and
#      never skips: somebody asked for this database, so its absence is a fault.
#   2. ORIZON_TEST_PG_REQUIRED, when set, forbids the fallbacks below. CI sets
#      it too, so a job whose DSN went missing fails rather than quietly running
#      the suite without its real-SQL tests.
#   3. pgserver (requirements-dev.txt), which starts a throwaway Postgres 16 for
#      this session from a pip wheel and deletes it at exit.
#   4. Otherwise the tests SKIP, with the reason saying how to get a database.
#      A developer without one still runs every other test.
#
# Isolation is a fresh SCHEMA per test, named into the connection string as
# `search_path` so every connection the store's own pool dials lands in it.
# A rolled-back transaction cannot isolate these tests: the store opens its own
# pool and commits its own transactions, and the races under test need several
# sessions to see each other's committed rows. A database per test would
# isolate them as well, but costs a CREATE DATABASE (a copy of the template)
# every time for no extra separation, since every statement in the store names
# its tables unqualified. The schema is also the connection's
# `application_name`, so teardown can end any session a failed test left
# holding a lock before it drops the schema.

PG_DSN_ENV = "ORIZON_TEST_PG_DSN"
PG_REQUIRED_ENV = "ORIZON_TEST_PG_REQUIRED"

# Every test that reached the database, by outcome, for the required-mode check
# at the end of the session.
_pg_ran: list[str] = []


def _pg_required() -> bool:
    return os.environ.get(PG_REQUIRED_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "postgres: runs the dispute store's SQL against a real Postgres (tests/conftest.py pg_dsn)",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Mark every test that needs the database, so `-m postgres` runs the real-SQL
    lane on its own and the required-mode check below can find it."""
    for item in items:
        if "pg_dsn" in getattr(item, "fixturenames", ()):
            item.add_marker(pytest.mark.postgres)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[None]) -> Any:
    """In required mode a real-Postgres test may not skip, for any reason.

    The fixture already fails rather than skips there; this also catches a
    `skipif` or a `pytest.skip()` added to one of the tests later, which would
    otherwise remove a money-path check from CI without failing anything."""
    report = yield
    if item.get_closest_marker("postgres") is None:
        return report
    if report.skipped and not hasattr(report, "wasxfail") and _pg_required():
        reason = report.longrepr[2] if isinstance(report.longrepr, tuple) else str(report.longrepr)
        report.outcome = "failed"
        report.longrepr = f"{PG_REQUIRED_ENV} is set, so a real-Postgres test may not skip: {reason}"
    elif report.when == "call":
        _pg_ran.append(report.outcome)
    return report


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """In required mode, a session that ran no real-Postgres test at all fails.

    That is the case the per-test check cannot see: the tests deselected,
    renamed out of collection or deleted outright."""
    if not _pg_required() or session.config.option.collectonly or exitstatus != pytest.ExitCode.OK:
        return
    if not _pg_ran:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
        reporter = session.config.pluginmanager.get_plugin("terminalreporter")
        if reporter is not None:
            # The progress line is still open in -q mode; end it first.
            reporter.write("\n")
            reporter.write_line(
                f"{PG_REQUIRED_ENV} is set but no real-Postgres test ran: the dispute store's SQL went untested",
                red=True,
            )


async def _pg_execute(dsn: str, *statements: str) -> None:
    import asyncpg

    conn = await asyncpg.connect(dsn, timeout=10)
    try:
        for statement in statements:
            await conn.execute(statement)
    finally:
        await conn.close()


def _pg_with(dsn: str, **server_settings: str) -> str:
    """The DSN with server settings appended as query parameters, which asyncpg
    applies to every connection it opens from it."""
    extra = "&".join(f"{key}={value}" for key, value in server_settings.items())
    return f"{dsn}{'&' if '?' in dsn else '?'}{extra}"


@pytest.fixture(scope="session")
def pg_server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """A reachable Postgres for the session, or a skip that says how to get one."""
    dsn = os.environ.get(PG_DSN_ENV, "").strip()
    if dsn:
        try:
            asyncio.run(_pg_execute(dsn, "SELECT 1"))
        except Exception as exc:
            pytest.fail(f"{PG_DSN_ENV} is set but that database cannot be reached: {exc!r}", pytrace=False)
        yield dsn
        return
    if _pg_required():
        pytest.fail(
            f"{PG_REQUIRED_ENV} is set but {PG_DSN_ENV} is not: the real-Postgres tests would not run",
            pytrace=False,
        )
    try:
        import pgserver
    except ModuleNotFoundError:
        pytest.skip(
            f"no Postgres for the real-SQL store tests: install pgserver (pip install -r requirements-dev.txt)"
            f" or set {PG_DSN_ENV}"
        )
    # pgserver narrates every pg_ctl call at INFO, and its own atexit hook
    # would do so after pytest has closed the streams it logs to.
    logging.getLogger("pgserver").setLevel(logging.WARNING)
    try:
        server = pgserver.get_server(tmp_path_factory.mktemp("pgdata"), cleanup_mode="delete")
        uri = server.get_uri()
        asyncio.run(_pg_execute(uri, "SELECT 1"))
    except Exception as exc:
        pytest.skip(f"pgserver is installed but could not start a Postgres: {exc!r}")
    try:
        yield uri
    finally:
        # Stopped and deleted here, while the session is still running, rather
        # than by pgserver's atexit hook after it.
        server.cleanup()


@pytest.fixture
def pg_dsn(pg_server: str) -> Iterator[str]:
    """A DSN whose every connection works in a schema of its own, dropped after
    the test with everything in it."""
    schema = f"t_{uuid.uuid4().hex[:20]}"
    asyncio.run(_pg_execute(pg_server, f"CREATE SCHEMA {schema}"))
    try:
        yield _pg_with(pg_server, search_path=schema, application_name=schema)
    finally:
        asyncio.run(
            _pg_execute(
                pg_server,
                f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
                f" WHERE application_name = '{schema}' AND pid <> pg_backend_pid()",
                f"DROP SCHEMA {schema} CASCADE",
            )
        )

"""Can this deployment write ratings? The rating writer's verdict.

`ReputationLedger.submit` accepts a rating only when `caller == Scorer`, the
address the ledger keeps in its instance storage — set by its constructor and
changed only by the admin's `set_scorer`. The backend signs every rating with
STELLAR_SIGNING_KEY, and only on wallet-authorized runs: a simulated run never
rates, by design. So three things have to line up before one rating lands —
reputation on with a ledger configured, a signing key, and that key being the
ledger's Scorer. The first two are config. The third exists only on the chain.

Each used to fail in silence. `_submit_ratings` returned without a word when
the config was incomplete; a key that was not the Scorer reverted every submit
with `Unauthorized` while /readiness reported `signer: configured`; and a
failed submit's trace line carried no reason. The testnet ledger sat at zero
ratings and nobody could say which of the three it was without Render's logs,
which the free tier loses on every restart.

This module gives the question a closed set of answers:

  disabled     REPUTATION_ENABLED is off, or STELLAR_REPUTATION_LEDGER is unset
  no_signer    no usable STELLAR_SIGNING_KEY
  scorer       the signer IS the ledger's stored Scorer — ratings can land
  not_scorer   it is not, or the ledger stores none — every submit will revert
  unchecked    the stored Scorer could not be read — never guessed

and says it in three places: one line at boot, `ratings` on /readiness, and a
reason on every rating a paid run fails to write.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass
from typing import Literal

from ..config import settings
from ..stellar import client as sc

logger = logging.getLogger(__name__)

WriterStatus = Literal["disabled", "no_signer", "scorer", "not_scorer", "unchecked"]
# Which ledger a verdict is about (S2-33): the legacy ReputationLedger every v2
# run still rates, or the receipt-bound ledger v3. Both take ratings only from
# their stored Scorer, kept in instance storage under the same `Scorer` key,
# so one read serves both. Every caller that names none means the legacy one.
Ledger = Literal["legacy", "v3"]


@dataclass(frozen=True)
class ConfigGap:
    """A setting whose absence stops this deployment writing any rating."""

    status: WriterStatus  # "disabled" or "no_signer"
    # For operators: names the setting and what is wrong with it.
    problem: str
    # For the task trace, which the buyer reads: names no setting or value.
    reason: str


_REPUTATION_OFF = ConfigGap("disabled", "REPUTATION_ENABLED is false", "reputation is disabled")
_NO_LEDGER = ConfigGap("disabled", "STELLAR_REPUTATION_LEDGER is unset", "no reputation ledger is configured")
_NO_KEY = ConfigGap("no_signer", "STELLAR_SIGNING_KEY is unset", "no signing key is configured")
_NO_LEDGER_V3 = ConfigGap("disabled", "REPUTATION_LEDGER_V3 is unset", "no receipt-bound ledger is configured")


def ledger_id(ledger: Ledger = "legacy") -> str:
    """The contract id configured for `ledger`, or "" when none is."""
    return (settings.reputation_ledger_v3 if ledger == "v3" else settings.stellar_reputation_ledger).strip()


def config_gap(ledger: Ledger = "legacy") -> ConfigGap | None:
    """The first missing setting that stops ratings, or None when all are set.

    Presence only, in the order an operator would fix them — and exactly the
    gate `_submit_ratings` applies, so the startup line, /readiness and a
    paid run's trace name the same setting for the same deployment.
    """
    if not settings.reputation_enabled:
        return _REPUTATION_OFF
    if not ledger_id(ledger):
        return _NO_LEDGER_V3 if ledger == "v3" else _NO_LEDGER
    if not settings.stellar_signing_key:
        return _NO_KEY
    return None


# ── the chain read ──────────────────────────────────────────────
# The stored Scorer changes only when the ledger admin calls `set_scorer`, or
# when the ledger is redeployed — and a redeploy is a new contract id, which
# the cache below does not match, so it is read at once. The TTL therefore
# only bounds how long a verdict can lag a `set_scorer`: five minutes is short
# enough that an operator fixing a mismatch sees /readiness agree before
# leaving the console, and one getLedgerEntries per five minutes — made only
# when someone asks — is nothing to the rate-limited SDF RPC.
SCORER_TTL_SECONDS = 300.0
# A failed read is retried sooner: an RPC blip at boot must not pin
# `unchecked` for five minutes, and a probe polled through an outage still
# costs at most one read per 30 s.
UNCHECKED_RETRY_SECONDS = 30.0
# Wall-clock bound on one read. The client's read profile caps each HTTP
# phase at 5 s, but per phase — connect and read separately — and not DNS;
# this is the promise that a verdict resolves, to `unchecked` if it must,
# instead of hanging. Above 5 s so a slow but live RPC still gets to answer.
SCORER_READ_TIMEOUT_SECONDS = 8.0


@dataclass(frozen=True)
class _ScorerRead:
    """One attempt to read the ledger's stored Scorer, and how it ended."""

    ledger: str  # the contract id read — a changed id makes this read moot
    at: float  # time.monotonic() when the attempt resolved
    scorer: str | None = None  # on success: the Scorer, None if none is stored
    # On failure: "timed out after 8s" or an exception TYPE name — never the
    # exception's text, so the cause is safe to repeat anywhere.
    error: str | None = None


# The last attempt per ledger, whatever its outcome. None until one resolves.
_last_read: _ScorerRead | None = None
_last_read_v3: _ScorerRead | None = None


def _stored_read(ledger: Ledger) -> _ScorerRead | None:
    return _last_read_v3 if ledger == "v3" else _last_read


def _store_read(ledger: Ledger, read: _ScorerRead) -> None:
    global _last_read, _last_read_v3
    if ledger == "v3":
        _last_read_v3 = read
    else:
        _last_read = read


async def _read_scorer(contract: str, ledger: Ledger = "legacy") -> None:
    """Read `ledger`'s stored Scorer once and remember the outcome. Never raises.

    `sc.ledger_scorer` is blocking (stellar-sdk is synchronous), so it runs on
    the bounded executor. `wait_for` stops waiting at the bound; the worker
    thread it leaves behind runs on until the client's own HTTP timeouts end
    it, which is why this bound sits above theirs rather than replacing them.
    """
    try:
        scorer = await asyncio.wait_for(asyncio.to_thread(sc.ledger_scorer, contract), SCORER_READ_TIMEOUT_SECONDS)
    except TimeoutError:
        read = _ScorerRead(contract, time.monotonic(), error=f"timed out after {SCORER_READ_TIMEOUT_SECONDS:g}s")
    except Exception as e:
        # The client's RPC span has already logged this at ERROR, text and
        # all; the verdict keeps the type alone.
        read = _ScorerRead(contract, time.monotonic(), error=type(e).__name__)
    else:
        read = _ScorerRead(contract, time.monotonic(), scorer=scorer)
    _store_read(ledger, read)


# ── the verdict ─────────────────────────────────────────────────

# A key that is set but does not parse. Deliberately not one of config_gap()'s
# answers: that gate is presence-only, like `_submit_ratings` has always been,
# so a malformed key still attempts each submit and fails it one by one — the
# verdict is where it is named up front.
_BAD_KEY = ConfigGap(
    "no_signer",
    "STELLAR_SIGNING_KEY is set but is neither an S… secret nor a 12/24-word mnemonic",
    "the signing key is unusable",
)


@dataclass(frozen=True)
class WriterVerdict:
    """What this process knows about its ability to write ratings."""

    status: WriterStatus
    # The G… address ratings are signed with — set exactly when the chain
    # decides (scorer / not_scorer / unchecked). A public key, never the secret.
    signer: str | None = None
    # The ledger's stored Scorer as last read — set only when a read found one.
    scorer: str | None = None
    # What stopped it, for disabled / no_signer.
    gap: ConfigGap | None = None
    # Why the Scorer is unknown, for unchecked. For the log line only.
    read_error: str | None = None


def _signer() -> str | None:
    """The public key ratings are signed with, or None when the key does not parse.

    The same cached keypair `submit_rating` signs with, so the verdict judges
    the key actually in use. The exception is swallowed unread:
    `_signer_keypair` interpolates stellar_sdk's message, which quotes the
    rejected seed back.
    """
    try:
        return sc.signer_public_key()
    except Exception:
        return None


def verdict(ledger: Ledger = "legacy") -> WriterVerdict:
    """The verdict for `ledger` from config and its last chain read. Never does I/O.

    A read older than its TTL is still reported — it is the best this process
    knows — until `check()` or `refresh_if_stale()` replaces it.
    """
    gap = config_gap(ledger)
    if gap is not None:
        return WriterVerdict(gap.status, gap=gap)
    signer = _signer()
    if signer is None:
        return WriterVerdict("no_signer", gap=_BAD_KEY)
    read = _stored_read(ledger)
    if read is None or read.ledger != ledger_id(ledger):
        return WriterVerdict("unchecked", signer=signer, read_error="not read yet")
    if read.error is not None:
        return WriterVerdict("unchecked", signer=signer, read_error=read.error)
    return WriterVerdict(
        "scorer" if read.scorer == signer else "not_scorer",
        signer=signer,
        scorer=read.scorer,
    )


# ── keeping it current ──────────────────────────────────────────

# The read in flight per ledger, shared by everyone who wants one — the startup
# check and any number of probes — so concurrent askers cost a single RPC call.
_read_task: asyncio.Task[None] | None = None
_read_task_v3: asyncio.Task[None] | None = None


def _needs_read(ledger: Ledger = "legacy") -> bool:
    """Whether the chain decides the verdict and the cached read cannot answer."""
    if config_gap(ledger) is not None or _signer() is None:
        return False
    read = _stored_read(ledger)
    if read is None or read.ledger != ledger_id(ledger):
        return True
    ttl = SCORER_TTL_SECONDS if read.error is None else UNCHECKED_RETRY_SECONDS
    return time.monotonic() - read.at >= ttl


def _start_read(ledger: Ledger = "legacy") -> asyncio.Task[None]:
    """The read in flight on this loop for `ledger`, starting one if there is none."""
    global _read_task, _read_task_v3
    loop = asyncio.get_running_loop()
    task = _read_task_v3 if ledger == "v3" else _read_task
    if task is None or task.done() or task.get_loop() is not loop:
        task = loop.create_task(_read_scorer(ledger_id(ledger), ledger))
        if ledger == "v3":
            _read_task_v3 = task
        else:
            _read_task = task
    return task


async def check(ledger: Ledger = "legacy") -> WriterVerdict:
    """The verdict, reading the chain first when the cached read cannot answer.

    Bounded by SCORER_READ_TIMEOUT_SECONDS and never raises: a read that fails
    or times out is the `unchecked` verdict, not an exception.
    """
    if _needs_read(ledger):
        await _start_read(ledger)
    return verdict(ledger)


def refresh_if_stale(ledger: Ledger = "legacy") -> None:
    """Start a background read when the cached one cannot answer. Never waits.

    For /readiness, which stays free of live network calls: the probe reports
    what is cached, and this is what makes the next probe current.
    """
    if _needs_read(ledger):
        _start_read(ledger)


# ── saying it at boot ───────────────────────────────────────────


def report(v: WriterVerdict, ledger: Ledger = "legacy") -> None:
    """Log the verdict as one line: INFO when ratings can land, WARNING otherwise.

    The healthy case speaks too, for the reason main.py's cold-start line does:
    a check that is heard only when it fails cannot be told apart from one
    that never ran. Every line names what an operator needs to act without
    opening source — both addresses when they disagree — and none can carry a
    secret: the signer is a public key, and read errors are type names.
    """
    contract = ledger_id(ledger)
    name = "ReputationLedger v3" if ledger == "v3" else "ReputationLedger"
    variable = "REPUTATION_LEDGER_V3" if ledger == "v3" else "STELLAR_REPUTATION_LEDGER"
    if v.status == "scorer":
        logger.info(
            "ratings writer ok: signer %s is the Scorer of %s %s, so wallet-authorized "
            "runs will write their ratings on-chain (simulated runs never rate, by design).",
            v.signer,
            name,
            contract,
        )
    elif v.status == "not_scorer" and v.scorer is not None:
        logger.warning(
            "ratings writer BROKEN: STELLAR_SIGNING_KEY signs as %s, but %s %s accepts "
            "ratings only from its Scorer %s. Every rating submit will revert with Unauthorized, so no "
            "paid run adds on-chain evidence and every agent stays on the prior — while /readiness "
            "still reports the signer configured. Fix it on-chain: the ledger admin calls "
            "set_scorer(%s). Swapping STELLAR_SIGNING_KEY instead would also change the settler and "
            "sealer.",
            v.signer,
            name,
            contract,
            v.scorer,
            v.signer,
        )
    elif v.status == "not_scorer":
        logger.warning(
            "ratings writer BROKEN: %s %s stores no Scorer on %s — no contract instance "
            "lives at that id on this network, or it is not a ReputationLedger. Every rating submit "
            "will fail, so paid runs will not be rated. Check %s against the "
            "ledger deployed for STELLAR_NETWORK=%s.",
            name,
            contract,
            settings.stellar_network,
            variable,
            settings.stellar_network,
        )
    elif v.status == "unchecked":
        logger.warning(
            "ratings writer unchecked: could not read the Scorer of %s %s (%s), so "
            "whether signer %s may rate is unknown. Paid runs still submit their ratings, and if the "
            "signer is not the Scorer each one reverts with Unauthorized. /readiness retries the read "
            "and reports ratings.writer once it lands.",
            name,
            contract,
            v.read_error,
            v.signer,
        )
    else:
        logger.warning(
            "ratings writer off (%s): %s, so wallet-authorized runs will not be rated and no agent "
            "earns on-chain evidence beyond the prior. Simulated runs never rate either, by design.",
            v.status,
            v.gap.problem if v.gap is not None else "configuration incomplete",
        )


# The boot-time check while it runs: held so it is not garbage collected
# mid-read, and so shutdown can cancel it.
_report_task: asyncio.Task[None] | None = None


async def _check_and_report() -> None:
    report(await check())
    # The receipt-bound ledger is checked only once it is configured: unset,
    # it is the rollout not yet reached, not a writer that is off.
    if ledger_id("v3"):
        report(await check("v3"), "v3")


def start() -> None:
    """Check the verdict and log it, in the background (lifespan startup).

    Deliberately not awaited. uvicorn accepts no connection until lifespan
    startup returns, and on the free tier every wake from idle is a boot with
    the request that woke it still waiting — so a read here, up to
    SCORER_READ_TIMEOUT_SECONDS against a rate-limited public RPC, would be
    paid for by a user, for a log line. Nothing needs the verdict first
    either: it gates nothing, and `_submit_ratings` never consults it.
    """
    global _report_task
    if _report_task is not None and not _report_task.done():
        return
    _report_task = asyncio.get_running_loop().create_task(_check_and_report())
    _report_task.add_done_callback(_on_report_done)


def _on_report_done(task: asyncio.Task[None]) -> None:
    # registry_sync._on_task_done's reason: nothing awaits this task, so an
    # exception inside it would otherwise vanish without a line anywhere.
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error("ratings writer startup check died: %s", exc, exc_info=exc)


async def stop() -> None:
    """Cancel the startup check and any read in flight (lifespan shutdown).

    Without this a shutdown inside a slow read leaves a pending task for the
    loop to destroy — the noise lifespan already goes out of its way to avoid.
    """
    global _report_task, _read_task, _read_task_v3
    loop = asyncio.get_running_loop()
    tasks = [
        t for t in (_report_task, _read_task, _read_task_v3) if t is not None and not t.done() and t.get_loop() is loop
    ]
    _report_task = _read_task = _read_task_v3 = None
    for task in tasks:
        task.cancel()
    for task in tasks:
        with contextlib.suppress(asyncio.CancelledError):
            await task


# ── why one rating did not land ─────────────────────────────────

# ReputationLedger's `Error` enum by discriminant
# (contract/reputation-ledger/src/lib.rs). The names are the contract's own, so
# a trace line reads exactly like the source an engineer opens next.
LEDGER_ERRORS: dict[int, str] = {1: "Unauthorized", 2: "NotFound", 7: "Replay", 100: "OutOfRange"}
# Everything that is not the contract's verdict: the RPC, the network, the
# signer's account, a sequence collision. Not worth splitting in a trace the
# buyer reads — the ERROR log beside it carries the detail.
GENERIC_FAILURE = "rpc error"


def failure_reason(exc: BaseException) -> str:
    """A short, secret-free reason for a rating submit that raised.

    The trace is world-readable, so this never interpolates exception text:
    a simulation error runs to the whole diagnostic event log, and a signer
    failure's message can quote the key. The only thing ever turned into words
    is the contract's error code, which the client has already parsed to an
    int.
    """
    if isinstance(exc, sc.ContractError):
        return LEDGER_ERRORS.get(exc.code, f"contract error #{exc.code}")
    return GENERIC_FAILURE


def unlanded_reason(status: object) -> str:
    """The reason for a rating that was sent but did not land.

    `timeout` is the client's word for a transaction still unconfirmed when the
    poll budget ran out — it may yet land, so it is not called a failure.
    Anything else short of SUCCESS is the ledger's FAILED.
    """
    return "unconfirmed" if status == "timeout" else "transaction failed"


# ── a paid run that rated nothing ───────────────────────────────

# A deployment missing a setting skips ratings on every paid run. A line per
# run buries the log; a line per process scrolls out of any recent window on a
# long-lived instance. Hourly per cause keeps it inside any hour of logs
# someone pulls, at no more than 24 lines a day — and a free-tier instance,
# which restarts on every wake, still says it on its first paid run.
SKIP_WARNING_INTERVAL_SECONDS = 3600.0
_skip_warned_at: dict[str, float] = {}
_skips_unreported: dict[str, int] = {}


def note_skipped(task_id: str, gap: ConfigGap) -> None:
    """Log that a paid run's ratings were skipped — at most hourly per cause.

    Runs in between are counted, not dropped: the next line says how many
    went unrated in silence, so the rate limit hides no volume.
    """
    now = time.monotonic()
    last = _skip_warned_at.get(gap.problem)
    if last is not None and now - last < SKIP_WARNING_INTERVAL_SECONDS:
        _skips_unreported[gap.problem] = _skips_unreported.get(gap.problem, 0) + 1
        return
    unreported = _skips_unreported.pop(gap.problem, 0)
    _skip_warned_at[gap.problem] = now
    logger.warning(
        "ratings not submitted for task %s: %s. Wallet-authorized runs on this deployment go unrated, "
        "so no agent earns on-chain evidence and routing runs on the prior alone. %d more run(s) "
        "were skipped for this reason since the last warning; this line repeats at most every %.0f "
        "minutes.",
        task_id,
        gap.problem,
        unreported,
        SKIP_WARNING_INTERVAL_SECONDS / 60,
    )

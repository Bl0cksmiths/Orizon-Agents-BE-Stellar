"""When a buyer may dispute a settled step, what it records, and how it is paid.

Stories 4.02 to 4.04, ADR 0002. This module is the gate in front of the money:
every credit the platform pays starts as a `DisputeRecord` written here and
leaves through `uphold` here, so every rule that decides whether a dispute may
exist and whether it may be paid lives in this one file, stated once, in an
order whose reasoning is written down beside it (see `open_dispute` for the
first and `uphold` for the second — in both, THE ORDER OF THE CHECKS IS THE
DELIVERABLE).

Three modules, three jobs, and keeping them apart is what makes each reviewable:

  - `external_binding` holds the PROOF — the challenge, the nonce lifecycle and
    the signature check, shared with bind and unbind;
  - `dispute_store` holds the RECORDS — the settlement a dispute is judged
    against and the dispute itself, durably, because a window measured in hours
    outlives the process that promised it;
  - this module holds the RULES, and owns the vocabulary the API answers with.

OPENING a dispute touches no chain, and that is a deliberate boundary rather
than an accident of scope: a dispute is a CLAIM. `open_dispute` must therefore
cost no RPC, submit no transaction and touch no reputation —
`tests/test_dispute_svc.py` asserts that rather than leaving it as a claim.

ADJUDICATING one is where that changes, and only there. `uphold` signs a
settler-funded transfer through `refund_svc`, under an adjudication this sprint
performs off-chain (ADR 0002's disclosed trust model), and once that credit has
landed it writes the dispute rating through `dispute_rating` (4.04). The credit
is FUNDED BY THE PLATFORM and is never clawed back from the agent — the
deployed escrow takes no custody, so there is nothing to reverse — and every
artifact a buyer can see has to say so (SOW §3.8). The rating is the agent's
consequence instead: a low score on the ReputationLedger that costs it future
routing.

The authority model in one line: THE PAYER PROVES THEMSELVES WITH A WALLET
SIGNATURE, checked against the payer recorded on the settlement at the moment it
settled. Not the in-memory task token — that dies with the process, and a
24 h window that a restart voids is not a window. The signature mirrors endpoint
binding, so a buyer who has already connected a wallet to pay has nothing new to
learn, and the service holds no credential it could lose.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import re
import time
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone

from .. import money
from ..config import settings
from ..schemas import TraceLevel, TraceLine
from ..state import state
from ..trace_bus import bus
from . import (
    dispute_rating,
    escrow_v3,
    rating_v3,
    rating_writer,
    refund_reconcile,
    refund_svc,
    release_sweeper,
    reputation_svc,
)
from . import external_binding as eb
from .dispute_store import (
    DISPUTE_RECORDED_EARLIER,
    DisputeRecord,
    DisputeStatus,
    DisputeStore,
    DuplicateDisputeError,
    HoldRow,
    SettlementRecord,
    SettlementStep,
    get_dispute_store,
    new_dispute_id,
)

logger = logging.getLogger(__name__)

# Told the ledger's own answer to a dispute rating, for an in-process caller
# that needs more than the record can say. The record answers "is a rating on
# file" and, since 4.06, "is it known to have landed" (`rating_confirmed`) —
# but not what THIS attempt drew: a FAILED rating and a collision both leave
# the record exactly as it was, and a timeout that replaced an earlier dead
# hash reads just like the one before it, so a tool reporting evidence to a
# human cannot tell them apart from the record alone. `uphold` keeps its
# single return type on purpose — an API response must never disagree with a
# later GET of the same dispute — so the answer is handed out through this
# declared seam instead, and only to a caller that asks for it.
RatingObserver = Callable[[dispute_rating.RatingOutcome], None]

# Re-exported so the router depends on ONE module for the whole dispute flow and
# the message the frontend shows is the message the verifier checks. Aliases
# rather than wrappers: a second copy of the format is a second thing to keep in
# step, and the format only stays trustworthy while there is exactly one.
DISPUTE_MESSAGE_PREFIX = eb.DISPUTE_MESSAGE_PREFIX
dispute_message = eb.dispute_message

# `secrets.token_hex(16)`, so 32 hex characters. Checked before the nonce is
# looked up: the value is caller-supplied, and a table lookup is not the place
# to discover that somebody sent a megabyte.
NONCE_HEX_CHARS = 32

# An ed25519 signature is 64 bytes — 88 characters in base64. Bounded before the
# decode for the reason `BindReq.signature` gives: 256 characters is ~3x what a
# real signature needs, so nothing legitimate is refused and nothing enormous is
# decoded.
_SIGNATURE_BYTES = 64
_MAX_SIGNATURE_CHARS = 256

# A dispute reason is MANDATORY (4.02 AC) and bounded. 500 characters mirrors
# `DecomposeRequest.intent`, which is this repo's existing answer to "how much
# free text is a field allowed to be": enough to say what was wrong with a
# step's output, not enough to write a novel into a store whose in-memory
# fallback holds 500 records and whose rows are read back into every dispute
# listing.
MAX_REASON_CHARS = 500


# ── dispute free text: the buyer's reason and the adjudicator's note ──
#
# Both are FIELDS a person reads — in the console, on the buyer's receipt, in an
# API response — and never text a model reads: no prompt-building site in this
# service (`worker_prompt`, `fence_untrusted` and their callers) is handed
# either one. So they are cleaned for a reader, by `clean_dispute_text`, and
# not for a prompt fence. `sanitize_untrusted` was the cleaner until D-059 and
# D-062, and it was the wrong one twice over: it stripped C0 but not C1 or the
# bidi controls, so a reason made of nothing but zero-width or override
# characters opened a dispute; and its fence defences rewrote ordinary words
# (`THE END RESULT` became `THE [redacted marker]`) and pushed a reason at the
# limit past it, which it then cut and marked `…[truncated]`.

# C0 and C1 controls and DEL, except tab and newline so a buyer may still write
# a paragraph. Replaced with a space rather than dropped, so `a\x00b` does not
# silently become one word. These forge structure in whatever renders them —
# `\x9b` is a one-byte CSI escape to a terminal, `\x85` a line break to some
# renderers — which is why the old docstring promised C1 was stripped.
_DISPUTE_TEXT_CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")

# Dropped outright. The bidi embeddings, overrides and isolates (U+202A-202E,
# U+2066-2069) and the implicit marks (U+200E, U+200F, U+061C) reorder how the
# REST of the text displays, so a reason can make an adjudicator read something
# other than what was stored; and lone surrogates cannot be encoded as UTF-8 at
# all, so a store write would fail on them.
_DISPUTE_TEXT_DROPPED = re.compile(r"[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069\ud800-\udfff]")

# Characters Unicode files as letters or marks that nonetheless render as
# nothing: the Hangul fillers, the braille blank, the combining grapheme joiner
# and the Khmer inherent vowels. Each one, alone, used to open a dispute.
_INVISIBLE_GLYPHS = frozenset("\u115f\u1160\u3164\uffa0\u2800\u034f\u17b4\u17b5")


def _is_visible(ch: str) -> bool:
    """False for whitespace, controls, format characters and the fillers above."""
    return unicodedata.category(ch)[0] not in ("C", "Z") and ch not in _INVISIBLE_GLYPHS


def clean_dispute_text(text: str | None) -> str:
    """A dispute's free text as it is stored, or "" when it says nothing a reader can see.

    The rules, in order:

      1. bidi controls and lone surrogates are DROPPED (`_DISPUTE_TEXT_DROPPED`);
      2. C0 and C1 controls and DEL, except tab and newline, become a space
         (`_DISPUTE_TEXT_CONTROLS`);
      3. the ends are trimmed of whitespace;
      4. text with no VISIBLE character left — nothing outside the control,
         format and separator categories and the invisible glyphs — is "".

    Nothing else is touched: no marker is redacted, no `====` run collapsed,
    and NOTHING IS EVER TRUNCATED. Cleaning only ever shortens, so the caller
    measures the result against its limit and refuses what is over it — the
    buyer sees their words stored as they wrote them, or a refusal that says
    why, never a silent cut. It is also not an escaping function: the console
    escapes on render, as it does for every stored string.

    None reads as "", so a caller that ignores the annotation is refused with
    its own code rather than a TypeError the API would answer as a 500.
    """
    cleaned = _DISPUTE_TEXT_DROPPED.sub("", text or "")
    cleaned = _DISPUTE_TEXT_CONTROLS.sub(" ", cleaned).strip()
    return cleaned if any(_is_visible(ch) for ch in cleaned) else ""


class DisputeError(Exception):
    """A dispute was refused, and why — in the vocabulary the API answers with.

    `code` is a stable snake token the frontend maps to a message and the
    envelope in `app/main.py` reproduces verbatim; `status_code` is the HTTP
    status that code always carries, kept here rather than in the router so the
    two cannot drift and so every caller of this service agrees on what a given
    refusal means. `message` is for a human and may name specifics (the time a
    window closed); it is never the place to put anything the caller has not
    already proved they may know.

    `existing` carries the ORIGINAL dispute on a duplicate. That is not an error
    the buyer can act on — they already disputed this step — so the router
    answers it with the dispute they already have, unchanged.
    """

    # Declared on the class too, so an instance built without `__init__` (a
    # test's stand-in) still reads as carrying no state.
    state: str | None = None

    def __init__(
        self,
        code: str,
        message: str = "",
        status_code: int = 400,
        existing: DisputeRecord | None = None,
        state: str | None = None,
    ) -> None:
        self.code = code
        # The envelope's own fallback (`main.http_exception_handler`) turns a
        # snake token into a human string exactly this way, so a refusal raised
        # without a message still reads as one rather than as an empty body.
        self.message = message or code.replace("_", " ")
        self.status_code = status_code
        self.existing = existing
        # The public on-chain state the refusal is about, when it is about one
        # (`hold_not_held`: the hold's state, or `missing`); the envelope
        # renders it as `error.state`.
        self.state = state
        super().__init__(self.message)


def _refuse(
    code: str, status_code: int, message: str, job_id_hex: str, step_index: int, *, state: str | None = None
) -> DisputeError:
    """Build a refusal and log it once, server-side, with the job it concerns.

    Returned rather than raised so the call site still reads `raise` — the
    refusals are the substance of this module and hiding them inside a helper
    would make them easy to miss. The reason token is logged but never the
    nonce or the signature: both are live credentials for their window.
    """
    logger.warning("dispute refused: job=%s step=%s reason=%s", job_id_hex, step_index, code)
    return DisputeError(code, message, status_code, state=state)


async def issue_dispute_challenge(job_id_hex: str, step_index: int) -> tuple[str, float]:
    """Mint the challenge a buyer signs to dispute `step_index` of `job_id_hex`.

    Returns (nonce, expires_at). Async because it reads the settlement store
    first, and it reads the settlement store for `bind_challenge`'s reason: the
    challenge table is bounded and its key is caller-supplied, so it may only
    ever hold pairs that could really be disputed. Without that, one public
    route would let anyone invent job ids and steps until the table evicts the
    challenges honest buyers and operators are mid-way through signing.

    "Could really be disputed" is every rule `open_dispute` asks before the
    signature is irrelevant — an unknown job (`unknown_job`), and then
    `_disputable_step`: a closed window (`dispute_window_closed`), a step the
    settlement does not have or that delivered nothing (`step_not_settled`),
    and a step nobody paid for (`nothing_was_charged`). This used to refuse
    only the first two and call the rest "private state", which they are not:
    job ids are public in the escrow's `charged` event, and `SettlementView`
    publishes the window, each step's delivery and its price. So a stranger
    could hold the whole `dispute` budget with (job, step) pairs whose windows
    closed months ago, re-minted every five minutes, and every buyer inside
    their 24 hours would be told `challenge_capacity_dispute`. Only a step
    inside its window, delivered and paid for, can take a slot now; the router
    adds a per-client rate limit on top.

    Whether a dispute already exists is still answered only in `open_dispute`,
    behind the signature: a duplicate is answered with the dispute itself,
    which is the buyer's to read back.
    """
    settlement = await get_dispute_store().get_settlement(job_id_hex)
    if settlement is None:
        raise _refuse("unknown_job", 404, "no settled workflow with that job id", job_id_hex, step_index)
    if is_v3_settlement(settlement):
        raise _refuse_onchain(job_id_hex, step_index)
    _disputable_step(settlement, step_index)
    return eb.issue_dispute_challenge(job_id_hex, step_index)


def _authenticate_payer(
    settlement: SettlementRecord,
    step_index: int,
    payer: str,
    nonce: str,
    signature_b64: str,
) -> None:
    """Prove that the caller is the party whose money moved, or refuse.

    The authority is `settlement.payer` — written when the workflow settled,
    before any dispute existed — never the `payer` in the request, which is
    checked against it and otherwise unused. A dispute is the buyer's remedy
    and only the buyer's: nobody else may spend the platform's credit budget,
    and nobody else may put a dispute rating on an agent's record.

    Four steps, cheapest first, and each one refuses with its own code because
    the three failures need different things from the caller:

      1. the signature's SHAPE — a pure decode, no table touched, so a client
         bug costs nothing (`signature_malformed`, 400);
      2. the challenge is LIVE and is the one this caller was given
         (`challenge_expired`, 400). Distinguished from a bad signature on
         purpose: a buyer who spent a minute in a wallet dialog needs to be told
         to ask for a new challenge, and "not the payer" would send them looking
         for a problem with their wallet instead;
      3. the address the caller claims IS the recorded payer — a string compare
         before any crypto, and before anything can consume the nonce
         (`not_the_payer`, 403);
      4. the signature verifies against that recorded payer, which consumes the
         nonce (`not_the_payer`, 403).

    3 and 4 share one code deliberately. "That is not the payer's address" and
    "that is not the payer's signature" are the same fact to anyone entitled to
    an answer, and two codes would turn this into an oracle for which addresses
    paid for which jobs — job ids are public in the escrow's `charged` event,
    so an enumerator would need nothing but patience.
    """
    job_id_hex = settlement.job_id_hex
    if len(signature_b64) > _MAX_SIGNATURE_CHARS:
        raise _refuse("signature_malformed", 400, "that is not an ed25519 signature", job_id_hex, step_index)
    try:
        raw = base64.b64decode(signature_b64, validate=True)
    except ValueError:
        # binascii.Error is a ValueError, so one handler covers a non-base64
        # body without masking a real bug.
        raise _refuse("signature_malformed", 400, "the signature is not valid base64", job_id_hex, step_index) from None
    if len(raw) != _SIGNATURE_BYTES:
        raise _refuse(
            "signature_malformed",
            400,
            f"an ed25519 signature is {_SIGNATURE_BYTES} bytes",
            job_id_hex,
            step_index,
        )
    if len(nonce) != NONCE_HEX_CHARS or not eb.dispute_challenge_is_live(job_id_hex, step_index, nonce):
        raise _refuse(
            "challenge_expired",
            400,
            "that challenge has expired or was already used — ask for a new one",
            job_id_hex,
            step_index,
        )
    if payer != settlement.payer:
        raise _refuse("not_the_payer", 403, "only the payer of a workflow may dispute it", job_id_hex, step_index)
    if not eb.verify_dispute_challenge(job_id_hex, step_index, settlement.payer, signature_b64):
        raise _refuse("not_the_payer", 403, "only the payer of a workflow may dispute it", job_id_hex, step_index)


# What the buyer is told on every refusal of their reason, whichever way it
# failed: one code (`reason_invalid`) and one sentence that names the bound, so
# a client can say exactly what to fix without a second mapping.
REASON_RULE = (
    f"a dispute reason must say what was wrong with the step in 1 to {MAX_REASON_CHARS} characters, "
    "at least one of them visible"
)


def _require_reason(reason: str, job_id_hex: str, step_index: int) -> str:
    """The buyer's reason, cleaned — or `reason_invalid` (422) if it is empty or too long.

    Cleaned by `clean_dispute_text`, whose rules are stated there: controls and
    bidi overrides out, nothing else changed. This string is read back into an
    API response, shown in the console and quoted in the dispute receipt, and an
    escape sequence, a NUL or an override in any of those forges structure
    nobody wrote. What this decides is what we STORE — evidence the buyer
    wrote, kept as close to verbatim as is safe.

    Empty after cleaning is a refusal, because "the buyer said what was wrong"
    is the whole evidentiary content of a dispute that a human will later
    adjudicate — and "empty" includes a reason of nothing but zero-width,
    override or filler characters (D-059), which displays as nothing. Longer
    than MAX_REASON_CHARS after cleaning is a refusal too, never a cut
    (D-062): the reason is the buyer's evidence, and storing the first 500
    characters of it without a word to them changes what they said.

    ONE code for both, `reason_invalid`, with a message naming the bound
    (D-061). An empty reason and a blank one used to be answered with two
    different codes, and an over-long one with a generic `validation_error`
    that echoed the whole reason back. The code sits deliberately outside the
    frozen set of job-state codes: those describe the WORKFLOW's state and each
    one is final, while this one describes the request and the caller can fix
    it — which is also why it is checked before the signature consumes the
    challenge.
    """
    cleaned = clean_dispute_text(reason)
    if not cleaned or len(cleaned) > MAX_REASON_CHARS:
        raise _refuse("reason_invalid", 422, REASON_RULE, job_id_hex, step_index)
    return cleaned


def _duplicate(existing: DisputeRecord, job_id_hex: str, step_index: int) -> DisputeError:
    """The `duplicate_dispute` refusal, carrying the ORIGINAL dispute.

    One builder for both places that raise it — the pre-check and the store's
    race backstop — so the two cannot answer the same situation differently.
    Logged at INFO, not WARNING: a buyer pressing a button twice is not a
    security event, and the dispute they already have is a useful answer.
    """
    logger.info(
        "duplicate dispute: job=%s step=%s answered with %s",
        job_id_hex,
        step_index,
        existing.id,
    )
    return DisputeError(
        "duplicate_dispute",
        f"step {step_index} of this workflow was already disputed",
        409,
        existing,
    )


@dataclass(frozen=True)
class _StepRefusal:
    """Why a step cannot be disputed: `DisputeError`'s three fields, not yet raised or logged."""

    code: str
    status_code: int
    message: str


def _step_refusal(settlement: SettlementRecord, step_index: int) -> SettlementStep | _StepRefusal:
    """The settled step a dispute may be raised against, or why not — decided, never logged.

    Rules 4 to 6 of `open_dispute` — the window, the step, the money — stated
    once and asked three times: by `open_dispute` behind the signature, by
    `issue_dispute_challenge` before a challenge slot is spent (both through
    `_disputable_step`, which raises and logs), and by `could_still_be_disputed`,
    which asks every step of a settlement and must not log a refusal per step.
    None of them is private: `SettlementView` publishes the window, each step's
    delivery and each step's price to anyone who can name the task, and the job
    id is public in the escrow's `charged` event.
    """
    if time.time() > settlement.window_closes_at:
        # `>` rather than `>=`: a dispute arriving on the exact stamped second
        # is inside the window the buyer was promised. The record's own value,
        # and never `settled_at + settings.dispute_window_seconds` — a promise
        # that a configuration change can retroactively shorten is not one.
        closed_at = datetime.fromtimestamp(settlement.window_closes_at, timezone.utc).isoformat(timespec="seconds")
        return _StepRefusal("dispute_window_closed", 409, f"the dispute window for this workflow closed at {closed_at}")

    step = settlement.step(step_index)
    if step is None:
        return _StepRefusal("step_not_settled", 409, f"that workflow has no step {step_index}")
    if not step.delivered:
        return _StepRefusal(
            "step_not_settled", 409, f"step {step_index} produced no output, so nothing was charged for it"
        )

    if settlement.settled_usdc <= 0:
        # `settled_usdc` is what actually moved on-chain, not the plan's
        # estimate: `charge` floors its total to dust, and a workflow whose
        # transfer never landed leaves nothing to credit back. Judged on the
        # settlement rather than the step because this is a fact about the
        # payment, and the payment is one transfer for the whole workflow.
        return _StepRefusal(
            "nothing_was_charged",
            409,
            "this workflow settled without charging anything, so there is nothing to credit",
        )
    if step.price_usdc <= 0:
        # Same rule at step granularity, and the same code: a free step is not
        # a cheap one to dispute, it is one with no charge to credit back.
        return _StepRefusal("nothing_was_charged", 409, f"step {step_index} was free, so there is nothing to credit")

    return step


def _disputable_step(settlement: SettlementRecord, step_index: int) -> SettlementStep:
    """The settled step a dispute may be raised against, or the logged refusal that says why not."""
    answer = _step_refusal(settlement, step_index)
    if isinstance(answer, _StepRefusal):
        raise _refuse(answer.code, answer.status_code, answer.message, settlement.job_id_hex, step_index)
    return answer


def could_still_be_disputed(settlement: SettlementRecord) -> bool:
    """Whether a dispute could be opened on ANY step of `settlement` right now.

    Exactly the set of (job, step) pairs `issue_dispute_challenge` will mint
    for, collapsed to the settlement: the window is open and at least one step
    delivered and was paid for. Judged on the stamped record alone, so it
    answers the same in a process that has never seen the task — which is the
    point of asking it (`dispute_read.issue_read_challenge`).
    """
    return any(not isinstance(_step_refusal(settlement, s.step_index), _StepRefusal) for s in settlement.steps)


async def open_dispute(
    *,
    job_id_hex: str,
    step_index: int,
    reason: str,
    payer: str,
    nonce: str,
    signature_b64: str,
) -> DisputeRecord:
    """Open a dispute against one settled step, or refuse with a `DisputeError`.

    THE ORDER OF THE CHECKS BELOW IS LOAD-BEARING, not house style — the bind
    route's docstring makes the same point about the same kind of gate. Two
    principles decide it: cheapest first, and nothing about a workflow's private
    state is answered before the caller has proved they are its buyer.

      1. **The reason** — pure local text handling: no store read, no crypto,
         nothing disclosed, so it is the cheapest check there is. It is also
         the ONLY refusal here the buyer can fix and retry, which is why it
         must come before step 3 rather than at the end: verifying the
         signature CONSUMES the challenge, so a buyer refused for an empty
         reason afterwards would need a fresh nonce and a second trip through
         their wallet to send the same dispute again.
      2. **The settlement** — one store read, and every rule after it needs the
         record anyway: the payer to check the signature against, the stamped
         window, the step's price. An unknown job is answered before anything
         else because there is nothing to judge (`unknown_job`, 404). It
         discloses only what the chain already does — a settled job id is public
         in the escrow's `charged` event, and this says no more than "we hold a
         settlement for it".
      3. **The payer** — see `_authenticate_payer`. Rules 4 to 6 are public
         facts (`SettlementView` serves them) and the mint already asked them,
         but they are asked again here because the answer can change between
         the two: a window closes while a buyer sits in a wallet dialog. Rule
         7 is the one that answers with a record, so only a proven buyer gets
         that far.
      4. **The window** — judged on the closing time STAMPED on the settlement
         record, never recomputed from `settings.dispute_window_seconds`. The
         buyer was told a deadline at settlement time; tuning the setting
         afterwards must not move it for work already done, in either direction
         (`dispute_window_closed`, 409, and the message says when it closed).
      5. **The step** — it must exist on the settlement and have been delivered.
         A step that failed was never part of what the buyer paid for, so there
         is nothing to credit (`step_not_settled`, 409).
      6. **Money actually moved** — the workflow charged something on-chain and
         this step had a price (`nothing_was_charged`, 409). A credit is a real
         transfer out of the platform wallet, so a dispute of a step nobody paid
         for is a withdrawal request, not a remedy.
      7. **One dispute per step** — a second attempt is answered with the first
         dispute, unchanged (`duplicate_dispute`, 409, carrying it). Last
         because it is the only rule whose answer is a whole record, and the
         store re-checks it under the race (see below).

    Returns the stored `DisputeRecord` (status `open`). Writes nothing on-chain
    and touches no reputation: 4.03 pays the credit, 4.04 writes the rating.
    """
    reason = _require_reason(reason, job_id_hex, step_index)

    store = get_dispute_store()

    settlement = await store.get_settlement(job_id_hex)
    if settlement is None:
        raise _refuse("unknown_job", 404, "no settled workflow with that job id", job_id_hex, step_index)
    if is_v3_settlement(settlement):
        raise _refuse_onchain(job_id_hex, step_index)

    _authenticate_payer(settlement, step_index, payer, nonce, signature_b64)

    step = _disputable_step(settlement, step_index)

    existing = await store.find_dispute(job_id_hex, step_index)
    if existing is not None:
        # The buyer gets their own dispute back rather than an error they
        # cannot act on: one dispute per (job, step) is a product rule (a step
        # is credited once), and the second press of a button is not a failure.
        raise _duplicate(existing, job_id_hex, step_index)

    # R12, named here so the collision cannot be rediscovered the hard way: the
    # settler has ALREADY auto-rated this job under `Rated(agent_id, job_id)`,
    # and `ReputationLedger.submit` checks that replay guard before it reads
    # `kind`. So the rating an upheld dispute earns (story 4.04, `uphold`) is
    # written under `dispute_rating.dispute_job_id(job_id, step_index)` — a
    # derived id unique to this disputed step — or the submission would come
    # back `Error::Replay` and the dispute would never land. Opening one writes
    # nothing on-chain at all.
    record = DisputeRecord(
        id=new_dispute_id(),
        job_id_hex=job_id_hex,
        task_id=settlement.task_id,
        step_index=step_index,
        agent_id=step.agent_id,
        # The RECORDED payer, not the one in the request — they are equal by
        # now, and the record should carry the one the settlement proved.
        payer=settlement.payer,
        # The cleaned text, which is what every reader of this record gets.
        reason=reason,
        status="open",
        # The step's price as the settlement recorded it: on a v2 settlement
        # what its payout actually moved (ADR 0010 D5), on a v1 one the plan's
        # price for it, since v1 moved one total for the whole workflow. The
        # credit is never paid from this alone either way:
        # `refund_svc.creditable_for` bounds it by what was actually settled,
        # net of the job's other credits.
        charged_usdc=step.price_usdc,
        creditable_usdc=refund_svc.credited_amount_usdc(step.price_usdc, settings.dispute_credited_fraction),
        opened_at=time.time(),
    )

    try:
        stored = await store.open_dispute(record)
    except DuplicateDisputeError as e:
        # The store enforces one dispute per (job, step) as well, and it is the
        # only check that holds under a race: two requests that both passed the
        # pre-check above still meet here, and the loser must get the winner's
        # dispute back rather than a 500. Same code, same shape, same record —
        # a race is not a different outcome, only a different path to it.
        raise _duplicate(e.existing, job_id_hex, step_index) from None
    logger.info(
        "dispute opened: id=%s job=%s step=%s agent=%s creditable=%.7f",
        stored.id,
        job_id_hex,
        step_index,
        step.agent_id,
        stored.creditable_usdc,
    )
    return stored


async def get_dispute(dispute_id: str) -> DisputeRecord | None:
    """One dispute by id, or None. The id is unguessable (`new_dispute_id`), so
    holding one is the authorization to read it — the same trade the receipt
    routes make, and the reason this needs no account."""
    return await get_dispute_store().get_dispute(dispute_id)


async def list_for_task(task_id: str) -> tuple[DisputeRecord, ...]:
    """Every dispute opened against a task, in the order they were opened."""
    return await get_dispute_store().list_disputes_for_task(task_id)


async def settlement_for_task(task_id: str) -> SettlementRecord | None:
    """The settlement a task produced, or None if it never settled.

    What the console needs to show a dispute button at all: the job id to
    challenge against, the steps that were charged, and the stamped
    `window_closes_at` that says whether there is still time.
    """
    return await get_dispute_store().get_settlement_by_task(task_id)


# ── adjudication: the money path (story 4.03, ADR 0002) ─────────
#
# Everything below decides whether the platform SIGNS A TRANSFER, so the order
# of the steps in `uphold` is the deliverable and not an implementation detail.
# Two facts shape all of it. `store.claim_refund` is the lock, taken before
# anything is signed and never a read-then-write (D2) — and neither is the
# adjudication that makes a dispute claimable in the first place, because a
# lock a stale read can re-open is not a lock. And a transfer can end in
# "submitted, may still land" (D3) — a `timeout` status, or any raise after the
# send — which is the only way this service can pay a buyer twice. Only the
# client's `NotSubmittedError` proves the opposite before anything was sent.


def _refuse_credit(
    dispute: DisputeRecord,
    code: str,
    status_code: int,
    message: str,
    *,
    amount_usdc: float | None = None,
    tx_hash: str | None = None,
    level: int = logging.WARNING,
) -> DisputeError:
    """Build an adjudication refusal and log it with what a reconciler needs.

    Separate from `_refuse` because the two refuse different things and so must
    log different facts: that one refuses to OPEN a dispute and is keyed by
    (job, step), while this one refuses to PAY one and names the dispute, the
    job, the buyer and the amount — the four values somebody holding the ledger
    and a block explorer needs in order to decide whether money moved. The
    transaction hash joins them whenever there is one, because on this path the
    hash IS the evidence. Returned rather than raised for `_refuse`'s reason:
    the refusals are the substance of this module, and the call site should
    still read `raise`.

    `level` is WARNING for a refusal an adjudicator caused and asked for, and
    ERROR for one that leaves money in a state a human has to resolve. Nothing
    secret is logged and nothing secret is reachable from here: the payer is a
    public address, and the platform's signing key never enters this module.
    """
    logger.log(
        level,
        "refund refused: dispute=%s job=%s payer=%s amount=%s tx=%s reason=%s",
        dispute.id,
        dispute.job_id_hex,
        dispute.payer,
        "-" if amount_usdc is None else f"{amount_usdc:.7f}",
        tx_hash or "-",
        code,
    )
    return DisputeError(code, message, status_code)


def _recorded(written: DisputeRecord | None, dispute_id: str, status: DisputeStatus) -> DisputeRecord:
    """The record an UNCONDITIONAL `append_status` wrote.

    `append_status` answers with an optional because a CONDITIONAL append — one
    given an `expected_status` — can lose its compare-and-set. An append made
    without one cannot: it has no precondition to fail, so None from one means
    the store broke its own contract, not that this module lost a race it
    ought to have reasoned about. The two are kept apart deliberately, because
    treating a contract breach as a lost race is how a real one gets absorbed.

    Raised rather than narrowed away with an `assert`, on both counts that
    matter here. Every one of these calls is on the money path, where carrying
    on with the record the caller already held would answer somebody with a
    dispute the store does not hold. And `python -O` deletes an assert, which
    would leave the one form of this check that costs nothing in production as
    the one that is not there. Each call site already sits inside a handler
    that knows what its own failed write means, and this is what reaches it.
    """
    if written is None:
        raise RuntimeError(f"the dispute store refused an unconditional {status!r} append for dispute {dispute_id}")
    return written


async def _load_for_adjudication(dispute_id: str) -> DisputeRecord:
    """The dispute an adjudicator named, or `unknown_dispute` (404).

    Shared by `uphold` and `reject` so the two cannot answer an id that does
    not exist differently — a 404 from one and a 409 from the other would make
    the two routes disagree about the same fact. 404 discloses nothing here:
    the id is unguessable (`new_dispute_id`), and this route is adjudicator-only
    (D1) rather than something a stranger can probe.
    """
    record = await get_dispute_store().get_dispute(dispute_id)
    if record is None:
        logger.warning("adjudication refused: dispute=%s reason=unknown_dispute", dispute_id)
        raise DisputeError("unknown_dispute", "no dispute with that id", 404)
    return record


async def reject(dispute_id: str, *, note: str) -> DisputeRecord:
    """Adjudicate a dispute AGAINST the claim, from `open` and from nowhere else,
    and tell the buyer why.

    A rejection is terminal and it is the one outcome that must never become
    payable again: `store.claim_refund` only ever claims an `upheld` dispute,
    `uphold` refuses a `rejected` one outright, and `append_status("rejected")`
    drops the refund claim row — three independent places, because "the
    platform does not pay this one" is the kind of decision that must not
    depend on a single check holding.

    Every other status is refused rather than absorbed, including `rejected`
    itself. The alternative — answering a second rejection with the existing
    record, the way a duplicate `open_dispute` is answered — would quietly
    accept a second adjudicator overruling the first, and would also accept a
    rejection of a dispute that is mid-payout or already paid, which is the one
    thing an adjudicator most needs to be told they cannot do.

    That check is a READ, so the write it guards is made CONDITIONAL on it
    (`expected_status="open"`) rather than trusting it across the await that
    separates them. What lands in that gap is not hypothetical: an uphold
    claiming the dispute moves it to `crediting` and signs a transfer, and an
    unconditional append would then write `rejected` over a payment that is on
    the network AND drop the refund claim row — which is at once the mutex
    stopping a second transfer and the whole of the reconciliation queue for
    the first. Losing the compare-and-set means precisely that happened, so
    the rejection is refused, naming the status the store really holds.

    Deliberately NOT gated on `DISPUTE_REFUNDS_ENABLED` the way `uphold` is.
    That switch guards the platform's WALLET, and a rejection signs nothing and
    pays nothing; gating it would mean a deployment with the refund path off
    could not close a dispute at all, leaving buyers with claims nobody is
    allowed to answer. The route still refuses both under `require_adjudicator`
    (D1) — the switch is a money control here and an authorisation control
    there, and only one of those is this module's to make.

    `note` is REQUIRED, and it is written FOR THE BUYER. It is the explanation
    their receipt shows beside the word "rejected" (story 4.06), so it is
    written in words the buyer can read — never internal adjudication
    shorthand, and never anything about another dispute. It is mandatory
    because a rejection with no explanation is worse than no dispute system:
    the buyer's side of the argument is durable from the moment they raise it
    (`reason`, frozen there), an upheld dispute leaves an amount and a
    transaction hash behind, and a refusal that said nothing would hand the
    buyer the outcome they are most likely to contest with nothing in it to
    contest. A buyer told "no" without a reason learns only that complaining
    here is pointless.

    It is checked FIRST, before the dispute is even read: pure text handling
    is the cheapest check there is, and it is the only refusal here an
    adjudicator can fix and send again. A note that is empty AFTER cleaning —
    missing, blank, or nothing but control, format or filler characters
    (`clean_dispute_text`) — is refused as
    `rejection_reason_required` (422, the status the buyer's own missing
    `reason` carries) before anything is written, because storing it would
    print an empty explanation on the receipt.

    It is cleaned HERE and nowhere else, because the store keeps what it is
    given byte for byte on purpose: bounding this and stripping the control
    characters out of it is this module's job, exactly as it is for the
    buyer's `reason` and for the same reason — it is read back into an API
    response and rendered in front of a person, where an escape sequence or a
    NUL forges structure nobody wrote.

    Redefining it from the audit-only note story 4.03 introduced is safe
    because nothing has ever been rejected: rejecting requires the refund path
    — the adjudication route refuses both decisions while
    DISPUTE_REFUNDS_ENABLED is off — and that path has never been enabled in
    production. No note exists that was written for an auditor and would now
    be shown to a buyer.

    It is still DELIBERATELY NOT LOGGED. `open_dispute` sets that convention
    and this follows it: free text about one complaint belongs on the record,
    never in the operator's log viewer, where it is unbounded, useless for
    reconstructing an incident, and — for the buyer's `reason`, which arrives
    over a public route — written by somebody else. The line below says that
    an explanation was recorded and whom the decision concerns; the
    explanation itself is read from the record by whoever needs it.
    """
    # The buyer's reason's cleaner, for the buyer's reason's reasons: it is
    # read by a person, never a model (D-059, D-062). It reads a None as "",
    # so a caller that ignores the annotation is refused below with the right
    # code rather than with a TypeError the API would answer as a 500.
    cleaned = clean_dispute_text(note)
    if len(cleaned) > MAX_REASON_CHARS:
        # Refused, never cut: a rejection the buyer reads with its end missing
        # is a different rejection. The edge bounds the note at the same number,
        # so only an in-process caller gets here.
        logger.warning("adjudication refused: dispute=%s reason=rejection_reason_too_long", dispute_id)
        raise DisputeError(
            "rejection_reason_too_long",
            f"a rejection reason is at most {MAX_REASON_CHARS} characters",
            422,
        )
    if not cleaned:
        logger.warning("adjudication refused: dispute=%s reason=rejection_reason_required", dispute_id)
        raise DisputeError(
            "rejection_reason_required",
            "a rejection must tell the buyer why their dispute was not upheld",
            422,
        )

    dispute = await _load_for_adjudication(dispute_id)
    if await _is_v3_dispute(dispute):
        # A v3 rejection is `resolve(0)` with the same note: the operator is
        # paid on chain and the existing reject tooling keeps working.
        return await resolve(dispute_id, refund_bps=0, note=cleaned)
    if dispute.status != "open":
        raise _refuse_credit(
            dispute,
            "dispute_not_open",
            409,
            f"this dispute is {dispute.status}, and only an open dispute can be rejected",
            amount_usdc=dispute.creditable_usdc,
            tx_hash=dispute.refund_tx,
        )
    rejected = await get_dispute_store().append_status(dispute_id, "rejected", note=cleaned, expected_status="open")
    if rejected is None:
        # The dispute moved under the read above. Refused rather than retried:
        # a rejection is an adjudicator's decision about a dispute in a
        # particular state, and the state it was decided about is gone.
        current = await _load_for_adjudication(dispute_id)
        raise _refuse_credit(
            current,
            "dispute_not_open",
            409,
            f"this dispute is {current.status}, and only an open dispute can be rejected",
            amount_usdc=current.creditable_usdc,
            tx_hash=current.refund_tx,
        )
    # `noted=` is the presence of the explanation and never its text. It reads
    # `yes` on every rejection now that none can be recorded without one, and
    # stays in the line so it reads the same as every rejection logged before.
    logger.info(
        "dispute rejected: id=%s job=%s step=%s payer=%s noted=%s",
        rejected.id,
        rejected.job_id_hex,
        rejected.step_index,
        rejected.payer,
        "yes" if rejected.note else "no",
    )
    return rejected


async def _trace_on_workflow(dispute: DisputeRecord, level: TraceLevel, what: str, msg: str) -> None:
    """Best effort: show one line about a resolved dispute on the workflow it disputes.

    THE DURABLE RECORD OF A DISPUTE'S OUTCOME IS THE DISPUTE, NOT THIS LINE.
    `app/state.py` keeps the newest 200 tasks and drops each one's traces with
    it, while a dispute window is 24 hours wide — so by the time one is
    adjudicated the workflow it disputes has usually been evicted, and this is
    decoration on the ones a console still has on screen. Nothing reads it
    back, nothing reconciles against it, and every caller emits it after the
    store already holds what it reports, so it can never be the reason a paid
    dispute looks unpaid.

    Which is exactly why it is GUARDED on `state.tasks` rather than simply
    appended. `state.append_trace` is `traces.setdefault(task_id, []).append(line)`,
    and for an evicted task that does not merely write where nobody looks: it
    RECREATES a `traces` entry whose task is gone, and eviction only ever
    removes traces alongside a task still in `task_order`, so nothing will
    remove it again. A dispute resolved hours later would leak one list per
    line for the life of the process, invisibly. Present task only, and never
    `setdefault` on an absent one.

    `state` and `bus` directly, not `execution_svc._emit`: that helper is keyed
    on the run's `time.monotonic()` start, which died with the request that
    held it, so it could not be reused here even if the import were free. And
    it would not be free — the module holding the dispute RULES would come to
    depend on the module that RUNS workflows, in the one direction ADR 0002
    keeps clear, for the sake of four lines. `TraceLine` and the bus are the
    whole of what the two actually share, so those are the whole of what this
    imports.

    `what` names the line in the warning a failed trace leaves, and nowhere
    else.
    """
    task = state.tasks.get(dispute.task_id)
    if task is None:
        return
    # The same elapsed-since-the-run-started clock every other line on this
    # task carries, so a credit sorts where it happened rather than at 00.000.
    elapsed = max(time.time() - task.started_at, 0.0)
    seconds, millis = divmod(int(elapsed * 1000), 1000)
    line = TraceLine(t=f"{seconds:02d}.{millis:03d}", level=level, msg=msg)
    try:
        state.append_trace(dispute.task_id, line)
        await bus.publish(dispute.task_id, line)
    except Exception:
        # What this line reports is already on the dispute record by the time
        # it runs. Letting a cosmetic line raise out of `uphold` would answer a
        # successful payout with a 500 and invite the one retry this whole
        # path exists to make safe, so it is logged and swallowed instead.
        logger.warning("could not trace the %s for dispute %s on task %s", what, dispute.id, dispute.task_id)


async def _note_credit_on_workflow(dispute: DisputeRecord, amount_usdc: float, tx_hash: str | None) -> None:
    """Show a landed credit on the workflow it came out of (`_trace_on_workflow`).

    `cost` because a refund is money, and the wording is the SOW §3.8 standard
    rather than a turn of phrase: the platform FUNDS this credit out of its own
    wallet, and the disputed agent keeps what it was paid. This is the only
    message about a refund the buyer ever sees, so it is the one that has to
    say so.
    """
    await _trace_on_workflow(
        dispute,
        "cost",
        "credit",
        f"dispute {dispute.id} upheld — step {dispute.step_index} credited "
        f"{money.format_amount(money.to_stroops(amount_usdc))} {money.asset_code()} "
        f"to the buyer, funded by the platform, not clawed back from agent {dispute.agent_id}"
        + (f" · tx {tx_hash}" if tx_hash else ""),
    )


async def _note_rating_on_workflow(dispute: DisputeRecord, outcome: dispute_rating.RatingOutcome) -> None:
    """Show a landed dispute rating on the workflow it disputes (`_trace_on_workflow`).

    `proof`, the level the settler's own ratings trace at, because this is the
    same kind of evidence: a transaction on the ReputationLedger. It states the
    consequence in plain words — the score, and that an upheld dispute earned
    it — because the credit line before it has just told the buyer the agent
    kept its money, and this is the line that says what the agent lost instead.
    The derived job id is named beside the hash so a reviewer can find the
    rating on Stellar Expert by either.
    """
    await _trace_on_workflow(
        dispute,
        "proof",
        "rating",
        f"reputation → agent {dispute.agent_id} rated {outcome.rating}/100 for upheld dispute {dispute.id}"
        f" on step {dispute.step_index} · dispute job {outcome.job_id_hex} · tx {outcome.tx_hash}",
    )


# ── the dispute rating: the reputation consequence (story 4.04) ─
#
# Everything below runs only once the buyer has been paid, and nothing in it
# may undo that (D3): no call on this path reaches `claim_refund`,
# `release_refund_claim` or `credit_refund`. A rating that fails is a
# consequence that has not landed YET, never a refund to reverse — and unlike
# the refund it can always be retried, because the ledger's replay guard on the
# derived id refuses a second landing, which is the whole of the idempotency
# the refund path needed a durable mutex to buy.


def _derived_id_hex(dispute: DisputeRecord) -> str:
    """The derived job id this dispute is rated under, for a log line only.

    Recomputed for the lines that have no `RatingOutcome` to read it from — an
    attempt that raised, and one never made — and never allowed to raise
    itself, because the derivation's own refusal may be the very failure the
    line reports.
    """
    try:
        return dispute_rating.dispute_job_id(bytes.fromhex(dispute.job_id_hex), dispute.step_index).hex()
    except ValueError:
        return "underivable"


def _log_rating(
    level: int,
    event: str,
    dispute: DisputeRecord,
    derived_hex: str,
    tx_hash: str | None,
    *,
    outcome: dispute_rating.RatingOutcome | None = None,
    exc_info: bool = False,
) -> None:
    """One line per rating outcome, carrying every id a reconciliation needs.

    The outcome the ledger's answer was filed as (`-` when no attempt drew
    one), the dispute, the sealed job it disputes, the DERIVED id the rating
    lives under on-chain, the agent it rates, the payer it was written for,
    and what that payer was CREDITED and by which refund transaction: with
    those, whoever holds a block explorer can find the rating or prove it is
    absent, and square it with the money that moved, from this line alone
    (D-075). The hash joins them whenever there is one, and the reason
    whenever a FAILED carries one. Nothing secret — all of it is public, and
    the scorer's key never enters this module.
    """
    credited = "-" if dispute.credited_usdc is None else f"{dispute.credited_usdc:.7f}"
    logger.log(
        level,
        "dispute rating %s: outcome=%s dispute=%s job=%s derived=%s agent=%s payer=%s credited_usdc=%s"
        " refund_tx=%s tx=%s reason=%s",
        event,
        outcome.status if outcome is not None else "-",
        dispute.id,
        dispute.job_id_hex,
        derived_hex,
        dispute.agent_id,
        dispute.payer,
        credited,
        dispute.refund_tx or "-",
        tx_hash or "-",
        (outcome.reason if outcome is not None else None) or "-",
        exc_info=exc_info,
    )


def _tell_observer(observer: RatingObserver, dispute: DisputeRecord, outcome: dispute_rating.RatingOutcome) -> None:
    """Hand the ledger's answer to an observer that asked for it, and survive it.

    By the time there is an answer the credit has landed, and this module's
    rule after that point is that nothing is raised — a paid dispute must never
    read as a failed one. A caller's observer is the caller's code, so a fault
    in it is logged against the dispute and goes no further.
    """
    try:
        observer(outcome)
    except Exception:
        logger.exception(
            "dispute rating observer raised; the rating stands as the ledger answered it: dispute=%s status=%s"
            " job=%s agent=%s credited_usdc=%s tx=%s",
            dispute.id,
            outcome.status,
            dispute.job_id_hex,
            dispute.agent_id,
            "-" if dispute.credited_usdc is None else f"{dispute.credited_usdc:.7f}",
            outcome.tx_hash or "-",
        )


async def _rate_credited(
    credited: DisputeRecord,
    settlement: SettlementRecord,
    *,
    on_rating: RatingObserver | None = None,
) -> DisputeRecord:
    """Write the rating an upheld dispute earns, and answer with the dispute.

    Only ever called with a dispute that is already `credited`: straight after
    its credit lands, and again on every later `uphold` of it. The five
    answers the ledger can give, and what each one means for THIS dispute:

      - **SUCCESS** — it landed. The hash is recorded as `rating_tx` with
        `rating_confirmed` True, the agent's cached score is invalidated so
        routing sees the rating now rather than one read TTL from now, and the
        workflow is told.
      - **REPLAY, with a `rating_tx` on record** — an earlier attempt of ours
        landed, so this is done: the hash on record is kept and the cache is
        invalidated, because a rating that timed out may have landed since.
        The replay is the ledger vouching for that hash, so a record that did
        not yet say so gets `rating_confirmed` True — the one move from
        unconfirmed to confirmed a rating makes — and one that already does
        is answered unchanged.
      - **REPLAY, with none** — a COLLISION (D4): the ledger holds a rating
        under this dispute's derived id that this dispute has no record of
        writing. Loud, and never read as resolved.
      - **TIMEOUT** — submitted and unconfirmed: it may still land. The
        in-flight hash is recorded at once, so the evidence exists the moment
        the rating does, with `rating_confirmed` False, so a receipt holding
        that hash does not claim a consequence nobody has seen land. The next
        `uphold` settles it — REPLAY if it landed, a fresh SUCCESS that
        replaces the hash if it never did. UNLESS this dispute's rating is
        already confirmed, in which case nothing is recorded at all and the
        hash is logged: see `_apply_rating`.
      - **FAILED** — nothing landed and nothing is recorded; retryable.

    A rating that cannot even be FORMED — `submit_dispute_rating` raises for a
    settlement with no such step or a job id that will not derive — is none of
    those, and is logged as the records problem it is. Nor is one this
    deployment is not configured to write (`rating_writer.config_gap`), which
    is never submitted at all.

    THE CALLER LEARNS WHETHER THE RATING LANDED FROM THE RECORD, never from an
    exception, and this never raises — short of a cancellation — once it has
    been handed a paid dispute:

      - `credited` WITH a `rating_tx`: the rating was submitted under the
        derived id — and landed when `rating_confirmed` is True, or, after a
        TIMEOUT, may still when it is False;
      - `credited` WITHOUT one: the buyer is paid and the reputation
        consequence is NOT on-chain — a FAILED rating, a collision, a
        deployment not configured to rate, or one that could not be formed or
        recorded. That dispute is not fully resolved, and upholding it again
        retries the rating alone.

    Not an exception, because by now the money has moved: a 5xx would tell
    the caller the adjudication failed when the buyer has in fact been paid.
    Not a second return type either, because it would be a second answer that
    the record contradicts the moment a response is lost — the record is what
    `GET /api/disputes/{id}` serves, what `DisputeResponse` already exposes
    (`status`, `rating_tx`), and what the operator script reads after every
    run. Durable, and one answer. What distinguishes a collision from a
    failure is what an OPERATOR does next, not the caller, so it is the ERROR
    line that names which one it was.
    """
    gap = rating_writer.config_gap()
    if gap is not None:
        # The presence-only gate the settler's own ratings pass
        # (`execution_svc._submit_ratings`). Without it a deployment that
        # cannot sign a rating still submits and is refused before the send —
        # a FAILED on every uphold, whose reason names the symptom rather
        # than the setting behind it. So nothing is submitted and the line
        # names the setting. ERROR per dispute rather than the settler's
        # hourly note: an upheld dispute whose agent is never rated breaks the
        # disclosed model's one promise about the agent — that its
        # consequence is reputational — and each one needs finding.
        _log_rating(
            logging.ERROR,
            f"not submitted — {gap.problem}; the credit stands and the agent is NOT rated until it is set"
            " and the dispute is upheld again",
            credited,
            _derived_id_hex(credited),
            None,
        )
        return credited
    try:
        outcome = await dispute_rating.submit_dispute_rating(credited, settlement)
    except Exception:
        # `submit_dispute_rating` turns every answer the CHAIN can give into
        # an outcome — a submit that raised included: FAILED when the client
        # says nothing was sent, TIMEOUT when it may have been — and
        # raises only when the rating cannot be formed from this dispute's
        # records. Those changed under a paid dispute, and no retry mends
        # that, so this says so rather than inviting one. Answered with the
        # record, not re-raised: the credit has landed.
        _log_rating(
            logging.ERROR,
            "could not be formed — the credit stands and no rating is recorded; a retry will not mend this,"
            " the dispute's records need a human",
            credited,
            _derived_id_hex(credited),
            None,
            exc_info=True,
        )
        return credited
    if on_rating is not None:
        _tell_observer(on_rating, credited, outcome)
    try:
        return await _apply_rating(credited, outcome)
    except Exception:
        # In practice only a store write can get here: the one after a
        # SUCCESS or a TIMEOUT, or the confirmation after a REPLAY.
        if outcome.status == "REPLAY":
            # The hash is already on record and only its confirmation was
            # lost, so there is nothing to record by hand: the next uphold is
            # refused as a replay again and writes the confirmation then.
            _log_rating(
                logging.ERROR,
                "was confirmed on-chain but the confirmation could not be recorded on the dispute — its"
                " rating_tx stands; uphold again to record it",
                credited,
                outcome.job_id_hex,
                credited.rating_tx,
                exc_info=True,
                outcome=outcome,
            )
            return credited
        # After a SUCCESS or a TIMEOUT the answer and its hash are already in
        # the log. The dispute is answered as the store last held it: paid,
        # and not shown as rated — which a later REPLAY will then report as a
        # collision, so this line is where that one is explained.
        # The write is spelled out for the collision line's reason — an operator
        # writes what the line says, and an omitted keyword means "leave it as
        # recorded" — and its flag follows the outcome rather than being fixed:
        # a SUCCESS has been vouched for by the ledger and a TIMEOUT has not,
        # so the hash goes on record either way but only one of them may be
        # shown to the buyer as a consequence that landed.
        _log_rating(
            logging.ERROR,
            f"was {outcome.status} but could not be recorded on the dispute — record it by hand with"
            " append_status(dispute_id, 'credited', rating_tx=<the tx above>,"
            f" rating_confirmed={outcome.status == 'SUCCESS'})",
            credited,
            outcome.job_id_hex,
            outcome.tx_hash,
            exc_info=True,
            outcome=outcome,
        )
        return credited


async def _apply_rating(credited: DisputeRecord, outcome: dispute_rating.RatingOutcome) -> DisputeRecord:
    """What one rating outcome means for this dispute — `_rate_credited`'s five.

    Keyed off `credited`'s own `rating_tx` and `rating_confirmed` — the record
    as `uphold` read it — never re-read from the store, so a REPLAY is judged
    against what this dispute had recorded before the attempt that drew it.
    """
    store = get_dispute_store()
    derived = outcome.job_id_hex

    if outcome.status == "SUCCESS":
        # Logged and the cache dropped BEFORE the record is written: the
        # rating is on-chain whatever happens to the store next, so the hash
        # must be in the log and the score fresh even if the write fails.
        _log_rating(logging.INFO, f"landed ({outcome.rating}/100)", credited, derived, outcome.tx_hash, outcome=outcome)
        reputation_svc.invalidate_rep(credited.agent_id)
        rated = _recorded(
            await store.append_status(credited.id, "credited", rating_tx=outcome.tx_hash, rating_confirmed=True),
            credited.id,
            "credited",
        )
        await _note_rating_on_workflow(rated, outcome)
        return rated

    if outcome.status == "REPLAY":
        if credited.rating_tx:
            reputation_svc.invalidate_rep(credited.agent_id)
            _log_rating(logging.INFO, "already on-chain — kept", credited, derived, credited.rating_tx, outcome=outcome)
            if credited.rating_confirmed:
                # Already confirmed: a second row would say nothing new and
                # would move `updated_at` for a dispute nothing happened to.
                return credited
            # A timeout that landed after its poll gave up, or a rating recorded
            # before 4.06 kept whether it landed: either way the ledger has now
            # vouched for the hash on record, and only now may the receipt say
            # the agent was rated.
            return _recorded(
                await store.append_status(credited.id, "credited", rating_confirmed=True), credited.id, "credited"
            )
        # `rating_confirmed=True` is spelled out and not left implied, because
        # an operator following this line writes exactly what it says and
        # `append_status` reads a missing keyword as "leave it as recorded".
        # Without the flag the hash lands on a dispute whose `rating_confirmed`
        # stays null, and the buyer's receipt shows the agent's consequence as
        # still in flight for good — while the operator has just read the
        # rating ON THE LEDGER, which is the very evidence that confirms it.
        # `docs/disputes.md` and `scripts/uphold_dispute.py` print the same
        # write, word for word, so all three agree on what closes this.
        _log_rating(
            logging.ERROR,
            "COLLISION — the ledger already holds a rating under this dispute's derived id and this"
            " dispute records none, so its reputation consequence did NOT land; the credit stands."
            " Look the derived id up on-chain: if it is this dispute's own unrecorded attempt (a"
            " timeout with no hash, or a record write that failed), record it with"
            " append_status(dispute_id, 'credited', rating_tx=<hash>, rating_confirmed=True)",
            credited,
            derived,
            None,
            outcome=outcome,
        )
        return credited

    if outcome.status == "TIMEOUT":
        if credited.rating_confirmed:
            # The ledger has ALREADY vouched for this dispute's rating, and a
            # confirmation is monotonic in the store — once TRUE it stays TRUE,
            # whatever a later transition says. So recording this hash would
            # leave `rating_confirmed` True beside a transaction nobody has
            # seen land, and the receipt would render a tick against a rating
            # that never happened: the premature success 4.06 exists to make
            # impossible, produced by the two halves of one write moving
            # apart. They move together here by not moving at all.
            #
            # Nothing is lost by declining. The ledger's replay guard makes a
            # second landing under this derived id impossible, so a submission
            # made after a confirmed one could only ever have been refused —
            # it is evidence of nothing, and the rating it would replace is
            # settled. WARNING rather than ERROR for that reason: the hash is
            # in the log for anyone reconciling a submission they can see, and
            # the dispute itself needs no one.
            _log_rating(
                logging.WARNING,
                "unconfirmed and NOT recorded — this dispute's rating is already confirmed on-chain, and a"
                " hash that has not landed must never replace the one that did",
                credited,
                derived,
                outcome.tx_hash,
                outcome=outcome,
            )
            return credited
        # Logged before it is recorded, for the reason SUCCESS is.
        _log_rating(
            logging.ERROR,
            "unconfirmed — it may still land; uphold again to settle it",
            credited,
            derived,
            outcome.tx_hash,
            outcome=outcome,
        )
        if outcome.tx_hash:
            # Evidence, and explicitly NOT confirmation: the hash is the
            # rating's the moment it lands, but until the ledger vouches for it
            # the receipt must not say the agent was rated.
            return _recorded(
                await store.append_status(credited.id, "credited", rating_tx=outcome.tx_hash, rating_confirmed=False),
                credited.id,
                "credited",
            )
        return credited

    # FAILED — and, deliberately, anything else: for a rating the safe
    # default is "not landed, retry", because the replay guard makes a retry
    # that double-rates impossible. Any hash an earlier TIMEOUT left on the
    # record stays, since this attempt says nothing about that one.
    _log_rating(
        logging.ERROR,
        f"failed ({outcome.status}) — nothing landed and nothing is in flight; fix what reason= names, then uphold"
        " again to retry",
        credited,
        derived,
        outcome.tx_hash,
        outcome=outcome,
    )
    return credited


async def _retry_rating(credited: DisputeRecord, *, on_rating: RatingObserver | None = None) -> DisputeRecord:
    """Re-attempt the rating of a dispute already `credited` — THE RATING ONLY.

    The repeat-uphold half of D3: it reads the settlement the rating is
    weighted from and hands over to `_rate_credited`, and it goes nowhere near
    the claim or the transfer. `tests/test_adjudication.py` booby-traps both
    to hold it to that.

    A settlement that is no longer on record leaves no step price to weight a
    rating with, so nothing is submitted. ERROR when that leaves the dispute
    with no rating on record — the consequence has not landed and cannot be
    retried from here — and WARNING when one is on record already, because
    all that is skipped then is the re-check.
    """
    settlement = await get_dispute_store().get_settlement(credited.job_id_hex)
    if settlement is None:
        _log_rating(
            logging.WARNING if credited.rating_tx else logging.ERROR,
            "not re-attempted — the settlement that weights it is no longer on record",
            credited,
            _derived_id_hex(credited),
            credited.rating_tx,
        )
        return credited
    return await _rate_credited(credited, settlement, on_rating=on_rating)


async def _already_adjudicated(dispute: DisputeRecord, *, on_rating: RatingObserver | None) -> DisputeRecord | None:
    """`uphold`'s steps 2–4: the answer a dispute already has, or None when it
    is still waiting for one.

    Lifted out of `uphold` because `uphold` has to ask this TWICE — once off
    its first read, and again when the `open → upheld` compare-and-set loses,
    because losing it means some other caller has already given this dispute
    one of these three answers. Asked from one place, so the two askings can
    never answer the same record differently.

      - `credited` — not a refusal: the adjudicator asked for this dispute to
        be credited and it is, so they are answered with the credit — same
        record, same refund hash, NO second transfer. What is retried is the
        RATING and only the rating (D3), on every repeat: one that already
        landed is refused as a replay at simulation, costing nothing on-chain,
        and one that never did is written now.
      - `crediting` — a transfer is on the network and nobody knows whether it
        landed. Never pay: the only ways out are the network confirming it or
        a human reconciling it, and a second transfer is neither.
      - `rejected` — adjudicated against the claim, and terminal.

    `open` and `upheld` answer None, because both still have a payment ahead
    of them and neither is this function's to make.
    """
    if dispute.status == "credited":
        logger.info(
            "dispute %s is already credited — tx %s, no transfer signed; re-attempting its rating only",
            dispute.id,
            dispute.refund_tx,
        )
        return await _retry_rating(dispute, on_rating=on_rating)

    if dispute.status == "crediting":
        raise _refuse_credit(
            dispute,
            "refund_in_flight",
            409,
            "a credit for this dispute is already on the network and its outcome is unknown —"
            " it must be reconciled by hand, never retried",
            amount_usdc=dispute.creditable_usdc,
            tx_hash=dispute.refund_tx,
            level=logging.ERROR,
        )

    if dispute.status == "rejected":
        raise _refuse_credit(
            dispute,
            "dispute_rejected",
            409,
            "this dispute was rejected, so it can never be credited",
            amount_usdc=dispute.creditable_usdc,
        )

    return None


def _credited_elsewhere(claimed: DisputeRecord, disputes: tuple[DisputeRecord, ...]) -> tuple[float, ...]:
    """What the job's OTHER disputes have been paid, or may yet be.

    The settled total bounds a workflow's credits together (D4), so each
    credit is bounded by what the others have left of it. A `credited`
    dispute counts what it moved (its promise, for one recorded before 4.06
    kept the amount); a `crediting` one counts its promise, because its
    transfer may still land and can move no more than that. Read AFTER this
    dispute's claim is taken, so of two credits of one job racing each other
    the second always sees the first — as `crediting` at the least.
    """
    return tuple(
        (d.credited_usdc if d.status == "credited" and d.credited_usdc is not None else d.creditable_usdc)
        for d in disputes
        if d.id != claimed.id and d.job_id_hex == claimed.job_id_hex and d.status in ("credited", "crediting")
    )


async def _hand_back(
    claimed: DisputeRecord, why: str, *, failed_tx: str | None = None, failed_usdc: float | None = None
) -> bool:
    """Release the refund claim on a path where NOTHING WAS PAID; never raises.

    Only for the paths that know that: a refusal before anything was signed,
    or a transfer the ledger answered FAILED. Never after a TIMEOUT (D3).

    Best effort, because the caller is already on its way out with a better
    answer than a store error — the refusal, or the exception that brought it
    here. A release that fails leaves the dispute `crediting` with its claim
    held, which is safe (nothing can pay it twice) but looks exactly like a
    transfer still on the network. So it is logged at ERROR as the opposite,
    and when the ledger's FAILED answer came with a hash that hash is written
    onto the dispute itself: positive evidence, on the record rather than in
    a log line, that the transfer it names moved nothing — beside the amount
    it was for (`failed_usdc`), so the reconcile sweep that later reads the
    same FAILED off the chain can check it is the transfer on record.

    Returns whether the claim was handed back.
    """
    store = get_dispute_store()
    try:
        await store.release_refund_claim(claimed.id)
        return True
    except Exception:
        logger.exception(
            "dispute %s: NOTHING WAS PAID (%s) but the refund claim could NOT be released — it stays crediting;"
            " release it by hand (job %s, payer %s, failed tx %s)",
            claimed.id,
            why,
            claimed.job_id_hex,
            claimed.payer,
            failed_tx or "-",
        )
    if failed_tx is not None:
        try:
            await store.append_status(
                claimed.id,
                "crediting",
                refund_tx=failed_tx,
                inflight_usdc=failed_usdc,
                expected_status="crediting",
            )
        except Exception:
            logger.exception(
                "dispute %s: the FAILED refund tx %s could not be recorded either — it is in this line only",
                claimed.id,
                failed_tx,
            )
    return False


async def _record_credit(
    store: DisputeStore, dispute_id: str, claimed: DisputeRecord, outcome: refund_svc.RefundOutcome
) -> DisputeRecord:
    """Record a credit that LANDED as `credited`, with the hash and what it moved.

    Recorded even over a dispute that moved mid-flight, because the money has
    moved. A record that cannot be written at all is logged at ERROR and
    raised: the claim stays held and the dispute stays `crediting`.
    """
    try:
        # Conditional on `crediting`, the status this outcome was decided
        # from: while the claim is held nothing else may move the dispute.
        written = await store.append_status(
            dispute_id,
            "credited",
            refund_tx=outcome.tx_hash,
            credited_usdc=outcome.amount_usdc,
            expected_status="crediting",
        )
        if written is None:
            # Something moved it mid-flight — only an operator can, by
            # releasing or editing a dispute whose transfer was out, which
            # docs/disputes.md warns against — and a second uphold may
            # already have paid it. The money HAS moved, so it is recorded
            # anyway: a record that hid a landed credit would invite a
            # third. CRITICAL, because this is the one line that says a
            # buyer may have been paid twice.
            moved = await store.get_dispute(dispute_id)
            logger.critical(
                "dispute %s: %.7f USDC LANDED as tx %s on a dispute no longer in crediting (now %s, refund tx"
                " %s) — an operator intervened mid-flight; POSSIBLE DOUBLE PAYMENT, reconcile by hand; the"
                " landed credit is recorded (job %s, payer %s)",
                dispute_id,
                outcome.amount_usdc,
                outcome.tx_hash,
                moved.status if moved else "missing",
                moved.refund_tx if moved else "-",
                claimed.job_id_hex,
                claimed.payer,
            )
            written = await store.append_status(
                dispute_id, "credited", refund_tx=outcome.tx_hash, credited_usdc=outcome.amount_usdc
            )
        return _recorded(written, dispute_id, "credited")
    except Exception:
        # The money has MOVED and nothing else would say so where anyone
        # would see it: `credit_refund`'s SUCCESS line is INFO, and an
        # exception let out from here reaches the caller as a bare 500
        # carrying no dispute, job, payer, amount or hash at all. Logged
        # before it is re-raised, because re-raising is still right: the
        # claim stays held and the dispute stays `crediting`, which is
        # exactly what a credit that landed and could not be recorded is.
        logger.exception(
            "dispute %s: %.7f USDC LANDED as tx %s and the credit could NOT be recorded — the dispute"
            " stays crediting with its claim held; record it by hand (job %s, payer %s)",
            dispute_id,
            outcome.amount_usdc,
            outcome.tx_hash,
            claimed.job_id_hex,
            claimed.payer,
        )
        raise


async def _record_in_flight(
    store: DisputeStore, dispute_id: str, claimed: DisputeRecord, outcome: refund_svc.RefundOutcome
) -> None:
    """Record an UNCONFIRMED transfer's hash and amount on the dispute it was for.

    The claim stays held and the dispute stays `crediting` whatever happens
    here, so a write that fails costs only the record of the hash: it is
    logged at ERROR in its place, never raised.
    """
    try:
        # Conditional on `crediting`, as the credited write is. Losing it
        # means somebody moved the dispute while the transfer was out; that
        # record is theirs and is not overwritten, and this line is what says
        # a transfer that may still land was sent against it.
        if (
            await store.append_status(
                dispute_id,
                "crediting",
                refund_tx=outcome.tx_hash,
                inflight_usdc=outcome.amount_usdc,
                expected_status="crediting",
            )
            is None
        ):
            moved = await store.get_dispute(dispute_id)
            logger.critical(
                "dispute %s: refund tx %s is UNCONFIRMED and MAY STILL LAND, but the dispute is no longer in"
                " crediting (now %s) — an operator intervened mid-flight; it was NOT overwritten, and a"
                " second credit may follow — reconcile by hand (job %s, payer %s, %.7f USDC)",
                dispute_id,
                outcome.tx_hash,
                moved.status if moved else "missing",
                claimed.job_id_hex,
                claimed.payer,
                outcome.amount_usdc,
            )
    except Exception:
        # Only the HASH was lost. `claim_refund` already moved this dispute to
        # `crediting` and the claim is still held, so both of the things that
        # stop a second transfer are in place whatever happened here. The
        # refusal below is therefore still the right answer and still carries
        # the hash, and raising instead would answer a 500 that says strictly
        # less than the 504 does. So this logs what the record will not say,
        # and the caller is answered properly.
        logger.exception(
            "dispute %s: the in-flight refund hash %s could NOT be recorded — the dispute is crediting with its"
            " claim held, and the hash is in this line only (job %s, payer %s, %.7f USDC)",
            dispute_id,
            outcome.tx_hash,
            claimed.job_id_hex,
            claimed.payer,
            outcome.amount_usdc,
        )


async def _price_claim(store: DisputeStore, claimed: DisputeRecord) -> tuple[SettlementRecord, float]:
    """The settlement a claimed dispute is paid against and the amount to pay, or the claim handed back.

    Every way out of here without an answer — a refusal, a missing
    settlement, any exception at all — releases the claim, because nothing
    has been signed yet.
    """
    # From the claim to the transfer NOTHING HAS BEEN SIGNED, so whatever goes
    # wrong in between — the store dropping out mid-read, a cancellation, a
    # bug — hands the claim back. Left held, it parks the dispute in
    # `crediting` with no hash: exactly what a transfer still on the network
    # looks like, so every later uphold refuses and only a human can pay the
    # buyer, for money that never moved. The guard ends where `credit_refund`
    # begins; past that line a transfer MAY have been sent and nothing may
    # ever be released on a guess.
    try:
        settlement = await store.get_settlement(claimed.job_id_hex)
        amount_usdc = (
            0.0
            if settlement is None
            else refund_svc.creditable_for(
                settlement,
                claimed,
                settings.dispute_credited_fraction,
                credited_elsewhere_usdc=_credited_elsewhere(
                    claimed, await store.list_disputes_for_task(claimed.task_id)
                ),
            )
        )
    except refund_svc.RefundRefused as refused:
        await _hand_back(claimed, refused.code)
        raise _refuse_credit(claimed, refused.code, 409, refused.message) from None
    except BaseException:
        await _hand_back(claimed, "the uphold failed before anything was signed")
        raise
    if settlement is None:
        # The amount is bounded by what the settlement says actually moved
        # (D4), so without the settlement there is no number that is safe to
        # pay. ERROR, not WARNING: a buyer with an upheld dispute and no
        # settlement to price it from can only be paid by a human, and the
        # claim is handed back so that a human still can.
        await _hand_back(claimed, "settlement_missing")
        raise _refuse_credit(
            claimed,
            "settlement_missing",
            409,
            "the settlement this dispute was judged against is no longer on record,"
            " so the credit cannot be bounded by what was actually charged",
            amount_usdc=claimed.creditable_usdc,
            level=logging.ERROR,
        )
    return settlement, amount_usdc


async def _after_a_lost_uphold(dispute_id: str, *, on_rating: RatingObserver | None) -> DisputeRecord:
    """The answer when the `open → upheld` compare-and-set lost: the one the dispute now has, or a refusal."""
    # The record moved under the read this decision was made on, so
    # nothing may be decided from it: it is read again and asked the
    # same three questions. A dispute that is merely `upheld` by now
    # has another adjudication running on it this instant — one that
    # is about to claim — and this caller refuses rather than racing
    # it, because the claim is the last gate and nothing should arrive
    # at it holding a record it already knows is stale.
    current = await _load_for_adjudication(dispute_id)
    settled = await _already_adjudicated(current, on_rating=on_rating)
    if settled is not None:
        return settled
    raise _refuse_credit(
        current,
        "adjudication_in_progress",
        409,
        "another adjudication of this dispute is already running and may be paying it —"
        " nothing was signed here; read the dispute back before deciding again",
        amount_usdc=current.creditable_usdc,
        tx_hash=current.refund_tx,
    )


async def uphold(dispute_id: str, *, on_rating: RatingObserver | None = None) -> DisputeRecord:
    """Adjudicate a dispute in the BUYER's favour, pay the credit, and rate the agent.

    THE ORDER BELOW IS THE STORY. Each step exists to close one way of paying a
    buyer twice, or of leaving one who is owed unable ever to be paid, so none
    of them may be reordered for tidiness:

      0. **The master switch** — `DISPUTE_REFUNDS_ENABLED` is checked before
         the store is even read, so the answer cannot depend on anything a
         dispute happens to say (`refunds_disabled`, 503). It is enforced HERE
         as well as in the route's `require_adjudicator` (D1) because the route
         is one of two doors: an operator script that imports this service
         credits a buyer without passing through FastAPI at all, and a switch
         that only one door honours is not a switch.
      1. **Load it** — an id nobody issued is `unknown_dispute` (404).
      2. **Already `credited`** — sign NO transfer: the refund is answered
         with the `refund_tx` it already carries. This is the retry acceptance
         criterion, and it sits ABOVE the claim on purpose: an adjudicator who
         double-clicks, a proxy that retries a 502, a queue that redelivers —
         all of them arrive here and none of them may depend on `claim_refund`
         to be told no. (The claim would also say no, because a credited
         dispute is not `upheld`. Two independent answers to "has this already
         been paid" is the point, not redundancy to trim.) What IS retried,
         every time, is the RATING and only the rating (step 10, D3) — safe
         because the ledger's replay guard makes a second landing impossible.
      3. **`crediting`** — a transfer for this dispute is ON THE NETWORK and
         nobody knows whether it landed (D3). Refuse with `refund_in_flight`
         and never pay: the only two ways out are the network confirming it or
         a human reconciling it, and a second transfer is neither.
      4. **`rejected`** — adjudicated against the claim, and terminal
         (`dispute_rejected`). A rejected dispute is never payable.
      5. **Configured to pay** — the presence-only gate on the settler's key
         and the asset SAC (`refund_svc.config_gap`), the twin of the one
         `_rate_credited` applies to the rating. It sits ABOVE the claim
         because a deployment that cannot sign must claim nothing: the key is
         read inside the transfer, where it raises before any submission, and
         a raise out of a transfer cannot be told from one that may have
         landed — so without this the claim is taken, the dispute parks in
         `crediting`, and only a database edit ever frees it
         (`refunds_not_configured`, 503).
      6. **`open` → `upheld`** — the adjudication itself, recorded BEFORE the
         claim because `claim_refund` only ever claims an `upheld` dispute.
         An `upheld` one skips straight to the claim, which is what makes a
         dispute left upheld by a FAILED transfer payable again. The write is
         a COMPARE-AND-SET on `open`, never a plain append, because steps 2–4
         read the dispute an await earlier: a caller holding a stale `open`
         read would otherwise RESURRECT a dispute that had since been claimed,
         credited and closed, and step 7 would then legitimately hand it the
         mutex and sign a second transfer for the same claim. Losing the set
         means the record moved, so it is read again and asked steps 2–4
         again; a dispute merely `upheld` by then has another adjudication
         running on it right now, and this one refuses
         (`adjudication_in_progress`, 409) rather than racing it to the claim.
      7. **Claim it** (D2) — the lock, taken before anything is signed and
         never a read-then-write. `None` means somebody else holds it, so the
         current record is returned rather than a second transfer signed.
      8. **Compute and cap the amount** (D4, D5) — `refund_svc` bounds it by
         what actually settled and refuses above the ceiling. Every
         `RefundRefused` is raised BEFORE the settler's key is touched, from
         either call, so the claim is RELEASED — nothing was signed and the
         buyer may still be owed — and the refusal is re-raised as a
         `DisputeError` in this module's vocabulary.
      9. **Transfer**, and treat its three answers as three different facts:
         SUCCESS records `credited` with the hash; FAILED definitively moved
         nothing, so the claim is released and the dispute is left `upheld` and
         payable; TIMEOUT **keeps the claim**, leaves the dispute `crediting`
         with the in-flight hash recorded, logs ERROR and refuses. Never a
         retry, never a release (D3).
     10. **Rate the agent** (story 4.04) — only after the credit has landed
         AND been recorded, so no rating ever exists for a dispute the buyer
         was not paid for. See `_rate_credited` for its five outcomes. A
         rating that does not land NEVER reverses or re-touches the refund:
         the dispute stays `credited` and its `rating_tx` stays empty.

    The return value is the dispute as the store holds it, and it is also how
    a caller learns whether the reputation consequence landed: `credited` with
    a `rating_tx` and `rating_confirmed` True has been rated; with
    `rating_confirmed` False the rating timed out and may yet land, and the
    next uphold settles which; and `credited` WITHOUT a `rating_tx` is paid but
    NOT fully resolved — uphold it again to retry the rating alone. A rating
    failure is never raised: by then the buyer has been paid, and an exception
    would say otherwise.

    The one window that remains is between a SUCCESS and the `append_status`
    that records it: if the store is unreachable at that instant the money has
    moved and the dispute stays `crediting` with its claim held. That is the
    safe side of the trade — the claim blocks a second payment — and the
    failure is logged HERE at ERROR with the dispute, the job, the payer, the
    amount and the hash, which is everything a reconciliation starts from.
    `refund_svc` logs the landed credit too, but at INFO, which is not a level
    anyone is watching: a credit that landed and could not be recorded is the
    highest-stakes line this service writes, so it writes its own.

    `on_rating`, when given, is handed the ledger's answer to the rating the
    moment there is one — at most once per call, and never when no rating was
    submitted. It exists for the operator tool, which must tell a human whether
    the reputation consequence actually landed, and the record cannot say that
    on its own. The HTTP route passes nothing, so what it answers stays exactly
    what a later `GET` of the dispute will answer.
    """
    if not settings.dispute_refunds_enabled:
        # Fails closed, and first: nothing below this line may run on a
        # deployment whose operator has not switched the refund path on, and
        # that must hold however the service was reached.
        logger.warning("adjudication refused: dispute=%s reason=refunds_disabled", dispute_id)
        raise DisputeError(
            "refunds_disabled",
            "dispute refunds are switched off on this deployment",
            503,
        )

    store = get_dispute_store()
    dispute = await _load_for_adjudication(dispute_id)
    if await _is_v3_dispute(dispute):
        # v3 refunds come out of the hold, on chain, by the arbiter: never a
        # platform credit (S2-30). The v2 path below is unchanged.
        raise DisputeError("use_resolve", "this dispute is on escrow v3: resolve it with refund_bps", 409)

    settled = await _already_adjudicated(dispute, on_rating=on_rating)
    if settled is not None:
        return settled

    gap = refund_svc.config_gap()
    if gap is not None:
        # Two lines, because they answer two people. This one names the
        # setting, for the operator who has to set it; `_refuse_credit`'s
        # names the dispute, job, payer and amount, which is the money-path
        # record every refusal here leaves. ERROR on both: nothing moved and
        # nothing is stuck, but an upheld dispute nobody is configured to pay
        # is a buyer waiting on a human.
        logger.error(
            "dispute %s cannot be credited — %s; nothing was claimed and nothing was signed (job %s, payer %s)",
            dispute.id,
            gap.problem,
            dispute.job_id_hex,
            dispute.payer,
        )
        raise _refuse_credit(
            dispute,
            "refunds_not_configured",
            503,
            f"this deployment cannot sign a credit: {gap.reason}",
            amount_usdc=dispute.creditable_usdc,
            level=logging.ERROR,
        )

    if dispute.status == "open":
        upheld = await store.append_status(dispute_id, "upheld", expected_status="open")
        if upheld is None:
            return await _after_a_lost_uphold(dispute_id, on_rating=on_rating)
        dispute = upheld

    claimed = await store.claim_refund(dispute_id)
    if claimed is None:
        # Another caller took the claim between the transition above and this
        # line. They are paying, or have just paid, so this one returns what
        # the dispute now says instead of signing a second transfer. Re-read
        # rather than return `dispute`: the winner has already moved it on.
        current = await store.get_dispute(dispute_id) or dispute
        logger.info("dispute %s is already claimed (%s) — nothing signed here", current.id, current.status)
        return current
    # The dispute is `crediting` now. If this uphold cannot settle it, the
    # reconcile sweep looks at it once the claim is old enough to judge.
    refund_reconcile.claim_taken()

    settlement, amount_usdc = await _price_claim(store, claimed)

    try:
        outcome = await refund_svc.credit_refund(claimed, amount_usdc)
    except refund_svc.RefundRefused as refused:
        # Every refusal — the cap, "nothing to credit", and an amount that is
        # not a finite number — is raised before `execute_refund` is called,
        # from `creditable_for` above and again from the transfer wrapper's
        # own re-check, so NOTHING WAS SIGNED on any of those paths. That is
        # what makes releasing the claim correct here and wrong after a
        # timeout. `refund_svc` has already logged the numbers, so this only
        # re-raises in the vocabulary the API answers with.
        await _hand_back(claimed, refused.code)
        raise _refuse_credit(claimed, refused.code, 409, refused.message) from None

    if outcome.status == "SUCCESS":
        # The amount the transfer MOVED, never `creditable_usdc`: that is the
        # promise frozen at opening, and D4 bounds the payment below it by the
        # step price at today's fraction and by what the charge settled. The
        # receipt prints this beside the refund hash, so it must be the number
        # the hash proves.
        credited = await _record_credit(store, dispute_id, claimed, outcome)
        await _note_credit_on_workflow(credited, outcome.amount_usdc, outcome.tx_hash)
        # Only now, with the credit landed AND recorded, is the agent rated —
        # and against the settlement the credit was just bounded by, so the
        # rating is weighted by the same step it refunded.
        return await _rate_credited(credited, settlement, on_rating=on_rating)

    if outcome.status == "FAILED":
        # The ledger rejected it, which is the ONE answer that says no funds
        # moved. The buyer is still owed, so the claim goes back and the
        # dispute is left `upheld` — a second uphold will claim it and try
        # again, which is the whole reason this release exists.
        released = await _hand_back(
            claimed, "refund_failed", failed_tx=outcome.tx_hash, failed_usdc=outcome.amount_usdc
        )
        raise _refuse_credit(
            claimed,
            "refund_failed",
            502,
            "the credit transfer did not settle, so nothing was paid — the dispute is still upheld"
            " and can be credited again"
            if released
            else "the credit transfer did not settle, so nothing was paid — but the dispute could not be"
            " handed back, and it stays crediting until it is released by hand",
            amount_usdc=outcome.amount_usdc,
            tx_hash=outcome.tx_hash,
            level=logging.ERROR,
        )

    # TIMEOUT, and anything the wrapper could not classify, which it maps here
    # for the same reason: a submission whose fate is unknown MAY STILL LAND.
    # The claim is NOT released and the dispute stays `crediting` — releasing
    # it would unlock a retry that credits the buyer a second time the moment
    # the first submission settles. The in-flight hash is recorded on the
    # dispute so the reconciliation starts from the record rather than from a
    # log search — and so is the amount it was FOR, as `inflight_usdc` and
    # never as `credited_usdc`: the reconcile sweep that later finds it landed
    # checks the chain's figure against this one, and a receipt must not show
    # a payment that may never arrive.
    await _record_in_flight(store, dispute_id, claimed, outcome)
    raise _refuse_credit(
        claimed,
        "refund_unconfirmed",
        504,
        "the credit was submitted and its outcome is unknown — it may still land, so it must be"
        " reconciled by hand and never retried",
        amount_usdc=outcome.amount_usdc,
        tx_hash=outcome.tx_hash,
        level=logging.ERROR,
    )


# ── escrow v3 disputes (S2-30, ADR 0020) ──────────────────────────────
# On escrow v3 the buyer opens a dispute ON CHAIN, from their own wallet
# (`open_dispute`), and the arbiter answers it on chain (`resolve`): the refund
# is paid out of the hold itself, never out of the platform's wallet. So none
# of v2's platform-credit machinery applies — no refund switch, no claim, no
# reconcile sweep — and the chain is the lock: a second `resolve` of a
# resolved hold is BadState, so a retry is always safe.
#
# A v3 dispute's record still lives in `dispute_events`, with the statuses
# open → resolving → refunded | rejected, and its on-chain facts (the hashes,
# the bps, the amounts) on the step's `escrow_holds` row. Whether a dispute is
# v3 is read from its settlement's auth id: width is the version.

# How long before `release_after` a dispute is no longer offered (OD-E15): a
# 5 s ledger close plus a wallet prompt easily exceed 30 s, and a transaction
# landing at or after `release_after` fails WindowClosed.
OPEN_DISPUTE_MARGIN_SECONDS = 60

# Called after a v3 dispute is resolved on chain, with the dispute as recorded,
# its hold and the bps the chain applied. Empty here; S2-33 registers the
# ledger's `record_dispute` (only for a refund, OD-E10). A hook that raises is
# logged and never fails the resolve: the money already moved.
OnResolved = Callable[[DisputeRecord, HoldRow, int], Awaitable[None]]
ON_RESOLVED: list[OnResolved] = []

# The reason a dispute adopted from the chain carries when its words were never
# stashed here (the buyer built the transaction elsewhere).
REASON_NOT_RECEIVED = "(reason not received)"


@dataclass(frozen=True)
class OpenDisputeBuild:
    """The buyer's unsigned `open_dispute`, and what it commits to."""

    xdr: str
    hold_id_hex: str
    escrow_contract: str
    reason_hash_hex: str
    reason: str
    release_after: int


def is_v3_settlement(settlement: SettlementRecord | None) -> bool:
    """Whether a settlement was made on escrow v3: its auth id is 32 bytes."""
    return settlement is not None and escrow_v3.is_v3_auth(settlement.auth_id_hex)


async def _is_v3_dispute(dispute: DisputeRecord) -> bool:
    """Whether a dispute is on escrow v3: its step has a hold.

    Read off the hold mirror, not the settlement: a v3 dispute exists only
    once it was adopted from its step's `escrow_holds` row, a v2 step never
    has one, and the v2 adjudication paths keep reading the settlement
    exactly when and as often as they always have.
    """
    return await get_dispute_store().hold_for_step(dispute.job_id_hex, dispute.step_index) is not None


async def holds_for_settlement(settlement: SettlementRecord) -> list[HoldRow]:
    """A v3 settlement's hold rows for the receipt; a pre-v3 one reads none and touches no table."""
    if not is_v3_settlement(settlement):
        return []
    return list(await get_dispute_store().holds_for_task(settlement.task_id))


async def is_v3_dispute_id(dispute_id: str) -> bool:
    """Whether a dispute id names a v3 dispute; False for an unknown id (the v2 gate then answers)."""
    dispute = await get_dispute_store().get_dispute(dispute_id)
    return dispute is not None and await _is_v3_dispute(dispute)


def _refuse_onchain(job_id_hex: str, step_index: int) -> DisputeError:
    return _refuse(
        "dispute_onchain",
        409,
        "this workflow settled on escrow v3: open the dispute from your wallet (POST /api/stellar/build/open-dispute)",
        job_id_hex,
        step_index,
    )


async def build_open_dispute(*, job_id_hex: str, step_index: int, payer: str, reason: str) -> OpenDisputeBuild:
    """Build the buyer's `open_dispute` for one settled v3 step, or refuse with a `DisputeError`.

    THE ORDER IS LOAD-BEARING, cheapest and least-disclosing first:
      1. the reason (local text; the one refusal the buyer can fix);
      2. the settlement (`unknown_job`, 404), and v3 only (`dispute_offchain`,
         409: a v2 run is disputed by signed message);
      3. the payer (`not_the_payer`, 403): a doomed transaction is not built;
      4. one dispute per step (`duplicate_dispute`, 409 with the record);
      5. the step's hold (`step_not_settled`, 409: no hold, nothing was paid);
      6. the hold as the chain reads it now (`hold_not_held`, 409);
      7. the window, `release_after` less the margin (`dispute_window_closed`).
    The reason's words are stashed under (hold, sha256) before the XDR is
    returned; the stash opens nothing — the dispute exists once the chain says
    the hold is Disputed (`adopt_onchain_dispute`).
    """
    reason = _require_reason(reason, job_id_hex, step_index)
    store = get_dispute_store()
    settlement = await store.get_settlement(job_id_hex)
    if settlement is None:
        raise _refuse("unknown_job", 404, "no settled workflow with that job id", job_id_hex, step_index)
    if not is_v3_settlement(settlement):
        raise _refuse(
            "dispute_offchain",
            409,
            "this workflow settled on escrow v2; dispute it with the signed-message dispute",
            job_id_hex,
            step_index,
        )
    if payer != settlement.payer:
        raise _refuse("not_the_payer", 403, "only the buyer who paid can dispute this workflow", job_id_hex, step_index)
    existing = await store.find_dispute(job_id_hex, step_index)
    if existing is not None:
        raise _duplicate(existing, job_id_hex, step_index)
    row = await store.hold_for_step(job_id_hex, step_index)
    if row is None:
        raise _refuse("step_not_settled", 409, "this step holds no payment to dispute", job_id_hex, step_index)
    hold = await asyncio.to_thread(escrow_v3.read_hold, row.escrow, bytes.fromhex(row.hold_id_hex))
    if hold is None or hold.state != "held":
        state = hold.state if hold is not None else "missing"
        raise _refuse(
            "hold_not_held", 409, f"this step's payment is {state}, not held", job_id_hex, step_index, state=state
        )
    if hold.release_after - time.time() < OPEN_DISPUTE_MARGIN_SECONDS:
        raise _refuse(
            "dispute_window_closed",
            409,
            f"the dispute window closes {OPEN_DISPUTE_MARGIN_SECONDS} s before the payment releases",
            job_id_hex,
            step_index,
        )
    reason_hash = hashlib.sha256(reason.encode("utf-8")).digest()
    await store.stash_reason(row.escrow, row.hold_id_hex, reason_hash.hex(), payer, reason, created_at=time.time())
    xdr = await asyncio.to_thread(escrow_v3.build_open_dispute_xdr, row.escrow, payer, hold.hold_id, reason_hash)
    return OpenDisputeBuild(
        xdr=xdr,
        hold_id_hex=row.hold_id_hex,
        escrow_contract=row.escrow,
        reason_hash_hex=reason_hash.hex(),
        reason=reason,
        release_after=hold.release_after,
    )


async def adopt_onchain_dispute(
    hold: escrow_v3.Hold, *, open_tx: str | None = None, reason_hash_hex: str | None = None
) -> DisputeRecord | None:
    """Record a dispute the chain already holds: the hold must READ Disputed.

    Called by the submit hook (with the transaction and its reason hash) and by
    the sweeper when a hold it was about to release reads Disputed. None when
    the hold is not one this backend settled, or does not read Disputed.
    Idempotent: a step already disputed answers with its dispute.
    """
    if hold.state != "disputed":
        return None
    store = get_dispute_store()
    row = await store.get_hold(hold.escrow, hold.hold_id.hex())
    if row is None:
        logger.warning("v3 dispute on a hold this backend did not settle: hold=%s", hold.hold_id.hex()[:16])
        return None
    # Written only when it adds something: a second adopt of one transaction
    # (a DUPLICATE send polled on both requests, or the sweeper after the
    # hook) leaves the row exactly as the first one did.
    fills = (open_tx is not None and row.dispute_tx is None) or (
        reason_hash_hex is not None and row.reason_hash_hex is None
    )
    if row.state == "held" or (row.state == "disputed" and fills):
        await store.cas_hold_state(
            row.escrow,
            row.hold_id_hex,
            expected=("held", "disputed"),
            new="disputed",
            dispute_tx=open_tx,
            reason_hash_hex=reason_hash_hex,
        )
    release_sweeper.note_disputed(row.escrow, row.hold_id_hex)
    existing = await store.find_dispute(row.job_id_hex, row.step_index)
    if existing is not None:
        return existing
    reason = None
    if reason_hash_hex is not None:
        reason = await store.reason_for(row.escrow, row.hold_id_hex, reason_hash_hex)
    charged = money.stroops_to_float(row.amount_stroops)
    record = DisputeRecord(
        id=new_dispute_id(),
        job_id_hex=row.job_id_hex,
        task_id=row.task_id,
        step_index=row.step_index,
        agent_id=row.agent_id,
        payer=row.payer,
        reason=reason or REASON_NOT_RECEIVED,
        status="open",
        # The whole hold is refundable: the arbiter's bps bound it on chain.
        charged_usdc=charged,
        creditable_usdc=charged,
        opened_at=time.time(),
    )
    try:
        stored = await store.open_dispute(record)
    except DuplicateDisputeError as e:
        return e.existing
    logger.info("v3 dispute adopted: id=%s job=%s step=%s", stored.id, stored.job_id_hex, stored.step_index)
    return stored


async def adopt_submitted_dispute(
    invocation: escrow_v3.Invocation, result: dict[str, object]
) -> dict[str, object] | None:
    """The submit hook for v3 `open_dispute` (R-13): adopt it once the hold reads Disputed."""
    args = invocation.args
    if len(args) != 3 or not all(isinstance(a, str) for a in args):
        return None
    payer, hold_hex, reason_hash_hex = args
    if payer != invocation.source:
        return None
    hold = await asyncio.to_thread(escrow_v3.read_hold, invocation.contract, bytes.fromhex(hold_hex))
    if hold is None:
        return None
    tx = result.get("hash")
    dispute = await adopt_onchain_dispute(
        hold, open_tx=tx if isinstance(tx, str) else None, reason_hash_hex=reason_hash_hex
    )
    if dispute is None:
        return None
    return {"kind": "dispute", "dispute_id": dispute.id}


def _refund_bps_rule(refund_bps: int) -> None:
    if isinstance(refund_bps, bool) or not isinstance(refund_bps, int) or not 0 <= refund_bps <= 10_000:
        raise DisputeError("bad_refund_bps", "refund_bps is a whole number from 0 to 10000", 422)


def _resolve_note(dispute_id: str, note: str) -> str:
    """The arbiter's note, cleaned and required (OD-E6): its sha256 goes on chain."""
    cleaned = clean_dispute_text(note)
    if len(cleaned) > MAX_REASON_CHARS:
        logger.warning("adjudication refused: dispute=%s reason=resolve_note_too_long", dispute_id)
        raise DisputeError("resolve_note_too_long", f"a resolve note is at most {MAX_REASON_CHARS} characters", 422)
    if not cleaned:
        logger.warning("adjudication refused: dispute=%s reason=resolve_note_required", dispute_id)
        raise DisputeError("resolve_note_required", "every resolve tells the buyer why, in a note", 422)
    return cleaned


async def _check_arbiter(contract: str) -> None:
    """503 `arbiter_mismatch` when the escrow's arbiter is not this key: the resolve would fail Unauthorized."""
    try:
        roles = await asyncio.to_thread(escrow_v3.read_roles, contract)
    except Exception as e:
        raise DisputeError("escrow_unreadable", "the escrow's roles could not be read; try again", 503) from e
    if roles.arbiter != escrow_v3.arbiter_keypair().public_key:
        logger.error("v3 resolve refused: the escrow's arbiter is not ARBITER_SIGNING_KEY's account")
        raise DisputeError("arbiter_mismatch", "this deployment's arbiter key is not the escrow's arbiter", 503)


async def _finish_resolved(
    dispute: DisputeRecord,
    row: HoldRow,
    hold: escrow_v3.Hold,
    *,
    refund_bps: int | None,
    resolve_tx: str | None,
    note: str | None,
) -> DisputeRecord:
    """Record a hold the chain reads Resolved: the hold row, the dispute's last status, then the hooks."""
    store = get_dispute_store()
    status: DisputeStatus = "refunded" if hold.refunded > 0 else "rejected"
    bps = refund_bps if refund_bps is not None else (hold.refunded * 10_000) // hold.amount
    await store.cas_hold_state(
        row.escrow,
        row.hold_id_hex,
        expected=("held", "disputed", "resolved"),
        new="resolved",
        resolve_tx=resolve_tx,
        refund_bps=bps,
        refund_stroops=hold.refunded,
        paid_stroops=hold.paid,
    )
    written = await store.append_status(
        dispute.id,
        status,
        refund_tx=resolve_tx,
        note=note,
        resolved_at=time.time(),
        credited_usdc=money.stroops_to_float(hold.refunded),
        expected_status=dispute.status,
    )
    if written is None:
        # Another caller that saw the same status finished it first (a
        # double-clicked resolve): its verdict stands, and its hooks ran.
        current = await store.get_dispute(dispute.id)
        return current if current is not None else dispute
    finished = written
    release_sweeper.note_moved(row.escrow, row.hold_id_hex)
    resolved_row = await store.get_hold(row.escrow, row.hold_id_hex) or row
    await _run_on_resolved(finished, resolved_row, bps)
    logger.info(
        "v3 dispute resolved: id=%s status=%s bps=%s refund=%s paid=%s",
        finished.id,
        status,
        bps,
        hold.refunded,
        hold.paid,
    )
    return finished


async def _run_on_resolved(dispute: DisputeRecord, row: HoldRow, refund_bps: int) -> None:
    """Run each `ON_RESOLVED` hook; one that raises is logged and the rest still run."""
    for hook in list(ON_RESOLVED):
        try:
            await hook(dispute, row, refund_bps)
        except Exception:
            logger.exception("on_resolved hook failed: dispute=%s", dispute.id)


async def resolve(dispute_id: str, *, refund_bps: int, note: str) -> DisputeRecord:
    """Resolve an open v3 dispute on chain with the arbiter key: refund `refund_bps` of the hold.

    The order: the arbiter configured (503) → the bps (422) and the note (422,
    required) → the dispute (404) → v3 only (`use_uphold`, 409) → `open`
    (`already_adjudicated`, 409 carrying the record) → its hold → the escrow's
    arbiter is this key (503) → `open → resolving` (compare-and-set) →
    `resolve(hold, bps, sha256(note))`. The outcome is READ from the hold,
    never from a contract error number: Resolved records `refunded` (refund >
    0) or `rejected`; still Disputed returns the dispute to `open`; an
    unreadable hold leaves it `resolving` for the sweeper or a retry.
    `DISPUTE_REFUNDS_ENABLED` and `MAX_REFUND_USDC` do not gate v3 (OD-E5): the
    contract bounds the refund by the hold.
    """
    try:
        escrow_v3.arbiter_keypair()
    except escrow_v3.ArbiterNotConfigured as e:
        raise DisputeError("arbiter_not_configured", "ARBITER_SIGNING_KEY is not set on this deployment", 503) from e
    _refund_bps_rule(refund_bps)
    cleaned = _resolve_note(dispute_id, note)
    dispute = await _load_for_adjudication(dispute_id)
    if not await _is_v3_dispute(dispute):
        raise DisputeError("use_uphold", "this dispute is on escrow v2: uphold or reject it", 409)
    store = get_dispute_store()
    row = await store.hold_for_step(dispute.job_id_hex, dispute.step_index)
    if row is None:
        raise DisputeError("hold_unknown", "this dispute's hold is not recorded", 409)
    if dispute.status == "resolving":
        reconciled = await reconcile_resolving(dispute, row)
        if reconciled.status != "open":
            raise DisputeError("already_adjudicated", f"this dispute is {reconciled.status}", 409, existing=reconciled)
        dispute = reconciled
    if dispute.status != "open":
        if dispute.status == "refunded":
            # A repeat resolve answers with the record and retries whatever
            # the first one's hooks did not finish (the S2-33 amendment); each
            # hook keeps its own state, so a finished one does nothing.
            await _run_on_resolved(dispute, row, row.refund_bps or 0)
        raise DisputeError("already_adjudicated", f"this dispute is {dispute.status}", 409, existing=dispute)
    await _check_arbiter(row.escrow)
    claimed = await store.append_status(dispute_id, "resolving", note=cleaned, expected_status="open")
    if claimed is None:
        current = await _load_for_adjudication(dispute_id)
        raise DisputeError("already_adjudicated", f"this dispute is {current.status}", 409, existing=current)
    reason_hash = hashlib.sha256(cleaned.encode("utf-8")).digest()
    tx_hash: str | None = None
    try:
        outcome = await escrow_v3.resolve(row.escrow, bytes.fromhex(row.hold_id_hex), refund_bps, reason_hash)
        tx_hash = outcome.get("hash") if outcome.get("status") == "SUCCESS" else None
    except Exception as e:
        logger.warning("v3 resolve did not confirm: dispute=%s (%s); reading the hold", dispute_id, type(e).__name__)
    try:
        hold = await asyncio.to_thread(escrow_v3.read_hold, row.escrow, bytes.fromhex(row.hold_id_hex))
    except Exception as e:
        raise DisputeError(
            "resolve_unconfirmed", "the resolve was sent and its outcome is not known yet; it is re-read later", 504
        ) from e
    if hold is not None and hold.state == "resolved":
        # The bps sent is the bps applied only when this resolve confirmed; an
        # earlier one that landed may have split it differently.
        bps = refund_bps if tx_hash is not None else None
        return await _finish_resolved(claimed, row, hold, refund_bps=bps, resolve_tx=tx_hash, note=cleaned)
    if hold is not None and hold.state == "disputed":
        await store.append_status(dispute_id, "open", expected_status="resolving")
        raise DisputeError("resolve_failed", "the resolve did not land; the dispute is open again", 502)
    raise DisputeError("resolve_unconfirmed", "the hold does not read resolved yet; it is re-read later", 504)


async def amend_reputation_v3(dispute: DisputeRecord, row: HoldRow, refund_bps: int) -> None:
    """The `ON_RESOLVED` hook for ledger v3 (S2-33): a refunded dispute marks the agent with `record_dispute`.

    Only a refund counts (OD-E10): a rejected dispute (0 bps) leaves no mark.
    The scorer writes against the hold's receipt; the ledger keys it per hold
    and answers `Replay` to a repeat, which reads as recorded earlier. Once
    the hold carries `dispute_recorded_tx` this does nothing, so the repeat
    resolve that retries it (`resolve`) never writes twice. A failure is
    logged and traced on the workflow, never raised: the refund already
    happened, and the resolve must answer so. Never retried on a timer.
    """
    if refund_bps <= 0:
        return
    gap = rating_v3.config_gap()
    if gap is not None:
        logger.warning("v3 dispute %s not recorded on the ledger: %s", dispute.id, gap.reason)
        return
    store = get_dispute_store()
    rated = (await store.hold_ratings([(row.escrow, row.hold_id_hex)])).get((row.escrow, row.hold_id_hex))
    if rated is not None and rated.dispute_recorded_tx is not None:
        return
    try:
        result = await rating_v3.record_dispute(row.escrow, row.hold_id_hex)
    except Exception as e:
        logger.exception("v3 dispute %s not recorded on the ledger (hold %s)", dispute.id, row.hold_id_hex)
        reason = rating_v3.failure_reason(e)
        await _trace_on_workflow(dispute, "error", "amendment", f"reputation amendment failed: {reason}")
        return
    status = result.get("status")
    if status != "SUCCESS":
        logger.error("v3 dispute %s record did not land: status=%s tx=%s", dispute.id, status, result.get("hash"))
        reason = rating_writer.unlanded_reason(status)
        await _trace_on_workflow(dispute, "error", "amendment", f"reputation amendment failed: {reason}")
        return
    tx = result.get("hash")
    recorded = tx if isinstance(tx, str) and tx else DISPUTE_RECORDED_EARLIER
    await store.set_dispute_recorded(row.escrow, row.hold_id_hex, recorded)
    reputation_svc.invalidate_rep(row.agent_id, ledger="v3")
    shown = "recorded earlier" if recorded == DISPUTE_RECORDED_EARLIER else f"tx {recorded[:10]}…"
    await _trace_on_workflow(dispute, "proof", "amendment", f"reputation → dispute recorded · {shown}")


async def reconcile_resolving(dispute: DisputeRecord, row: HoldRow) -> DisputeRecord:
    """A `resolving` dispute, settled from its hold: Resolved finishes it, Disputed reopens it."""
    hold = await asyncio.to_thread(escrow_v3.read_hold, row.escrow, bytes.fromhex(row.hold_id_hex))
    if hold is not None and hold.state == "resolved":
        return await _finish_resolved(dispute, row, hold, refund_bps=None, resolve_tx=None, note=None)
    if hold is not None and hold.state == "disputed":
        reopened = await get_dispute_store().append_status(dispute.id, "open", expected_status="resolving")
        return reopened or dispute
    return dispute


async def reconcile_resolved(hold: escrow_v3.Hold) -> DisputeRecord | None:
    """Record a hold the chain reads Resolved that this backend has not finished (the sweeper's case)."""
    if hold.state != "resolved":
        return None
    store = get_dispute_store()
    row = await store.get_hold(hold.escrow, hold.hold_id.hex())
    if row is None:
        return None
    dispute = await store.find_dispute(row.job_id_hex, row.step_index)
    if dispute is None or dispute.status not in ("open", "resolving"):
        await store.cas_hold_state(
            row.escrow,
            row.hold_id_hex,
            expected=("held", "disputed"),
            new="resolved",
            refund_stroops=hold.refunded,
            paid_stroops=hold.paid,
        )
        return dispute
    return await _finish_resolved(dispute, row, hold, refund_bps=None, resolve_tx=None, note=None)

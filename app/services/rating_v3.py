"""The receipt-bound ReputationLedger v3 client (S2-33).

Ledger v3 accepts a rating only against an allow-listed escrow v3 receipt: it
reads the hold from the escrow, so the weight is what the payer was charged
(`amount - refunded`, capped at 12 units) and never a number the backend
asserts. Three writes:

  submit_for_receipt(scorer, escrow, hold_id, rating, "auto")  the backend's
      automatic rating of one paid step — no weight, no payer argument
  rate(payer, escrow, hold_id, rating)                          the buyer's own
      rating, signed in their wallet; built here, never signed here
  record_dispute(scorer, escrow, hold_id)                       a refunded
      dispute (OD-E10, OD-S32-B), disputed += 1

Each is replay-keyed on `Rated(escrow, hold_id, kind)` (R-04), so one hold
takes one rating of each kind. The backend's calls go through
`channels.invoke` with source-account credentials and no `auth_signer`: the
scorer is the platform key (OD-D6), the operation's source. A split scorer key
(OD-D6, SCF) would pass `auth_signer` here.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ..config import settings
from ..stellar import client as sc
from . import rating_writer, reputation_svc
from .dispute_store import HoldRating, HoldRow, get_dispute_store

if TYPE_CHECKING:
    from .escrow_v3 import Invocation

logger = logging.getLogger(__name__)

# ReputationLedger v3's `Error` enum by discriminant: the legacy codes kept,
# plus the three receipt checks. The contract's own names, so a trace line
# reads like the source an engineer opens next.
LEDGER_V3_ERRORS: dict[int, str] = {
    **rating_writer.LEDGER_ERRORS,
    20: "NotAllowed",
    21: "ReceiptMismatch",
    22: "NotSettled",
}
REPLAY = 7
KIND_AUTO = "auto"
# The token stored as `rating_error` for a write that may have landed: the
# send or the poll failed after signing, or the poll ran out (`timeout`). A
# DUPLICATE answer is not one of these: it means the same signed transaction
# was already sent, and the client polls it to its outcome like PENDING.
IN_FLIGHT = "rpc"
# The token stored for an automatic rating whose transaction FAILED on chain
# after its simulation passed.
FAILED = "failed"

_HOLD_ID = re.compile(r"[0-9a-f]{64}")


def config_gap() -> rating_writer.ConfigGap | None:
    """What stops the backend writing to ledger v3, or None: reputation off,
    REPUTATION_LEDGER_V3 unset, or no signing key — in that order."""
    return rating_writer.config_gap("v3")


def _ledger() -> str:
    ledger = rating_writer.ledger_id("v3")
    if not ledger:
        raise RuntimeError("REPUTATION_LEDGER_V3 is unset")
    return ledger


def _hold(escrow: str, hold_id_hex: str) -> list[Any]:
    """The (escrow, hold_id) pair every write names. A hold id is not unique
    across the two escrows, so the escrow always travels with it."""
    if not _HOLD_ID.fullmatch(hold_id_hex):
        raise ValueError("hold_id_hex must be 64 lowercase hex characters")
    return [sc.addr(escrow), sc.bytes32(bytes.fromhex(hold_id_hex))]


def _rating(rating: int) -> Any:
    if isinstance(rating, bool) or not isinstance(rating, int) or not 0 <= rating <= 100:
        raise ValueError("a rating is a whole number from 0 to 100")
    return sc.u32(rating)


async def submit_auto(escrow: str, hold_id_hex: str, rating: int) -> dict[str, Any]:
    """The automatic rating of one paid step, against its hold. Raises as
    `channels.invoke` does; the result is its `{hash, status, ledger, result}`."""
    from ..stellar import channels

    args = [sc.addr(sc.signer_public_key()), *_hold(escrow, hold_id_hex), _rating(rating), sc.sym(KIND_AUTO)]
    return await channels.invoke(_ledger(), "submit_for_receipt", args)


async def record_dispute(escrow: str, hold_id_hex: str) -> dict[str, Any]:
    """Record a refunded dispute against its hold (OD-E10).

    `Replay` means the hold's dispute is already recorded — a retry of one
    that landed — so it answers as recorded, with `replayed` set and no hash
    of its own, rather than as a failure.
    """
    from ..stellar import channels

    args = [sc.addr(sc.signer_public_key()), *_hold(escrow, hold_id_hex)]
    try:
        return await channels.invoke(_ledger(), "record_dispute", args)
    except sc.ContractError as e:
        if e.code != REPLAY:
            raise
        return {"hash": None, "status": "SUCCESS", "ledger": None, "result": None, "replayed": True}


def build_rate_xdr(payer: str, escrow: str, hold_id_hex: str, rating: int) -> str:
    """The unsigned `rate(payer, escrow, hold_id, rating)` for the buyer's wallet.

    The payer is the transaction source, so the envelope signature alone
    authorizes it (source-account credentials: no auth entry, no nonce). The
    amount is never sent: the ledger reads it from the receipt. Blocking —
    simulation is a round trip — so callers run it off the event loop.
    """
    args = [sc.addr(payer), *_hold(escrow, hold_id_hex), _rating(rating)]
    return sc.build_invoke_xdr(_ledger(), "rate", args, source=payer)


def failure_reason(exc: BaseException) -> str:
    """A short, secret-free reason for the world-readable trace: the
    contract's error name, or "rpc error" — never exception text."""
    if isinstance(exc, sc.ContractError):
        return LEDGER_V3_ERRORS.get(exc.code, f"contract error #{exc.code}")
    return rating_writer.GENERIC_FAILURE


def error_token(exc: BaseException) -> str:
    """What a hold row stores as `rating_error`: the contract's error name,
    or `rpc` for anything else — a write that may yet have landed included."""
    if isinstance(exc, sc.ContractError):
        return LEDGER_V3_ERRORS.get(exc.code, f"contract error #{exc.code}")
    return IN_FLIGHT


# ── the buyer's signed rating (OD-E12) ─────────────────────────────


class RatingRefusal(Exception):
    """A buyer rating the backend will not build, in the API's vocabulary.

    Each refusal mirrors what the ledger would refuse or what OD-E12 rules out,
    so the wallet is never asked to sign a doomed transaction.
    """

    def __init__(self, code: str, message: str, status_code: int) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


@dataclass(frozen=True)
class RateBuild:
    """The buyer's unsigned `rate`, and every argument it commits to."""

    xdr: str
    ledger_contract: str
    escrow_contract: str
    hold_id_hex: str
    rating: int


async def build_rate(*, payer: str, escrow: str, hold_id_hex: str, rating: int) -> RateBuild:
    """The unsigned `rate(payer, escrow, hold_id, rating)` for one hold, or a `RatingRefusal`.

    In order: ratings on (503 `ratings_unavailable`); the hold known here
    (404 `unknown_hold`); the payer its payer (403 `not_the_payer`); not the
    agent owner's own wallet (409 `own_agent`, OD-S32-A); not under dispute
    (409 `rating_after_resolution`, OD-E12); something charged (409
    `nothing_to_rate` — a full refund); not rated by the buyer already (409
    `already_rated`). The ledger checks all of it again from the receipt.
    """
    ledger = rating_writer.ledger_id("v3")
    if not settings.buyer_rating_enabled or not ledger or not settings.reputation_enabled:
        raise RatingRefusal("ratings_unavailable", "buyer ratings are not available on this deployment", 503)
    store = get_dispute_store()
    hold = await store.get_hold(escrow, hold_id_hex)
    if hold is None:
        raise RatingRefusal("unknown_hold", "no escrow v3 hold with that id on that escrow", 404)
    if payer != hold.payer:
        raise RatingRefusal("not_the_payer", "only the wallet that paid for this step can rate it", 403)
    refused = _hold_refusal(hold, (await store.hold_ratings([(escrow, hold_id_hex)])).get((escrow, hold_id_hex)))
    if refused is not None:
        raise refused
    xdr = await asyncio.to_thread(build_rate_xdr, payer, escrow, hold_id_hex, rating)
    return RateBuild(xdr=xdr, ledger_contract=ledger, escrow_contract=escrow, hold_id_hex=hold_id_hex, rating=rating)


def _hold_refusal(hold: HoldRow, rated: HoldRating | None) -> RatingRefusal | None:
    """Why the hold's payer may not rate it now, or None: the rules the receipt and the build share."""
    if hold.payer == hold.owner:
        return RatingRefusal("own_agent", "an agent's owner cannot rate their own agent", 409)
    if hold.state == "disputed":
        return RatingRefusal("rating_after_resolution", "rate this step once its dispute is resolved", 409)
    if hold.paid_stroops == 0:
        return RatingRefusal("nothing_to_rate", "this step was fully refunded, so there is nothing to rate", 409)
    if rated is not None and rated.buyer_rating_tx is not None:
        return RatingRefusal("already_rated", "you have already rated this step", 409)
    return None


def rateable(hold: HoldRow, rated: HoldRating | None) -> bool:
    """Whether the receipt offers the hold's payer a rating: what `build_rate` would build.

    Buyer ratings on, ledger v3 set, and none of `_hold_refusal`'s reasons.
    Who is asking is the frontend's viewer rule (the payer only).
    """
    enabled = settings.buyer_rating_enabled and settings.reputation_enabled and bool(rating_writer.ledger_id("v3"))
    return enabled and _hold_refusal(hold, rated) is None


async def adopt_submitted_rating(invocation: Invocation, result: dict[str, object]) -> dict[str, object] | None:
    """The submit hook for ledger v3 `rate` (OD-E12): record the buyer's landed rating on its hold.

    Runs only for a landed transaction. The rating is the chain's; this keeps
    the receipt's copy and drops the agent's cached score. Idempotent per
    transaction: a second `/submit` of the same envelope runs this again and
    gets the same answer with no second write, since the ledger takes one
    buyer rating per receipt and the row already carries this hash.
    """
    args = invocation.args
    if len(args) != 4 or not all(isinstance(a, str) for a in args[:3]) or not isinstance(args[3], int):
        return None
    payer, escrow, hold_hex, rating = args
    tx = result.get("hash")
    if payer != invocation.source or not isinstance(tx, str) or not _HOLD_ID.fullmatch(hold_hex):
        return None
    store = get_dispute_store()
    hold = await store.get_hold(escrow, hold_hex)
    if hold is None or hold.payer != payer:
        return None
    recorded: dict[str, object] = {"kind": "rating", "escrow_contract": escrow, "hold_id_hex": hold_hex}
    rated = (await store.hold_ratings([(escrow, hold_hex)])).get((escrow, hold_hex))
    if rated is not None and rated.buyer_rating_tx is not None:
        return recorded
    await store.set_hold_rating(escrow, hold_hex, kind="buyer", rating=rating, tx=tx)
    reputation_svc.invalidate_rep(hold.agent_id, ledger="v3")
    return recorded

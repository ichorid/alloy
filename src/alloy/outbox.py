"""Deliver pending `bd_outbox` rows.

A local SQLite commit (a run's status transition plus its enqueued bd-facing
side effects, written together) is the one authoritative write. Pushing that
commit out to bd -- an external process, no shared transaction -- is a
replayable side effect, never a second authoritative write that can half-land.
Delivery is safe to call as often as useful: an already-delivered row is
skipped (`pending_bd_updates` only returns undelivered ones), and a `status`
row's compare-and-set is itself idempotent to repeat.

Ownership fencing. A status-only CAS (`--if-status implementing`) cannot tell
*which* run put bd in that status: a stale terminal write from an old run A,
stuck undelivered through an outage, would still match after a human reopened
the bead and a newer run B claimed it -- and close or fail B's work. So every
row a run enqueues (`bd_outbox.run_id` set) that *changes* bd's state --
`status`, `metadata`, `close` -- is delivered only while bd's `alloy_run_id`
still names that run. `BeadsClient.claim` stamps `alloy_run_id` atomically
with its status CAS, so the stamp is exactly "the run whose claim landed
last"; a run that no longer owns the bead has nothing left to say to it, and
its row is consumed as a conflict, like a lost CAS. Notes are history about
their own run and are delivered regardless. bd has no metadata CAS, so the
check is a read just before the write. A `status` or `close` row then puts
the assignee that read saw into the same `bd update` CAS as the status, and
a takeover claim (bead already `implementing`, so no status change) stamps
its own `alloy:<run>` assignee in its claim CAS -- so a takeover landing
after the ownership read makes the write lose. What remains open needs two
foreign writes in that window (a reopen *and* an ordinary claim, which does
not stamp), or a takeover of a bead a human is assigned to (never
overwritten, so not fenced; a hand landing refuses such a bead unless the
operator allowed that assignee, see `allow_assigned` below);
`metadata`/`label` rows keep the read-only check.

A payload may carry `expect_owner` (a run id, or null for "no owner"): the
row is then delivered only while bd's `alloy_run_id` is exactly that, for
any kind. This lets a writer with no run of its own (a hand landing of an
unowned bead) fence against a claim that arrives later.

A payload may carry `allow_assigned` (a foreign assignee's exact name, or
null): the row is then delivered only while bd's assignee is Alloy's own
(none, or an `alloy:<run>` stamp) or exactly that name. For a `status` row
the assignee this read saw is the one the CAS asserts, so the check and the
close are the same `bd update`. A hand landing uses it so that a human's
bead -- which a foreign takeover cannot be fenced on -- is closed only when
the operator named that human. Such a row is never consumed over a foreign
assignee: delivery keeps it queued (a retryable failure that stalls the
bead's later rows), and `Store.block_landing` marks the landing blocked by
that assignee -- also when the assignee arrives between the read and the
CAS, so the CAS loses. The operator then allows that assignee or aborts the
landing (`alloy manager land --allow-assigned` / `--abort`).

A `metadata` payload may also give `unset` (a list of keys to remove).

A `status` payload may give `if_status_in` (a list) instead of `if_status`:
the status read for the ownership check is then CAS-guarded on whichever of
those it is -- for a transition that is right from several states (a cancel
reverting `implementing` *or* `waiting-human` to ready) without ever
degrading to an unconditional write.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any

from alloy.beads import META_RUN_ID, BeadsClient, BeadsError, is_alloy_assignee
from alloy.store import Store

log = logging.getLogger("alloy.outbox")


@dataclass
class DeliveryResult:
    outbox_id: int
    bead_id: str
    kind: str
    ok: bool
    conflict: bool = False
    fenced: bool = False
    error: str | None = None
    blocked_assignee: str | None = None
    """Kept queued: bd is assigned to this foreign name, which the row's
    `allow_assigned` fence does not allow."""


_FENCED_KINDS = frozenset({"status", "metadata", "label", "close"})


@dataclass
class _BeadView:
    """What delivery knows of one bead's bd state during one sweep: read once
    (lazily, only if a fenced row needs it) and kept current with this
    sweep's own writes, instead of a `bd show` per row."""

    status: str
    owner: str | None
    assignee: str = ""


def deliver_pending(store: Store, beads: BeadsClient, *, bead_id: str | None = None) -> list[DeliveryResult]:
    """Deliver every pending row, in id order. Per bead, a failed row (a
    transient bd error, not a CAS conflict) stops delivery for *that bead*
    for this call -- a later row might be a status transition that assumed
    the failed one already landed (`implementing -> closed` assuming
    `open -> implementing` succeeded); delivering it anyway would either
    silently reorder bd's history or manufacture a CAS conflict that looks
    like a human intervened when the real cause was Alloy's own failed
    delivery. Other beads are unaffected. `bead_id=None` sweeps every bead
    with something pending, which is the bounded set
    `Store.pending_bd_bead_ids` names, not Alloy's whole history."""
    results: list[DeliveryResult] = []
    stalled: set[str] = set()
    views: dict[str, _BeadView] = {}
    for row in store.pending_bd_updates(bead_id):
        owner = row["bead_id"]
        if owner in stalled:
            continue
        result = _deliver_one(store, beads, row, views)
        results.append(result)
        if not result.ok:
            stalled.add(owner)
            views.pop(owner, None)
    return results


def _view(beads: BeadsClient, bead_id: str, views: dict[str, _BeadView]) -> _BeadView:
    view = views.get(bead_id)
    if view is None:
        bead = beads.show(bead_id)  # BeadsError: a transient failure like any other
        owner = bead.metadata.get(META_RUN_ID)
        view = views[bead_id] = _BeadView(
            status=bead.status, owner=str(owner) if owner else None, assignee=bead.assignee or ""
        )
    return view


def _is_fenced(row: dict[str, Any], payload: dict[str, Any]) -> bool:
    """Whether `row` is checked against bd's current state before delivery."""
    if "expect_owner" in payload or "allow_assigned" in payload:
        return True
    return bool(row.get("run_id")) and row["kind"] in _FENCED_KINDS


def _fence(row: dict[str, Any], payload: dict[str, Any], view: _BeadView) -> str | None:
    """Why `row` must not be delivered to a bead bd says `view` of; None
    when it may."""
    if "expect_owner" in payload and view.owner != payload["expect_owner"]:
        # An exact owner fence, *including* "no owner": a hand landing that
        # found the bead unowned must not write once any claim stamped it.
        # Applies to every kind (a landing note on someone else's live work
        # is wrong too).
        return f"bd belongs to run {view.owner}, the write expected {payload['expect_owner']}"
    run_id = row.get("run_id")
    # No stamp at all (a bead no Alloy claim ever touched) has no newer owner
    # to protect; any *other* stamp does.
    if run_id and row["kind"] in _FENCED_KINDS and view.owner is not None and view.owner != run_id:
        return f"from run {run_id}, bd now belongs to run {view.owner}"
    return None


def _assignee_block(payload: dict[str, Any], view: _BeadView) -> str | None:
    """The foreign assignee `payload`'s `allow_assigned` fence does not
    allow on a bead bd says `view` of; None when there is none."""
    if "allow_assigned" not in payload or is_alloy_assignee(view.assignee):
        return None
    return None if view.assignee == payload["allow_assigned"] else view.assignee


def _hold(store: Store, row: dict[str, Any], payload: dict[str, Any], assignee: str) -> DeliveryResult:
    """Keep `row` queued over a foreign `assignee` and block its landing."""
    bead_id = row["bead_id"]
    error = f"held: bd is assigned to {assignee!r}, which the write does not allow"
    store.mark_bd_delivered(row["id"], error=error)
    store.block_landing(bead_id, assignee, payload.get("landing"))
    log.info("%s: outbox #%s (%s) %s; kept queued", bead_id, row["id"], row["kind"], error)
    return DeliveryResult(row["id"], bead_id, row["kind"], ok=False, error=error, blocked_assignee=assignee)


def _stop_at_fence(
    store: Store, row: dict[str, Any], payload: dict[str, Any], view: _BeadView
) -> DeliveryResult | None:
    """A fenced row's verdict before any write: consumed as a conflict, kept
    queued over a foreign assignee, or None to deliver it."""
    fence = _fence(row, payload, view)
    if fence is not None:
        store.mark_bd_delivered(row["id"])
        log.info("%s: outbox #%s (%s) fenced off: %s; not delivered", row["bead_id"], row["id"], row["kind"], fence)
        return DeliveryResult(row["id"], row["bead_id"], row["kind"], ok=True, conflict=True, fenced=True)
    assignee = _assignee_block(payload, view)
    return _hold(store, row, payload, assignee) if assignee is not None else None


def _deliver_one(
    store: Store, beads: BeadsClient, row: dict[str, Any], views: dict[str, _BeadView] | None = None
) -> DeliveryResult:
    views = {} if views is None else views
    payload = json.loads(row["payload_json"])
    bead_id = row["bead_id"]
    kind = row["kind"]
    try:
        view: _BeadView | None = None
        if _is_fenced(row, payload):
            view = _view(beads, bead_id, views)
            stopped = _stop_at_fence(store, row, payload, view)
            if stopped is not None:
                return stopped
        if kind == "status":
            return _deliver_status(store, beads, row, payload, view, views)
        if kind == "metadata":
            _deliver_metadata(beads, bead_id, payload, views)
        elif kind == "note":
            # check=True: note()/close() default to best-effort (never raise)
            # for their many direct callers, but a silently swallowed failure
            # here would mark an undelivered row delivered forever.
            beads.note(bead_id, payload["text"], check=True)
        elif kind == "label":
            beads.add_label(bead_id, payload["label"], check=True)
        elif kind == "close":
            return _deliver_close(store, beads, row, view, views)
        else:
            raise ValueError(f"unknown bd_outbox kind: {kind!r}")
        store.mark_bd_delivered(row["id"])
        return DeliveryResult(row["id"], bead_id, kind, ok=True)
    except BeadsError as exc:
        store.mark_bd_delivered(row["id"], error=str(exc))
        log.warning("%s: outbox #%s (%s) delivery failed, will retry: %s", bead_id, row["id"], kind, exc)
        return DeliveryResult(row["id"], bead_id, kind, ok=False, error=str(exc))


def _deliver_metadata(beads: BeadsClient, bead_id: str, payload: dict[str, Any], views: dict[str, _BeadView]) -> None:
    beads.set_metadata(bead_id, payload["values"])
    if payload.get("unset"):
        beads.unset_metadata(bead_id, list(payload["unset"]))
    if bead_id in views and META_RUN_ID in payload["values"]:
        views[bead_id].owner = str(payload["values"][META_RUN_ID])


def _deliver_close(
    store: Store, beads: BeadsClient, row: dict[str, Any], view: _BeadView | None, views: dict[str, _BeadView]
) -> DeliveryResult:
    bead_id = row["bead_id"]
    if view is not None:  # fenced: owner and status checked in bd's own CAS
        ok = beads.set_status(bead_id, "closed", if_status=view.status, if_assignee=view.assignee)
    else:
        beads.close(bead_id, check=True)
        ok = True
    store.mark_bd_delivered(row["id"])
    views.pop(bead_id, None)
    return DeliveryResult(row["id"], bead_id, row["kind"], ok=True, conflict=not ok)


def _deliver_status(
    store: Store,
    beads: BeadsClient,
    row: dict[str, Any],
    payload: dict[str, Any],
    view: _BeadView | None,
    views: dict[str, _BeadView],
) -> DeliveryResult:
    bead_id, kind = row["bead_id"], row["kind"]
    if_status = payload.get("if_status")
    allowed = payload.get("if_status_in")
    if allowed is not None:
        current = view.status if view is not None else _view(beads, bead_id, views).status
        if current not in allowed:
            store.mark_bd_delivered(row["id"])
            log.info(
                "%s: outbox #%s status -> %s skipped: bd is %r, not one of %s",
                bead_id,
                row["id"],
                payload["status"],
                current,
                allowed,
            )
            return DeliveryResult(row["id"], bead_id, kind, ok=True, conflict=True)
        if_status = current
    # A fenced row's ownership check is a read; the assignee it saw goes into
    # the same CAS as the status, so a takeover after that read (which stamps
    # its own assignee, see `BeadsClient.claim`) makes this write lose.
    if view is not None:
        ok = beads.set_status(bead_id, payload["status"], if_status=if_status, if_assignee=view.assignee)
    else:
        ok = beads.set_status(bead_id, payload["status"], if_status=if_status)
    if not ok and view is not None and "allow_assigned" in payload:
        # Lost to an assignee that arrived after the read, with the status
        # still the one asserted: keep it queued, never consumed (cluster H).
        views.pop(bead_id, None)
        fresh = _view(beads, bead_id, views)
        assignee = _assignee_block(payload, fresh)
        if assignee is not None and fresh.status == if_status:
            return _hold(store, row, payload, assignee)
    store.mark_bd_delivered(row["id"])
    if ok:
        if bead_id in views:
            views[bead_id].status = payload["status"]
    else:
        views.pop(bead_id, None)  # bd moved under us: re-read before trusting it again
        # Something else -- most likely a human -- already moved bd
        # away from the status this transition assumed. The row is
        # still consumed (there is nothing to retry towards: the
        # precondition it was written under no longer holds), but the
        # conflict is worth a human noticing, not silently dropping.
        log.info(
            "%s: outbox #%s status -> %s (if %s) lost the race in bd; not retried",
            bead_id,
            row["id"],
            payload["status"],
            if_status,
        )
    return DeliveryResult(row["id"], bead_id, kind, ok=True, conflict=not ok)

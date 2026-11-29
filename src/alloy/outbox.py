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
after the ownership read makes the write lose. A bead a human is assigned
to keeps that assignee through a takeover, so a fenced status write to an
`implementing` human-assigned bead parks it first (`_fenced_set_status`):
the park is a CAS no later takeover can get past, and the owner is re-read
after it. What remains open needs two foreign writes in that window (a
reopen *and* an ordinary claim, which does not stamp); `metadata`/`label`
rows keep the read-only check.

A payload may carry `expect_owner` (a run id, or null for "no owner"): the
row is then delivered only while bd's `alloy_run_id` is exactly that, for
any kind. This lets a writer with no run of its own (a hand landing of an
unowned bead) fence against a claim that arrives later.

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

from alloy.beads import (
    META_RUN_ID,
    META_SETTLE_LOCK,
    OWNER_ASSIGNEE_PREFIX,
    STATUS_IMPLEMENTING,
    STATUS_WAITING_HUMAN,
    BeadsClient,
    BeadsError,
)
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


_FENCED_KINDS = frozenset({"status", "metadata", "label", "close"})


@dataclass
class _BeadView:
    """What delivery knows of one bead's bd state during one sweep: read once
    (lazily, only if a fenced row needs it) and kept current with this
    sweep's own writes, instead of a `bd show` per row."""

    status: str
    owner: str | None
    assignee: str = ""
    settle_lock: str | None = None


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
        view = views[bead_id] = _read_view(beads, bead_id)
    return view


def _read_view(beads: BeadsClient, bead_id: str) -> _BeadView:
    bead = beads.show(bead_id)  # BeadsError: a transient failure like any other
    owner = bead.metadata.get(META_RUN_ID)
    lock = bead.metadata.get(META_SETTLE_LOCK)
    return _BeadView(
        status=bead.status,
        owner=str(owner) if owner else None,
        assignee=bead.assignee or "",
        settle_lock=str(lock) if lock else None,
    )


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


def _deliver_one(
    store: Store, beads: BeadsClient, row: dict[str, Any], views: dict[str, _BeadView] | None = None
) -> DeliveryResult:
    views = {} if views is None else views
    payload = json.loads(row["payload_json"])
    bead_id = row["bead_id"]
    kind = row["kind"]
    run_id = row.get("run_id")
    try:
        view: _BeadView | None = None
        if "expect_owner" in payload or (run_id and kind in _FENCED_KINDS):
            view = _view(beads, bead_id, views)
            fence = _fence(row, payload, view)
            if fence is not None:
                store.mark_bd_delivered(row["id"])
                log.info("%s: outbox #%s (%s) fenced off: %s; not delivered", bead_id, row["id"], kind, fence)
                return DeliveryResult(row["id"], bead_id, kind, ok=True, conflict=True, fenced=True)
        if kind == "status":
            return _deliver_status(store, beads, row, payload, view, views)
        if kind == "metadata":
            beads.set_metadata(bead_id, payload["values"])
            if bead_id in views and META_RUN_ID in payload["values"]:
                views[bead_id].owner = str(payload["values"][META_RUN_ID])
        elif kind == "note":
            # check=True: note()/close() default to best-effort (never raise)
            # for their many direct callers, but a silently swallowed failure
            # here would mark an undelivered row delivered forever.
            beads.note(bead_id, payload["text"], check=True)
        elif kind == "label":
            beads.add_label(bead_id, payload["label"], check=True)
        elif kind == "close":
            if view is not None:  # fenced: owner and status checked in bd's own CAS
                ok = _fenced_set_status(beads, row, payload, view, "closed", view.status)
                store.mark_bd_delivered(row["id"])
                views.pop(bead_id, None)
                return DeliveryResult(row["id"], bead_id, kind, ok=True, conflict=not ok)
            beads.close(bead_id, check=True)
            views.pop(bead_id, None)
        else:
            raise ValueError(f"unknown bd_outbox kind: {kind!r}")
        store.mark_bd_delivered(row["id"])
        return DeliveryResult(row["id"], bead_id, kind, ok=True)
    except BeadsError as exc:
        store.mark_bd_delivered(row["id"], error=str(exc))
        log.warning("%s: outbox #%s (%s) delivery failed, will retry: %s", bead_id, row["id"], kind, exc)
        return DeliveryResult(row["id"], bead_id, kind, ok=False, error=str(exc))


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
    if view is not None and _holds_settle_lock(row, view):
        # This very row parked the bead before a crash or a failed re-read:
        # finish it from where it stopped (`_fenced_set_status`).
        if_status, allowed = STATUS_IMPLEMENTING, None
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
        ok = _fenced_set_status(beads, row, payload, view, payload["status"], if_status)
    else:
        ok = beads.set_status(bead_id, payload["status"], if_status=if_status)
    store.mark_bd_delivered(row["id"])
    if ok:
        if bead_id in views:
            views[bead_id].status = payload["status"]
            views[bead_id].settle_lock = None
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


def _settle_token(row: dict[str, Any]) -> str:
    """Names one outbox row in bd's `alloy_settle_lock` (row ids repeat across
    Alloy homes; the creation time makes the pair unique in practice)."""
    return f"outbox:{row['id']}:{row.get('created_at') or ''}"


def _holds_settle_lock(row: dict[str, Any], view: _BeadView) -> bool:
    return view.status == STATUS_WAITING_HUMAN and view.settle_lock == _settle_token(row)


def _fenced_set_status(
    beads: BeadsClient,
    row: dict[str, Any],
    payload: dict[str, Any],
    view: _BeadView,
    status: str,
    if_status: str | None,
) -> bool:
    """An owner-fenced status write; False when it lost.

    Normally one `bd update` CAS on the status and the assignee `view` saw:
    a takeover stamps its own `alloy:<run>` assignee, so it makes this lose.
    A takeover of a bead a *human* is assigned to stamps nothing (the
    assignment is never overwritten, the status stays `implementing`), so
    nothing bd can compare-and-set would change. For that case the write
    first parks the bead -- `implementing` -> `waiting-human` plus an
    `alloy_settle_lock` naming this row, one CAS -- so no takeover (which
    CASes on `implementing`) can land from then on; then re-reads the owner:
    still the one the fence expects, the target status is written (CAS on the
    parked state, clearing the lock); another run's, the bead is put back to
    `implementing` for it and the write loses. A crash in between leaves the
    bead parked in `waiting-human` (frozen, so nothing dispatches it) with
    the lock, and redelivering the row finishes from there."""
    bead_id = row["bead_id"]
    held = _holds_settle_lock(row, view)
    human = bool(view.assignee) and not view.assignee.startswith(OWNER_ASSIGNEE_PREFIX)
    if not held and not (human and if_status == STATUS_IMPLEMENTING):
        return beads.set_status(bead_id, status, if_status=if_status, if_assignee=view.assignee)
    token = _settle_token(row)
    if not held and not beads.set_status(
        bead_id,
        STATUS_WAITING_HUMAN,
        if_status=STATUS_IMPLEMENTING,
        if_assignee=view.assignee,
        set_metadata={META_SETTLE_LOCK: token},
    ):
        return False
    parked = _read_view(beads, bead_id)
    if not _holds_settle_lock(row, parked) or parked.assignee != view.assignee:
        return False  # moved on since we parked it: not ours to finish or restore
    if _fence(row, payload, parked) is not None:
        log.info("%s: outbox #%s: a takeover landed before the park; putting the bead back", bead_id, row["id"])
        beads.set_status(
            bead_id,
            STATUS_IMPLEMENTING,
            if_status=STATUS_WAITING_HUMAN,
            if_assignee=view.assignee,
            unset_metadata=[META_SETTLE_LOCK],
        )
        return False
    return beads.set_status(
        bead_id,
        status,
        if_status=STATUS_WAITING_HUMAN,
        if_assignee=view.assignee,
        unset_metadata=[META_SETTLE_LOCK],
    )

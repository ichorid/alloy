"""`bd_outbox`: enqueue, then deliver.

A local SQLite commit is the one authoritative write; delivering it to bd is a
replayable side effect. These tests talk to a throwaway `Store` and a fake,
in-memory stand-in for `BeadsClient` -- `alloy.outbox` only calls four of its
methods (`set_status`, `set_metadata`, `note`, `close`), so there is nothing
to gain from a real `bd` subprocess here (that belongs to test_beads.py).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from alloy.beads import META_RUN_ID, Bead, BeadsError
from alloy.outbox import deliver_pending
from alloy.store import Store


@pytest.fixture
def store(tmp_path: Path) -> Store:
    return Store(tmp_path / "alloy.db")


class FakeBeadsClient:
    """Records every call; `set_status` honors `if_status` like the real CAS
    claim does. `fail_next` makes the next call of that method raise
    `BeadsError`, once, to exercise the transient-failure retry path."""

    def __init__(self) -> None:
        self.statuses: dict[str, str] = {}
        self.metadata: dict[str, dict] = {}
        self.assignees: dict[str, str] = {}
        self.notes: list[tuple[str, str]] = []
        self.closed: list[str] = []
        self.calls: list[tuple[str, tuple]] = []
        self._fail_next: set[str] = set()

    def fail_next(self, method: str) -> None:
        self._fail_next.add(method)

    def _maybe_fail(self, method: str) -> None:
        if method in self._fail_next:
            self._fail_next.discard(method)
            raise BeadsError(f"simulated {method} failure")

    def show(self, bead_id: str) -> Bead:
        self.calls.append(("show", (bead_id,)))
        self._maybe_fail("show")
        return Bead(
            id=bead_id,
            status=self.statuses.get(bead_id, ""),
            assignee=self.assignees.get(bead_id) or None,
            metadata=dict(self.metadata.get(bead_id, {})),
        )

    def set_status(
        self, bead_id: str, status: str, *, if_status: str | None = None, if_assignee: str | None = None
    ) -> bool:
        self.calls.append(("set_status", (bead_id, status, if_status)))
        self._maybe_fail("set_status")
        current = self.statuses.get(bead_id)
        if if_status is not None and current != if_status:
            return False
        if if_assignee is not None and self.assignees.get(bead_id, "") != if_assignee:
            return False
        self.statuses[bead_id] = status
        return True

    def set_metadata(self, bead_id: str, values: dict) -> None:
        self.calls.append(("set_metadata", (bead_id, values)))
        self._maybe_fail("set_metadata")
        self.metadata.setdefault(bead_id, {}).update(values)

    def note(self, bead_id: str, text: str, *, check: bool = False) -> None:
        self.calls.append(("note", (bead_id, text)))
        self._maybe_fail("note")
        self.notes.append((bead_id, text))

    def close(self, bead_id: str, *, check: bool = False) -> None:
        self.calls.append(("close", (bead_id,)))
        self._maybe_fail("close")
        self.closed.append(bead_id)


@pytest.fixture
def beads() -> FakeBeadsClient:
    return FakeBeadsClient()


# -- happy path, one per kind -------------------------------------------------


def test_delivers_a_status_update(store: Store, beads: FakeBeadsClient):
    beads.statuses["b-1"] = "implementing"
    store.enqueue_bd_status("b-1", "closed", if_status="implementing")

    results = deliver_pending(store, beads)

    assert len(results) == 1 and results[0].ok and not results[0].conflict
    assert beads.statuses["b-1"] == "closed"
    assert store.pending_bd_updates() == []


def test_delivers_metadata(store: Store, beads: FakeBeadsClient):
    store.enqueue_bd_metadata("b-1", {"alloy_stage": "finished"})

    deliver_pending(store, beads)

    assert beads.metadata["b-1"] == {"alloy_stage": "finished"}
    assert store.pending_bd_updates() == []


def test_delivers_a_note(store: Store, beads: FakeBeadsClient):
    store.enqueue_bd_note("b-1", "alloy: done")

    deliver_pending(store, beads)

    assert beads.notes == [("b-1", "alloy: done")]
    assert store.pending_bd_updates() == []


def test_delivers_a_close(store: Store, beads: FakeBeadsClient):
    store.enqueue_bd_close("b-1")

    deliver_pending(store, beads)

    assert beads.closed == ["b-1"]
    assert store.pending_bd_updates() == []


# -- ordering, scoping --------------------------------------------------------


def test_delivers_rows_for_one_bead_in_id_order(store: Store, beads: FakeBeadsClient):
    beads.statuses["b-1"] = "open"
    store.enqueue_bd_status("b-1", "implementing", if_status="open")
    store.enqueue_bd_status("b-1", "closed", if_status="implementing")

    deliver_pending(store, beads)

    assert [c[1][1] for c in beads.calls if c[0] == "set_status"] == ["implementing", "closed"]
    assert beads.statuses["b-1"] == "closed"


def test_bead_id_scopes_delivery_to_one_bead(store: Store, beads: FakeBeadsClient):
    store.enqueue_bd_note("b-1", "for b-1")
    store.enqueue_bd_note("b-2", "for b-2")

    deliver_pending(store, beads, bead_id="b-1")

    assert beads.notes == [("b-1", "for b-1")]
    pending_ids = {row["bead_id"] for row in store.pending_bd_updates()}
    assert pending_ids == {"b-2"}


def test_pending_bd_bead_ids_lists_only_beads_with_something_undelivered(store: Store, beads: FakeBeadsClient):
    store.enqueue_bd_note("b-1", "x")
    store.enqueue_bd_note("b-2", "y")
    deliver_pending(store, beads, bead_id="b-1")

    assert store.pending_bd_bead_ids() == ["b-2"]


# -- CAS conflict: consumed, not retried --------------------------------------


def test_a_cas_conflict_is_consumed_not_retried(store: Store, beads: FakeBeadsClient):
    beads.statuses["b-1"] = "closed"  # a human already moved it away from "implementing"
    store.enqueue_bd_status("b-1", "failed", if_status="implementing")

    results = deliver_pending(store, beads)

    assert results[0].ok and results[0].conflict
    assert beads.statuses["b-1"] == "closed"  # untouched by the losing write
    assert store.pending_bd_updates() == []  # consumed, not left pending forever

    # A second delivery call must not re-attempt it.
    beads.calls.clear()
    deliver_pending(store, beads)
    assert beads.calls == []


# -- transient failure: left pending, retried ---------------------------------


def test_a_transient_failure_leaves_the_row_pending_and_retries_next_call(store: Store, beads: FakeBeadsClient):
    beads.fail_next("set_metadata")
    store.enqueue_bd_metadata("b-1", {"alloy_stage": "finished"})

    first = deliver_pending(store, beads)
    assert not first[0].ok and first[0].error

    pending = store.pending_bd_updates()
    assert len(pending) == 1
    assert pending[0]["attempts"] == 1
    assert pending[0]["last_error"]

    second = deliver_pending(store, beads)
    assert second[0].ok
    assert beads.metadata["b-1"] == {"alloy_stage": "finished"}
    assert store.pending_bd_updates() == []


# -- redelivery of an already-applied row is idempotent -----------------------


def test_redelivering_an_already_delivered_row_is_a_noop(store: Store, beads: FakeBeadsClient):
    beads.statuses["b-1"] = "implementing"
    outbox_id = store.enqueue_bd_status("b-1", "closed", if_status="implementing")
    deliver_pending(store, beads)
    assert beads.statuses["b-1"] == "closed"

    # Marking an already-delivered row delivered again (e.g. a delivery loop
    # that double-processes a stale snapshot) must not re-call bd.
    store.mark_bd_delivered(outbox_id)
    beads.calls.clear()
    deliver_pending(store, beads)

    assert beads.calls == []
    assert beads.statuses["b-1"] == "closed"


# -- a failed row stalls later rows for that bead, not other beads -----------


def test_a_failed_row_stalls_later_rows_for_the_same_bead_only(store: Store, beads: FakeBeadsClient):
    """A dependent row (`implementing -> closed`) must not be attempted after
    an earlier one for the same bead (`open -> implementing`) failed --
    attempting it anyway would either silently skip ahead or manufacture a
    false CAS conflict that looks like a human intervened."""
    beads.statuses["b-1"] = "open"
    beads.fail_next("set_status")
    store.enqueue_bd_status("b-1", "implementing", if_status="open")
    store.enqueue_bd_status("b-1", "closed", if_status="implementing")
    store.enqueue_bd_note("b-2", "unaffected")

    results = deliver_pending(store, beads)

    b1_results = [r for r in results if r.bead_id == "b-1"]
    assert len(b1_results) == 1  # the second row for b-1 was never attempted
    assert not b1_results[0].ok
    assert beads.statuses["b-1"] == "open"  # neither write landed

    pending = {row["bead_id"] for row in store.pending_bd_updates()}
    assert pending == {"b-1"}  # both b-1 rows still pending; b-2 was delivered
    assert beads.notes == [("b-2", "unaffected")]

    # Once bd is reachable again, both pending rows for b-1 deliver in order.
    second = deliver_pending(store, beads)
    assert [r.ok for r in second] == [True, True]
    assert beads.statuses["b-1"] == "closed"


# -- run-id fencing: a stale run's writes never touch a newer run's bead -----


def _enqueue_for_run(store: Store, run_id: str, bead_id: str, outbox: list) -> None:
    """What the engine does: a run-row write carrying its outbox rows, so each
    row records the run_id that enqueued it."""
    store.create_run(
        run_id=run_id,
        bead_id=bead_id,
        thread_id=run_id,
        recipe="tdd-loop",
        repo=Path("/repo"),
        worktree=None,
        branch=None,
        log_dir=None,
    )
    store.update_run(run_id, bead_id=bead_id, outbox=outbox, stage="settling")


def test_a_stale_runs_terminal_write_is_fenced_off_after_a_newer_claim(store: Store, beads: FakeBeadsClient):
    """Run A's `implementing -> closed` sat undelivered through an outage;
    meanwhile a human reopened the bead and run B claimed it (bd back to
    `implementing`, stamped B). A status-only CAS would still match and close
    B's work -- the run-id fence must drop A's row instead."""
    _enqueue_for_run(
        store,
        "run-a",
        "b-1",
        [
            ("status", {"status": "closed", "if_status": "implementing"}),
            ("metadata", {"values": {"alloy_stage": "finished"}}),
            ("note", {"text": "alloy: run-a succeeded"}),
        ],
    )
    beads.statuses["b-1"] = "implementing"
    beads.metadata["b-1"] = {META_RUN_ID: "run-b", "alloy_stage": "implement"}

    results = deliver_pending(store, beads)

    assert beads.statuses["b-1"] == "implementing"  # B's claim untouched
    assert beads.metadata["b-1"] == {META_RUN_ID: "run-b", "alloy_stage": "implement"}
    assert [(r.kind, r.fenced) for r in results] == [("status", True), ("metadata", True), ("note", False)]
    assert beads.notes == [("b-1", "alloy: run-a succeeded")]  # history about A itself still lands
    assert store.pending_bd_updates() == []  # consumed, not retried forever


def test_the_owning_runs_writes_deliver_normally(store: Store, beads: FakeBeadsClient):
    _enqueue_for_run(store, "run-a", "b-1", [("status", {"status": "closed", "if_status": "implementing"})])
    beads.statuses["b-1"] = "implementing"
    beads.metadata["b-1"] = {META_RUN_ID: "run-a"}

    results = deliver_pending(store, beads)

    assert results[0].ok and not results[0].conflict
    assert beads.statuses["b-1"] == "closed"


def test_the_fence_reads_bd_once_per_bead_per_sweep(store: Store, beads: FakeBeadsClient):
    _enqueue_for_run(
        store,
        "run-a",
        "b-1",
        [
            ("metadata", {"values": {"alloy_stage": "x"}}),
            ("status", {"status": "closed", "if_status": "implementing"}),
            ("metadata", {"values": {"alloy_stage": "finished"}}),
        ],
    )
    beads.statuses["b-1"] = "implementing"
    beads.metadata["b-1"] = {META_RUN_ID: "run-a"}

    deliver_pending(store, beads)

    assert [c[0] for c in beads.calls].count("show") == 1
    assert beads.statuses["b-1"] == "closed"


def test_a_bead_no_claim_ever_stamped_is_not_fenced(store: Store, beads: FakeBeadsClient):
    _enqueue_for_run(store, "run-a", "b-1", [("metadata", {"values": {META_RUN_ID: "run-a"}})])

    deliver_pending(store, beads)

    assert beads.metadata["b-1"] == {META_RUN_ID: "run-a"}


def test_a_failed_fence_read_is_transient_and_stalls_the_bead(store: Store, beads: FakeBeadsClient):
    _enqueue_for_run(store, "run-a", "b-1", [("status", {"status": "closed", "if_status": "implementing"})])
    beads.statuses["b-1"] = "implementing"
    beads.metadata["b-1"] = {META_RUN_ID: "run-a"}
    beads.fail_next("show")

    first = deliver_pending(store, beads)

    assert not first[0].ok
    assert beads.statuses["b-1"] == "implementing"
    assert len(store.pending_bd_updates()) == 1
    deliver_pending(store, beads)
    assert beads.statuses["b-1"] == "closed"


# -- if_status_in: guarded on whichever allowed state bd is in ---------------


@pytest.mark.parametrize("current", ["implementing", "waiting-human"])
def test_if_status_in_reverts_from_any_allowed_state(store: Store, beads: FakeBeadsClient, current: str):
    beads.statuses["b-1"] = current
    store.enqueue_bd_status("b-1", "open")
    with store.connect() as conn:  # the shape `_cancel_bookkeeping` enqueues
        conn.execute(
            "UPDATE bd_outbox SET payload_json = ?",
            ('{"status": "open", "if_status_in": ["implementing", "waiting-human"]}',),
        )

    results = deliver_pending(store, beads)

    assert results[0].ok and not results[0].conflict
    assert beads.statuses["b-1"] == "open"
    assert ("set_status", ("b-1", "open", current)) in beads.calls  # CAS'd on what it read, never unguarded


def test_if_status_in_never_reopens_a_bead_a_human_closed(store: Store, beads: FakeBeadsClient):
    """The cancel revert enqueued while bd was unreachable (status unknown at
    cancel time) must still lose to a human's close, not overwrite it."""
    beads.statuses["b-1"] = "closed"
    store.enqueue_bd_status("b-1", "open")
    with store.connect() as conn:
        conn.execute(
            "UPDATE bd_outbox SET payload_json = ?",
            ('{"status": "open", "if_status_in": ["implementing", "waiting-human"]}',),
        )

    results = deliver_pending(store, beads)

    assert results[0].ok and results[0].conflict
    assert beads.statuses["b-1"] == "closed"
    assert not [c for c in beads.calls if c[0] == "set_status"]

"""alloy-cgf.4: `hand-landed` is a terminal outcome for the manager memory consumers."""

from __future__ import annotations

from datetime import timedelta

from alloy.events import EVENT_HAND_LANDED, EventLog
from alloy.manager_memory import ManagerLedger, candidates, outcome
from alloy.models import utcnow


def _decision(ts, bead="task-1", id="d1", sig="needs-human:max-wall-time"):
    return {"id": id, "ts": ts.isoformat(), "bead": bead, "signature": sig, "action": "hand-land", "why": "w"}


def test_hand_landed_counts_as_landed():
    now = utcnow()
    decision = _decision(now)
    events = [{"ts": (now + timedelta(seconds=1)).isoformat(), "event": EVENT_HAND_LANDED, "bead": "task-1"}]

    assert outcome(decision, events, [decision]) == "landed"
    (row,) = candidates([decision], events, min_count=1)
    assert (row["landed"], row["resolved"]) == (1, 1)


def test_a_promise_after_a_bead_is_due_when_it_is_hand_landed(tmp_path):
    ledger = ManagerLedger(tmp_path / "manager-state.json")
    promise = ledger.add("promise", "check the landing", after="task-1")
    record = EventLog(tmp_path / "events.jsonl").emit(EVENT_HAND_LANDED, bead="task-1", run=None)
    stamp = utcnow() + timedelta(seconds=1)

    due = list(ledger.promise_due(record, stamp, announced=set()))

    assert [event["promise_id"] for event in due] == [promise]

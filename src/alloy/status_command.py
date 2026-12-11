"""status command domain behavior for the CLI."""

from __future__ import annotations

from rich.table import Table

from alloy import beads as bd
from alloy import lanes
from alloy.cli_common import _emit, _engine, _fail, console
from alloy.scheduler import (
    read_held_idle,
    read_pid,
)
from alloy.status_display import (
    _agent_label,
    _bead_row,
    _coloured,
    _status_sort_key,
    _truncate,
)


def _sandbox_status(engine) -> dict:
    """Per-run sandbox (alloy.sandbox): what the scheduler resolved at start
    (`host`, else resolved now) and the sandbox of every active run."""
    from alloy.sandbox import host_info, read_status

    data = read_status(engine.paths.root)
    host = data.get("host")
    if not host:
        try:
            host = host_info()
        except Exception as exc:  # status must never fail on this
            host = {"error": str(exc)}
    return {"host": host, "runs": list((data.get("runs") or {}).values())}


def _lane_queue_positions(beads_list: list[bd.Bead], ready_ids: set[str]) -> dict[str, int]:
    """Each ready bead's place in its own lane's queue (every lane is its own
    queue: a position counts the ready beads of that lane only)."""
    queue_order = sorted((b for b in beads_list if b.id in ready_ids), key=lambda b: (b.priority, b.id))
    positions: dict[str, int] = {}
    depth: dict[str, int] = {}
    for b in queue_order:
        depth[b.lane] = depth.get(b.lane, 0) + 1
        positions[b.id] = depth[b.lane]
    return positions


def _print_scheduler_notes(payload: dict) -> None:
    """The held-idle line and one line per unavailable runner."""
    held = payload["scheduler"].get("held_idle")
    if held:
        console.print(
            f"[yellow]held-idle[/]: {held.get('ready_idle')} ready bead(s) idle since {held.get('since')} "
            f"behind {held.get('holder')} ({held.get('hold_kind')})"
        )
    for slot in (payload.get("pipeline") or {}).get("slots", []):
        who = f" {slot['bead']} (run {slot['run']})" if slot.get("bead") else ""
        console.print(f"pipeline buffer slot-{slot['slot']}: {slot['state']}{who} at {slot['path']}")
    for entry in payload["runners_unavailable"]:
        label = f"{entry['harness']}:{entry['model']}" if entry["model"] else entry["harness"]
        source = {"window": "from rate-limit state", "message": "from the limit message"}.get(
            entry.get("source"), "default wait, no reset time known"
        )
        console.print(
            f"runner [yellow]{label}[/] unavailable until {entry['until']} "
            f"({entry.get('window') or 'unknown'} window, {source}) -- {entry['reason']}"
        )


def _pipeline_status(engine) -> dict:
    """{"pipeline": ...} once the root ever pipelined (docs/pipeline.md), else {}."""
    from alloy.pipeline import status as pipeline_status

    pipeline = pipeline_status(engine)
    return {"pipeline": pipeline} if pipeline is not None else {}


def status_impl(bead_id, repo, root, json, limit):
    """Show every bead Alloy tracks -- queued, running, or finished -- with its
    place in the schedule. Designed to be read by humans and by agents."""
    engine = _engine(repo, root)
    scheduler_pid = read_pid(engine.paths.scheduler_pid)

    if bead_id:
        try:
            beads_list = [engine.beads.show(bead_id)]
        except bd.BeadsError as exc:
            _fail(str(exc))
            return
    else:
        beads_list = engine.beads.alloy_beads()

    scheduler_lane = lanes.root_lane(engine.paths.root)
    ready_ids = {b.id for b in engine.beads.ready(limit=max(limit, 1000))}
    queue_position = _lane_queue_positions(beads_list, ready_ids)
    lane_of = {b.id: b.lane for b in beads_list}

    rows = [_bead_row(engine, b, ready_ids) for b in beads_list]
    for row in rows:
        row["queue_position"] = queue_position.get(row["bead"])
        row["lane"] = lane_of.get(row["bead"], lanes.DEFAULT_LANE)
    rows.sort(key=_status_sort_key)
    if not bead_id:
        rows = rows[:limit]

    scheduler = {"running": scheduler_pid is not None, "pid": scheduler_pid, "lane": scheduler_lane}
    if scheduler_pid is not None and (held_idle := read_held_idle(engine.paths)) is not None:
        scheduler["held_idle"] = held_idle
    payload = {
        "root": str(engine.paths.root),
        "repo": str(engine.repo),
        "scheduler": scheduler,
        # Runner circuit breaker: harnesses (or single models) skipped until
        # `until`; `window` (5h/weekly/month/unknown) blocks them and `source`
        # (window/message/default) says where `until` came from.
        "runners_unavailable": engine.store.runners_unavailable(),
        "sandbox": _sandbox_status(engine),
        "beads": rows,
    }
    payload.update(_pipeline_status(engine))
    if json:
        _emit(payload, True)
        return

    console.print(
        f"scheduler: [{'green' if scheduler_pid else 'yellow'}]"
        f"{'running (pid ' + str(scheduler_pid) + ')' if scheduler_pid else 'stopped'}[/]"
        f"  lane {scheduler_lane}"
    )
    _print_scheduler_notes(payload)
    if not rows:
        console.print("alloy is not tracking any beads yet")
        return
    show_lane = scheduler_lane != lanes.DEFAULT_LANE or any(row["lane"] != lanes.DEFAULT_LANE for row in rows)
    table = Table(show_header=True, header_style="bold", expand=True)
    # One line per bead, whatever the terminal width: the title gives way
    # first, identifiers and numbers keep their minimum widths.
    for column, min_width in (
        *((("lane", 4),) if show_lane else ()),
        ("parent", 10),
        ("bead", 12),
        ("title", 12),
        ("pri", 3),
        ("queue", 5),
        ("status", 9),
        ("stage", 9),
        ("agent", 14),
        ("iter", 4),
        ("tests", 18),
        ("elapsed", 7),
    ):
        table.add_column(
            column,
            no_wrap=True,
            overflow="ellipsis",
            min_width=min_width,
            ratio=4 if column == "title" else (2 if column == "agent" else None),
        )
    for row in rows:
        queue = str(row["queue_position"]) if row["queue_position"] else "-"
        max_iter = row["max_iterations"] if row["max_iterations"] is not None else "-"
        table.add_row(
            *((row["lane"],) if show_lane else ()),
            row.get("parent_bead_id") or "-",
            row["bead"],
            _truncate(row["title"], 32),
            str(row["priority"]),
            queue,
            _coloured(row["status"] or row["bead_status"]),
            row["stage"] or "-",
            _agent_label(row),
            f"{row['iteration']}/{max_iter}",
            row["tests"] or "-",
            row["elapsed"],
        )
    console.print(table)

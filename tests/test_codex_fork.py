"""Codex forks keep the parent's prompt-cache route (alloy.runners.codex_fork)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from alloy.runners import RunnerRegistry, codex_fork

PARENT = "01a2a768-0000-7000-8000-000000000001"

# Stores threads as codex-cli 0.180.0 does: the id a thread sends as its cache
# route is the `session_id` in the first line of its own rollout file.
FAKE_CODEX = """#!{python}
import json, os, sys
from pathlib import Path

home = Path(os.environ["CODEX_HOME"])
day = home / "sessions" / "2026" / "12" / "24"
argv = sys.argv[1:]
verb, source = argv[1], argv[2]
rest, prompt = iter(argv[3:]), None
for arg in rest:
    if arg in ("-c", "--model"):
        next(rest)
    elif arg == "-" or not arg.startswith("-"):
        prompt = sys.stdin.read() if arg == "-" else arg

def path_of(thread):
    return next(day.glob(f"*{{thread}}.jsonl"))

if verb == "fork" and prompt is None and (home / "needs-prompt").exists():
    sys.exit(1)
if verb == "fork":
    number = len(list(day.glob("*.jsonl"))) + 1
    thread = f"01a2a768-0000-7000-8000-{{number:012d}}"
    meta = {{"id": thread, "session_id": thread, "forked_from_id": source, "note": "\\u00fc"}}
    if (home / "odd-format").exists():
        del meta["session_id"]
    lines = [{{"type": "session_meta", "payload": meta}}, {{"type": "event_msg", "payload": {{"text": "\\u2028"}}}}]
    (day / f"rollout-x-{{thread}}.jsonl").write_text(
        "".join(json.dumps(line, ensure_ascii=False, separators=(",", ":")) + "\\n" for line in lines),
        encoding="utf-8",
    )
else:
    thread = source
print(json.dumps({{"type": "thread.started", "thread_id": thread}}))
if prompt is not None:
    with path_of(thread).open(encoding="utf-8") as handle:
        route = json.loads(handle.readline())["payload"].get("session_id")
    with (home / "requests.jsonl").open("a") as handle:
        request = {{"verb": verb, "thread": thread, "route": route, "argv": argv, "prompt": prompt}}
        handle.write(json.dumps(request) + "\\n")
    print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": "done"}}}}))
    print(json.dumps({{"type": "turn.completed", "usage": {{"input_tokens": 10, "cached_input_tokens": 9}}}}))
"""


class FakeCodex:
    def __init__(self, home: Path, binary: Path) -> None:
        self.home, self.binary = home, binary
        self.day = home / "sessions" / "2026" / "12" / "24"
        self.parent = self.day / f"rollout-x-{PARENT}.jsonl"

    def runner(self, name: str = "codex"):
        return RunnerRegistry({name: {"binary": str(self.binary)}}).get(name)

    @property
    def requests(self) -> list[dict]:
        return [json.loads(line) for line in (self.home / "requests.jsonl").read_text().splitlines()]


@pytest.fixture
def codex(tmp_path, monkeypatch) -> FakeCodex:
    home = tmp_path / "codex-home"
    binary = tmp_path / "codex"
    binary.write_text(FAKE_CODEX.format(python=sys.executable), encoding="utf-8")
    binary.chmod(0o755)
    fake = FakeCodex(home, binary)
    fake.day.mkdir(parents=True)
    fake.parent.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": PARENT, "session_id": PARENT}}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("CODEX_HOME", str(home))
    return fake


async def test_forks_share_the_parents_route_but_are_threads_of_their_own(codex, project):
    before = codex.parent.read_bytes()
    writer = await codex.runner().run("Implement it.", project, model="m", fork_session=PARENT)
    reader = await codex.runner("codex-readonly").run("Verify it.", project, model="m", fork_session=PARENT)

    assert writer.ok and reader.ok
    assert writer.text == "done" and writer.usage["cached_input_tokens"] == 9
    assert len({PARENT, writer.session_id, reader.session_id}) == 3
    first, second = codex.requests  # the forks themselves asked the model nothing
    assert (first["thread"], first["route"], first["prompt"]) == (writer.session_id, PARENT, "Implement it.")
    assert (second["thread"], second["route"], second["prompt"]) == (reader.session_id, PARENT, "Verify it.")
    assert 'sandbox_mode="workspace-write"' in first["argv"]
    assert 'sandbox_mode="read-only"' in second["argv"] and 'sandbox_mode="workspace-write"' not in second["argv"]
    assert codex.parent.read_bytes() == before


async def test_a_later_turn_and_a_fork_of_a_fork_keep_the_route(codex, project):
    runner = codex.runner()
    branch = await runner.run("one", project, fork_session=PARENT)
    again = await runner.run("two", project, resume_session=branch.session_id)
    nested = await runner.run("three", project, fork_session=branch.session_id)
    assert again.session_id == branch.session_id != nested.session_id
    assert [request["route"] for request in codex.requests] == [PARENT] * 3


async def test_a_long_prompt_reaches_the_fork_on_stdin(codex, project):
    prompt = "x" * 70_000
    result = await codex.runner().run(prompt, project, fork_session=PARENT)
    assert result.ok
    assert codex.requests[0]["prompt"] == prompt and codex.requests[0]["route"] == PARENT


def test_only_the_session_id_bytes_of_the_fork_change(codex):
    fork = PARENT[:-1] + "2"
    path = codex.day / f"rollout-x-{fork}.jsonl"
    meta = f'{{"type":"session_meta","payload":{{"session_id":"%s","id":"{fork}","text":"\u00fc \\u2028"}}}}\n'
    rest = '{"type":"event_msg","payload":{"text":"\u2028"}}\n{"unfinished'
    path.write_text(meta % fork + rest, encoding="utf-8")
    path.chmod(0o600)
    codex_fork.share_cache_route(codex.home, PARENT, fork)
    assert path.read_bytes() == (meta % PARENT + rest).encode("utf-8")
    assert path.stat().st_mode & 0o777 == 0o600
    assert not [p for p in codex.day.iterdir() if p.name.startswith(".")]


async def test_a_codex_that_needs_a_prompt_gets_a_plain_fork(codex, project):
    (codex.home / "needs-prompt").touch()
    result = await codex.runner().run("go", project, fork_session=PARENT)
    assert result.ok
    (request,) = codex.requests
    assert request["verb"] == "fork" and request["prompt"] == "go"
    assert request["thread"] == request["route"] == result.session_id


@pytest.mark.parametrize("problem", ["odd-format", "parent-missing", "parent-is-another-thread"])
async def test_an_unknown_rollout_is_left_alone_and_the_fork_still_runs(codex, project, problem):
    if problem == "odd-format":
        (codex.home / "odd-format").touch()
    elif problem == "parent-missing":
        codex.parent.unlink()
    else:
        codex.parent.write_text('{"type": "session_meta", "payload": {"id": "other", "session_id": "s"}}\n')
    result = await codex.runner().run("go", project, fork_session=PARENT)
    assert result.ok and result.session_id != PARENT
    (request,) = codex.requests
    assert request["thread"] == result.session_id and request["route"] != PARENT


def test_only_forks_go_through_the_launcher(codex):
    runner = codex.runner()
    fresh = runner.build_command("hi", model=None, structured_schema=None)
    resumed = runner.build_command("hi", model=None, structured_schema=None, resume_session="s")
    forked = runner.build_command("hi", model=None, structured_schema=None, fork_session="s")
    assert runner.full_argv("/bin/codex", fresh) == ["/bin/codex", *fresh]
    assert runner.full_argv("/bin/codex", resumed) == ["/bin/codex", *resumed]
    assert runner.full_argv("/bin/codex", forked)[1:3] == [codex_fork.__file__, "/bin/codex"]

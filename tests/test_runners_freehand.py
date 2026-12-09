"""The Freehand adapter and the shim it runs Freehand through."""

from __future__ import annotations

import json
import subprocess
import sys
import types
from datetime import timedelta
from pathlib import Path

import pytest

from alloy.runners import RunnerRegistry
from alloy.runners import freehand_shim as shim
from alloy.runners.freehand import CODEX_KEY_ENV, SHIM, FreehandRunner, interpreter_of


def registry(tmp_path: Path, **config) -> RunnerRegistry:
    # The fake `freehand` on PATH stands in for Freehand's interpreter.
    return RunnerRegistry({"freehand": {"python": "freehand", **config}}, log_dir=tmp_path / "logs")


def calls(fake_harnesses) -> list[dict]:
    lines = (fake_harnesses.workdir / "calls.jsonl").read_text().splitlines()
    return [json.loads(line) for line in lines]


async def test_reads_the_result_event_and_this_calls_usage(fake_harnesses, project, tmp_path):
    fake_harnesses.configure({"implement": {"text": "changed one file", "session_id": "20261209-1"}})
    runner = registry(tmp_path).get("freehand")
    result = await runner.run("Implement the smallest change.", project, model="gpt-6.2-sol")
    assert result.ok
    assert result.runner == "freehand"
    assert result.text == "changed one file"
    assert result.session_id == "20261209-1"
    # call_usage (this call) wins over usage (the whole session).
    assert result.usage == {
        "input_tokens": 100,
        "cached_input_tokens": 60,
        "output_tokens": 20,
        "reasoning_output_tokens": 5,
        "model_calls": 2,
        "tool_calls": 1,
    }


async def test_prompt_goes_on_stdin_through_the_shim(fake_harnesses, project, tmp_path):
    fake_harnesses.configure({})
    await registry(tmp_path).get("freehand").run("-starts with a dash. Implement the smallest change.", project)
    (call,) = calls(fake_harnesses)
    assert call["argv"][:4] == [SHIM, "-p", "-", "--json"]
    assert call["role"] == "implement"
    assert call["prompt"].startswith("-starts with a dash")


async def test_new_sessions_use_the_codex_backend(fake_harnesses, project, tmp_path):
    fake_harnesses.configure({})
    await registry(tmp_path).get("freehand").run("Implement the smallest change.", project)
    argv = calls(fake_harnesses)[0]["argv"]
    assert argv[argv.index("--api-base") + 1] == shim.CODEX_BASE
    assert argv[argv.index("--api-key-env") + 1] == CODEX_KEY_ENV


async def test_without_codex_auth_freehand_uses_its_own_sign_in(fake_harnesses, project, tmp_path):
    fake_harnesses.configure({})
    await registry(tmp_path, codex_auth=False).get("freehand").run("Implement the smallest change.", project)
    assert "--api-base" not in calls(fake_harnesses)[0]["argv"]


async def test_resume_and_fork(fake_harnesses, project, tmp_path):
    fake_harnesses.configure({})
    runner = registry(tmp_path).get("freehand")
    assert runner.can_fork()
    await runner.run("Implement the smallest change.", project, resume_session="s-1")
    await runner.run("Implement the smallest change.", project, fork_session="s-2")
    resumed, forked = calls(fake_harnesses)
    assert resumed["resume"] == "s-1" and "fork" not in resumed
    assert forked["fork"] == "s-2" and "--fork" in forked["argv"]
    # A session keeps the API it started with; Freehand would only warn.
    assert "--api-base" not in resumed["argv"] and "--api-base" not in forked["argv"]


async def test_error_status_with_exit_zero_is_a_failed_call(fake_harnesses, project, tmp_path):
    fake_harnesses.configure({"implement": {"exit": 0, "status": "error", "text": "usage limit reached"}})
    result = await registry(tmp_path).get("freehand").run("Implement the smallest change.", project)
    assert not result.ok
    assert "usage limit reached" in (result.error or "")


async def test_a_call_stopped_at_the_time_limit_keeps_its_session(fake_harnesses, project, tmp_path):
    fake_harnesses.configure({"implement": {"sleep": 5, "session_id": "20261209-slow"}})
    result = (
        await registry(tmp_path)
        .get("freehand")
        .run("Implement the smallest change.", project, timeout=timedelta(seconds=1))
    )
    assert not result.ok
    assert result.session_id == "20261209-slow"


def test_effort_and_model_flags():
    runner = FreehandRunner(python=sys.executable)
    args = runner.build_command_stdin(model="gpt-6.2-sol", structured_schema=None, effort="minimal")
    assert args[args.index("--model") + 1] == "gpt-6.2-sol"
    assert args[args.index("--effort") + 1] == "low"
    args = runner.build_command_stdin(model=None, structured_schema=None, effort="high")
    assert args[args.index("--effort") + 1] == "high" and "--model" not in args


def test_home_and_codex_auth_reach_the_environment():
    runner = FreehandRunner(home="~/fh-home")
    assert runner.env_overrides["FREEHAND_HOME"] == str(Path("~/fh-home").expanduser())
    assert runner.env_overrides[shim.CODEX_AUTH_ENV] == "1"
    assert shim.CODEX_AUTH_ENV not in FreehandRunner(codex_auth=False).env_overrides


def test_interpreter_comes_from_the_launchers_shebang(tmp_path):
    launcher = tmp_path / "freehand"
    launcher.write_text(f"#!{sys.executable}\nimport sys\n")
    assert interpreter_of(str(launcher)) == sys.executable
    launcher.write_text("#!/usr/bin/env python3\n")
    assert interpreter_of(str(launcher)) is None
    assert interpreter_of(None) is None


def test_registry_resolves_freehand_to_its_interpreter(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    launcher = bindir / "freehand"
    launcher.write_text(f"#!{sys.executable}\n")
    launcher.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir))
    runner = RunnerRegistry().get("freehand")
    assert runner.available()
    assert runner.resolve_binary() == sys.executable


# -- the shim ------------------------------------------------------------------


def test_call_usage_subtracts_the_counters_a_session_started_with(tmp_path):
    state = tmp_path / ".state"
    state.mkdir()
    (state / "meta.json").write_text(json.dumps({"input_tokens": 1000, "cached_tokens": 900, "model_calls": 4}))
    before = shim.read_counters(tmp_path)
    (state / "meta.json").write_text(json.dumps({"input_tokens": 1500, "cached_tokens": 1300, "model_calls": 6}))
    usage = shim.call_usage(before, shim.read_counters(tmp_path))
    assert usage["input_tokens"] == 500 and usage["cached_tokens"] == 400 and usage["model_calls"] == 2
    assert shim.read_counters(tmp_path / "missing") == {}


def test_codex_headers_carry_the_codex_sign_in(tmp_path):
    auth = tmp_path / "auth.json"
    auth.write_text(json.dumps({"tokens": {"access_token": "tok", "account_id": "acct"}}))
    headers = shim.codex_headers({"Authorization": "Bearer unused", "session_id": "s"}, auth)
    assert headers["Authorization"] == "Bearer tok"
    assert headers["ChatGPT-Account-ID"] == "acct"
    assert headers["session_id"] == "s"


@pytest.fixture
def fake_freehand(monkeypatch):
    """The three Freehand hooks the shim patches, as a stand-in package."""
    trusted: list[Path] = []
    posted: list[tuple[str, dict]] = []
    emitted: list[dict] = []

    class JsonEvents:
        def emit(self, obj):
            emitted.append(obj)

    def post(agent, url, headers, body, read_stream):
        posted.append((url, headers))
        return {}

    package = types.ModuleType("freehand")
    package.__path__ = []
    session = types.SimpleNamespace(set_trust=lambda cwd, value: trusted.append(cwd))
    ui = types.SimpleNamespace(JsonEvents=JsonEvents)
    runtime = types.ModuleType("freehand.runtime")
    runtime.__path__ = []
    providers = types.SimpleNamespace(_post=post)
    package.session, package.ui, package.runtime, runtime.providers = session, ui, runtime, providers
    for name, module in {
        "freehand": package,
        "freehand.session": session,
        "freehand.ui": ui,
        "freehand.runtime": runtime,
        "freehand.runtime.providers": providers,
    }.items():
        monkeypatch.setitem(sys.modules, name, module)
    return types.SimpleNamespace(
        trusted=trusted, posted=posted, emitted=emitted, JsonEvents=JsonEvents, providers=providers
    )


def test_shim_trusts_the_worktree_and_routes_codex_calls(fake_freehand, tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "auth.json").write_text(json.dumps({"tokens": {"access_token": "tok", "account_id": "acct"}}))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv(shim.CODEX_AUTH_ENV, "1")
    shim.install(tmp_path)
    assert fake_freehand.trusted == [tmp_path]
    fake_freehand.providers._post(None, shim.CODEX_BASE + "/responses", {"Authorization": "Bearer unused"}, {}, None)
    api = "https://api.openai.com/v1/responses"
    fake_freehand.providers._post(None, api, {"Authorization": "Bearer key"}, {}, None)
    (_, codex_headers), (_, other_headers) = fake_freehand.posted
    assert codex_headers["Authorization"] == "Bearer tok"
    assert other_headers["Authorization"] == "Bearer key"


def test_shim_leaves_calls_alone_without_codex_auth(fake_freehand, tmp_path, monkeypatch):
    monkeypatch.delenv(shim.CODEX_AUTH_ENV, raising=False)
    shim.install(tmp_path)
    fake_freehand.providers._post(None, shim.CODEX_BASE + "/responses", {"Authorization": "Bearer x"}, {}, None)
    assert fake_freehand.posted[0][1] == {"Authorization": "Bearer x"}


def test_shim_adds_this_calls_usage_to_the_result_event(fake_freehand, tmp_path):
    session_dir = tmp_path / "session"
    (session_dir / ".state").mkdir(parents=True)
    meta = session_dir / ".state" / "meta.json"
    meta.write_text(json.dumps({"input_tokens": 1000, "output_tokens": 50}))
    shim.install(tmp_path)
    events = fake_freehand.JsonEvents()
    events.emit({"type": "session", "id": "s", "path": str(session_dir)})
    meta.write_text(json.dumps({"input_tokens": 1800, "output_tokens": 80}))
    events.emit({"type": "result", "status": "done", "usage": {"input_tokens": 1800}})
    result = fake_freehand.emitted[-1]
    assert result["call_usage"]["input_tokens"] == 800
    assert result["call_usage"]["output_tokens"] == 30
    assert result["usage"] == {"input_tokens": 1800}


def test_shim_runs_as_a_script_with_the_real_package_not_alloys_module(tmp_path):
    """Run as a script, the shim's own folder (with Alloy's freehand.py) must
    not shadow the freehand package."""
    package = tmp_path / "site" / "freehand"
    (package / "runtime").mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (package / "session.py").write_text("def set_trust(cwd, value):\n    pass\n\nfind = fork = None\n")
    (package / "ui.py").write_text("class JsonEvents:\n    def emit(self, obj):\n        print(obj)\n")
    (package / "runtime" / "__init__.py").write_text("")
    (package / "runtime" / "providers.py").write_text("def _post(*args):\n    return {}\n")
    (package / "cli.py").write_text("import sys\ndef main():\n    print('real freehand', sys.argv[1:])\n    return 0\n")
    done = subprocess.run(
        [sys.executable, SHIM, "-p", "-"],
        cwd=tmp_path,
        env={"PYTHONPATH": str(tmp_path / "site"), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    assert "real freehand ['-p', '-']" in done.stdout


def test_fork_makes_a_copy_and_resumes_it(tmp_path):
    forked: list[Path] = []

    def fork(source: Path) -> Path:
        forked.append(source)
        return tmp_path / "branch-2"

    argv = ["-p", "-", "--json", "--resume", "tests-1", "--fork", "--model", "m"]
    out = shim.fork_in_argv(argv, lambda prefix: tmp_path / prefix, fork)
    assert out == ["-p", "-", "--json", "--resume", "branch-2", "--model", "m"]
    assert forked == [tmp_path / "tests-1"]
    assert shim.fork_in_argv(["-p", "-", "--resume", "x"], None, None) == ["-p", "-", "--resume", "x"]
    unknown = ["-p", "-", "--resume", "nope", "--fork"]
    assert shim.fork_in_argv(unknown, lambda prefix: None, fork) == unknown

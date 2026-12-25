"""The landing gate: before any recipe finishes a bead as done, Alloy runs the
recipe's `landing_gate:` checks whose path globs match what the bead's diff
touches -- on the final tree. A red gate check keeps the bead from finishing."""

from __future__ import annotations

from dataclasses import replace

import pytest
from conftest import IMPLEMENTATION, implement_entry, verifier_run_entry, verifier_stop_entry
from support import load_config, make_bead, make_harness
from test_fast_track import done_entry, run_check_entry
from test_landing_gate_known_red import _dispositions
from workflow_support import FULL_SUITE, TARGETED_SLUGIFY, verification_script

from alloy.config import ConfigError, Limits, RecipeConfig, load_recipe
from alloy.recipes.landing_gate import gate_checks, path_matches

GATE_FILE = "mypkg/gate.txt"
GATE_CMD = f"test -f {GATE_FILE}"
PROBE = "test -f mypkg/__init__.py"


def gate(paths, cmd=GATE_CMD, purpose="package suite"):
    return RecipeConfig.parse(
        {"name": "x", "landing_gate": [{"paths": paths, "checks": [{"cmd": cmd, "purpose": purpose}]}]}
    ).landing_gate


# -- selection ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "glob", "expected"),
    [
        ("packages/client/lib/a.dart", "packages/client/**", True),
        ("packages/client", "packages/client/**", True),
        ("packages/server/lib/a.dart", "packages/client/**", False),
        ("packages/client/pubspec.yaml", "packages/*/pubspec.yaml", True),
        ("packages/client/lib/pubspec.yaml", "packages/*/pubspec.yaml", False),
        ("docs/a.md", "**/*.md", True),
        ("a.md", "**/*.md", True),
        ("scripts/run.sh", "scripts/*", True),
        ("scripts/sub/run.sh", "scripts/*", False),
    ],
)
def test_path_globs(path, glob, expected):
    assert path_matches(path, glob) is expected


def test_every_matching_entry_is_selected_once_in_order():
    config = RecipeConfig.parse(
        {
            "name": "x",
            "landing_gate": [
                {"paths": ["packages/client/**"], "checks": [{"cmd": "client-gates"}, {"cmd": "shared"}]},
                {"paths": ["packages/server/**"], "checks": [{"cmd": "server-suite"}]},
                {"paths": ["packages/*/pubspec.yaml"], "checks": [{"cmd": "shared"}, {"cmd": "pub-check"}]},
            ],
        }
    )
    selected = gate_checks(config.landing_gate, ["packages/client/pubspec.yaml", "README.md"])
    assert [spec.cmd for spec in selected] == ["client-gates", "shared", "pub-check"]
    assert gate_checks(config.landing_gate, ["README.md"]) == []


def test_landing_gate_entries_need_paths_and_checks():
    with pytest.raises(ConfigError, match="paths"):
        RecipeConfig.parse({"name": "x", "landing_gate": [{"checks": [{"cmd": "x"}]}]})
    with pytest.raises(ConfigError, match="checks"):
        RecipeConfig.parse({"name": "x", "landing_gate": [{"paths": ["a/**"]}]})


def test_no_landing_gate_by_default():
    assert load_config().landing_gate == ()


# -- fast-track ---------------------------------------------------------------


def fast_track(paths, **limits):
    config = load_recipe("fast-track")
    config = replace(config, landing_gate=gate(paths))
    if limits:
        config = replace(config, limits=replace(config.limits, **limits))
    return config


def harness_for(project, alloy_home, config, recipe_name):
    return make_harness(
        project,
        alloy_home,
        bead=make_bead(metadata={"alloy_recipe": recipe_name}),
        config=config,
        recipe_name=recipe_name,
    )


GREEN_FAST_TRACK = [
    run_check_entry(PROBE, write=[{"path": "mypkg/__init__.py", "content": IMPLEMENTATION}]),
    done_entry(reason="verified"),
    run_check_entry(PROBE, reason="final pass check"),
    done_entry(reason="final pass verified"),
]


GREEN_GATED_FAST_TRACK = GREEN_FAST_TRACK[:2]
"""A gated recipe has no final broader pass: done goes straight to the gate."""


async def test_fast_track_red_gate_goes_back_to_the_agent_as_a_failed_check(project, alloy_home, fake_harnesses):
    fake_harnesses.configure(
        {
            "implement": [
                *GREEN_GATED_FAST_TRACK,
                run_check_entry(GATE_CMD, write=[{"path": GATE_FILE, "content": "ok"}]),
                done_entry(reason="gate fixed"),
            ]
        }
    )
    harness = harness_for(project, alloy_home, fast_track(["mypkg/**"], max_iterations=20), "fast-track")
    final = await harness.start()

    assert final["outcome"] == "done"
    gate_runs = [c for c in final["checks"] if c["command"] == GATE_CMD and c["purpose"] == "package suite"]
    assert [c["exit_code"] for c in gate_runs] == [1, 0]
    calls = fake_harnesses.calls_for("implement")
    assert len(calls) == 4, "no final-pass round once a landing gate is configured"
    after_gate = calls[2]["prompt"]
    assert "landing gate" in after_gate and GATE_CMD in after_gate
    assert not any("broadest" in call["prompt"] for call in calls)


async def test_a_gate_whose_paths_the_diff_does_not_touch_never_runs(project, alloy_home, fake_harnesses):
    fake_harnesses.configure({"implement": GREEN_FAST_TRACK})
    harness = harness_for(project, alloy_home, fast_track(["packages/server/**"]), "fast-track")
    final = await harness.start()

    assert final["outcome"] == "done"
    assert all(c["command"] != GATE_CMD for c in final["checks"])


async def test_a_red_gate_at_the_iteration_limit_parks_for_a_human(project, alloy_home, fake_harnesses):
    fake_harnesses.configure({"implement": GREEN_FAST_TRACK})
    harness = harness_for(project, alloy_home, fast_track(["mypkg/**"], max_iterations=4), "fast-track")
    final = await harness.start()

    assert "__interrupt__" in final
    payload = final["__interrupt__"][0].value
    assert "landing gate" in payload["reason"] and GATE_CMD in payload["reason"]
    assert final.get("outcome") is None


# -- tdd-loop -----------------------------------------------------------------


async def test_tdd_loop_red_gate_is_a_new_implement_iteration(project, alloy_home, fake_harnesses):
    fake_harnesses.configure(
        verification_script(
            implement=[
                implement_entry(succeed=True),
                {
                    "text": "Added the gate file.",
                    "write": [
                        {"path": "mypkg/__init__.py", "content": IMPLEMENTATION},
                        {"path": GATE_FILE, "content": "ok"},
                    ],
                },
            ]
        )
    )
    harness = harness_for(project, alloy_home, load_config(landing_gate=gate(["mypkg/**"])), "tdd-loop")
    final = await harness.start()

    assert final["outcome"] == "done"
    assert final["iteration"] == 2
    second = fake_harnesses.calls_for("implement")[1]["prompt"]
    assert "landing gate" in second and GATE_CMD in second
    verifier_prompts = [call["prompt"] for call in fake_harnesses.calls_for("verifier")]
    assert verifier_prompts, "the verifier ran"
    assert not any("broadest" in prompt for prompt in verifier_prompts), "gated: no final broader pass"


async def test_gate_only_command_is_refused_in_the_loop_and_runs_at_landing(project, alloy_home, fake_harnesses):
    fake_harnesses.configure(
        verification_script(
            verifier=[verifier_run_entry(PROBE), verifier_run_entry(TARGETED_SLUGIFY), verifier_stop_entry("green")],
        )
    )
    verification = RecipeConfig.parse({"name": "x", "verification": {"gate_only": [r"^test -f mypkg/"]}}).verification
    config = load_config(verification=verification, landing_gate=gate(["mypkg/**"], cmd=PROBE))
    final = await harness_for(project, alloy_home, config, "tdd-loop").start()

    assert final["outcome"] == "done"
    refusal, landing = [check for check in final["checks"] if check["command"] == PROBE]
    assert refusal["refused"].startswith("gate-only, runs at landing")
    assert landing["origin"] == "gate" and landing["exit_code"] == 0
    assert final["iteration_checks"] == 1
    second = fake_harnesses.calls_for("verifier")[1]["prompt"]
    assert "gate-only, runs at landing" in second
    assert f"`{PROBE}` was not run: whole suites are gate-only" in second
    assert "## Whole suites are not checks" in second and f"`{PROBE}`" in second.split("## Whole suites")[1]


def _batch(*commands):
    return {
        "structured": {
            "action": "run",
            "command": "",
            "purpose": "",
            "kind": "regression",
            "required": True,
            "reason": "",
            "checks": [
                {"command": command, "purpose": "whole suite", "kind": "regression", "required": True}
                for command in commands
            ],
        }
    }


SUITE_A = "AFFECTED_FULL=1 ./scripts/run_tests.sh client-affected"
SUITE_B = "env -u X ./scripts/run_tests.sh server-affected"
TENTURA_GATE_ONLY = [
    r"""\brun_tests\.sh['"]?\s+['"]?[a-z]+-(?:affected|all|unit|regression)\b""",
]


async def test_gate_only_suites_asked_twice_end_verification_instead_of_parking(project, alloy_home, fake_harnesses):
    """tentura-kh67.1 / 1brc.1 (2026-12-06): the verifier asked for the
    client-affected + server-affected pair twice; both refusals counted as
    unrunnable commands and the run parked for a human, who resumed it
    unchanged. Now the first ask is answered, the second ends verification and
    the acceptance gate reads the targeted evidence that did run."""
    fake_harnesses.configure(
        verification_script(
            verifier=[
                verifier_run_entry(TARGETED_SLUGIFY),
                _batch(SUITE_A, SUITE_B),
                _batch(SUITE_B, SUITE_A),
                verifier_stop_entry("must not be asked"),
            ],
        )
    )
    verification = RecipeConfig.parse({"name": "x", "verification": {"gate_only": TENTURA_GATE_ONLY}}).verification
    config = load_config(verification=verification, landing_gate=gate(["mypkg/**"], cmd=PROBE))
    final = await harness_for(project, alloy_home, config, "tdd-loop").start()

    assert "__interrupt__" not in final, "no human stop for gate-only suites"
    assert final["outcome"] == "done"
    assert len(fake_harnesses.calls_for("verifier")) == 3, "the third ask never reaches the agent"
    refused = [check for check in final["checks"] if check["refused"]]
    assert [check["command"] for check in refused] == [SUITE_A, SUITE_B, SUITE_B, SUITE_A]
    assert all(check["refused"].startswith("gate-only") for check in refused)
    assert final["iteration_checks"] == 1, "refusals spend no check budget"
    assert final["verifier_stop"]["reason"].startswith("Alloy ended verification")
    assert [c for c in final["checks"] if c["origin"] == "gate"][0]["command"] == PROBE


async def test_a_gate_only_ask_followed_by_a_real_check_keeps_verifying(project, alloy_home, fake_harnesses):
    fake_harnesses.configure(
        verification_script(
            verifier=[
                _batch(SUITE_A),
                verifier_run_entry(TARGETED_SLUGIFY),
                _batch(SUITE_B),
                verifier_stop_entry("green"),
            ],
        )
    )
    verification = RecipeConfig.parse({"name": "x", "verification": {"gate_only": TENTURA_GATE_ONLY}}).verification
    config = load_config(verification=verification, landing_gate=gate(["mypkg/**"], cmd=PROBE))
    final = await harness_for(project, alloy_home, config, "tdd-loop").start()

    assert final["outcome"] == "done"
    assert len(fake_harnesses.calls_for("verifier")) == 4, "a runnable check in between resets the count"
    assert final["verifier_stop"]["reason"] == "green"


async def test_budget_landing_also_needs_the_gate(project, alloy_home, fake_harnesses):
    from conftest import acceptance_entry

    fake_harnesses.configure(
        verification_script(
            verifier=[verifier_run_entry(FULL_SUITE, kind="regression"), verifier_stop_entry("green")],
            acceptance=[acceptance_entry("verify_more", "would like an extra lint run")],
        )
    )
    limits = Limits(max_iterations=5, max_consiliums=0, max_agent_calls=100, max_cheap_agent_calls=4)
    config = load_config(limits=limits, landing_gate=gate(["mypkg/**"]))
    harness = harness_for(project, alloy_home, config, "tdd-loop")
    final = await harness.start()

    assert "__interrupt__" in final, "a red gate must keep a budget stop from landing"
    assert final.get("budget_landed") is None
    assert GATE_CMD in final["__interrupt__"][0].value["reason"]


# -- which paths count --------------------------------------------------------


def _commit(project, files):
    import subprocess

    for path, content in files.items():
        (project / path).parent.mkdir(parents=True, exist_ok=True)
        (project / path).write_text(content)
    subprocess.run(["git", "add", "-A"], cwd=project, check=True)
    subprocess.run(["git", "commit", "-qm", "seed"], cwd=project, check=True)


def _worktree(project):
    from alloy.worktree import Worktree, WorktreeManager

    manager = WorktreeManager(repo=project, root=project.parent / "wt")
    return manager, Worktree("t-1", project, "", manager.head(project))


@pytest.mark.parametrize("staged", [False, True])
def test_a_moved_file_counts_under_its_old_and_new_path(project, staged):
    import subprocess

    _commit(project, {"packages/server/lib/x.dart": "class X {}\n" * 20})
    manager, worktree = _worktree(project)
    (project / "packages/shared").mkdir(parents=True)
    if staged:
        subprocess.run(["git", "mv", "packages/server/lib/x.dart", "packages/shared/x.dart"], cwd=project, check=True)
    else:
        (project / "packages/server/lib/x.dart").rename(project / "packages/shared/x.dart")

    changed = manager.changed_files(worktree)
    assert "packages/server/lib/x.dart" in changed and "packages/shared/x.dart" in changed


def test_lockfiles_count_for_gate_selection_but_stay_out_of_the_default_list(project):
    _commit(project, {"packages/web/pnpm-lock.yaml": "lockfileVersion: 1\n"})
    manager, worktree = _worktree(project)
    (project / "packages/web/pnpm-lock.yaml").write_text("lockfileVersion: 2\n")

    assert manager.changed_files(worktree) == []
    assert manager.changed_files(worktree, keep_lockfiles=True) == ["packages/web/pnpm-lock.yaml"]


async def test_moving_a_file_out_of_a_gated_package_still_runs_its_gate(project, alloy_home, fake_harnesses):
    _commit(project, {"mypkg/old.py": "OLD = 1\n" * 20})
    move = {"write": [{"path": "other/old.py", "content": "OLD = 1\n" * 20}], "delete": ["mypkg/old.py"]}
    fake_harnesses.configure(
        {
            "implement": [
                {**run_check_entry("test -f other/old.py"), **move},
                done_entry(reason="verified"),
                run_check_entry("test -f other/old.py", reason="final pass check"),
                done_entry(reason="final pass verified"),
            ]
        }
    )
    config = fast_track(["mypkg/**"])
    config = replace(config, landing_gate=gate(["mypkg/**"], cmd="test -f other/old.py"))
    harness = harness_for(project, alloy_home, config, "fast-track")
    final = await harness.start()

    assert final["outcome"] == "done"
    assert any(c["purpose"] == "package suite" for c in final["checks"]), "the mypkg gate must have run"


# -- order (landing_gate_order) -----------------------------------------------


async def test_the_gate_runs_in_ranking_order_and_logs_why(project, alloy_home, fake_harnesses, tmp_path):
    import json
    from datetime import datetime, timezone

    from alloy.config import GateOrderSpec

    first, second = "test -f mypkg/__init__.py", "test -d mypkg"
    ranking = tmp_path / "ranking.json"
    ranking.write_text(
        json.dumps(
            {
                "version": 1,
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "areas": {"pkg": ["mypkg/**"]},
                "commands": {
                    first: {"by_area": {"*": {"p_fail": 0.01, "cost_s": 600}}},
                    second: {"by_area": {"pkg": {"p_fail": 0.2, "cost_s": 10, "n": 9}}},
                },
            }
        )
    )
    fake_harnesses.configure(verification_script())
    landing = RecipeConfig.parse(
        {"name": "x", "landing_gate": [{"paths": ["mypkg/**"], "checks": [{"cmd": first}, {"cmd": second}]}]}
    ).landing_gate
    config = load_config(landing_gate=landing, landing_gate_order=GateOrderSpec(ranking=str(ranking)))
    harness = harness_for(project, alloy_home, config, "tdd-loop")
    final = await harness.start()

    assert final["outcome"] == "done"
    assert [c["command"] for c in final["checks"] if c["origin"] == "gate"] == [second, first]
    assert any("landing gate order (ranked p_fail/cost, pkg)" in line for line in final["journal"])
    logs = [*alloy_home.rglob("landing-gate-order-*.log"), *project.rglob("landing-gate-order-*.log")]
    assert logs and "ratio=" in logs[0].read_text(), "the order and its reasons are in the run's log dir"


async def test_without_a_ranking_file_the_gate_keeps_recipe_order(project, alloy_home, fake_harnesses):
    from alloy.config import GateOrderSpec

    first, second = "test -f mypkg/__init__.py", "test -d mypkg"
    fake_harnesses.configure(verification_script())
    landing = RecipeConfig.parse(
        {"name": "x", "landing_gate": [{"paths": ["mypkg/**"], "checks": [{"cmd": first}, {"cmd": second}]}]}
    ).landing_gate
    config = load_config(landing_gate=landing, landing_gate_order=GateOrderSpec(ranking="no/such.json"))
    final = await harness_for(project, alloy_home, config, "tdd-loop").start()

    assert [c["command"] for c in final["checks"] if c["origin"] == "gate"] == [first, second]
    assert any("(recipe order: ranking file no/such.json not found)" in line for line in final["journal"]), final[
        "journal"
    ]


# -- checks that never finished ------------------------------------------------


def _flaky_machine(project, exits):
    """A gate command that exits with each of `exits` in turn."""
    script = project.parent / "gate.sh"
    counter = project.parent / "gate-count"
    script.write_text(
        f"n=$(cat {counter} 2>/dev/null || echo 0); echo $((n+1)) > {counter}\n"
        f'set -- {" ".join(map(str, exits))}; shift $n; exit "$1"\n'
    )
    return f"sh {script}"


async def test_a_gate_check_stopped_by_infrastructure_runs_again_without_implement(project, alloy_home, fake_harnesses):
    fake_harnesses.configure(verification_script())
    config = load_config(landing_gate=gate(["mypkg/**"], cmd=_flaky_machine(project, [75, 0])))
    final = await harness_for(project, alloy_home, config, "tdd-loop").start()

    assert final["outcome"] == "done"
    assert final["iteration"] == 1 and len(fake_harnesses.calls_for("implement")) == 1
    assert [c["exit_code"] for c in final["checks"] if c["origin"] == "gate"] == [75, 0]
    assert any("did not finish" in line and "running it again" in line for line in final["journal"])


async def test_a_gate_check_that_timed_out_runs_again(project, alloy_home, fake_harnesses):
    fake_harnesses.configure(verification_script())
    once = project.parent / "ran-once"
    entry = {"cmd": f"test -f {once} || {{ touch {once}; sleep 30; }}", "timeout_minutes": 0.02}
    landing = RecipeConfig.parse({"name": "x", "landing_gate": [{"paths": ["mypkg/**"], "checks": [entry]}]})
    config = load_config(landing_gate=landing.landing_gate)
    final = await harness_for(project, alloy_home, config, "tdd-loop").start()

    assert final["outcome"] == "done"
    assert final["iteration"] == 1
    assert [c["timed_out"] for c in final["checks"] if c["origin"] == "gate"] == [True, False]


async def test_infrastructure_twice_parks_instead_of_going_to_implement(project, alloy_home, fake_harnesses):
    fake_harnesses.configure(verification_script())
    config = load_config(landing_gate=gate(["mypkg/**"], cmd=_flaky_machine(project, [75, 75, 0])))
    final = await harness_for(project, alloy_home, config, "tdd-loop").start()

    assert "__interrupt__" in final
    assert final["__interrupt__"][0].value["reason"].startswith("infrastructure: the landing gate check")
    assert _dispositions(alloy_home) == ["rerun", "timeout"], "exit 75 is not counted as returned to implement"
    assert len(fake_harnesses.calls_for("implement")) == 1


async def test_a_stopped_check_that_names_a_failing_test_is_the_beads_failure(project, alloy_home, fake_harnesses):
    """run_tests.sh exits 124 when one chunk timed out, also when another chunk had a real failure."""
    red = "sh -c 'test -f mypkg/gate.txt || { echo \"00:01 +0 -1: test/a_test.dart: broken [E]\"; exit 124; }'"
    fixed = {
        "text": "fixed",
        "write": [{"path": "mypkg/__init__.py", "content": IMPLEMENTATION}, {"path": GATE_FILE, "content": "ok"}],
    }
    fake_harnesses.configure(verification_script(implement=[implement_entry(succeed=True), fixed]))
    config = load_config(landing_gate=gate(["mypkg/**"], cmd=red))
    final = await harness_for(project, alloy_home, config, "tdd-loop").start()

    assert final["outcome"] == "done" and final["iteration"] == 2
    assert [c["exit_code"] for c in final["checks"] if c["origin"] == "gate"] == [124, 0]

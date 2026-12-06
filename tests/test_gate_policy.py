"""Gate-only classification of verifier commands (alloy.recipes.gate_policy).

The command strings are real verifier proposals from Tentura's
`.alloy/logs/*/check-*.log` (2026-11-22 .. 2026-12-06), and the patterns are
the one Tentura's generated recipes carried then plus the broadened one.
"""

from __future__ import annotations

import re

import pytest

from alloy.recipes.gate_policy import gate_only_commands, gate_only_note, is_gate_only, simple_commands

# The pattern in Tentura's generated recipes until 2026-12-06.
CURRENT = re.compile(
    r"""\brun_tests\.sh['"]?\s+(?:(?:--dry-run|-j\s+\S+)\s+)*['"]?"""
    r"""(?:server-affected|client-affected|server-unit|client-all|server-regression)\b"""
)
# Its broadened form: every *-affected / *-all / *-unit / *-regression profile.
BROAD = re.compile(r"""\brun_tests\.sh['"]?\s+['"]?[a-z]+-(?:affected|all|unit|regression)\b""")

GATE_ONLY = [
    "./scripts/run_tests.sh server-affected",
    "scripts/run_tests.sh client-all",
    "AFFECTED_FULL=1 ./scripts/run_tests.sh client-affected",
    "AFFECTED_FULL=1 scripts/run_tests.sh -j 4 client-affected",
    "TZ=UTC AFFECTED_FULL=1 ./scripts/run_tests.sh client-affected",
    "TZ=Europe/Amsterdam TENTURA_PG_TESTS_REQUIRED=1 scripts/run_tests.sh server-affected",
    "env -u INVITATION_TTL AFFECTED_FULL=1 scripts/run_tests.sh server-affected",
    "env AFFECTED_FULL=1 TENTURA_PG_TESTS_REQUIRED=1 scripts/run_tests.sh server-affected",
    "env -u MIN_CLIENT_VERSION TENTURA_PG_TESTS_REQUIRED=1 scripts/run_tests.sh server-regression",
    "scripts/run_tests.sh --dry-run client-affected",
    "./scripts/run_with_test_cleanup.sh -- scripts/run_tests.sh server-regression",
    "bash -o pipefail -c './scripts/run_tests.sh server-affected 2>&1 | tail -n 80'",
    "bash -o pipefail -c 'AFFECTED_FULL=1 scripts/run_tests.sh server-affected 2>&1 | awk '\\''/\\[E\\]/ { c=12 }'\\'''",
    "log=$(mktemp) || exit 1; trap 'rm -f \"$log\"' EXIT; rc=0; scripts/run_tests.sh server-affected >\"$log\" 2>&1 || rc=$?",
    "log=$(mktemp /tmp/tentura-client-affected.XXXXXX) || exit 1\n"
    "AFFECTED_FULL=1 ./scripts/run_tests.sh client-affected >\"$log\" 2>&1\nstatus=$?",
    "rc=0; scripts/run_tests.sh client-gates || rc=1; scripts/run_tests.sh client-all || rc=1; "
    "scripts/run_tests.sh server-regression || rc=1; exit \"$rc\"",
    "scripts/run_tests.sh client-gates && scripts/run_tests.sh client-all && scripts/run_tests.sh server-regression",
    "nice -n 19 ./scripts/run_tests.sh server-unit",
    "timeout 30m scripts/run_tests.sh server-unit",
]

# Missed by CURRENT: the profile reaches run_tests.sh through a loop variable
# (two such runs took 28 min each in the loop).
LOOPED = [
    "bash -c 'log=$(mktemp) || exit 1; trap \"rm -f -- \\\"$log\\\"\" EXIT; status=0; "
    "for profile in server-affected client-affected; do rc=0; "
    "scripts/run_tests.sh \"$profile\" >\"$log\" 2>&1 || rc=$?; printf \"\\n%s exit code %s\\n\" \"$profile\" \"$rc\"; "
    "done; exit \"$status\"'",
    "scripts/test_job.sh start -- bash -c 'rc=0; for profile in client-gates client-all server-regression; "
    "do status=0; scripts/run_tests.sh \"$profile\" || status=$?; done; exit \"$rc\"'",
]

# Targeted checks and log searches: never gate-only.
CHECKS = [
    "./scripts/run_tests.sh server-gates",
    "scripts/run_tests.sh client-gates",
    "scripts/run_tests.sh server-files test/api/closure_graphql_test.dart",
    "scripts/run_tests.sh client-files test/features/beacon_view",
    "scripts/run_tests.sh -j 6 server-pg",
    "scripts/run_tests.sh server-mr",
    "python3 scripts/check_repo_files_tags.py",
    "python3 -B -m unittest -v scripts.test_run_tests_server_files.ServerFilesDirectoryTest",
    # Searches of earlier logs name a suite inside a pattern, not as a command.
    "rg --hidden --no-ignore -l -g 'check-11-regression-*.log' '^\\$ .*server-affected$' .alloy/logs | head -n 1",
    "rg -n -C 6 -e 'server-regression\\)' -e '^server_regression\\(' scripts/run_tests.sh",
    "find .alloy/logs -type f -mmin -180 -print0 | xargs -0 -r rg -n 'client-affected.*(exit|failed)|\\[E\\]'",
]


@pytest.mark.parametrize("command", GATE_ONLY)
def test_real_whole_suite_commands_are_gate_only(command):
    assert is_gate_only(command, [CURRENT])
    assert is_gate_only(command, [BROAD])


@pytest.mark.parametrize("command", LOOPED)
def test_a_loop_over_suite_profiles_is_gate_only(command):
    assert not CURRENT.search(command), "the raw pattern alone misses it"
    assert is_gate_only(command, [CURRENT])


@pytest.mark.parametrize("command", CHECKS)
def test_targeted_checks_and_log_searches_are_not_gate_only(command):
    assert not is_gate_only(command, [CURRENT])
    assert not is_gate_only(command, [BROAD])


def test_no_patterns_means_nothing_is_gate_only():
    assert not is_gate_only("./scripts/run_tests.sh client-all", [])


def test_flags_before_the_profile_are_dropped_in_the_canonical_form():
    # A pattern written for the bare form still matches options and `./`.
    bare = re.compile(r"^scripts/run_tests\.sh client-all$")
    assert is_gate_only("./scripts/run_tests.sh -j 4 --dry-run -n client-all", [bare])
    assert is_gate_only("AFFECTED_FULL=1 bash -lc 'scripts/run_tests.sh -j 2 client-all'", [bare])
    assert not is_gate_only("./scripts/run_tests.sh client-files test/a_test.dart", [bare])


def test_simple_commands_unwraps_shells_wrappers_and_redirections():
    forms = simple_commands("env -u X A=1 bash -o pipefail -c 'nice -n 19 ./x.sh -j 4 go 2>&1 | tail -n 5'")
    assert "x.sh go" in forms
    assert "tail" in forms  # leading options dropped, as for the script


def test_an_unparseable_command_falls_back_to_the_raw_match():
    assert is_gate_only("scripts/run_tests.sh client-all 'unterminated", [CURRENT])
    assert not is_gate_only("echo 'unterminated", [CURRENT])


def test_gate_only_commands_lists_the_refused_ones_once():
    checks = [
        {"command": "a", "refused": "gate-only, runs at landing: ..."},
        {"command": "b", "refused": ""},
        {"command": "a", "refused": "gate-only, runs at landing: ..."},
        {"command": "c", "refused": "Alloy runs each check to the end itself"},
    ]
    assert gate_only_commands(checks) == ["a"]


def test_the_note_names_the_gate_commands():
    note = gate_only_note(["./scripts/run_tests.sh server-unit", "./scripts/run_tests.sh server-affected"])
    assert "never run here" in note and "`./scripts/run_tests.sh server-unit`" in note
    assert "For this diff" not in gate_only_note([])

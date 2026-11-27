"""Install and preview Claude Code manager hooks through the Alloy CLI."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

BRIEF_MATCHER = "startup|resume|compact|clear"
BD_PRIME = {"type": "command", "command": "bd prime --hook-json"}
COMPACT_HOOK = {"type": "command", "command": "printf 'before compacting'"}
STOP_HOOK = {"hooks": [{"type": "command", "command": "printf 'stopping'"}]}


@pytest.fixture
def alloy_executable() -> Path:
    executable = shutil.which("alloy")
    assert executable is not None, "Run this test from the uv-managed Alloy environment"
    return Path(executable).absolute()


@pytest.fixture
def project(tmp_path):
    repo = tmp_path / "project with spaces"
    repo.mkdir()
    return repo


@pytest.fixture
def settings_file(project):
    path = project / ".claude" / "settings.json"
    path.parent.mkdir()
    return path


@pytest.fixture
def install_hooks(alloy_executable, project):
    source = Path(__file__).resolve().parents[1] / "src"

    def invoke(*options, expect_success=True):
        result = subprocess.run(
            [str(alloy_executable), "manager", "install-hooks", "--repo", str(project), *options],
            cwd=project.parent,
            env={**os.environ, "PYTHONPATH": str(source)},
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if expect_success:
            assert result.returncode == 0, result.stdout + result.stderr
        return result

    return invoke


def _command_hooks(settings, event):
    return [
        (entry.get("matcher"), hook["command"])
        for entry in settings["hooks"][event]
        for hook in entry["hooks"]
        if hook["type"] == "command"
    ]


def _assert_manager_hooks(settings, executable):
    for event, subcommand in (("SessionStart", "brief"), ("PreCompact", "snapshot")):
        matches = [
            (matcher, command)
            for matcher, command in _command_hooks(settings, event)
            if shlex.split(command)[1:3] == ["manager", subcommand]
        ]
        assert len(matches) == 1, matches
        matcher, command = matches[0]
        if event == "SessionStart":
            assert matcher == BRIEF_MATCHER
        program, *args = shlex.split(command)
        assert Path(program).is_absolute()
        assert Path(program).resolve() == executable.resolve()
        assert args == ["manager", subcommand, "--hook", "--repo", "$CLAUDE_PROJECT_DIR"]
        assert command.endswith(' --repo "$CLAUDE_PROJECT_DIR"')


def test_install_preserves_existing_settings_and_reports_both_hooks(install_hooks, alloy_executable, settings_file):
    original_start = {"matcher": "", "hooks": [BD_PRIME]}
    original_compact = {"matcher": "manual", "hooks": [COMPACT_HOOK]}
    original = {
        "env": {"PROJECT_MODE": "local"},
        "permissions": {"deny": ["Read(.env)"]},
        "hooks": {"SessionStart": [original_start], "PreCompact": [original_compact], "Stop": [STOP_HOOK]},
    }
    settings_file.write_text(json.dumps(original), encoding="utf-8")

    result = install_hooks()

    installed = json.loads(settings_file.read_text(encoding="utf-8"))
    assert installed["env"] == original["env"]
    assert installed["permissions"] == original["permissions"]
    assert installed["hooks"]["Stop"] == [STOP_HOOK]
    assert original_start in installed["hooks"]["SessionStart"]
    assert original_compact in installed["hooks"]["PreCompact"]
    _assert_manager_hooks(installed, alloy_executable)
    report = result.stdout.lower()
    assert "sessionstart" in report or "brief" in report
    assert "precompact" in report or "snapshot" in report


def test_reinstall_produces_byte_identical_settings(install_hooks, alloy_executable, settings_file):
    settings_file.write_text('{"env": {"PROJECT_MODE": "local"}}\n', encoding="utf-8")

    install_hooks()
    first_install = settings_file.read_bytes()
    install_hooks()

    assert settings_file.read_bytes() == first_install
    _assert_manager_hooks(json.loads(first_install), alloy_executable)


def test_install_replaces_old_manager_commands_and_keeps_hooks_in_the_same_group(
    install_hooks, alloy_executable, settings_file
):
    old_alloy = "'/previous installation/bin/alloy'"
    old_brief = f'{old_alloy} manager brief --repo "$CLAUDE_PROJECT_DIR"'
    old_snapshot = f'{old_alloy} manager snapshot --repo "$CLAUDE_PROJECT_DIR"'
    settings_file.write_text(
        json.dumps(
            {
                "hooks": {
                    "SessionStart": [
                        {"matcher": "startup", "hooks": [BD_PRIME, {"type": "command", "command": old_brief}]}
                    ],
                    "PreCompact": [{"hooks": [COMPACT_HOOK, {"type": "command", "command": old_snapshot}]}],
                },
            }
        ),
        encoding="utf-8",
    )

    install_hooks()

    installed = json.loads(settings_file.read_text(encoding="utf-8"))
    _assert_manager_hooks(installed, alloy_executable)
    assert ("startup", BD_PRIME["command"]) in _command_hooks(installed, "SessionStart")
    assert (None, COMPACT_HOOK["command"]) in _command_hooks(installed, "PreCompact")


def test_install_creates_settings_when_claude_directory_is_missing(install_hooks, alloy_executable, project):
    path = project / ".claude" / "settings.json"

    install_hooks()

    _assert_manager_hooks(json.loads(path.read_text(encoding="utf-8")), alloy_executable)


def test_dry_run_prints_the_merged_settings_and_keeps_the_original_bytes(
    install_hooks, alloy_executable, settings_file
):
    original = b'{ "env": {"PROJECT_MODE": "local"} }\n'
    settings_file.write_bytes(original)

    preview = json.loads(install_hooks("--dry-run").stdout)

    assert settings_file.read_bytes() == original
    assert preview["env"] == {"PROJECT_MODE": "local"}
    _assert_manager_hooks(preview, alloy_executable)
    install_hooks()
    assert preview == json.loads(settings_file.read_text(encoding="utf-8"))


def test_dry_run_previews_hooks_without_creating_claude_directory(install_hooks, alloy_executable, project):
    preview = json.loads(install_hooks("--dry-run").stdout)

    _assert_manager_hooks(preview, alloy_executable)
    assert not (project / ".claude").exists()


@pytest.mark.parametrize(
    "invalid_settings",
    [b'{"hooks":', b"[]\n", b'{"hooks": []}\n'],
    ids=["malformed-json", "non-object-settings", "non-object-hooks"],
)
def test_install_rejects_invalid_settings_and_leaves_the_file_untouched(install_hooks, settings_file, invalid_settings):
    settings_file.write_bytes(invalid_settings)

    result = install_hooks(expect_success=False)

    assert result.returncode != 0
    assert settings_file.read_bytes() == invalid_settings
    settings_file.write_text("{}", encoding="utf-8")
    install_hooks()


def test_install_replaces_commands_from_an_install_before_the_hook_flag(install_hooks, alloy_executable, settings_file):
    legacy = f'{shlex.quote(str(alloy_executable))} manager brief --repo "$CLAUDE_PROJECT_DIR"'
    settings_file.write_text(
        json.dumps(
            {"hooks": {"SessionStart": [{"matcher": BRIEF_MATCHER, "hooks": [{"type": "command", "command": legacy}]}]}}
        ),
        encoding="utf-8",
    )

    install_hooks()

    installed = json.loads(settings_file.read_text(encoding="utf-8"))
    _assert_manager_hooks(installed, alloy_executable)
    assert legacy not in [command for _, command in _command_hooks(installed, "SessionStart")]

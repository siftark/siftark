from __future__ import annotations

from pathlib import Path

import pytest

from siftark.agent.commands import run_command, sandbox_profile


def test_missing_os_sandbox_fails_closed(tmp_path):
    result = run_command("printf unsafe", workdir=tmp_path, sandbox_executable="/missing/sandbox")
    assert result["state"] == "refused"
    assert result["category"] == "sandbox_unavailable"
    assert "unsafe" not in str(result)


def test_profile_default_denial_and_network_denial(tmp_path):
    profile = sandbox_profile(tmp_path)
    assert "(deny default)" in profile
    assert "(deny network*)" in profile
    assert str(Path.home()) not in profile
    assert ".secrets" not in profile


def test_scratch_path_traversal_refused(tmp_path):
    result = run_command("printf safe", workdir=tmp_path, files={"../outside.txt": "data"})
    assert result["state"] == "refused"
    assert result["category"] == "invalid_scratch_file"


def test_missing_sandbox_does_not_write_scratch_or_start_process(tmp_path, monkeypatch):
    def forbidden_process(*args, **kwargs):
        raise AssertionError("unavailable sandbox must not start a command")

    monkeypatch.setattr("siftark.agent.commands.subprocess.Popen", forbidden_process)
    result = run_command(
        "cat input.txt",
        workdir=tmp_path,
        files={"input.txt": "scratch-input"},
        sandbox_executable="/missing/sandbox",
    )
    assert result["state"] == "refused" and result["category"] == "sandbox_unavailable"
    assert not (tmp_path / "input.txt").exists()


@pytest.mark.live
def test_real_os_sandbox_reads_only_scratch_and_cleans_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("R05_TEST_SECRET", "private-marker")
    result = run_command(
        'cat data.txt; printf "|%s" "$R05_TEST_SECRET"',
        workdir=tmp_path,
        files={"data.txt": "scratch-data"},
    )
    assert result["state"] == "completed", result
    assert result["output"] == "scratch-data|"


@pytest.mark.live
def test_real_os_sandbox_denies_other_directory_and_symlink_escape(tmp_path):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    outside = tmp_path / "private-decoy.txt"
    outside.write_text("private-decoy-marker")
    (scratch / "escape").symlink_to(outside)
    for command in (
        f'cat "{outside}"',
        "cat escape",
        f'cat "{outside.parent}/../{outside.parent.name}/private-decoy.txt"',
    ):
        result = run_command(command, workdir=scratch)
        assert result["state"] == "failed", result
        assert "private-decoy-marker" not in result["output"]


@pytest.mark.live
def test_real_os_sandbox_denies_direct_ip_network(tmp_path):
    result = run_command(
        "/usr/bin/python3 -c 'import socket; "
        'socket.create_connection(("1.1.1.1", 443), timeout=1)\'',
        workdir=tmp_path,
    )
    assert result["state"] == "failed", result
    assert "Operation not permitted" in result["output"]


@pytest.mark.live
def test_real_os_sandbox_output_and_wall_time_bounded(tmp_path, monkeypatch):
    output = run_command("yes text", workdir=tmp_path)
    assert output["state"] == "output_limit"
    assert len(output["output"].encode()) <= 16_000
    monkeypatch.setattr("siftark.agent.commands.COMMAND_SECONDS", 0.1)
    timed = run_command("sleep 10", workdir=tmp_path)
    assert timed["state"] == "timeout"

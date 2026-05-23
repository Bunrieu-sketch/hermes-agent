"""Tests for the read-only ``git_read`` inspection tool."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile

import pytest

from tools import git_read_tool
from tools.git_read_tool import git_read


@pytest.fixture
def git_repo(tmp_path):
    """A small throwaway git repo with one commit on the default branch."""
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
        "GIT_TERMINAL_PROMPT": "0",
    }

    def g(*args):
        subprocess.run(
            ["git", *args],
            cwd=repo,
            check=True,
            env=env,
            capture_output=True,
        )

    g("init", "-b", "main")
    (repo / "README.md").write_text("hello\n")
    g("add", "README.md")
    g("commit", "-m", "first")
    (repo / "README.md").write_text("hello\nworld\n")
    g("add", "README.md")
    g("commit", "-m", "second")
    return repo


def _decode(payload: str) -> dict:
    return json.loads(payload)


# --- Allowlist enforcement ------------------------------------------------


def test_unknown_action_rejected():
    out = _decode(git_read(action="rm-rf"))
    assert "error" in out
    assert "action must be one of" in out["error"]


def test_missing_action_rejected():
    out = _decode(git_read(action=""))
    assert "error" in out


@pytest.mark.parametrize(
    "field,value",
    [
        ("rev", "main; rm -rf /"),
        ("rev", "main && touch x"),
        ("rev", "main`whoami`"),
        ("rev", "$(id)"),
    ],
)
def test_metachar_rejected_in_rev(field, value):
    out = _decode(git_read(action="show", **{field: value}))
    assert "error" in out
    assert "forbidden" in out["error"] or "outside the allowlist" in out["error"]


def test_forbidden_flag_in_paths_rejected():
    out = _decode(git_read(action="log", paths=["--exec"]))
    assert "error" in out
    assert "not allowed" in out["error"] or "outside the allowlist" in out["error"]


def test_forbidden_dash_c_flag_in_paths_rejected():
    out = _decode(git_read(action="log", paths=["-c"]))
    assert "error" in out


def test_mutating_subcommand_token_rejected():
    # "push" is on the mutating-subcommand denylist even though no action
    # ever uses it. Defence in depth.
    out = _decode(git_read(action="log", paths=["push"]))
    assert "error" in out
    assert "mutating" in out["error"] or "outside" in out["error"]


def test_path_with_dotdot_rejected():
    out = _decode(git_read(action="log", paths=["../etc/passwd"]))
    assert "error" in out


def test_path_starting_with_dash_rejected():
    out = _decode(git_read(action="log", paths=["-Hbad"]))
    assert "error" in out


def test_cwd_must_be_absolute():
    out = _decode(git_read(action="status", cwd="relative/dir"))
    assert "error" in out
    assert "absolute" in out["error"]


def test_cwd_must_exist():
    out = _decode(git_read(action="status", cwd="/nonexistent/path/xyz123"))
    assert "error" in out


def test_log_max_count_bounds():
    out = _decode(git_read(action="log", max_count=0))
    assert "error" in out
    out = _decode(git_read(action="log", max_count=10_000))
    assert "error" in out


def test_blame_requires_file():
    out = _decode(git_read(action="blame"))
    assert "error" in out
    assert "file" in out["error"]


# --- Subprocess argv shape -------------------------------------------------


def test_uses_shell_false_and_argv_list(monkeypatch):
    """Confirm we never invoke a shell — argv must be a list, shell=False."""
    captured = {}

    class FakeProc:
        returncode = 0
        stdout = "ok\n"
        stderr = ""

    def fake_run(argv, **kw):
        captured["argv"] = argv
        captured["shell"] = kw.get("shell")
        captured["env"] = kw.get("env")
        return FakeProc()

    monkeypatch.setattr(subprocess, "run", fake_run)
    out = _decode(git_read(action="status", cwd=os.getcwd()))
    assert "stdout" in out
    assert isinstance(captured["argv"], list)
    assert captured["shell"] is False
    assert captured["argv"][1] == "status"
    # Sanitised env — no GIT_DIR / GIT_WORK_TREE leaking from caller.
    env = captured["env"]
    assert "GIT_DIR" not in env
    assert "GIT_WORK_TREE" not in env


# --- Smoke against a real repo --------------------------------------------


def test_status_runs(git_repo):
    out = _decode(git_read(action="status", cwd=str(git_repo)))
    assert out["exit_code"] == 0
    assert "main" in out["stdout"]


def test_log_runs(git_repo):
    out = _decode(git_read(action="log", cwd=str(git_repo), max_count=5))
    assert out["exit_code"] == 0
    assert "first" in out["stdout"]
    assert "second" in out["stdout"]


def test_diff_with_rev(git_repo):
    out = _decode(git_read(action="diff", cwd=str(git_repo), rev="HEAD~1..HEAD"))
    assert out["exit_code"] == 0
    assert "world" in out["stdout"]


def test_show_runs(git_repo):
    out = _decode(git_read(action="show", cwd=str(git_repo), rev="HEAD"))
    assert out["exit_code"] == 0
    assert "second" in out["stdout"]


def test_branch_list_runs(git_repo):
    out = _decode(git_read(action="branch_list", cwd=str(git_repo)))
    assert out["exit_code"] == 0
    assert "main" in out["stdout"]


def test_ls_files_runs(git_repo):
    out = _decode(git_read(action="ls_files", cwd=str(git_repo)))
    assert out["exit_code"] == 0
    assert "README.md" in out["stdout"]


def test_blame_runs(git_repo):
    out = _decode(git_read(action="blame", cwd=str(git_repo), file="README.md"))
    assert out["exit_code"] == 0
    assert "hello" in out["stdout"]

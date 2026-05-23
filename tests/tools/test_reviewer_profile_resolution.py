"""Probe: load reviewer-style profile toolsets and assert resolved tool surface.

Mirrors the live reviewer profile config — enabled_toolsets =
[repo-review-readonly, kanban-reviewer, repo-review-git], with
HERMES_KANBAN_TASK set so the dispatcher's worker-injection logic also
fires. Asserts read-only tools are present and write/mutation tools are
not.
"""

from __future__ import annotations

import pytest


REQUIRED_READONLY = {
    "read_file",
    "search_files",
    "git_read",
    "kanban_show",
    "kanban_complete",
    "kanban_block",
    "kanban_heartbeat",
    "kanban_comment",
}

FORBIDDEN = {
    "terminal",
    "process",
    "write_file",
    "patch",
    "execute_code",
    "skill_manage",
    "delegate_task",
    "send_message",
    "kanban_create",
    "kanban_link",
    "kanban_unblock",
    "kanban_list",
    "browser_navigate",
    "computer_use",
    "image_generate",
    "text_to_speech",
    "cronjob",
}


def _resolve_reviewer_tool_names(monkeypatch, tmp_path) -> set[str]:
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_probe")
    monkeypatch.setenv("HERMES_PROFILE", "reviewer")
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))

    # Force-import tool modules so registration runs.
    import tools.git_read_tool  # noqa: F401
    import tools.kanban_tools  # noqa: F401
    import tools.file_tools  # noqa: F401

    from model_tools import _clear_tool_defs_cache, get_tool_definitions
    from tools.registry import invalidate_check_fn_cache

    invalidate_check_fn_cache()
    _clear_tool_defs_cache()
    schema = get_tool_definitions(
        enabled_toolsets=[
            "repo-review-readonly",
            "kanban-reviewer",
            "repo-review-git",
        ],
        quiet_mode=True,
    )
    return {s["function"].get("name") for s in schema if "function" in s}


def test_reviewer_profile_resolved_tools_include_readonly(monkeypatch, tmp_path):
    names = _resolve_reviewer_tool_names(monkeypatch, tmp_path)
    missing = REQUIRED_READONLY - names
    assert not missing, f"reviewer profile is missing required tools: {missing}"


def test_reviewer_profile_resolved_tools_exclude_mutators(monkeypatch, tmp_path):
    names = _resolve_reviewer_tool_names(monkeypatch, tmp_path)
    leaked = FORBIDDEN & names
    assert not leaked, f"reviewer profile leaks mutating tools: {leaked}"


def test_repo_review_git_toolset_is_just_git_read():
    """Ensure the new toolset is narrowly scoped."""
    from toolsets import resolve_toolset

    assert set(resolve_toolset("repo-review-git")) == {"git_read"}

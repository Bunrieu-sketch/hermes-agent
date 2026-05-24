"""Lane-B end-to-end dispatcher smoke for reviewer toolset wiring.

Truthful evidence that ``_default_spawn`` forwards the assignee profile's
``toolsets:`` to the child as ``--toolsets <csv>`` AND that the resulting
csv, fed through ``_compute_tool_definitions`` exactly as the worker
would see it on startup, yields the intended read-only inspection
surface (read_file + search_files + git_read + the kanban-reviewer
review workflow) and **no** mutation surfaces.

Why a dispatcher-level test rather than a live spawn:

* the running gateway on this host was started before Lane A's commit
  ``ed8d375d4`` and would dispatch with stale in-memory code,
* a deterministic test imports the freshly patched ``kanban_db`` module
  and runs the exact ``--toolsets`` wiring against the live
  ``_compute_tool_definitions`` registry — the same code path the
  child runs at startup.

Acceptance from task t_80146122:

1. concrete evidence reviewer kanban worker gets read_file +
   search_files + git_read + kanban-reviewer tools;
2. concrete evidence mutation tools are NOT in that worker's schema.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hermes_cli import kanban_db
from hermes_cli.kanban_db import Task, _default_spawn, _resolve_worker_toolsets
from model_tools import _compute_tool_definitions


REVIEWER_TOOLSETS = ["repo-review-readonly", "kanban-reviewer", "repo-review-git"]

# Expected READ-ONLY inspection surface. ``vision_analyze`` is in the
# ``repo-review-readonly`` toolset but its registry check_fn requires an
# auxiliary vision provider; on hosts without one it's filtered out at
# definition time. The other tools are unconditional and must always be
# present.
EXPECTED_PRESENT = {
    # repo-review-readonly (core, always-on)
    "read_file", "search_files",
    "skills_list", "skill_view",
    "session_search",
    # kanban-reviewer
    "kanban_show", "kanban_complete", "kanban_block",
    "kanban_heartbeat", "kanban_comment",
    # repo-review-git
    "git_read",
}

# Mutation / write / shell-out surfaces that must NEVER appear in a
# reviewer worker's tool schema.
EXPECTED_ABSENT = {
    "terminal", "process", "execute_code",
    "write_file", "patch",
    "skill_manage",
    "delegate_task",
    "send_message",
    "browser_navigate", "browser_click", "browser_type",
    "computer_use",
    "image_generate", "video_generate",
    "text_to_speech",
    # mutating kanban surfaces — reviewer must NOT have these.
    "kanban_create", "kanban_link", "kanban_unblock",
    "kanban_reassign", "kanban_list",
}


@pytest.fixture
def reviewer_home(tmp_path: Path) -> Path:
    """Build a minimal HERMES_HOME with a reviewer profile config.yaml."""
    home = tmp_path / "hermes-home"
    profile_dir = home / "profiles" / "reviewer"
    profile_dir.mkdir(parents=True)
    (profile_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "toolsets": REVIEWER_TOOLSETS,
                "agent": {
                    "disabled_toolsets": [
                        "browser", "code_execution", "computer_use", "cronjob",
                    ],
                },
            }
        )
    )
    return home


def test_resolve_worker_toolsets_reads_reviewer_profile(reviewer_home: Path):
    """The new helper reads ``toolsets:`` from the assignee profile config."""
    resolved = _resolve_worker_toolsets(str(reviewer_home / "profiles" / "reviewer"))
    assert resolved == REVIEWER_TOOLSETS


def test_default_spawn_forwards_toolsets_csv(reviewer_home: Path, monkeypatch: pytest.MonkeyPatch):
    """``_default_spawn`` forwards the reviewer profile's ``toolsets:`` as ``--toolsets <csv>``."""
    task = Task(
        id="t_smoke_reviewer",
        title="smoke: reviewer toolset wiring",
        body="",
        assignee="reviewer",
        status="running",
        priority=0,
        created_by="test",
        created_at=0,
        started_at=None,
        completed_at=None,
        workspace_kind="scratch",
        workspace_path=None,
        claim_lock=None,
        claim_expires=None,
        tenant="afstudio-smoke",
        current_run_id=1,
    )
    workspace = str(reviewer_home / "ws")
    os.makedirs(workspace, exist_ok=True)

    captured: dict = {}

    class _FakeProc:
        def __init__(self):
            self.pid = 12345

    def fake_popen(cmd, *args, **kwargs):  # noqa: D401, ANN001
        captured["cmd"] = list(cmd)
        captured["env"] = dict(kwargs.get("env", {}))
        return _FakeProc()

    # Make the patched profile dir resolvable as the assignee's HERMES_HOME.
    def fake_resolve_profile_env(profile: str) -> str:  # noqa: ANN001
        return str(reviewer_home / "profiles" / profile)

    # Pin kanban DB / board / workspaces resolution into the temp home so
    # the dispatcher does not touch the real board.
    db_path = reviewer_home / "kanban.db"
    monkeypatch.setattr(kanban_db, "kanban_db_path", lambda board=None: db_path)
    monkeypatch.setattr(kanban_db, "workspaces_root", lambda board=None: reviewer_home / "workspaces")
    monkeypatch.setattr(kanban_db, "get_current_board", lambda: "smoke-board")
    monkeypatch.setattr(kanban_db, "_kanban_worker_skill_available", lambda home: False)
    monkeypatch.setattr(
        "hermes_cli.profiles.resolve_profile_env", fake_resolve_profile_env
    )

    with patch("subprocess.Popen", side_effect=fake_popen):
        pid = _default_spawn(task, workspace, board="smoke-board")

    assert pid == 12345
    cmd = captured["cmd"]
    assert "--toolsets" in cmd, f"--toolsets missing from spawn cmd: {cmd}"
    idx = cmd.index("--toolsets")
    csv = cmd[idx + 1]
    assert csv == ",".join(REVIEWER_TOOLSETS), (
        f"unexpected --toolsets csv: {csv!r} (cmd={cmd})"
    )

    # HERMES_PROFILE / HERMES_KANBAN_TASK present so the child triggers
    # the kanban worker injection in _compute_tool_definitions.
    env = captured["env"]
    assert env.get("HERMES_PROFILE") == "reviewer"
    assert env.get("HERMES_KANBAN_TASK") == "t_smoke_reviewer"


def test_reviewer_worker_schema_has_read_only_surface_and_no_mutation():
    """Resolving the reviewer csv through ``_compute_tool_definitions``
    yields the read-only inspection surface and excludes all mutation tools.

    Simulates the env the dispatched child runs under: HERMES_KANBAN_TASK
    set and HERMES_PROFILE=reviewer, so the dispatcher-side auto-inject
    of ``kanban-reviewer`` fires too.
    """
    env_overrides = {
        "HERMES_KANBAN_TASK": "t_smoke_reviewer",
        "HERMES_PROFILE": "reviewer",
    }
    with patch.dict(os.environ, env_overrides, clear=False):
        tools = _compute_tool_definitions(
            enabled_toolsets=list(REVIEWER_TOOLSETS),
            disabled_toolsets=["browser", "code_execution", "computer_use", "cronjob"],
            quiet_mode=True,
        )

    names = {t["function"]["name"] for t in tools}

    missing = EXPECTED_PRESENT - names
    leaked = EXPECTED_ABSENT & names
    assert not missing, (
        f"reviewer schema missing required read-only tools: {sorted(missing)}\n"
        f"full schema: {sorted(names)}"
    )
    assert not leaked, (
        f"reviewer schema leaks mutation tools: {sorted(leaked)}\n"
        f"full schema: {sorted(names)}"
    )

    # Document the actual schema for the evidence packet.
    print("RESOLVED_REVIEWER_TOOLS=" + ",".join(sorted(names)))

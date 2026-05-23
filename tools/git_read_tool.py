"""Read-only git inspection tool for reviewer-style profiles.

Exposes a single ``git_read`` tool with a strict action allowlist. Each
action maps to a hard-coded ``git`` argv list; the only user-supplied bits
are limited string parameters that are validated before being appended. No
shell is invoked (``shell=False``), and a small set of metacharacters /
mutating flags are explicitly rejected to keep the surface read-only even
if a future action accidentally widens the parameter set.

Available actions:
    status        -- ``git status --porcelain=v1 -b``
    log           -- ``git log --pretty=format:... -n <max_count> [paths...]``
    diff          -- ``git diff [--stat] [<rev>] [-- <paths>]``
    show          -- ``git show --stat [--patch] <rev>``
    branch_list   -- ``git branch --list [-a]``
    ls_files      -- ``git ls-files [-- <paths>]``
    blame         -- ``git blame --line-porcelain <file>``

The tool is registered under the ``repo-review-git`` toolset so that
profiles which already enable ``repo-review-readonly`` / ``kanban-reviewer``
can opt into git inspection without unlocking the raw terminal.
"""

from __future__ import annotations

import os
import re
import subprocess
from typing import Iterable, List, Optional

from tools.registry import registry, tool_error, tool_result


_GIT_BIN = "/usr/bin/git" if os.path.exists("/usr/bin/git") else "git"
_DEFAULT_TIMEOUT_S = 30
_MAX_OUTPUT_CHARS = 200_000

# Characters and flags that must never appear in a user-supplied argv token.
# We are strict here because we want the allowlist to fail closed: anything
# that smells like shell metasyntax, env mutation, or a mutating git option
# is rejected before the subprocess fires.
_FORBIDDEN_SUBSTRINGS = (
    ";", "&", "|", "`", "$", ">", "<", "\n", "\r", "\\",
)
_FORBIDDEN_FLAGS = {
    "--exec", "--upload-pack", "--receive-pack",
    "-c",            # `-c core.something=...` lets you reconfigure git mid-call
    "--config-env",
    "--git-dir",
    "--work-tree",
    "--namespace",
    "--super-prefix",
}
_FORBIDDEN_TOKENS = {
    # Hard-block any mutating git subcommand even though the allowlist would
    # already reject them; defence in depth in case an action ever passes
    # through unsanitised tokens.
    "push", "pull", "fetch", "clone", "checkout", "switch", "restore",
    "merge", "rebase", "reset", "commit", "add", "rm", "mv", "stash",
    "clean", "gc", "remote", "tag", "branch", "worktree", "init",
    "config", "update-ref", "update-index", "filter-branch",
    "format-patch", "apply", "am", "cherry-pick", "revert", "bisect",
    "hook", "hooks", "submodule", "notes", "reflog",
}
# Subset of those that the allowlist legitimately uses as a leading subcommand
# (e.g. "branch --list"). We allow them only when emitted by our own action
# handlers; user-supplied parameters still get screened.
_ACTION_INTERNAL_TOKENS = {"branch"}

_REV_RE = re.compile(r"^[A-Za-z0-9_./@^~:\-]{1,200}$")
_REF_LIST_RE = re.compile(r"^[A-Za-z0-9_./@^~:\-]{1,200}$")
_PATH_RE = re.compile(r"^[A-Za-z0-9_./@\-+]+$")


def _reject_dangerous_token(token: str) -> Optional[str]:
    if not isinstance(token, str):
        return f"argv token must be a string, got {type(token).__name__}"
    if token == "":
        return "argv token must be non-empty"
    if len(token) > 1024:
        return "argv token too long"
    for bad in _FORBIDDEN_SUBSTRINGS:
        if bad in token:
            return f"argv token contains forbidden character {bad!r}"
    if token in _FORBIDDEN_FLAGS:
        return f"argv flag {token!r} is not allowed"
    # Block --foo=... variants of forbidden flags too.
    for flag in _FORBIDDEN_FLAGS:
        if token.startswith(flag + "="):
            return f"argv flag {token!r} is not allowed"
    return None


def _validate_user_tokens(tokens: Iterable[str]) -> Optional[str]:
    for t in tokens:
        err = _reject_dangerous_token(t)
        if err:
            return err
        # Block mutating subcommands smuggled in as a user token.
        if t in _FORBIDDEN_TOKENS and t not in _ACTION_INTERNAL_TOKENS:
            return f"argv token {t!r} maps to a mutating git subcommand"
    return None


def _validate_rev(rev: str) -> Optional[str]:
    if not _REV_RE.match(rev):
        return f"rev {rev!r} contains characters outside the allowlist"
    return None


def _validate_paths(paths: List[str]) -> Optional[str]:
    for p in paths:
        if not _PATH_RE.match(p):
            return f"path {p!r} contains characters outside the allowlist"
        if p.startswith("-"):
            return f"path {p!r} must not start with '-'"
        if ".." in p.split("/"):
            return f"path {p!r} must not contain '..' components"
    return None


def _resolve_workdir(args: dict) -> tuple[Optional[str], Optional[str]]:
    cwd = args.get("cwd")
    if cwd is None:
        return (os.getcwd(), None)
    if not isinstance(cwd, str) or not cwd:
        return (None, "cwd must be a non-empty string")
    if not os.path.isabs(cwd):
        return (None, "cwd must be an absolute path")
    if not os.path.isdir(cwd):
        return (None, f"cwd {cwd!r} is not a directory")
    return (cwd, None)


def _run_git(argv: List[str], cwd: str) -> dict:
    """Run a fully-prepared git argv list with shell=False."""
    full = [_GIT_BIN] + argv
    try:
        proc = subprocess.run(
            full,
            cwd=cwd,
            shell=False,
            capture_output=True,
            text=True,
            timeout=_DEFAULT_TIMEOUT_S,
            env={
                # Minimal env: git needs PATH for hook lookups but we strip
                # everything user-configurable that could alter behaviour.
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": os.environ.get("HOME", "/"),
                "LANG": "C.UTF-8",
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_OPTIONAL_LOCKS": "0",
            },
        )
    except subprocess.TimeoutExpired:
        return {"error": f"git {argv[0] if argv else ''} timed out after {_DEFAULT_TIMEOUT_S}s"}
    except FileNotFoundError:
        return {"error": "git binary not found"}
    out = proc.stdout or ""
    err = proc.stderr or ""
    truncated = False
    if len(out) > _MAX_OUTPUT_CHARS:
        out = out[:_MAX_OUTPUT_CHARS]
        truncated = True
    return {
        "argv": ["git"] + argv,
        "cwd": cwd,
        "exit_code": proc.returncode,
        "stdout": out,
        "stderr": err[:_MAX_OUTPUT_CHARS],
        "truncated": truncated,
    }


# --- Action handlers -------------------------------------------------------


def _action_status(args: dict, cwd: str) -> dict:
    return _run_git(["status", "--porcelain=v1", "-b"], cwd)


def _action_log(args: dict, cwd: str) -> dict:
    max_count = args.get("max_count", 20)
    if not isinstance(max_count, int) or not (1 <= max_count <= 500):
        return {"error": "max_count must be an int in [1, 500]"}
    paths = args.get("paths") or []
    if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
        return {"error": "paths must be a list of strings"}
    path_err = _validate_paths(paths)
    if path_err:
        return {"error": path_err}
    rev = args.get("rev")
    argv = [
        "log",
        f"-n{max_count}",
        "--no-color",
        "--date=iso",
        "--pretty=format:%H%x09%an%x09%ad%x09%s",
    ]
    if rev:
        if not isinstance(rev, str):
            return {"error": "rev must be a string"}
        err = _validate_rev(rev)
        if err:
            return {"error": err}
        argv.append(rev)
    if paths:
        argv.append("--")
        argv.extend(paths)
    return _run_git(argv, cwd)


def _action_diff(args: dict, cwd: str) -> dict:
    stat = bool(args.get("stat", False))
    rev = args.get("rev")
    paths = args.get("paths") or []
    if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
        return {"error": "paths must be a list of strings"}
    path_err = _validate_paths(paths)
    if path_err:
        return {"error": path_err}
    argv = ["diff", "--no-color"]
    if stat:
        argv.append("--stat")
    if rev:
        if not isinstance(rev, str):
            return {"error": "rev must be a string"}
        err = _validate_rev(rev)
        if err:
            return {"error": err}
        argv.append(rev)
    if paths:
        argv.append("--")
        argv.extend(paths)
    return _run_git(argv, cwd)


def _action_show(args: dict, cwd: str) -> dict:
    rev = args.get("rev")
    if not rev or not isinstance(rev, str):
        return {"error": "rev is required and must be a string"}
    err = _validate_rev(rev)
    if err:
        return {"error": err}
    patch = bool(args.get("patch", True))
    argv = ["show", "--stat", "--no-color"]
    if not patch:
        argv.append("--no-patch")
    argv.append(rev)
    return _run_git(argv, cwd)


def _action_branch_list(args: dict, cwd: str) -> dict:
    include_remote = bool(args.get("all", False))
    argv = ["branch", "--list", "--no-color"]
    if include_remote:
        argv.append("-a")
    return _run_git(argv, cwd)


def _action_ls_files(args: dict, cwd: str) -> dict:
    paths = args.get("paths") or []
    if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
        return {"error": "paths must be a list of strings"}
    path_err = _validate_paths(paths)
    if path_err:
        return {"error": path_err}
    argv = ["ls-files"]
    if paths:
        argv.append("--")
        argv.extend(paths)
    return _run_git(argv, cwd)


def _action_blame(args: dict, cwd: str) -> dict:
    file = args.get("file")
    if not file or not isinstance(file, str):
        return {"error": "file is required and must be a string"}
    err = _validate_paths([file])
    if err:
        return {"error": err}
    rev = args.get("rev")
    argv = ["blame", "--line-porcelain"]
    if rev:
        if not isinstance(rev, str):
            return {"error": "rev must be a string"}
        rerr = _validate_rev(rev)
        if rerr:
            return {"error": rerr}
        argv.append(rev)
    argv.extend(["--", file])
    return _run_git(argv, cwd)


_ACTIONS = {
    "status": _action_status,
    "log": _action_log,
    "diff": _action_diff,
    "show": _action_show,
    "branch_list": _action_branch_list,
    "ls_files": _action_ls_files,
    "blame": _action_blame,
}


def git_read(action: str, **kwargs) -> str:
    """Public entrypoint — validate then dispatch to an action handler."""
    if not isinstance(action, str) or action not in _ACTIONS:
        return tool_error(
            f"action must be one of {sorted(_ACTIONS)}; got {action!r}"
        )

    # Generic argv-token screen on every user-supplied string field. This
    # catches shell metacharacters / forbidden flags / mutating subcommand
    # names even before the action-specific validators run.
    suspect_strings: List[str] = []
    for key, val in kwargs.items():
        if isinstance(val, str):
            suspect_strings.append(val)
        elif isinstance(val, list):
            suspect_strings.extend(v for v in val if isinstance(v, str))
    tok_err = _validate_user_tokens(suspect_strings)
    if tok_err:
        return tool_error(tok_err)

    cwd, cwd_err = _resolve_workdir(kwargs)
    if cwd_err or cwd is None:
        return tool_error(cwd_err or "cwd resolution failed")

    result = _ACTIONS[action](kwargs, cwd)
    if "error" in result:
        return tool_error(result["error"])
    return tool_result(result)


def _handle_git_read(args: dict, **_kw) -> str:
    action = args.get("action") or ""
    return git_read(
        action=action,
        rev=args.get("rev"),
        paths=args.get("paths"),
        file=args.get("file"),
        max_count=args.get("max_count"),
        stat=args.get("stat"),
        patch=args.get("patch"),
        all=args.get("all"),
        cwd=args.get("cwd"),
    )


GIT_READ_SCHEMA = {
    "name": "git_read",
    "description": (
        "Read-only git inspection. action ∈ "
        "{status, log, diff, show, branch_list, ls_files, blame}. "
        "Subprocess uses shell=False with a strict argv allowlist — no "
        "mutating subcommands, no -c/--exec/etc. Defaults run in the "
        "current working directory; pass cwd=<absolute path> to inspect "
        "another checkout."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": sorted(_ACTIONS),
                "description": "Which read-only git inspection to run.",
            },
            "rev": {
                "type": "string",
                "description": (
                    "Optional revision / branch / range for log, diff, "
                    "show, blame. Validated against a strict char allowlist."
                ),
            },
            "paths": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Optional path filter for log/diff/ls_files. Each path "
                    "must match [A-Za-z0-9_./@+-]+ and not contain '..'."
                ),
            },
            "file": {
                "type": "string",
                "description": "Single file (required for blame).",
            },
            "max_count": {
                "type": "integer",
                "description": "log only: max commits, default 20, max 500.",
            },
            "stat": {
                "type": "boolean",
                "description": "diff only: include --stat summary.",
            },
            "patch": {
                "type": "boolean",
                "description": "show only: include the patch body (default true).",
            },
            "all": {
                "type": "boolean",
                "description": "branch_list only: include remote branches.",
            },
            "cwd": {
                "type": "string",
                "description": (
                    "Absolute path to run inside. Defaults to the agent's "
                    "current working directory."
                ),
            },
        },
        "required": ["action"],
    },
}


registry.register(
    name="git_read",
    toolset="repo-review-git",
    schema=GIT_READ_SCHEMA,
    handler=_handle_git_read,
    emoji="🔍",
)

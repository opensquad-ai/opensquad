"""
Filesystem Tools v5.0 (Enhanced Safety & Usability)
Provides safe filesystem operation capabilities including grep, glob, paginated reading, and directory creation.
"""

import fnmatch
import glob as glob_mod
import logging
import os
import re
import shutil
import subprocess
from typing import Any

logger = logging.getLogger(__name__)

from opensquad.utils.path_utils import (
    get_workspace_root,
    set_session_cwd_for,
)
from opensquad.utils.path_utils import is_path_safe as _is_path_safe_unified

try:
    from ..system_config import syscfg
except Exception:
    syscfg = None


def _get_workspace_root() -> str:
    """Get current workspace root (delegates to opensquad.utils.path_utils)."""
    return get_workspace_root()


def _resolve_path(path: str) -> str:
    """Resolve *path* against the effective workspace root (incl. session_cwd)."""
    p = (path or ".").strip() or "."
    if os.path.isabs(p):
        return os.path.normcase(os.path.abspath(p))
    return os.path.normcase(os.path.abspath(os.path.join(_get_workspace_root(), p)))


# Filesystem root (workspace-aware)
_PROJECT_ROOT = _get_workspace_root()

# Per-agent extra allowed working directory whitelist (injected by agents_boot.py at startup via set_allowed_dirs())
_EXTRA_ALLOWED_DIRS: list[str] = []

# Agent's config.json path (injected by agents_boot.py at startup via set_config_path())
# Used by add_allowed_dir() to persist new directories back to config.json
_CONFIG_PATH: str | None = None

# Default excluded directory names (exact match)
EXCLUDE_DIRS = {
    ".git",
    ".svn",
    ".hg",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    "venv",
    ".venv",
    "env",
    ".env",
    "dist",
    "build",
    ".next",
    ".nuxt",
    ".idea",
    ".vscode",
    "coverage",
    ".nyc_output",
    "eggs",
}

# Default excluded directory suffixes (fnmatch patterns)
EXCLUDE_DIR_PATTERNS = ["*.egg-info"]


def _publish_allowed_dirs() -> None:
    """Mirror this module's whitelist onto the unified ``path_utils`` copy.

    Both modules keep an ``_EXTRA_ALLOWED_DIRS``. This one is passed explicitly
    to ``is_path_safe`` here, but ``terminal_session`` / ``security.sandbox``
    read ``path_utils``'. A runtime addition that updated only one of them would
    leave those callers seeing a stale whitelist.
    """
    from opensquad.utils.path_utils import set_allowed_dirs as _set_allowed_dirs_unified

    _set_allowed_dirs_unified(list(_EXTRA_ALLOWED_DIRS))


def set_allowed_dirs(dirs: list[str]) -> None:
    """
    Set the config-derived part of the allowed working directory whitelist
    (called by agents_boot.py at startup and on every config re-apply).

    Whitelist directories are added on top of the workspace root. Specifying a parent
    directory automatically allows all its subdirectories.
    Supports absolute and relative paths (relative paths are resolved against workspace root).

    Config dirs are **replaced** — removing one from config.json must revoke
    access. Live per-session picks made via :func:`set_session_cwd` are
    **unioned** in by ``path_utils.resolve_allowed_dirs``, so a re-apply never
    drops a folder the user picked in the UI. See that function for why the two
    lifecycles are kept apart.

    Args:
        dirs: List of directory paths to allow access to.
    """
    global _EXTRA_ALLOWED_DIRS
    from opensquad.utils.path_utils import resolve_allowed_dirs

    _EXTRA_ALLOWED_DIRS = resolve_allowed_dirs(dirs)
    _publish_allowed_dirs()
    logger.info(f"[filesystem] Extra allowed dirs: {_EXTRA_ALLOWED_DIRS}")


def set_session_cwd(path: str, session_id: str = "") -> dict[str, Any]:
    """Set a session-level working directory.

    Called by the gateway when the user picks a folder via the chat UI
    folder-picker button. The selected directory becomes the default cwd
    for all shell commands and file operations — ``ls(".")`` will list
    this directory, ``run_command("dir")`` will run in it, etc.

    With *session_id* the value is stored **per session** and only that
    session's shells are recycled, so a sibling pane running a command in its
    own directory keeps running. Without it the historical process-wide
    behaviour is preserved for CLI / serial callers.

    The directory is also added to ``_EXTRA_ALLOWED_DIRS`` so that
    ``is_path_safe()`` permits access.

    Args:
        path: Absolute directory path selected by the user.
        session_id: Owning chat session; empty = the legacy shared value.

    Returns:
        Dict with status and the resolved path.
    """
    global _EXTRA_ALLOWED_DIRS

    if not path or not path.strip():
        return {"status": "error", "message": "Path cannot be empty."}

    abs_path = os.path.normcase(os.path.abspath(path.strip()))
    if not os.path.isdir(abs_path):
        return {"status": "error", "message": f"Directory does not exist: {abs_path}"}

    sid = (session_id or "").strip()

    # 0. Store the cwd — per session when the session is known, otherwise in the
    #    legacy module-level slot (also what keyless executor threads read).
    set_session_cwd_for(sid, abs_path)

    # 1. Only the legacy (sid-less) path writes AgentContext.session_cwd. That
    #    field hangs off the single AgentContext object every session shares,
    #    so storing a pane's project there is exactly the cross-session leak
    #    this function no longer performs.
    if not sid:
        try:
            from opensquad._context import get_current_context

            ctx = get_current_context()
            if ctx:
                ctx.session_cwd = abs_path
        except Exception as e:
            logger.warning(f"[filesystem] Could not set AgentContext.session_cwd: {e}")

    # 2. Add to _EXTRA_ALLOWED_DIRS so is_path_safe() allows access.
    #    Deliberately a union: reads are not whitelist-gated at all, and
    #    mutating tools are bounded by the session-root check, so a strict
    #    per-session whitelist would only break legitimate cross-project work.
    #    The entry is a session pick with no durable home, so a later config
    #    re-apply must union it back in — path_utils.resolve_allowed_dirs does.
    if abs_path not in _EXTRA_ALLOWED_DIRS:
        _EXTRA_ALLOWED_DIRS.append(abs_path)
        _publish_allowed_dirs()

    # 3. Recycle the shells this cwd change invalidates.
    #    - With a session id: only shells owned by it (``ShellSession.ui_sid``)
    #      plus unattributed ones (created outside a tool call → CLI / serial,
    #      which follow the focused cwd). A sibling pane's shell is left alone.
    #    - Without one: the historical "everything not already in the target
    #      directory" heuristic, which the cwd guard tests lock in.
    try:
        from opensquad.tools import system as _sysmod

        def _in_scope(sess) -> bool:
            if not sid:
                return True
            return (getattr(sess, "ui_sid", "") or "") in (sid, "")

        stale: list[str] = []
        kept = 0
        for shell_sid, sess in list(_sysmod._SESSIONS.items()):
            if not _in_scope(sess):
                kept += 1
                continue
            shell_cwd = getattr(sess, "working_directory", "") or ""
            if shell_cwd and os.path.normcase(os.path.abspath(shell_cwd)) == abs_path:
                kept += 1
                continue
            stale.append(shell_sid)
        for shell_sid in stale:
            sess = _sysmod._SESSIONS.pop(shell_sid, None)
            if sess is None:
                continue
            try:
                sess.close()
            except Exception:
                pass
        logger.info(f"[filesystem] Recycled {len(stale)} shell session(s) for new cwd (kept {kept} already in target)")
    except Exception as e:
        logger.warning(f"[filesystem] Could not clear shell sessions: {e}")

    logger.info(f"[filesystem] Session working directory set to: {abs_path} (session={sid or 'legacy'})")
    return {"status": "success", "path": abs_path}


def set_config_path(config_path: str) -> None:
    """
    Set the agent's config.json path (called by agents_boot.py at startup).
    Allows add_allowed_dir() to persist new directories back to config.json.

    Args:
        config_path: Absolute path to config.json.
    """
    global _CONFIG_PATH
    _CONFIG_PATH = config_path
    logger.info(f"[filesystem] Config path set to: {_CONFIG_PATH}")


def _should_exclude_dir(dirname: str) -> bool:
    """Check whether a directory name should be excluded."""
    if dirname in EXCLUDE_DIRS or dirname.startswith("."):
        return True
    return any(fnmatch.fnmatch(dirname, pat) for pat in EXCLUDE_DIR_PATTERNS)


def _is_path_safe(path: str) -> bool:
    """
    Check path safety.
    Delegates to opensquad.utils.path_utils.is_path_safe which supports
    workspace root and whitelist directories.

    Policy: only MUTATING tools (write_file / replace_in_file / delete_file /
    create_directory) are gated by this check. Read-only tools (list_directory,
    read_file, search_files, find_files) intentionally skip the whitelist so
    browsing / searching outside the workspace is never rejected — reads have
    no side effects and the UI needs them for file-tree navigation.
    """
    return _is_path_safe_unified(path, extra_allowed_dirs=_EXTRA_ALLOWED_DIRS)


def add_allowed_dir(path: str) -> dict[str, Any]:
    """
    Dynamically add a working directory to the whitelist (takes effect immediately at runtime)
    and persist it back to config.json.

    Takes effect immediately without restarting the agent. Also writes the directory to the
    agent's config.json under the filesystem.workspace_dirs field so it is loaded automatically
    on the next startup.

    Args:
        path: Directory path to add (absolute or relative path).
              Relative paths are resolved against workspace root.
              Example: "C:\\\\work\\\\shared_data" or "../shared_data"
    """
    global _EXTRA_ALLOWED_DIRS, _CONFIG_PATH

    if not path or not path.strip():
        return {"status": "error", "message": "Path cannot be empty."}

    # Resolve to absolute path and normalize
    resolved = os.path.normcase(os.path.abspath(path.strip()))

    # Check whether the directory exists (allow pre-configuring non-existent directories, with a warning)
    dir_exists = os.path.isdir(resolved)

    # Add to in-memory whitelist (deduplicated)
    if resolved not in _EXTRA_ALLOWED_DIRS:
        _EXTRA_ALLOWED_DIRS.append(resolved)
        logger.info(f"[filesystem] Added to allowed dirs: {resolved}")
        _publish_allowed_dirs()

    # Persist back to config.json
    persisted = False
    persist_error = None
    if _CONFIG_PATH and os.path.isfile(_CONFIG_PATH):
        try:
            import json as _json

            with open(_CONFIG_PATH, encoding="utf-8") as f:
                cfg = _json.load(f)

            # Ensure filesystem.workspace_dirs field exists
            if "filesystem" not in cfg or not isinstance(cfg["filesystem"], dict):
                cfg["filesystem"] = {}
            existing = cfg["filesystem"].get("workspace_dirs", [])
            if not isinstance(existing, list):
                existing = []

            # Write original path (preserve user input format), deduplicated
            raw = path.strip()
            if raw not in existing:
                existing.append(raw)
                cfg["filesystem"]["workspace_dirs"] = existing
                with open(_CONFIG_PATH, "w", encoding="utf-8") as f:
                    _json.dump(cfg, f, ensure_ascii=False, indent=2)
                persisted = True
                logger.info(f"[filesystem] Persisted workspace_dir to config.json: {raw}")
            else:
                persisted = True  # already in config
        except Exception as e:
            persist_error = str(e)
            logger.warning(f"[filesystem] Failed to persist workspace_dir: {e}")
    else:
        persist_error = "config.json path not set or file not found"

    result: dict[str, Any] = {
        "status": "success",
        "message": f"Directory '{resolved}' added to whitelist.",
        "resolved_path": resolved,
        "dir_exists": dir_exists,
        "persisted_to_config": persisted,
        "current_allowed_dirs": list(_EXTRA_ALLOWED_DIRS),
    }
    if not dir_exists:
        result["warning"] = f"Directory does not exist yet: {resolved}. It will be accessible once created."
    if persist_error:
        result["persist_warning"] = f"Could not persist to config.json: {persist_error}. Change is in-memory only."
    return result


def list_directory(path: str = ".") -> dict[str, Any]:
    """
    List directory contents.
    """
    resolved = _resolve_path(path)

    try:
        items = os.listdir(resolved)
        workspace_root = os.path.realpath(_get_workspace_root())
        safe_items = []
        for item in items:
            full_path = os.path.join(resolved, item)
            if os.path.islink(full_path):
                real_target = os.path.realpath(full_path)
                root = os.path.realpath(workspace_root)
                if not (real_target == root or real_target.startswith(root + os.sep)):
                    safe_items.append(f"{item} -> (external symlink, hidden)")
                    continue
            safe_items.append(item)
        return {
            "status": "success",
            "data": {
                "directories": [d for d in safe_items if os.path.isdir(os.path.join(resolved, d))],
                "files": [f for f in safe_items if os.path.isfile(os.path.join(resolved, f))],
            },
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


def read_file(path: str, start_line: int = 1, end_line: int = -1, max_lines: int = 200) -> dict[str, Any]:
    """
    Read file content with pagination support; output includes line numbers.

    Args:
        path: File path.
        start_line: Starting line number (1-indexed), default 1.
        end_line: Ending line number (-1 means auto-limit to max_lines), default -1.
        max_lines: Maximum lines to read when end_line=-1, default 200. Set to -1 to read all.
    """
    resolved = _resolve_path(path)

    try:
        if not os.path.isfile(resolved):
            return {"status": "error", "message": "File not found."}

        # Use utf-8-sig to handle Windows BOM files written by write_file
        with open(resolved, encoding="utf-8-sig", errors="ignore") as f:
            lines = f.readlines()

        total_lines = len(lines)
        start_idx = max(0, start_line - 1)

        if end_line == -1:
            # Smart default: read at most max_lines (unless max_lines=-1 means all)
            end_idx = min(total_lines, start_idx + max_lines) if max_lines > 0 else total_lines
        else:
            end_idx = min(total_lines, end_line)

        # If the read range exceeds the file
        if start_idx >= total_lines:
            content = ""
            truncated = False
        else:
            # Output with line numbers
            numbered_lines = []
            for i in range(start_idx, end_idx):
                numbered_lines.append(f"{i + 1}: {lines[i].rstrip()}")
            content = "\n".join(numbered_lines)
            truncated = end_idx < total_lines

        # PERF-3: cap the tool output size at the source so a single
        # read_file result cannot blow the context window on the provider side
        # (local token estimates undercount ~2.6-3x). 8K chars is generous for
        # paginated reads; the model can request further pages via start_line.
        _MAX_READ_CHARS = 8000
        if len(content) > _MAX_READ_CHARS:
            content = content[:_MAX_READ_CHARS] + "\n... [truncated by read_file output cap]"
            truncated = True

        result = {
            "status": "success",
            "content": content,
            "meta": {"total_lines": total_lines, "read_range": f"{start_idx + 1}-{end_idx}", "truncated": truncated},
        }
        if truncated:
            result["meta"]["hint"] = f"File has {total_lines} lines total. Use start_line={end_idx + 1} to read more."
        return result
    except Exception as e:
        return {"status": "error", "message": str(e)}


def search_files(
    path: str = ".",
    pattern: str = "",
    include: str = "*",
    case_sensitive: bool = False,
    context_lines: int = 0,
    max_results: int = 100,
) -> dict[str, Any]:
    """
    Full-text search (Grep). Search file contents in the specified directory and subdirectories
    for lines matching a regular expression. Automatically skips node_modules, __pycache__,
    .git, venv, and other common irrelevant directories.
    If ripgrep (rg) is installed on the system, it will be used automatically to speed up search.

    Args:
        path: Root directory to search, default ".".
        pattern: Regular expression match pattern (Regex).
        include: Filename match pattern (Glob), e.g. "*.py". Default "*".
        case_sensitive: Whether to be case-sensitive, default False.
        context_lines: Show N lines of context before and after each match (like grep -C N), default 0.
        max_results: Maximum number of matches to return, default 100.
    """
    resolved = _resolve_path(path)

    if not pattern:
        return {"status": "error", "message": "Pattern cannot be empty."}

    # Try ripgrep first
    rg_path = shutil.which("rg")
    if rg_path:
        return _search_with_ripgrep(rg_path, resolved, pattern, include, case_sensitive, context_lines, max_results)

    # Fall back to pure Python implementation
    return _search_pure_python(resolved, pattern, include, case_sensitive, context_lines, max_results)


def _search_with_ripgrep(
    rg_path: str, path: str, pattern: str, include: str, case_sensitive: bool, context_lines: int, max_results: int
) -> dict[str, Any]:
    """Use ripgrep for fast search."""
    try:
        cmd = [rg_path, "--line-number", "--no-heading", "--color=never", f"--max-count={max_results}"]

        if not case_sensitive:
            cmd.append("--ignore-case")
        if context_lines > 0:
            cmd.append(f"-C{context_lines}")
        if include != "*":
            cmd.extend(["--glob", include])

        cmd.extend([pattern, path])

        result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)

        lines = result.stdout.strip().split("\n") if result.stdout.strip() else []

        # Convert to relative paths
        base_cwd = os.getcwd()
        results = []
        for line in lines[:max_results]:
            if line.strip():
                # ripgrep output format: path:line:content
                try:
                    parts = line.split(":", 2)
                    if len(parts) >= 2:
                        rel = os.path.relpath(parts[0], base_cwd)
                        rest = ":".join(parts[1:])
                        results.append(f"{rel}:{rest[:150]}")
                    else:
                        results.append(line[:200])
                except Exception:
                    results.append(line[:200])

        return {
            "status": "success",
            "matches": results,
            "count": len(results),
            "files_searched": -1,  # ripgrep does not report file count
            "truncated": len(results) >= max_results,
            "engine": "ripgrep",
        }
    except subprocess.TimeoutExpired:
        return {"status": "error", "message": "ripgrep search timed out after 30s"}
    except Exception as e:
        logger.warning(f"ripgrep failed, falling back to Python: {e}")
        return _search_pure_python(path, pattern, include, case_sensitive, context_lines, max_results)


def _search_pure_python(
    path: str, pattern: str, include: str, case_sensitive: bool, context_lines: int, max_results: int
) -> dict[str, Any]:
    """Pure Python search implementation (fallback when ripgrep is unavailable)."""
    results = []
    files_searched = 0
    try:
        flags = 0 if case_sensitive else re.IGNORECASE
        regex = re.compile(pattern, flags)

        matches_count = 0

        for root, dirs, files in os.walk(path):
            # Filter excluded directories
            dirs[:] = [d for d in dirs if not _should_exclude_dir(d)]

            for file in files:
                if not fnmatch.fnmatch(file, include):
                    continue

                file_path = os.path.join(root, file)
                files_searched += 1
                try:
                    with open(file_path, encoding="utf-8", errors="ignore") as f:
                        all_lines = f.readlines()

                    for i, line in enumerate(all_lines):
                        if regex.search(line):
                            rel_path = os.path.relpath(file_path, os.getcwd())

                            if context_lines > 0:
                                ctx_start = max(0, i - context_lines)
                                ctx_end = min(len(all_lines), i + context_lines + 1)
                                ctx_block = []
                                for ci in range(ctx_start, ctx_end):
                                    prefix = ">>>" if ci == i else "   "
                                    ctx_block.append(f"  {prefix} {ci + 1}: {all_lines[ci].rstrip()[:120]}")
                                results.append(f"{rel_path}:{i + 1}:\n" + "\n".join(ctx_block))
                            else:
                                results.append(f"{rel_path}:{i + 1}: {line.strip()[:150]}")

                            matches_count += 1
                            if matches_count >= max_results:
                                break
                except Exception:
                    continue

            if matches_count >= max_results:
                break

        return {
            "status": "success",
            "matches": results,
            "count": matches_count,
            "files_searched": files_searched,
            "truncated": matches_count >= max_results,
            "engine": "python",
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


# Alias: grep = search_files
grep = search_files


def find_files(path: str = ".", pattern: str = "**/*", sort_by: str = "name", max_results: int = 200) -> dict[str, Any]:
    """
    Find files (Glob). Find file paths matching a filename pattern.
    Automatically skips node_modules, __pycache__, .git, venv, and other common irrelevant directories.

    Args:
        path: Root directory, default ".".
        pattern: Glob pattern, e.g. "**/*.py" or "src/components/*.tsx".
        sort_by: Sort order: "name" (default, by name) or "mtime" (by modification time, newest first).
        max_results: Maximum number of results, default 200.
    """
    resolved = _resolve_path(path)

    try:
        full_search_pattern = os.path.join(resolved, pattern)
        files = glob_mod.glob(full_search_pattern, recursive=True)

        base_root = resolved
        rel_files = []

        for f in files:
            if not os.path.isfile(f):
                continue

            # Check if the path contains any excluded directories
            rel = os.path.relpath(f, base_root)
            parts = rel.replace("\\", "/").split("/")
            if any(_should_exclude_dir(p) for p in parts):
                continue

            rel_files.append(rel)

        # Sort
        if sort_by == "mtime":
            rel_files.sort(key=lambda f: os.path.getmtime(f), reverse=True)
        else:
            rel_files.sort()

        total_found = len(rel_files)
        truncated = total_found > max_results

        return {"status": "success", "files": rel_files[:max_results], "count": total_found, "truncated": truncated}
    except Exception as e:
        return {"status": "error", "message": str(e)}


# Alias: glob = find_files
glob = find_files


def _session_project_root() -> str:
    """Active session project folder (session_cwd) or permanent workspace."""
    return _get_workspace_root()


def _path_under_root(root: str, abs_path: str) -> bool:
    try:
        r = os.path.normcase(os.path.abspath(root))
        p = os.path.normcase(os.path.abspath(abs_path))
        return os.path.commonpath([r, p]) == r
    except Exception:
        return False


def _reject_outside_session_project(resolved: str) -> str | None:
    """When a session folder is selected, keep mutations inside it for Changes tracking.

    Absolute paths under the permanent workspace / other allowed dirs used to
    succeed while session changeset tracking no-op'd (path outside session
    root) — UI Changes then never saw the edit.

    The session folder is resolved from the **executing turn's** sid first.
    Reading only the process-wide override meant a sibling pane's folder (or
    none at all) decided whether this write was rejected — which is how a
    legitimate write came back ``Path outside project root`` after some other
    pane touched the folder picker.
    """
    try:
        from opensquad.utils.path_utils import (
            current_session_id,
            get_session_cwd_for,
            get_session_cwd_override,
        )

        session = (get_session_cwd_for(current_session_id()) or "").strip()
        if not session:
            session = (get_session_cwd_override() or "").strip()
        if not session:
            from opensquad._context import get_current_context

            ctx = get_current_context()
            session = (ctx.session_cwd if ctx and ctx.session_cwd else "") or ""
        if not session or not os.path.isdir(session):
            return None
        if _path_under_root(session, resolved):
            return None
        return (
            f"Path outside session project folder ({os.path.normcase(os.path.abspath(session))}). "
            "Use a path relative to the selected project folder so Changes can track the edit."
        )
    except Exception:
        return None


def _track_mutation(path: str, *, deleting: bool = False) -> None:
    """Record session changeset baseline before mutating a project file."""
    try:
        from opensquad.utils.session_changeset import ensure_baseline_before_write, note_deleted

        root = _session_project_root()
        if not _path_under_root(root, path):
            logger.warning(
                "[filesystem] session changeset skip: path outside project root root=%s path=%s",
                root,
                path,
            )
            return
        if deleting:
            note_deleted(root, path)
        else:
            ensure_baseline_before_write(root, path)
    except Exception:
        logger.debug("[filesystem] session changeset track failed", exc_info=True)


def _track_mutation_done(path: str) -> None:
    """Refresh incremental +/- after a successful mutation."""
    try:
        from opensquad.utils.session_changeset import note_after_mutation

        root = _session_project_root()
        if not _path_under_root(root, path):
            return
        note_after_mutation(root, path)
    except Exception:
        logger.debug("[filesystem] session changeset note_after failed", exc_info=True)


def write_file(path: str, content: str) -> dict[str, Any]:
    """
    Write file (overwrite).
    """
    if not _is_path_safe(path):
        return {"status": "error", "message": "Security Denied: Path outside project."}

    resolved = _resolve_path(path)
    outside = _reject_outside_session_project(resolved)
    if outside:
        return {"status": "error", "message": outside}

    try:
        # Capture previous body for the chat FileDiffBlock red/green payload
        prev_content: str | None = None
        if os.path.isfile(resolved):
            try:
                with open(resolved, encoding="utf-8-sig", errors="replace") as f:
                    prev_content = f.read()
            except Exception:
                prev_content = None

        _track_mutation(resolved)
        parent = os.path.dirname(resolved)
        if parent:
            os.makedirs(parent, exist_ok=True)
        # Use plain utf-8 (no BOM). The earlier utf-8-sig writer was used to
        # handle Windows BOMs from external editors, but writing with utf-8-sig
        # *adds* a BOM to every file produced by this tool — which then breaks
        # downstream json.load() callers that read with plain "utf-8"
        # (notably all mcp_config.json / mcp_global.json handlers). Read paths
        # elsewhere now use "utf-8-sig" so they are BOM-tolerant, and writers
        # should stay BOM-free so freshly produced files round-trip cleanly.
        new_content = content if content is not None else ""
        with open(resolved, "w", encoding="utf-8") as f:
            f.write(new_content)
        _track_mutation_done(resolved)

        out: dict[str, Any] = {
            "status": "success",
            "message": f"File '{resolved}' written successfully.",
        }
        # Full-file before/after for chat FileDiffBlock (same keys as replace_in_file)
        _MAX_WRITE_DIFF = 400_000
        if prev_content is not None and len(prev_content) <= _MAX_WRITE_DIFF and len(new_content) <= _MAX_WRITE_DIFF:
            out["diff_old"] = prev_content
            out["diff_new"] = new_content
            out["diff_start_line"] = 1
        elif prev_content is None:
            # Brand-new file: still emit empty→new so UI can show green adds
            if len(new_content) <= _MAX_WRITE_DIFF:
                out["diff_old"] = ""
                out["diff_new"] = new_content
                out["diff_start_line"] = 1
        return out
    except Exception as e:
        return {"status": "error", "message": str(e)}


def _expand_replace_context(
    content: str,
    old_str: str,
    new_str: str,
    context_lines: int = 3,
) -> tuple[str, str, int] | None:
    """Build old/new snippets with surrounding unchanged context for UI diffs.

    Returns (old_snippet, new_snippet, start_line_1based) or None if old_str
    is not found. Context is taken from the real file so the web UI can show
    nearby unchanged lines even when the model only sent a tiny old_str/new_str.
    """
    if not old_str or old_str not in content:
        return None

    idx = content.find(old_str)
    end = idx + len(old_str)

    # Line starts (0-based character offsets)
    line_starts = [0]
    for i, ch in enumerate(content):
        if ch == "\n":
            line_starts.append(i + 1)

    def char_to_line(pos: int) -> int:
        """0-based line index for character position."""
        lo, hi = 0, len(line_starts) - 1
        ans = 0
        while lo <= hi:
            mid = (lo + hi) // 2
            if line_starts[mid] <= pos:
                ans = mid
                lo = mid + 1
            else:
                hi = mid - 1
        return ans

    first = char_to_line(idx)
    last = char_to_line(max(end - 1, idx))
    ctx_start = max(0, first - context_lines)
    ctx_end = min(len(line_starts), last + 1 + context_lines)

    start_char = line_starts[ctx_start]
    end_char = line_starts[ctx_end] if ctx_end < len(line_starts) else len(content)

    old_snippet = content[start_char:end_char]
    new_full = content[:idx] + new_str + content[end:]
    new_end_char = end_char + (len(new_str) - len(old_str))
    new_snippet = new_full[start_char:new_end_char]

    # Normalize trailing newline so split('\n') line counts stay stable in UI
    if old_snippet.endswith("\n"):
        old_snippet = old_snippet[:-1]
    if new_snippet.endswith("\n"):
        new_snippet = new_snippet[:-1]

    return old_snippet, new_snippet, ctx_start + 1


def replace_in_file(path: str, old_str: str, new_str: str, replace_all: bool = False) -> dict[str, Any]:
    """
    Replace a string in a file. By default, only replaces the first match.

    Args:
        path: File path.
        old_str: String to be replaced.
        new_str: Replacement string.
        replace_all: Whether to replace all occurrences, default False (only first).
    """
    if not _is_path_safe(path):
        return {"status": "error", "message": "Security Denied: Path outside project."}

    resolved = _resolve_path(path)
    outside = _reject_outside_session_project(resolved)
    if outside:
        return {"status": "error", "message": outside}

    try:
        # Use utf-8-sig to handle Windows BOM files written by write_file
        with open(resolved, encoding="utf-8-sig", errors="ignore") as f:
            content = f.read()

        if old_str not in content:
            return {"status": "error", "message": "Target string not found in file."}

        count = content.count(old_str)

        # Capture UI context from the first match before mutating the file.
        context = _expand_replace_context(content, old_str, new_str, context_lines=3)

        if replace_all or count == 1:
            new_content = content.replace(old_str, new_str)
            replaced = count
        else:
            # Replace only the first one
            new_content = content.replace(old_str, new_str, 1)
            replaced = 1

        _track_mutation(resolved)
        # See write_file() for why we use plain utf-8 here: we must not add a
        # BOM on write, otherwise subsequent json.load() calls (which read with
        # utf-8-sig but still treat the BOM as content) will see corrupted data.
        with open(resolved, "w", encoding="utf-8") as f:
            f.write(new_content)

        _track_mutation_done(resolved)
        msg = f"Replaced {replaced} of {count} occurrences in '{resolved}'."
        if count > 1 and not replace_all:
            msg += f" WARNING: {count - 1} more occurrences remain. Set replace_all=True to replace all."

        out: dict[str, Any] = {
            "status": "success",
            "message": msg,
            "total_matches": count,
            "replaced": replaced,
        }
        if context is not None:
            diff_old, diff_new, start_line = context
            out["diff_old"] = diff_old
            out["diff_new"] = diff_new
            out["diff_start_line"] = start_line
        return out
    except Exception as e:
        return {"status": "error", "message": str(e)}


def delete_file(path: str) -> dict[str, Any]:
    """
    Delete the specified file.
    """
    if not _is_path_safe(path):
        return {"status": "error", "message": "Security Denied: Path outside project."}

    resolved = _resolve_path(path)
    outside = _reject_outside_session_project(resolved)
    if outside:
        return {"status": "error", "message": outside}

    try:
        if os.path.isfile(resolved):
            # Baseline is snapshotted from disk inside note_deleted, before the remove.
            _track_mutation(resolved, deleting=True)
            os.remove(resolved)
            _track_mutation_done(resolved)
            return {"status": "success", "message": f"Deleted file '{resolved}'."}
        return {"status": "error", "message": "Not a file or file not found."}
    except Exception as e:
        return {"status": "error", "message": str(e)}


def create_directory(path: str, parents: bool = True) -> dict[str, Any]:
    """
    Create a directory.

    Args:
        path: Directory path.
        parents: Whether to automatically create parent directories, default True.
    """
    if not _is_path_safe(path):
        return {"status": "error", "message": "Security Denied: Path outside project."}

    resolved = _resolve_path(path)

    resolved = _resolve_path(path)

    try:
        if os.path.exists(resolved):
            if os.path.isdir(resolved):
                return {"status": "success", "message": f"Directory '{resolved}' already exists."}
            return {"status": "error", "message": f"Path '{resolved}' exists but is not a directory."}

        if parents:
            os.makedirs(resolved, exist_ok=True)
        else:
            os.mkdir(resolved)
        return {"status": "success", "message": f"Directory '{resolved}' created."}
    except Exception as e:
        return {"status": "error", "message": str(e)}

"""
Harness — discovers tools, builds the system prompt, and runs tools safely.
All tools live under the single ./tools/ directory with versioned storage:
    tools/<name>/<semver>/manifest.json + main.py
Registry at tools/registry.json is written atomically.
"""

import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import datetime
from sandbox import run_tool, run_raw
from worker_gateway import worker_mode

# ---------------------------------------------------------------------------
# Tree-sitter for code parsing (replaces ast)
# ---------------------------------------------------------------------------

try:
    from tree_sitter import Language, Parser
    import tree_sitter_python as tspython
    _PY_LANGUAGE = Language(tspython.language())
    _TS_PARSER = Parser(_PY_LANGUAGE)
    HAS_TREE_SITTER = True
except ImportError:
    HAS_TREE_SITTER = False
    _TS_PARSER = None

# ---------------------------------------------------------------------------
# Helpers: timestamps and sensitive scrubbing
# ---------------------------------------------------------------------------

def _iso_now() -> str:
    """Return ISO formatted UTC timestamp string."""
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _scrub(text: str) -> str:
    """Scrub sensitive information such as API keys from text."""
    if not isinstance(text, str):
        return text
    for key_name in ("API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY"):
        val = os.environ.get(key_name)
        if val and len(val.strip()) > 4:
            text = text.replace(val.strip(), "[REDACTED]")
    return text


# ---------------------------------------------------------------------------
# JSON logging for validation observability
# ---------------------------------------------------------------------------

_LOG_DIR = pathlib.Path(__file__).parent / "logs"
_LOG_FILE = _LOG_DIR / "validation.json"


def _log_validation(event: dict) -> None:
    """Append a JSON line to the validation log file for observability."""
    _LOG_DIR.mkdir(parents=True, exist_ok=True)
    entry = {
        "timestamp": _iso_now(),
        **event,
    }
    with open(_LOG_FILE, "a", encoding="utf-8") as f:
        f.write(_scrub(json.dumps(entry)) + "\n")

# Directory where all tools reside
TOOLS_DIR = pathlib.Path(__file__).parent / "tools"
REGISTRY_PATH = TOOLS_DIR / "registry.json"
PENDING_DIR = TOOLS_DIR / "_pending_review"
WORKSPACE_DIR = pathlib.Path(__file__).parent / "workspace"
WORKER_PROJECT_DIR = pathlib.Path(__file__).parent
_MODEL_BLOCKED_TOOLS = {"rollback_tool", "list_available_tools"}
_WORKER_ONLY_TOOLS = {
    "worker_list_files", "worker_read_file", "worker_write_file", "worker_run_tests",
}
MAX_WORKER_FILE_BYTES = 256 * 1024
MAX_WORKER_PATH_LENGTH = 4096
MAX_WORKER_TEST_PATHS = 32
MAX_WORKER_TEST_TIMEOUT = 120
MAX_WORKER_TEST_OUTPUT = 16 * 1024

# ---------------------------------------------------------------------------
# Semver helpers
# ---------------------------------------------------------------------------

_SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


def _semver_parse(version_str: str) -> tuple:
    """Parse 'X.Y.Z' into (X, Y, Z) tuple. Raises ValueError on bad format."""
    m = _SEMVER_RE.match(version_str)
    if not m:
        raise ValueError(f"Invalid semver: {version_str}")
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def _semver_compare(v1: str, v2: str) -> int:
    """Compare two semver strings. Returns -1, 0, or 1."""
    t1 = _semver_parse(v1)
    t2 = _semver_parse(v2)
    if t1 < t2:
        return -1
    elif t1 > t2:
        return 1
    return 0


# ---------------------------------------------------------------------------
# Registry — atomic read/write
# ---------------------------------------------------------------------------

class RegistryLoadError(RuntimeError):
    """Raised when the registry exists but cannot be safely loaded."""


def _default_registry_entry():
    """Return a default registry entry for a new tool."""
    return {
        "active": None,
        "versions": {},
        "stats": {
            "calls": 0,
            "failures": 0,
            "consecutive_failures": 0,
            "last_used": None,
        },
        "quarantined": False,
    }


def load_registry() -> dict:
    """Load the registry; fail closed rather than treating corruption as an empty registry."""
    if not REGISTRY_PATH.exists():
        return {}
    try:
        registry = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        raise RegistryLoadError(
            f"Tool registry at {REGISTRY_PATH} is unreadable or corrupt; it was left unchanged"
        ) from exc
    if not isinstance(registry, dict):
        raise RegistryLoadError(
            f"Tool registry at {REGISTRY_PATH} must contain a JSON object; it was left unchanged"
        )
    return registry


def save_registry(registry: dict) -> None:
    """Atomically save the registry to tools/registry.json."""
    TOOLS_DIR.mkdir(parents=True, exist_ok=True)
    tmp = REGISTRY_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(registry, indent=2), encoding="utf-8")
    os.replace(str(tmp), str(REGISTRY_PATH))


# ---------------------------------------------------------------------------
# Migration — flat tools/<name>/ → tools/<name>/1.0.0/
# ---------------------------------------------------------------------------

def _migrate_flat_tools(registry: dict) -> dict:
    """Detect flat tools/<name>/ layout and migrate to versioned structure.
    Returns the updated registry."""
    if not TOOLS_DIR.is_dir():
        return registry

    for folder in sorted(TOOLS_DIR.iterdir()):
        if not folder.is_dir():
            continue
        name = folder.name
        # Skip registry.json, non-directories, and already-versioned folders
        if name.startswith("_") or name == "registry.json":
            continue
        manifest_path = folder / "manifest.json"
        entry_path = folder / "main.py"
        if not (manifest_path.is_file() and entry_path.is_file()):
            continue
        # Check if already versioned (has subdirectories with semver names)
        has_versions = any(
            sub.is_dir() and _SEMVER_RE.match(sub.name)
            for sub in folder.iterdir()
        )
        if has_versions:
            continue
        # This is a flat tool — migrate it
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            print(f"Warning: skipping tool '{name}' — invalid manifest")
            continue

        tool_name = manifest.get("name", name)
        version_dir = folder / "1.0.0"
        version_dir.mkdir(parents=True, exist_ok=True)

        # Enrich manifest with versioned fields
        enriched = {
            "name": tool_name,
            "version": "1.0.0",
            "description": manifest.get("description", ""),
            "input_schema": manifest.get(
                "input_schema",
                {"type": "object", "properties": manifest.get("args", {})},
            ),
            "output_schema": manifest.get("output_schema", {"type": "object"}),
            "examples": manifest.get("examples", []),
            "permissions": manifest.get("permissions", {}),
            "tags": manifest.get("tags", []),
        }
        (version_dir / "manifest.json").write_text(
            json.dumps(enriched, indent=2), encoding="utf-8"
        )
        shutil.move(str(entry_path), str(version_dir / "main.py"))

        # Update registry
        if tool_name not in registry:
            registry[tool_name] = _default_registry_entry()
        entry = registry[tool_name]
        entry["active"] = "1.0.0"
        entry["versions"]["1.0.0"] = {
            "description": enriched["description"],
            "tags": enriched.get("tags", []),
            "permissions": enriched.get("permissions", {}),
            "healthy": True,
            "created_at": _iso_now(),
        }

        # The version_dir is inside the old flat folder. Move it to the correct
        # location under TOOLS_DIR, then remove the old flat folder.
        final_dir = TOOLS_DIR / tool_name
        if final_dir.exists():
            # Already exists — merge versions
            pass
        else:
            final_dir.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(version_dir), str(final_dir / "1.0.0"))

        # Remove the old flat folder (now empty or nearly empty)
        try:
            # Clean up leftover manifest.json in the flat folder
            leftover_manifest = folder / "manifest.json"
            if leftover_manifest.is_file():
                leftover_manifest.unlink()
            # Remove the empty folder
            if folder.is_dir() and not any(folder.iterdir()):
                folder.rmdir()
        except OSError:
            pass

        print(f"Migrated tool '{tool_name}' to versioned layout (1.0.0)")

    return registry


# ---------------------------------------------------------------------------
# Scanning — versioned tool discovery
# ---------------------------------------------------------------------------

def _scan_versioned(registry: dict) -> dict:
    """Return a dict mapping tool name → manifest for every active, non-quarantined tool.
    The manifest is enriched with '_entry' (path to main.py) and '_version'."""
    tools = {}
    if not TOOLS_DIR.is_dir():
        return tools

    for tool_name, entry in registry.items():
        if entry.get("quarantined"):
            continue
        active_version = entry.get("active")
        if not active_version:
            continue
        version_dir = TOOLS_DIR / tool_name / active_version
        manifest_path = version_dir / "manifest.json"
        entry_path = version_dir / "main.py"
        if manifest_path.is_file():
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                if manifest.get("kind") == "workflow":
                    # Workflow tools have no main.py
                    manifest["_entry"] = None
                elif entry_path.is_file():
                    manifest["_entry"] = str(entry_path)
                else:
                    continue
                manifest["_version"] = active_version
                manifest["_tool_name"] = tool_name
                tools[tool_name] = manifest
            except (json.JSONDecodeError, KeyError):
                pass

    return tools


# ---------------------------------------------------------------------------
# Search capabilities
# ---------------------------------------------------------------------------

def search_capabilities(query: str, limit: int = 5) -> list:
    """Keyword search over name, tags, description, and example text.
    Returns matching tools with name, version, description, args schema, and one example.
    Hides quarantined tools."""
    registry = load_registry()
    query_lower = query.lower()
    results = []

    for tool_name, entry in registry.items():
        if entry.get("quarantined"):
            continue
        active_version = entry.get("active")
        if not active_version:
            continue
        version_info = entry.get("versions", {}).get(active_version, {})
        version_dir = TOOLS_DIR / tool_name / active_version
        manifest_path = version_dir / "manifest.json"
        if not manifest_path.is_file():
            continue
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue

        # Search in name, tags, description, and example text
        searchable = (
            tool_name
            + " "
            + " ".join(version_info.get("tags", []))
            + " "
            + manifest.get("description", "")
            + " "
            + json.dumps(manifest.get("examples", []))
        ).lower()

        # Simple keyword matching: any word in query matches
        query_words = query_lower.split()
        if any(word in searchable for word in query_words):
            result = {
                "name": tool_name,
                "version": active_version,
                "description": manifest.get("description", ""),
                "input_schema": manifest.get("input_schema", {}),
                "output_schema": manifest.get("output_schema", {}),
                "tags": version_info.get("tags", []),
            }
            examples = manifest.get("examples", [])
            if examples:
                result["example"] = examples[0]
            results.append(result)

    # Sort by relevance (name match first, then description match)
    results.sort(
        key=lambda r: (
            0 if query_lower in r["name"].lower() else 1,
            0 if query_lower in r["description"].lower() else 1,
        )
    )

    return results[:limit]


# ---------------------------------------------------------------------------
# Human-readable description for the system prompt
# ---------------------------------------------------------------------------

def describe() -> str:
    """Return a short description of available core tools and how to discover capabilities."""
    registry = load_registry()
    tools = _scan_versioned(registry)
    if not tools:
        return "(no installed capabilities — use search_capabilities to discover tools)"
    lines = []
    for name, m in tools.items():
        version = m.get("_version", "unknown")
        desc = m.get("description", "")
        lines.append(f"- {name} (v{version}): {desc}")
    return "\n".join(lines)


def list_available_tools() -> list:
    """Return the model-facing basic tools and installed capabilities."""
    result = [
        {"name": "ws_write", "type": "core", "version": "built-in",
         "description": "Write content to a file in the workspace.",
         "input_schema": {"type": "object", "properties": {
             "path": {"type": "string"}, "content": {"type": "string"}},
             "required": ["path", "content"]}},
        {"name": "ws_list", "type": "core", "version": "built-in",
         "description": "List files in a workspace directory.",
         "input_schema": {"type": "object", "properties": {
             "path": {"type": "string"}}}},
        {"name": "search_capabilities", "type": "core", "version": "built-in",
         "description": "Search for installed tools by keyword.",
         "input_schema": {"type": "object", "properties": {
             "query": {"type": "string"}, "limit": {"type": "integer"}},
             "required": ["query"]}},
        {"name": "submit_tool", "type": "core", "version": "built-in",
         "description": "Validate and queue a capability for human review before installation.",
         "input_schema": {"type": "object", "properties": {
             "manifest": {"type": "object"}, "code": {"type": "string"},
             "dry_run": {"type": "boolean", "default": False}},
             "required": ["manifest", "code"]}},
        {"name": "run_code", "type": "core", "version": "built-in",
         "description": "Run a Python snippet in the sandbox using the workspace.",
         "input_schema": {"type": "object", "properties": {
             "code": {"type": "string"}, "timeout": {"type": "number"}},
             "required": ["code"]}},
    ]
    if worker_mode():
        result.extend([
            {"name": "worker_list_files", "type": "worker", "version": "built-in",
             "description": "List files in the disposable project copy.",
             "input_schema": {"type": "object", "properties": {
                 "path": {"type": "string"}}}},
            {"name": "worker_read_file", "type": "worker", "version": "built-in",
             "description": "Read a UTF-8 text file from the disposable project copy.",
             "input_schema": {"type": "object", "properties": {
                 "path": {"type": "string"}}, "required": ["path"]}},
            {"name": "worker_write_file", "type": "worker", "version": "built-in",
             "description": "Create or update a UTF-8 text file in the disposable project copy.",
             "input_schema": {"type": "object", "properties": {
                 "path": {"type": "string"}, "content": {"type": "string"}},
                 "required": ["path", "content"]}},
            {"name": "worker_run_tests", "type": "worker", "version": "built-in",
             "description": "Run pytest on paths inside the disposable project copy.",
             "input_schema": {"type": "object", "properties": {
                 "paths": {"type": "array", "items": {"type": "string"}},
                 "timeout": {"type": "number"}}}},
        ])
    # Installed capabilities from registry
    registry = load_registry()
    tools = _scan_versioned(registry)
    for name, m in tools.items():
        result.append({
            "name": name,
            "type": "capability",
            "version": m.get("_version", "unknown"),
            "description": m.get("description", ""),
            "input_schema": m.get("input_schema", {}),
        })
    return result


# ---------------------------------------------------------------------------
# Workspace core tools
# ---------------------------------------------------------------------------

def _ws_write(path: str, content: str) -> dict:
    """Write content to a file in the workspace. Path must be relative and safe."""
    try:
        ws_resolved = WORKSPACE_DIR.resolve()
        target = (WORKSPACE_DIR / path).resolve()
        if not (target == ws_resolved or target.is_relative_to(ws_resolved)):
            return {"error": "path_escape", "detail": f"Path '{path}' escapes workspace"}
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return {"result": f"wrote {len(content)} bytes to {path}"}
    except Exception as e:
        return {"error": type(e).__name__, "detail": _scrub(str(e))}


def _ws_list(path: str = "") -> dict:
    """List files in a workspace directory. Path must be relative and safe."""
    try:
        ws_resolved = WORKSPACE_DIR.resolve()
        target = (WORKSPACE_DIR / path).resolve()
        if not (target == ws_resolved or target.is_relative_to(ws_resolved)):
            return {"error": "path_escape", "detail": f"Path '{path}' escapes workspace"}
        if not target.is_dir():
            return {"error": "not_a_directory", "detail": str(target)}
        entries = [p.name for p in target.iterdir()]
        return {"result": entries}
    except Exception as e:
        return {"error": type(e).__name__, "detail": _scrub(str(e))}


def _worker_project_path(path: str, *, allow_root: bool = False) -> pathlib.Path:
    """Resolve a relative path inside the disposable project, rejecting links and escapes."""
    if (
        not isinstance(path, str)
        or not path
        or len(path) > MAX_WORKER_PATH_LENGTH
        or "\0" in path
    ):
        raise ValueError("path_escape")
    relative = pathlib.Path(path)
    windows_path = pathlib.PureWindowsPath(path)
    if (
        relative.is_absolute()
        or windows_path.is_absolute()
        or windows_path.drive
        or ".." in relative.parts
        or ".." in windows_path.parts
    ):
        raise ValueError("path_escape")

    root = WORKER_PROJECT_DIR.resolve()
    target = root / relative
    current = root
    for part in relative.parts:
        if part in ("", "."):
            continue
        current = current / part
        if current.is_symlink():
            raise ValueError("path_escape")
    resolved = target.resolve()
    if not resolved.is_relative_to(root) or (not allow_root and resolved == root):
        raise ValueError("path_escape")
    return resolved


def _worker_list_files(path: str = ".") -> dict:
    try:
        target = _worker_project_path(path, allow_root=True)
        if not target.is_dir():
            return {"error": "not_a_directory"}
        entries = sorted(
            item.name for item in target.iterdir() if not item.is_symlink()
        )
        return {"result": entries[:500], "truncated": len(entries) > 500}
    except ValueError as exc:
        return {"error": str(exc)}
    except OSError as exc:
        return {"error": "project_read_failed", "detail": _scrub(str(exc))}


def _worker_read_file(path: str) -> dict:
    try:
        target = _worker_project_path(path)
        if not target.is_file():
            return {"error": "not_found"}
        if target.stat().st_size > MAX_WORKER_FILE_BYTES:
            return {"error": "file_too_large"}
        try:
            content = target.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            return {"error": "not_utf8_text"}
        return {"content": content}
    except ValueError as exc:
        return {"error": str(exc)}
    except OSError as exc:
        return {"error": "project_read_failed", "detail": _scrub(str(exc))}


def _worker_write_file(path: str, content: str) -> dict:
    if not isinstance(content, str):
        return {"error": "invalid_content"}
    if len(content.encode("utf-8")) > MAX_WORKER_FILE_BYTES:
        return {"error": "file_too_large"}
    try:
        target = _worker_project_path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        # Re-check after directory creation so a symlinked parent is never followed.
        target = _worker_project_path(path)
        target.write_text(content, encoding="utf-8")
        return {"ok": True, "bytes_written": len(content.encode("utf-8"))}
    except ValueError as exc:
        return {"error": str(exc)}
    except OSError as exc:
        return {"error": "project_write_failed", "detail": _scrub(str(exc))}


def _worker_run_tests(paths=None, timeout=120) -> dict:
    if paths is None:
        paths = ["."]
    if (
        not isinstance(paths, list)
        or not paths
        or len(paths) > MAX_WORKER_TEST_PATHS
        or isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not 1 <= timeout <= MAX_WORKER_TEST_TIMEOUT
    ):
        return {"error": "invalid_test_request"}

    root = WORKER_PROJECT_DIR.resolve()
    safe_paths = []
    try:
        for path in paths:
            target = _worker_project_path(path, allow_root=True)
            if not target.exists():
                return {"error": "not_found", "path": path}
            safe_paths.append(str(target.relative_to(root)) or ".")
    except ValueError as exc:
        return {"error": str(exc)}

    environment = os.environ.copy()
    for key in (
        "WORKER_RUN_ID", "WORKER_RUN_TOKEN", "WORKER_GATEWAY_URL",
        "API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY",
    ):
        environment.pop(key, None)
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    command = [
        sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--", *safe_paths
    ]

    def bounded_text(stream):
        stream.seek(0, os.SEEK_END)
        size = stream.tell()
        stream.seek(max(0, size - MAX_WORKER_TEST_OUTPUT))
        text = stream.read(MAX_WORKER_TEST_OUTPUT).decode("utf-8", errors="replace")
        if size > MAX_WORKER_TEST_OUTPUT:
            text = "[earlier output truncated]\n" + text
        return _scrub(text)

    with tempfile.TemporaryFile() as stdout_file, tempfile.TemporaryFile() as stderr_file:
        try:
            result = subprocess.run(
                command,
                cwd=root,
                env=environment,
                stdout=stdout_file,
                stderr=stderr_file,
                timeout=float(timeout),
                check=False,
            )
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "timed_out": True,
                "stdout": bounded_text(stdout_file),
                "stderr": bounded_text(stderr_file),
            }
        except OSError as exc:
            return {"ok": False, "error": "test_runner_failed", "detail": _scrub(str(exc))}

        return {
            "ok": result.returncode == 0,
            "exit_code": result.returncode,
            "stdout": bounded_text(stdout_file),
            "stderr": bounded_text(stderr_file),
        }


# ---------------------------------------------------------------------------
# Run code core tool
# ---------------------------------------------------------------------------

def _run_code(code: str, timeout: float = 10.0) -> dict:
    """Run a Python snippet in the sandbox with workspace as cwd.
    Uses run_raw so plain print() output works, not just JSON.
    Applies static checks to prevent unauthorized operations."""
    check = _static_check(code, manifest={"permissions": {}})
    if not check["ok"]:
        return {
            "ok": False,
            "error": "static_check_failed",
            "detail": "; ".join(check["details"])
        }
    WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
    tmp_dir = pathlib.Path(tempfile.mkdtemp())
    script = tmp_dir / "snippet.py"
    script.write_text(code, encoding="utf-8")
    try:
        result = run_raw(
            str(script), timeout=timeout, cwd=str(WORKSPACE_DIR), require_docker=True
        )
        return result
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Rollback tool
# ---------------------------------------------------------------------------

def _rollback_tool(name: str, version: str = None) -> dict:
    """Revert a tool to a previous healthy version. Clears quarantine."""
    registry = load_registry()
    if name not in registry:
        return {"error": "not_found", "detail": f"Tool '{name}' not in registry"}

    entry = registry[name]
    available = [
        v for v, info in entry.get("versions", {}).items() if info.get("healthy")
    ]
    if not available:
        return {"error": "no_healthy_version", "detail": f"No healthy version of '{name}'"}

    if version and version in available:
        target = version
    else:
        # Pick the newest healthy version
        target = sorted(available, key=lambda v: _semver_parse(v), reverse=True)[0]

    entry["active"] = target
    entry["quarantined"] = False
    entry["stats"]["consecutive_failures"] = 0
    save_registry(registry)
    return {"result": f"Rolled back '{name}' to version {target}"}


# ---------------------------------------------------------------------------
# Call tool — with health tracking, fallback, and quarantine
# ---------------------------------------------------------------------------

def call_tool(name: str, args: dict) -> dict:
    """Run a tool by name via the sandbox with health tracking.
    On failure: marks version unhealthy, tries fallback, quarantines after 3 consecutive failures.
    Returns a dict with 'result' or 'error' keys. Never raises."""
    registry = load_registry()

    # Check quarantine
    if name in registry and registry[name].get("quarantined"):
        return {"error": "quarantined", "detail": f"Tool '{name}' is quarantined"}

    tools = _scan_versioned(registry)
    if name not in tools:
        return {"error": "not_found", "detail": f"Tool '{name}' not found"}

    manifest = tools[name]
    tool_entry = registry.get(name, {})
    is_workflow = manifest.get("kind") == "workflow"

    if is_workflow:
        return execute_workflow(manifest, args)

    entry_path = manifest.get("_entry")
    if entry_path is None:
        return {"error": "no_entry", "detail": f"Tool '{name}' has no entry point"}

    # Validate input against input_schema (bad input doesn't count against health)
    err = _schema_error(args, manifest.get("input_schema", {}))
    if err:
        return {"error": "invalid_input", "detail": err}

    active_version = manifest.get("_version", "")
    result = run_tool(entry_path, args, cwd=str(WORKSPACE_DIR))

    if result["ok"]:
        output = result["output"]
        # Tool-reported errors don't count as failures
        if isinstance(output, dict) and "error" in output:
            # Update stats but don't mark unhealthy
            _update_stats(registry, name, success=True)
            save_registry(registry)
            response = {"result": output}
            if result.get("sandbox_warning"):
                response["warning"] = result["sandbox_warning"]
            return response
        # Validate output against output_schema
        err = _schema_error(output, manifest.get("output_schema", {}))
        if err:
            _record_failure(registry, name, active_version)
            fallback_result = _try_fallback(registry, name, args)
            save_registry(registry)
            if fallback_result is not None:
                return fallback_result
            return {"error": "invalid_output", "detail": f"Output does not match output_schema: {err}"}
        # Success
        _update_stats(registry, name, success=True)
        save_registry(registry)
        response = {"result": output}
        if result.get("sandbox_warning"):
            response["warning"] = result["sandbox_warning"]
        return response

    # Sandbox error — mark version unhealthy and try fallback
    _record_failure(registry, name, active_version)

    # Try fallback to a healthy older version
    fallback_result = _try_fallback(registry, name, args)
    if fallback_result is not None:
        save_registry(registry)
        if "note" in fallback_result:
            return fallback_result
        return fallback_result

    # No fallback available
    save_registry(registry)
    return {"error": result.get("error", "unknown"), "detail": result.get("detail", "")}


def _update_stats(registry: dict, name: str, success: bool) -> None:
    """Update call stats for a tool."""
    if name not in registry:
        return
    stats = registry[name].get("stats", {})
    stats["calls"] = stats.get("calls", 0) + 1
    stats["last_used"] = _iso_now()
    if success:
        stats["consecutive_failures"] = 0


def _record_failure(registry: dict, name: str, version: str) -> None:
    """Record a failure: mark version unhealthy, update stats, check quarantine."""
    if name not in registry:
        return
    entry = registry[name]
    stats = entry.get("stats", {})
    stats["failures"] = stats.get("failures", 0) + 1
    stats["consecutive_failures"] = stats.get("consecutive_failures", 0) + 1

    # Mark version unhealthy
    versions = entry.get("versions", {})
    if version in versions:
        versions[version]["healthy"] = False

    # Quarantine after 3 consecutive failures
    if stats["consecutive_failures"] >= 3:
        entry["quarantined"] = True


def _try_fallback(registry: dict, name: str, args: dict) -> dict:
    """Try to fall back to a healthy older version. Returns result dict or None."""
    entry = registry.get(name, {})
    versions = entry.get("versions", {})
    active = entry.get("active", "")

    # Find healthy versions, sorted newest first, excluding the current active
    healthy_versions = [
        v for v, info in versions.items()
        if info.get("healthy") and v != active
    ]
    healthy_versions.sort(key=lambda v: _semver_parse(v), reverse=True)

    for ver in healthy_versions:
        ver_dir = TOOLS_DIR / name / ver
        entry_path = ver_dir / "main.py"
        if not entry_path.is_file():
            continue
        result = run_tool(str(entry_path), args, cwd=str(WORKSPACE_DIR))
        if result["ok"]:
            # Fallback succeeded — make it active
            entry["active"] = ver
            entry["stats"]["consecutive_failures"] = 0
            fallback = {
                "result": result["output"],
                "note": f"Fallback to {name} v{ver} (v{active} was unhealthy)",
            }
            if result.get("sandbox_warning"):
                fallback["warning"] = result["sandbox_warning"]
            return fallback
        # This fallback also failed — mark it unhealthy too
        if ver in versions:
            versions[ver]["healthy"] = False

    return None


# ---------------------------------------------------------------------------
# Workflow executor
# ---------------------------------------------------------------------------

def execute_workflow(workflow_manifest: dict, input_data: dict) -> dict:
    """Execute a workflow tool by resolving steps and references.
    References: $input.<field> and $steps.<id>.<field>; other strings are literals."""
    steps = workflow_manifest.get("steps", [])
    step_results = {}

    for step in steps:
        step_id = step.get("id")
        tool_name = step.get("tool")
        raw_input = step.get("input", {})

        # Resolve references in input
        resolved_input = _resolve_refs(raw_input, input_data, step_results)

        # Call the tool
        result = call_tool(tool_name, resolved_input)

        if "error" in result:
            return result

        step_results[step_id] = result.get("result", {})

    # Resolve output template
    output_template = workflow_manifest.get("output", {})
    final_output = _resolve_refs(output_template, input_data, step_results)
    return {"result": final_output}


def _resolve_refs(value, input_data, step_results):
    """Recursively resolve $input.<field> and $steps.<id> / $steps.<id>.<field> references."""
    if isinstance(value, str):
        if value.startswith("$input."):
            field = value[len("$input."):]
            return input_data.get(field, value)
        elif value.startswith("$steps."):
            rest = value[len("$steps."):]
            dot_idx = rest.find(".")
            if dot_idx != -1:
                # $steps.<id>.<field> — resolve a specific field
                step_id = rest[:dot_idx]
                field = rest[dot_idx + 1:]
                step_out = step_results.get(step_id, {})
                return step_out.get(field, value)
            else:
                # $steps.<id> — resolve the entire step result
                step_id = rest
                return step_results.get(step_id, value)
        return value
    elif isinstance(value, dict):
        return {k: _resolve_refs(v, input_data, step_results) for k, v in value.items()}
    elif isinstance(value, list):
        return [_resolve_refs(v, input_data, step_results) for v in value]
    return value


# ---------------------------------------------------------------------------
# Validation pipeline — 6 stages
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# JSON Schema validation helpers — safe import to avoid UnboundLocalError
# ---------------------------------------------------------------------------

try:
    from jsonschema import validate as _js_validate, ValidationError as _JSError, Draft7Validator, SchemaError
except ImportError:
    _js_validate, _JSError = None, Exception
    Draft7Validator, SchemaError = None, None


def _schema_error(instance, schema):
    """Return an error message if instance violates schema, else None."""
    if not schema or _js_validate is None:
        return None
    try:
        _js_validate(instance=instance, schema=schema)
    except _JSError as e:
        return e.message
    except Exception:
        return None  # malformed schema: skip rather than crash
    return None


# Known stdlib modules (Python 3.12) — allow these without permission
_STDLIB_MODULES = set(sys.stdlib_module_names) if hasattr(sys, "stdlib_module_names") else {
    "json", "sys", "os", "pathlib", "re", "math", "datetime", "collections",
    "itertools", "functools", "typing", "string", "io", "abc", "copy",
    "logging", "time", "random", "struct", "textwrap", "unicodedata",
    "hashlib", "base64", "csv", "html", "urllib", "http", "socket",
    "ssl", "subprocess", "threading", "multiprocessing", "tempfile",
    "shutil", "glob", "fnmatch", "stat", "fileinput", "difflib",
    "pprint", "traceback", "warnings", "contextlib", "dataclasses",
    "enum", "numbers", "operator", "decimal", "fractions",
    "ast", "dis", "inspect", "importlib", "ctypes",
}

_NETWORK_MODULES = {"socket", "ssl", "http", "urllib", "urllib.request", "urllib.parse", "requests", "httplib"}
_SUBPROCESS_MODULES = {"subprocess", "ctypes"}
_OS_PROCESS_CALLS = {
    "system", "popen", "popen2", "popen3", "popen4", "startfile",
    "execl", "execle", "execlp", "execlpe", "execv", "execve",
    "execvp", "execvpe", "spawnl", "spawnle", "spawnlp", "spawnlpe",
    "spawnv", "spawnve", "spawnvp", "spawnvpe",
}


def _is_os_process_call(name: str) -> bool:
    return name in _OS_PROCESS_CALLS or name.startswith(("exec", "spawn"))


def _validate_manifest(manifest: dict, registry: dict) -> dict:
    """Stage 1: Manifest lint. Returns {"ok": bool, "details": [...]}. """
    details = []
    tool_name = manifest.get("name", "")
    version = manifest.get("version", "")
    description = manifest.get("description", "")

    if not isinstance(tool_name, str) or not re.match(r"^[a-z][a-z0-9_]*$", tool_name):
        details.append(f"Invalid tool name: {tool_name}")
    if not isinstance(version, str) or not _SEMVER_RE.match(version):
        details.append(f"Invalid version: {version}")
    if not isinstance(description, str) or len(description) < 10:
        details.append("Description must be at least 10 characters")
    if "permissions" not in manifest:
        manifest["permissions"] = {}
    permissions = manifest["permissions"]
    if not isinstance(permissions, dict):
        details.append("permissions must be an object")
    elif any(
        not isinstance(permission, str) or not isinstance(enabled, bool)
        for permission, enabled in permissions.items()
    ):
        details.append("permissions must map string names to boolean values")
    is_workflow = manifest.get("kind") == "workflow"
    for key in ("input_schema", "output_schema"):
        if key not in manifest:
            details.append(f"Missing {key}")
            continue
        schema = manifest.get(key)
        if not isinstance(schema, dict):
            details.append(f"{key} must be a JSON Schema object")
            continue
        if Draft7Validator is not None:
            try:
                Draft7Validator.check_schema(schema)
            except Exception as exc:
                details.append(f"{key} is not a valid JSON Schema: {exc}")
                continue
        if "type" not in schema:
            details.append(f'{key} needs a "type"')
    ins = manifest.get("input_schema")
    if isinstance(ins, dict) and not (
        ins.get("type") == "object" and isinstance(ins.get("properties"), dict)
    ):
        details.append('input_schema must look like {"type": "object", "properties": {...}, "required": [...]}')
    if is_workflow:
        outs = manifest.get("output_schema")
        if isinstance(outs, dict) and not (
            outs.get("type") == "object" and isinstance(outs.get("properties"), dict)
        ):
            details.append('Workflow output_schema must be an object schema with "properties"')
    examples = manifest.get("examples", [])
    if not is_workflow:
        if not isinstance(examples, list) or not examples:
            details.append("At least 1 example required")
        elif len(examples) > 20:
            details.append("At most 20 examples allowed")
        else:
            for i, ex in enumerate(examples):
                if not isinstance(ex, dict):
                    details.append(f"Example {i} must be an object")
                    continue
                if "input" not in ex:
                    details.append(f"Example {i}: missing 'input'")
                if "output" not in ex:
                    details.append(f"Example {i}: missing 'output'")
                # Validate examples against schemas
                if "input" in ex:
                    err = _schema_error(ex["input"], manifest.get("input_schema", {}))
                    if err:
                        details.append(f"Example {i} input violates input_schema: {err}")
                if "output" in ex:
                    err = _schema_error(ex["output"], manifest.get("output_schema", {}))
                    if err:
                        details.append(f"Example {i} output violates output_schema: {err}")

    # Version ordering
    if (
        isinstance(tool_name, str)
        and isinstance(version, str)
        and _SEMVER_RE.match(version)
        and tool_name in registry
    ):
        existing_versions = list(registry[tool_name].get("versions", {}).keys())
        if existing_versions:
            latest = sorted(existing_versions, key=lambda v: _semver_parse(v), reverse=True)[0]
            if _semver_compare(version, latest) <= 0:
                details.append(f"Version {version} must be greater than latest {latest}")
            if version in registry[tool_name].get("versions", {}):
                details.append(f"Version {version} already exists")

    # Workflow validation
    if is_workflow:
        details.extend(_validate_workflow_manifest(manifest, registry))

    return {"ok": len(details) == 0, "details": details}


def _registered_manifest(tool_name: str, registry: dict):
    """Load the active manifest for a registry entry without trusting its contents."""
    if not isinstance(tool_name, str) or not re.match(r"^[a-z][a-z0-9_]*$", tool_name):
        return None
    entry = registry.get(tool_name, {})
    if not isinstance(entry, dict):
        return None
    version = entry.get("active")
    if not isinstance(version, str) or not _SEMVER_RE.match(version):
        return None
    path = TOOLS_DIR / tool_name / version / "manifest.json"
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return manifest if isinstance(manifest, dict) else None


def _workflow_reaches_or_cycles(tool_name, target_name, registry, visiting=None, visited=None):
    """Detect an indirect dependency on the candidate or an existing workflow cycle."""
    if tool_name == target_name:
        return True
    visiting = set() if visiting is None else visiting
    visited = set() if visited is None else visited
    if tool_name in visiting:
        return True
    if tool_name in visited:
        return False
    visiting.add(tool_name)
    manifest = _registered_manifest(tool_name, registry)
    if manifest and manifest.get("kind") == "workflow":
        steps = manifest.get("steps", [])
        if not isinstance(steps, list):
            return True
        for step in steps:
            dependency = step.get("tool") if isinstance(step, dict) else None
            if not isinstance(dependency, str) or dependency not in registry:
                return True
            if _workflow_reaches_or_cycles(
                dependency, target_name, registry, visiting, visited
            ):
                return True
    visiting.remove(tool_name)
    visited.add(tool_name)
    return False


def _validate_workflow_references(value, input_fields, previous_steps, details, location):
    if isinstance(value, str):
        if value.startswith("$input."):
            field = value[len("$input."):]
            if not field or "." in field or field not in input_fields:
                details.append(f"{location} references undeclared input field '{field}'")
        elif value.startswith("$steps."):
            parts = value.split(".")
            if len(parts) not in (2, 3) or not parts[1] or (len(parts) == 3 and not parts[2]):
                details.append(f"{location} has malformed step reference '{value}'")
            elif parts[1] not in previous_steps:
                details.append(f"{location} references unknown or forward step '{parts[1]}'")
            elif len(parts) == 3:
                output_schema = previous_steps[parts[1]]
                output_fields = (
                    output_schema.get("properties", {})
                    if isinstance(output_schema, dict) else {}
                )
                if not isinstance(output_fields, dict) or parts[2] not in output_fields:
                    details.append(
                        f"{location} references undeclared output field '{parts[2]}'"
                    )
        return
    if isinstance(value, dict):
        for child in value.values():
            _validate_workflow_references(
                child, input_fields, previous_steps, details, location
            )
    elif isinstance(value, list):
        for child in value:
            _validate_workflow_references(
                child, input_fields, previous_steps, details, location
            )


def _contains_workflow_reference(value):
    if isinstance(value, str):
        return value.startswith(("$input.", "$steps."))
    if isinstance(value, dict):
        return any(_contains_workflow_reference(child) for child in value.values())
    if isinstance(value, list):
        return any(_contains_workflow_reference(child) for child in value)
    return False


def _validate_workflow_template(value, schema, details, location):
    """Validate literal template values while leaving dynamic references unresolved."""
    schema = schema if isinstance(schema, dict) else {}
    has_references = _contains_workflow_reference(value)

    if isinstance(value, dict):
        schema_type = schema.get("type")
        allowed_types = schema_type if isinstance(schema_type, list) else [schema_type]
        if schema_type is not None and "object" not in allowed_types:
            details.append(f"{location} must match an object schema")
            return
        properties = schema.get("properties", {})
        if not isinstance(properties, dict):
            properties = {}
        missing = set(schema.get("required", [])) - set(value)
        if missing:
            details.append(f"{location} is missing required fields: {sorted(missing)}")
        if schema.get("additionalProperties") is False:
            extra = set(value) - set(properties)
            if extra:
                details.append(f"{location} has undeclared fields: {sorted(extra)}")
        if not has_references:
            error = _schema_error(value, schema)
            if error:
                details.append(f"{location} violates its schema: {error}")
            return
        for key, child in value.items():
            child_schema = properties.get(key, schema.get("additionalProperties", {}))
            if child_schema is False:
                continue
            _validate_workflow_template(
                child, child_schema, details, f"{location}.{key}"
            )
        return

    if isinstance(value, list) and has_references:
        schema_type = schema.get("type")
        allowed_types = schema_type if isinstance(schema_type, list) else [schema_type]
        if schema_type is not None and "array" not in allowed_types:
            details.append(f"{location} must match an array schema")
            return
        item_schema = schema.get("items", {})
        for index, child in enumerate(value):
            _validate_workflow_template(
                child, item_schema, details, f"{location}[{index}]"
            )
        return

    if isinstance(value, str) and value.startswith(("$input.", "$steps.")):
        return
    error = _schema_error(value, schema)
    if error:
        details.append(f"{location} violates its schema: {error}")


def _validate_workflow_manifest(manifest: dict, registry: dict) -> list:
    details = []
    steps = manifest.get("steps")
    if not isinstance(steps, list) or not steps:
        return ["Workflow must have at least 1 step"]
    if len(steps) > 64:
        details.append("Workflow may contain at most 64 steps")

    input_schema = manifest.get("input_schema", {})
    input_fields = input_schema.get("properties", {}) if isinstance(input_schema, dict) else {}
    if not isinstance(input_fields, dict):
        input_fields = {}
    output_schema = manifest.get("output_schema", {})
    output_fields = output_schema.get("properties", {}) if isinstance(output_schema, dict) else {}
    if not isinstance(output_fields, dict):
        output_fields = {}

    previous_steps = {}
    step_ids = set()
    dependencies = []
    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            details.append(f"Workflow step {index} must be an object")
            continue
        step_id = step.get("id")
        if not isinstance(step_id, str) or not re.match(r"^[a-z][a-z0-9_]*$", step_id):
            details.append(f"Workflow step {index} has an invalid id")
            continue
        if step_id in step_ids:
            details.append(f"Duplicate step id: {step_id}")
            continue
        step_ids.add(step_id)

        tool_name = step.get("tool")
        if not isinstance(tool_name, str) or not re.match(r"^[a-z][a-z0-9_]*$", tool_name):
            details.append(f"Step '{step_id}' has an invalid tool name")
            continue
        if tool_name == manifest.get("name"):
            details.append(f"Step '{step_id}' references itself")
            continue
        if tool_name not in registry:
            details.append(f"Step '{step_id}' references unknown tool '{tool_name}'")
            continue
        registry_entry = registry[tool_name]
        if not isinstance(registry_entry, dict):
            details.append(f"Step '{step_id}' references tool '{tool_name}' with an invalid registry entry")
            continue
        if registry_entry.get("quarantined"):
            details.append(f"Step '{step_id}' references quarantined tool '{tool_name}'")
            continue
        tool_manifest = _registered_manifest(tool_name, registry)
        if tool_manifest is None:
            details.append(f"Step '{step_id}' references tool '{tool_name}' with no valid manifest")
            continue

        step_input = step.get("input", {})
        if not isinstance(step_input, dict):
            details.append(f"Step '{step_id}' input must be an object")
            continue
        tool_input_schema = tool_manifest.get("input_schema", {})
        tool_input_fields = (
            tool_input_schema.get("properties", {})
            if isinstance(tool_input_schema, dict) else {}
        )
        if not isinstance(tool_input_fields, dict):
            tool_input_fields = {}
        _validate_workflow_references(
            step_input, input_fields, previous_steps, details, f"Step '{step_id}' input"
        )
        _validate_workflow_template(
            step_input, tool_input_schema, details, f"Step '{step_id}' input"
        )

        dependencies.append(tool_name)
        previous_steps[step_id] = tool_manifest.get("output_schema", {})

    output_template = manifest.get("output")
    if not isinstance(output_template, dict):
        details.append("Workflow output must be an object template")
        output_template = {}
    _validate_workflow_references(
        output_template, input_fields, previous_steps, details, "Workflow output"
    )
    _validate_workflow_template(
        output_template, output_schema, details, "Workflow output"
    )

    for dependency in dependencies:
        if _workflow_reaches_or_cycles(dependency, manifest.get("name"), registry):
            details.append(
                f"Workflow dependency '{dependency}' creates or reaches a workflow cycle"
            )
            break
    return details


def _static_check_ast(code: str, manifest: dict) -> dict:
    """Static checks with Python ast standard library. Returns {"ok": bool, "details": [...]}. """
    import ast
    details = []
    permissions = manifest.get("permissions", {})
    if not isinstance(permissions, dict):
        return {"ok": False, "details": ["permissions must be an object"]}

    try:
        root = ast.parse(code)
    except SyntaxError as e:
        return {"ok": False, "details": [f"SyntaxError in code: {e}"]}

    imports = []
    calls = []

    for node in ast.walk(root):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imports.append(node.module)
            for alias in node.names:
                if alias.name in ("__import__", "importlib"):
                    imports.append(alias.name)
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                calls.append(node.func.id)
            elif isinstance(node.func, ast.Attribute):
                calls.append(node.func.attr)

    for mod_full in imports:
        mod = mod_full.split(".")[0]
        if mod in _NETWORK_MODULES and not permissions.get("network"):
            details.append(f"Import '{mod_full}' requires permissions.network")
        if mod in _SUBPROCESS_MODULES and not permissions.get("subprocess"):
            details.append(f"Import '{mod_full}' requires permissions.subprocess")
        if mod_full in ("__import__", "importlib") or mod in ("__import__", "importlib"):
            details.append(f"Import '{mod_full}' is not allowed")

    for call_name in calls:
        if call_name == "__import__":
            details.append("Call to __import__ is not allowed")
        if _is_os_process_call(call_name):
            details.append(f"OS process call '{call_name}' is not allowed")

    return {"ok": len(details) == 0, "details": details}


def _static_check(code: str, manifest: dict) -> dict:
    """Stage 2: Static checks. Uses tree-sitter if available, falls back to ast. Returns {"ok": bool, "details": [...]}. """
    if not HAS_TREE_SITTER:
        return _static_check_ast(code, manifest)

    details = []
    permissions = manifest.get("permissions", {})
    if not isinstance(permissions, dict):
        return {"ok": False, "details": ["permissions must be an object"]}

    tree = _TS_PARSER.parse(bytes(code, "utf-8"))
    if tree.root_node.has_error:
        # Tree-sitter recovers from errors, but note them
        pass

    # Collect all imports and calls by walking the AST
    imports = []  # list of module names (top-level)
    calls = []    # list of function names

    def _walk(node):
        for child in node.children:
            if child.type == "import_statement":
                # import socket / import sys, json
                for sub in child.children:
                    if sub.type == "dotted_name":
                        imports.append(sub.text.decode("utf-8"))
            elif child.type == "import_from_statement":
                # from os import path — first dotted_name is the module
                found_import_kw = False
                for sub in child.children:
                    if sub.type == "import":
                        found_import_kw = True
                        continue
                    if sub.type == "dotted_name":
                        if not found_import_kw:
                            # This is the "from" module (e.g., "os")
                            imports.append(sub.text.decode("utf-8"))
            elif child.type == "call":
                for sub in child.children:
                    if sub.type == "identifier":
                        calls.append(sub.text.decode("utf-8"))
                    elif sub.type == "attribute":
                        # e.g., os.system() — get the attribute name
                        for attr_child in sub.children:
                            if attr_child.type == "identifier":
                                calls.append(attr_child.text.decode("utf-8"))
            _walk(child)

    _walk(tree.root_node)

    # Check imports against permissions
    for mod_full in imports:
        mod = mod_full.split(".")[0]
        if mod in _NETWORK_MODULES and not permissions.get("network"):
            details.append(f"Import '{mod_full}' requires permissions.network")
        if mod in _SUBPROCESS_MODULES and not permissions.get("subprocess"):
            details.append(f"Import '{mod_full}' requires permissions.subprocess")
        if mod_full in ("__import__", "importlib") or mod in ("__import__", "importlib"):
            details.append(f"Import '{mod_full}' is not allowed")

    # Check calls
    for call_name in calls:
        if call_name == "__import__":
            details.append("Call to __import__ is not allowed")
        if _is_os_process_call(call_name):
            details.append(f"OS process call '{call_name}' is not allowed")

    return {"ok": len(details) == 0, "details": details}


def _copy_workspace_for_validation(destination: pathlib.Path) -> None:
    """Copy regular workspace files into a disposable tree, excluding all symlinks."""
    source = pathlib.Path(WORKSPACE_DIR).resolve()
    destination.mkdir(parents=True, exist_ok=True)
    if not source.is_dir():
        return

    for current, directories, filenames in os.walk(source, followlinks=False):
        current_path = pathlib.Path(current)
        relative = current_path.relative_to(source)
        target_dir = destination / relative
        target_dir.mkdir(parents=True, exist_ok=True)
        directories[:] = [
            name for name in directories
            if not (current_path / name).is_symlink()
        ]
        for filename in filenames:
            source_file = current_path / filename
            if source_file.is_symlink() or not source_file.is_file():
                continue
            shutil.copy2(source_file, target_dir / filename)


def _run_validation_example(script: pathlib.Path, payload: dict) -> dict:
    """Run one candidate example against a disposable copy of the workspace."""
    try:
        with tempfile.TemporaryDirectory(prefix="capability-validation-") as temp_dir:
            workspace = pathlib.Path(temp_dir) / "workspace"
            _copy_workspace_for_validation(workspace)
            return run_tool(
                str(script),
                payload,
                timeout=5.0,
                cwd=str(workspace),
                require_docker=True,
            )
    except OSError as exc:
        return {
            "ok": False,
            "error": "validation_workspace_error",
            "detail": str(exc),
        }


def _run_example_tests(code: str, manifest: dict) -> dict:
    """Stage 3: Run manifest examples in sandbox. Returns {"ok": bool, "details": [...]}. """
    details = []
    examples = manifest.get("examples", [])
    if not examples:
        return {"ok": True, "details": ["No examples to test"]}

    is_workflow = manifest.get("kind") == "workflow"
    if is_workflow:
        return {"ok": True, "details": ["Workflow tools skip example tests"]}

    # Write code to temp file
    tmp_dir = pathlib.Path(tempfile.mkdtemp())
    try:
        script = tmp_dir / "main.py"
        script.write_text(code, encoding="utf-8")
        for i, ex in enumerate(examples):
            inp = ex.get("input", {})
            expected = ex.get("output", {})
            result = _run_validation_example(script, inp)
            if not result["ok"]:
                details.append(f"Example {i}: tool error — {result.get('error', 'unknown')}: {result.get('detail', '')}")
                continue
            actual = result["output"]
            if actual != expected:
                details.append(f"Example {i}: expected {expected}, got {actual}")

        # Determinism check: run example 0 twice
        if examples:
            r1 = _run_validation_example(script, examples[0].get("input", {}))
            r2 = _run_validation_example(script, examples[0].get("input", {}))
            if r1["ok"] and r2["ok"] and r1["output"] != r2["output"]:
                details.append("Example 0 is non-deterministic: two runs gave different output")

    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    return {"ok": len(details) == 0, "details": details}


def _run_regression_tests(tool_name: str, version: str, code: str, manifest: dict, registry: dict) -> dict:
    """Stage 4: Regression tests. Returns {"ok": bool, "details": [...]}. """
    details = []
    if tool_name not in registry:
        return {"ok": True, "details": ["New tool — no regression tests"]}

    new_major = _semver_parse(version)[0]
    entry = registry[tool_name]
    is_workflow = manifest.get("kind") == "workflow"

    # Check earlier versions with same MAJOR
    for ver, info in entry.get("versions", {}).items():
        if ver == version:
            continue
        ver_major = _semver_parse(ver)[0]
        if ver_major != new_major:
            continue
        # Load old manifest and run its examples with new code
        old_manifest_path = TOOLS_DIR / tool_name / ver / "manifest.json"
        if not old_manifest_path.is_file():
            continue
        old_manifest = json.loads(old_manifest_path.read_text(encoding="utf-8"))
        old_examples = old_manifest.get("examples", [])
        if not old_examples or is_workflow:
            continue

        tmp_dir = pathlib.Path(tempfile.mkdtemp())
        try:
            script = tmp_dir / "main.py"
            script.write_text(code, encoding="utf-8")
            for i, ex in enumerate(old_examples):
                inp = ex.get("input", {})
                expected = ex.get("output", {})
                result = _run_validation_example(script, inp)
                if not result["ok"]:
                    details.append(f"Regression v{ver} example {i}: tool error")
                    continue
                if result["output"] != expected:
                    details.append(f"Regression v{ver} example {i}: output changed (breaking change requires MAJOR bump)")
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    return {"ok": len(details) == 0, "details": details}


def _check_permission_escalation(tool_name: str, new_permissions: dict, registry: dict) -> dict:
    """Stage 5: Permission escalation check. Returns {"ok": bool, "details": [...]}. """
    details = []
    if not isinstance(new_permissions, dict):
        return {"ok": False, "details": ["permissions must be an object"]}
    if tool_name not in registry:
        return {"ok": True, "details": ["New tool — no escalation check"]}

    entry = registry[tool_name]
    active = entry.get("active")
    if not active:
        return {"ok": True, "details": ["No active version"]}

    old_permissions = entry.get("versions", {}).get(active, {}).get("permissions", {})
    if not isinstance(old_permissions, dict):
        return {"ok": False, "details": ["Registered permissions must be an object"]}
    escalated = {
        permission
        for permission, value in new_permissions.items()
        if value and value != old_permissions.get(permission)
    }
    if escalated:
        details.append(f"New permissions {escalated} require approval")
        return {"ok": False, "details": details, "needs_approval": True}

    return {"ok": True, "details": ["No permission escalation"]}


def _promote_version(tool_name: str, version: str, code: str, manifest: dict, registry: dict) -> dict:
    """Stage 6: Promote — install as immutable version. Returns {"ok": bool, "details": [...]}. """
    details = []
    is_workflow = manifest.get("kind") == "workflow"

    version_dir = TOOLS_DIR / tool_name / version
    version_dir.mkdir(parents=True, exist_ok=True)

    (version_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2), encoding="utf-8"
    )
    if not is_workflow and code:
        (version_dir / "main.py").write_text(code, encoding="utf-8")

    if tool_name not in registry:
        registry[tool_name] = _default_registry_entry()
    entry = registry[tool_name]
    entry["active"] = version
    entry["versions"][version] = {
        "description": manifest.get("description", ""),
        "tags": manifest.get("tags", []),
        "permissions": manifest.get("permissions", {}),
        "healthy": True,
        "created_at": _iso_now(),
    }
    entry["quarantined"] = False

    # Warn on similar descriptions
    for other_name, other_entry in registry.items():
        if other_name == tool_name:
            continue
        other_active = other_entry.get("active")
        if other_active:
            other_desc = other_entry.get("versions", {}).get(other_active, {}).get("description", "")
            my_desc = manifest.get("description", "")
            if other_desc and my_desc and other_desc.lower() == my_desc.lower():
                details.append(f"Warning: description identical to '{other_name}'")

    return {"ok": True, "details": [f"Installed {tool_name} v{version}"] + details}


def _stage_pending_tool(tool_name: str, version: str, code: str, manifest: dict) -> dict:
    """Store a validated model submission without making it executable by the agent."""
    PENDING_DIR.mkdir(parents=True, exist_ok=True)
    tool_dir = PENDING_DIR / tool_name
    if PENDING_DIR.is_symlink() or tool_dir.is_symlink():
        return {"ok": False, "details": ["Pending review path must not contain symlinks"]}
    tool_dir.mkdir(parents=True, exist_ok=True)
    pending_path = tool_dir / version
    if pending_path.exists() or pending_path.is_symlink():
        return {"ok": False, "details": ["This version is already waiting for review"]}

    staging_path = pathlib.Path(tempfile.mkdtemp(prefix=f".{version}-", dir=tool_dir))
    try:
        (staging_path / "manifest.json").write_text(
            json.dumps(manifest, indent=2), encoding="utf-8"
        )
        if manifest.get("kind") != "workflow" and code:
            (staging_path / "main.py").write_text(code, encoding="utf-8")
        staging_path.replace(pending_path)
    except Exception:
        shutil.rmtree(staging_path, ignore_errors=True)
        raise
    return {
        "ok": True,
        "details": [f"Queued {tool_name} v{version} for human review"],
        "pending_path": str(pending_path),
    }


def list_pending_tools() -> list:
    """Return validated model submissions awaiting a local human review."""
    pending = []
    if not PENDING_DIR.is_dir() or PENDING_DIR.is_symlink():
        return pending

    for tool_dir in sorted(PENDING_DIR.iterdir()):
        if (
            not tool_dir.is_dir()
            or tool_dir.is_symlink()
            or not re.match(r"^[a-z][a-z0-9_]*$", tool_dir.name)
        ):
            continue
        for version_dir in sorted(tool_dir.iterdir()):
            manifest_path = version_dir / "manifest.json"
            if (
                not version_dir.is_dir()
                or version_dir.is_symlink()
                or not _SEMVER_RE.match(version_dir.name)
                or not manifest_path.is_file()
                or manifest_path.is_symlink()
            ):
                continue
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                code_path = version_dir / "main.py"
                if code_path.is_symlink():
                    continue
                code = code_path.read_text(encoding="utf-8") if code_path.is_file() else ""
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(manifest, dict):
                continue
            pending.append({"manifest": manifest, "code": code})
    return pending


def approve_tool(tool_name: str, version: str) -> dict:
    """Revalidate and promote a pending capability after an explicit local approval."""
    if not re.match(r"^[a-z][a-z0-9_]*$", tool_name) or not _SEMVER_RE.match(version):
        return {"ok": False, "status": "rejected", "details": ["Invalid tool name or version"]}

    tool_dir = PENDING_DIR / tool_name
    pending_path = tool_dir / version
    try:
        pending_path.resolve().relative_to(PENDING_DIR.resolve())
    except (OSError, ValueError):
        return {"ok": False, "status": "not_found", "details": ["Pending path is invalid"]}
    if (
        not pending_path.is_dir()
        or pending_path.is_symlink()
        or tool_dir.is_symlink()
        or PENDING_DIR.is_symlink()
    ):
        return {"ok": False, "status": "not_found", "details": ["Pending version not found"]}

    try:
        manifest_path = pending_path / "manifest.json"
        code_path = pending_path / "main.py"
        if manifest_path.is_symlink() or code_path.is_symlink():
            return {"ok": False, "status": "rejected", "details": ["Pending files must not be symlinks"]}
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        code = code_path.read_text(encoding="utf-8") if code_path.is_file() else ""
    except (OSError, json.JSONDecodeError) as exc:
        return {"ok": False, "status": "rejected", "details": [f"Could not read pending version: {exc}"]}

    if (
        not isinstance(manifest, dict)
        or manifest.get("name") != tool_name
        or manifest.get("version") != version
    ):
        return {"ok": False, "status": "rejected", "details": ["Pending manifest does not match its directory"]}

    validation = submit_tool(manifest, code, dry_run=True, approval_granted=True)
    if not validation["ok"]:
        return {"ok": False, "status": "rejected", "details": validation["stages"]}

    registry = load_registry()
    promoted = _promote_version(tool_name, version, code, manifest, registry)
    if not promoted["ok"]:
        return {"ok": False, "status": "rejected", "details": promoted["details"]}
    save_registry(registry)
    shutil.rmtree(pending_path)
    _log_validation({
        "event": "approve_tool",
        "tool": tool_name,
        "version": version,
        "status": "accepted",
    })
    return {"ok": True, "status": "accepted", "details": promoted["details"]}


def _safe_review_text(value) -> str:
    """Escape terminal controls and Unicode formatting characters in untrusted text."""
    safe = []
    for character in str(value):
        if character in ("\n", "\t") or character.isprintable():
            safe.append(character)
        else:
            safe.append(f"\\u{ord(character):04x}")
    return "".join(safe)


def review_pending_tools_cli() -> None:
    """Display queued capabilities and require explicit local approval to install."""
    pending = list_pending_tools()
    if not pending:
        print("No capabilities are waiting for review.\n")
        return

    for candidate in pending:
        manifest = candidate["manifest"]
        name = _safe_review_text(manifest.get("name", ""))
        version = _safe_review_text(manifest.get("version", ""))
        approval = f"approve {name}@{version}"
        print(f"\nPending capability: {name} v{version}")
        print("Manifest:")
        print(json.dumps(manifest, indent=2))
        if candidate["code"]:
            print("Source code:")
            print(_safe_review_text(candidate["code"]))
        confirmation = input(
            f"Review the content above. Type '{approval}' to install, or press Enter to skip: "
        ).strip()
        if confirmation != approval:
            print("Left pending.\n")
            continue
        result = approve_tool(name, version)
        print(f"Review result: {result}\n")


def _find_similar_tools(description: str, registry: dict) -> list:
    """Find tools with very similar descriptions."""
    similar = []
    desc_lower = description.lower()
    for name, entry in registry.items():
        active = entry.get("active")
        if active:
            other_desc = entry.get("versions", {}).get(active, {}).get("description", "")
            if other_desc and other_desc.lower() == desc_lower:
                similar.append(name)
    return similar


# ---------------------------------------------------------------------------
# Submit tool — full 6-stage validation pipeline
# ---------------------------------------------------------------------------

def submit_tool(
    manifest_data: dict,
    code: str = "",
    dry_run: bool = False,
    require_approval: bool = False,
    approval_granted: bool = False,
) -> dict:
    """Submit a new or updated tool through the 6-stage validation pipeline.
    Returns structured report: {"ok", "status", "stages": [{"name", "ok", "details"}]}.
    Every run is logged to logs/validation.json for observability."""
    registry = load_registry()
    stages = []

    tool_name = manifest_data.get("name", "")
    version = manifest_data.get("version", "1.0.0")
    is_workflow = manifest_data.get("kind") == "workflow"

    def _result(ok, status):
        """Build result dict and log it."""
        result = {"ok": ok, "status": status, "stages": stages}
        _log_validation({
            "event": "submit_tool",
            "tool": tool_name,
            "version": version,
            "status": status,
            "dry_run": dry_run,
            "stages": stages,
        })
        return result

    # Stage 1: Manifest lint
    stage = _validate_manifest(manifest_data, registry)
    stages.append({"name": "manifest_lint", "ok": stage["ok"], "details": stage["details"]})
    if not stage["ok"]:
        return _result(False, "rejected")

    # Stage 2: Static checks (skip for workflows)
    if not is_workflow:
        if not isinstance(code, str) or not code.strip():
            stage = {
                "ok": False,
                "details": ["Tool code is required for non-workflow capabilities"],
            }
        else:
            stage = _static_check(code, manifest_data)
        stages.append({"name": "static_check", "ok": stage["ok"], "details": stage["details"]})
        if not stage["ok"]:
            return _result(False, "rejected")

    # Stage 3: Example tests (skip for workflows)
    if not is_workflow and code:
        stage = _run_example_tests(code, manifest_data)
        stages.append({"name": "example_tests", "ok": stage["ok"], "details": stage["details"]})
        if not stage["ok"]:
            return _result(False, "rejected")

    # Stage 4: Regression tests (skip for workflows)
    if not is_workflow and code:
        stage = _run_regression_tests(tool_name, version, code, manifest_data, registry)
        stages.append({"name": "regression_tests", "ok": stage["ok"], "details": stage["details"]})
        if not stage["ok"]:
            return _result(False, "rejected")

    # Stage 5: Permission escalation
    stage = _check_permission_escalation(tool_name, manifest_data.get("permissions", {}), registry)
    if stage.get("needs_approval") and require_approval:
        stages.append({"name": "permission_escalation", "ok": False, "details": stage["details"]})
        if dry_run:
            return _result(False, "needs_approval")
        pending = _stage_pending_tool(tool_name, version, code, manifest_data)
        stages.append({"name": "human_review", "ok": pending["ok"], "details": pending["details"]})
        if not pending["ok"]:
            return _result(False, "rejected")
        return _result(True, "pending_review")
    if stage.get("needs_approval") and approval_granted:
        stage = {"ok": True, "details": ["Permission escalation approved by a human"]}
    stages.append({"name": "permission_escalation", "ok": stage["ok"], "details": stage["details"]})
    if not stage["ok"]:
        if stage.get("needs_approval"):
            return _result(False, "needs_approval")
        return _result(False, "rejected")

    if dry_run:
        stages.append({"name": "dry_run", "ok": True, "details": ["Validation passed (dry run)"]})
        return _result(True, "accepted")

    if require_approval:
        stage = _stage_pending_tool(tool_name, version, code, manifest_data)
        stages.append({"name": "human_review", "ok": stage["ok"], "details": stage["details"]})
        if not stage["ok"]:
            return _result(False, "rejected")
        return _result(True, "pending_review")

    # Stage 6: Promote
    stage = _promote_version(tool_name, version, code, manifest_data, registry)
    stages.append({"name": "promote", "ok": stage["ok"], "details": stage["details"]})
    if not stage["ok"]:
        return _result(False, "rejected")

    save_registry(registry)
    return _result(True, "accepted")


# ---------------------------------------------------------------------------
# Execute — unified dispatcher (never raises)
# ---------------------------------------------------------------------------

def execute(name: str, args: dict) -> dict:
    """Unified dispatcher for all operations. Never raises — always returns a dict."""
    try:
        if name in _MODEL_BLOCKED_TOOLS:
            return {"error": "tool_not_allowed"}
        if name in _WORKER_ONLY_TOOLS and not worker_mode():
            return {"error": "tool_not_allowed"}
        if name == "ws_write":
            return _ws_write(args.get("path", ""), args.get("content", ""))
        elif name == "ws_list":
            return _ws_list(args.get("path", ""))
        elif name == "worker_list_files":
            return _worker_list_files(args.get("path", "."))
        elif name == "worker_read_file":
            return _worker_read_file(args.get("path", ""))
        elif name == "worker_write_file":
            return _worker_write_file(args.get("path", ""), args.get("content", ""))
        elif name == "worker_run_tests":
            return _worker_run_tests(args.get("paths"), args.get("timeout", 120))
        elif name == "search_capabilities":
            results = search_capabilities(args.get("query", ""), args.get("limit", 5))
            return {"result": results}
        elif name == "submit_tool":
            manifest = args.get("manifest", {})
            code = args.get("code", "")
            dry_run = args.get("dry_run", False)
            return submit_tool(
                manifest, code, dry_run=dry_run, require_approval=True
            )
        elif name == "rollback_tool":
            return _rollback_tool(args.get("name", ""), args.get("version"))
        elif name == "run_code":
            return _run_code(args.get("code", ""), args.get("timeout", 10.0))
        elif name == "list_available_tools":
            return {"result": list_available_tools()}
        else:
            # Try as a regular tool
            return call_tool(name, args)
    except Exception as e:
        # Absolute last resort — never raise to the agent
        return {"error": "harness_error", "detail": _scrub(f"{type(e).__name__}: {e}")}


if __name__ == "__main__":
    if sys.argv[1:] == ["review_tools"]:
        review_pending_tools_cli()
    else:
        print("Usage: python harness.py review_tools")

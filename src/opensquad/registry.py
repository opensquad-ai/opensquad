import contextvars
import functools
import inspect
import json
import re
import threading
from typing import Any, Union

from .log_setup import get_tool_call_debug_logger
from .tool import logger

_FN_DESC_MAX = 160
_PARAM_DESC_MAX = 96
_FN_DESC_MAX_EXTENDED = 96


def _clip_desc(text: str, limit: int) -> str:
    t = (text or "").strip()
    if len(t) <= limit:
        return t
    return t[: limit - 1].rstrip() + "…"


def _compact_json_schema(node: dict, *, strip_desc: bool = False) -> dict:
    """Keep types/required; clip or drop verbose description strings."""
    out = dict(node)
    desc = out.get("description")
    if strip_desc:
        out.pop("description", None)
    elif isinstance(desc, str):
        out["description"] = _clip_desc(desc, _PARAM_DESC_MAX)
    props = out.get("properties")
    if isinstance(props, dict):
        out["properties"] = {
            key: _compact_json_schema(val, strip_desc=strip_desc) if isinstance(val, dict) else val
            for key, val in props.items()
        }
    items = out.get("items")
    if isinstance(items, dict):
        out["items"] = _compact_json_schema(items, strip_desc=strip_desc)
    return out


def _compact_openai_tool(tool: dict, *, strip_param_desc: bool = False, fn_desc_max: int = _FN_DESC_MAX) -> dict:
    """Shrink per-turn tool JSON without dropping names, types, or required keys."""
    if not isinstance(tool, dict):
        return tool
    fn = tool.get("function")
    if not isinstance(fn, dict):
        return tool
    new_fn = dict(fn)
    if isinstance(new_fn.get("description"), str):
        new_fn["description"] = _clip_desc(new_fn["description"], fn_desc_max)
    params = new_fn.get("parameters")
    if isinstance(params, dict):
        new_fn["parameters"] = _compact_json_schema(params, strip_desc=strip_param_desc)
    return {**tool, "function": new_fn}


# PERF-13: ``get_type_hints`` is slow (evaluates string annotations / walks
# MRO) and is invoked on every tool call.  Cache per-function.  We deliberately
# let exceptions propagate: the call site treats a failure exactly like the
# original uncached call (original args are kept untouched).
@functools.lru_cache(maxsize=512)
def _cached_type_hints(func: object) -> dict:
    from typing import get_type_hints

    return get_type_hints(func)


# When the model omits the namespace (e.g. calls bare ``memory_write``), resolve
# against registered tools. Prefer these namespaces on name collisions.
_BARE_NAME_NS_PRIORITY: tuple[str, ...] = (
    "memory",  # legacy registration name used by some runners
    "long_memory",  # agents_boot registration name
    "filesystem",
    "system",
    "im",
    "help",
    "agent_mode",
    "choice_tools",
    "followup_tools",
    "goal",
    "collaboration",
    "agent_setup",
    "workspace",
    "task_watch",
    "delegate_task",
)

# Hard preferences for well-known prompt shorthand → try these namespaces first
# for that function name (still must exist on the registered module).
_BARE_TOOL_PREFERRED_NS: dict[str, tuple[str, ...]] = {
    "memory_write": ("memory", "long_memory"),
    "memory_query": ("memory", "long_memory"),
    "memory_log": ("memory", "long_memory"),
    "memory_find_chain": ("memory", "long_memory"),
}


def _alias_ns(ns: str, names: tuple[str, ...], target: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for n in names:
        out[n] = target
        out[f"{ns}.{n}"] = target
    return out


# Cheap models invent prompt/UI names (``shell``, ``grep``, ``read``) instead of
# ``namespace.function``. Map those shorthands before dispatch so they do not
# die as ``Error: Invalid format …``. Values are dotted names.
_TOOL_NAME_ALIASES: dict[str, str] = {}
_TOOL_NAME_ALIASES.update(
    _alias_ns(
        "system",
        (
            "shell",
            "terminal",
            "cmd",
            "bash",
            "powershell",
            "run_command",
            "execute_command",
            "exec_command",
            "execute",
            "exec",
        ),
        "system.run_session_job",
    )
)
_TOOL_NAME_ALIASES.update(
    _alias_ns(
        "filesystem",
        ("read", "view_file", "read_multiple_files", "cat", "type"),
        "filesystem.read_file",
    )
)
_TOOL_NAME_ALIASES.update(_alias_ns("filesystem", ("grep",), "filesystem.search_files"))
_TOOL_NAME_ALIASES.update(_alias_ns("filesystem", ("glob",), "filesystem.find_files"))
_TOOL_NAME_ALIASES.update(
    _alias_ns("filesystem", ("ls", "list_dir", "listdir", "list_files"), "filesystem.list_directory")
)
_TOOL_NAME_ALIASES.update(
    _alias_ns(
        "filesystem",
        ("edit_file", "str_replace", "apply_diff", "patch", "edit"),
        "filesystem.replace_in_file",
    )
)
_TOOL_NAME_ALIASES.update(_alias_ns("filesystem", ("create_file",), "filesystem.write_file"))
_TOOL_NAME_ALIASES.update(_alias_ns("filesystem", ("mkdir",), "filesystem.create_directory"))
_TOOL_NAME_ALIASES.update(_alias_ns("filesystem", ("rm", "unlink"), "filesystem.delete_file"))
_TOOL_NAME_ALIASES.update(_alias_ns("websearch", ("search", "web_search", "google", "bing"), "websearch.search"))
_TOOL_NAME_ALIASES.update(_alias_ns("websearch", ("webfetch", "fetch_url", "browse", "open_url"), "websearch.fetch"))
_TOOL_NAME_ALIASES.update(
    {
        "执行命令": "system.run_session_job",
        "读取文件": "filesystem.read_file",
        "写入文件": "filesystem.write_file",
        "浏览目录": "filesystem.list_directory",
        "列出文件": "filesystem.list_directory",
        "文件搜索": "filesystem.search_files",
        "网络搜索": "websearch.search",
        "list_tools": "help.get_tool_help",
        "list-tools": "help.get_tool_help",
        "listtools": "help.get_tool_help",
        "webfetch.fetch": "websearch.fetch",
        "webfetch.search": "websearch.search",
    }
)

# Invented argument keys → real parameter names (only applied when the dest
# exists on the target function and the dest is not already set).
_ARG_KEY_ALIASES: dict[str, str] = {
    "file_path": "path",
    "filepath": "path",
    "target_file": "path",
    "filename": "path",
    "target_directory": "path",
    "directory": "path",
    "contents": "content",
    "old_string": "old_str",
    "oldString": "old_str",
    "new_string": "new_str",
    "newString": "new_str",
    "glob_pattern": "pattern",
    "regex": "pattern",
    "cmd": "command",
    "q": "query",
    "url": "urls",
    "glob": "include",
}


def _apply_arg_aliases(func: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Rename invented arg keys onto the target function's real parameters."""
    if not args:
        return args
    try:
        params = set(inspect.signature(func).parameters)
    except (TypeError, ValueError):
        return args
    out = dict(args)
    if "path" in params and "path" not in out and "paths" in out:
        paths = out.get("paths")
        if isinstance(paths, list) and paths:
            out["path"] = paths[0]
        elif isinstance(paths, str) and paths:
            out["path"] = paths
    for src, dst in _ARG_KEY_ALIASES.items():
        if src in out and dst in params and dst not in out and src not in params:
            out[dst] = out.pop(src)
    return out


def _filter_call_args(func: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Drop kwargs the target function does not accept (e.g. job_name, stat)."""
    if not args:
        return args
    try:
        sig = inspect.signature(func)
    except (TypeError, ValueError):
        return args
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
        return args
    allowed = {
        name
        for name, p in sig.parameters.items()
        if p.kind
        in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        )
        and name not in ("self", "cls")
    }
    dropped = [k for k in args if k not in allowed]
    if not dropped:
        return args
    logger.debug("[registry] dropping unknown kwargs for %s: %s", getattr(func, "__name__", func), dropped)
    return {k: v for k, v in args.items() if k in allowed}


class ToolRegistry:
    """Tool discovery and dispatch center"""

    def __init__(self):
        self._lock = threading.Lock()
        self._tools = {}  # {namespace: {"module": tool_set, "level": "core"/"extended"}}
        self._mcp_adapter = None
        self._desc_cache: str | None = None  # cache for generate_tool_descriptions()
        self._openai_tools_cache: dict[str, list[dict]] = {}  # tool_filter -> cached tools
        self._bare_name_index: dict[str, list[tuple[str, str]]] | None = None  # fn -> [(ns, level)]
        # Register help tool by default
        self.register(self, "help", level="core")

    def register(self, tool_set: object, namespace: str, level: str = "extended"):
        """Register a tool set. Warns if namespace already exists."""
        with self._lock:
            if namespace in self._tools:
                old_module = self._tools[namespace]["module"]
                logger.warning(
                    "Tool namespace %r is being re-registered (old=%r, new=%r). This may indicate a plugin conflict.",
                    namespace,
                    old_module.__class__.__name__ if old_module is not None else "<lazy>",
                    tool_set.__class__.__name__,
                )
            self._tools[namespace] = {"module": tool_set, "level": level}
        self._desc_cache = None  # invalidate cache
        self._openai_tools_cache.clear()
        self._bare_name_index = None
        logger.info(f"Tool set '{namespace}' registered as [{level}].")

    def register_lazy(
        self,
        module_path: str,
        namespace: str,
        level: str = "extended",
        on_loaded=None,
    ):
        """Register a tool module by import path without importing it yet.

        The module is imported on first use (tool call, description/schema
        generation, bare-name index). ``on_loaded(module)`` runs after the
        import so per-module configuration (agent id, allowed dirs) still
        happens — just not during boot.
        """
        with self._lock:
            self._tools[namespace] = {
                "module": None,
                "module_path": module_path,
                "level": level,
                "on_loaded": on_loaded,
            }
        self._desc_cache = None
        self._openai_tools_cache.clear()
        self._bare_name_index = None
        logger.info(f"Tool set '{namespace}' registered lazily as [{level}] (import deferred).")

    def _ensure_module(self, info: dict) -> object | None:
        """Resolve a possibly-lazy tool module, importing it on first use."""
        module = info.get("module")
        if module is not None:
            return module
        module_path = info.get("module_path")
        if not module_path:
            return None
        try:
            import importlib

            module = importlib.import_module(module_path)
        except Exception as exc:
            logger.error(f"[Registry] Lazy import failed for '{module_path}': {exc}")
            return None
        on_loaded = info.get("on_loaded")
        if on_loaded is not None:
            try:
                on_loaded(module)
            except Exception as exc:
                logger.error(f"[Registry] on_loaded callback failed for '{module_path}': {exc}")
        # Direct assignment (atomic); no lock here because callers may already
        # hold self._lock (generate_tool_descriptions iterates under it) and
        # Lock is not reentrant. A duplicate concurrent import is harmless.
        info["module"] = module
        return module

    def unregister(self, namespace: str):
        """Remove a tool set by namespace. Returns True if removed."""
        with self._lock:
            if namespace in self._tools:
                del self._tools[namespace]
                self._desc_cache = None  # invalidate cache
                self._openai_tools_cache.clear()
                self._bare_name_index = None
                logger.info(f"Tool set '{namespace}' unregistered.")
                return True
            return False

    def register_mcp_adapter(self, adapter, level: str = "extended"):
        with self._lock:
            self._mcp_adapter = adapter
        self._desc_cache = None  # invalidate cache
        self._openai_tools_cache.clear()
        if hasattr(adapter, "_registry"):
            adapter._registry = self
        logger.info(f"MCP adapter registered as [{level}].")

    def invalidate_mcp_tools(self):
        """Drop MCP-influenced prompt/tool caches after runtime connect changes."""
        with self._lock:
            self._desc_cache = None
            self._openai_tools_cache.clear()

    def log_inventory(self, boot_logger=None) -> list[str]:
        """Log the full set of registered tool namespaces.

        Called at boot completion so smoke tests / crash logs can verify the
        tool set is complete. A missing namespace here means a plugin failed
        to register silently — the class of bug where one plugin's exception
        cascaded and hid subsequent plugins' tools.

        Returns the namespace list (for assertions in smoke tests).
        """
        with self._lock:
            namespaces = sorted(self._tools.keys())
            mcp_attached = self._mcp_adapter is not None
        line = f"[Boot] ToolRegistry inventory: {namespaces} (mcp_adapter={'yes' if mcp_attached else 'no'})"
        if boot_logger is not None:
            boot_logger.info(line)
        else:
            logger.info(line)
        return namespaces

    def get_tool_help(self, namespace: str = "") -> str:
        """Get detailed documentation for a specific tool set"""
        ns = (namespace or "").strip()
        if not ns:
            with self._lock:
                names = [name for name, info in self._tools.items() if info["level"] != "hidden"]
            listed = ", ".join(names) if names else "(none)"
            return f"Available tool namespaces: {listed}. Call help.get_tool_help(namespace='<name>') for details."
        with self._lock:
            if ns in self._tools and self._tools[ns]["level"] != "hidden":
                info = self._tools[ns]
                module = self._ensure_module(info)
                if module is not None:
                    return self._generate_single_tool_desc(ns, module, detail=True)

        if namespace.startswith("mcp__") and self._mcp_adapter:
            return self._generate_mcp_desc(detail=True, filter_server=namespace)

        return f"Error: Tool namespace '{namespace}' not found."

    def generate_tool_descriptions(self) -> str:
        """Generate the tool list used in the Prompt"""
        if self._desc_cache is not None:
            return self._desc_cache

        descriptions = []
        with self._lock:
            for namespace, info in self._tools.items():
                # Injection-level gate: keep "hidden" namespaces out of the
                # XML prompt text too, mirroring generate_openai_tools(). A
                # hidden namespace must not surface in either rendering, or
                # the two views of the tool set diverge.
                if info["level"] == "hidden":
                    continue
                desc = self._generate_single_tool_desc(namespace, self._ensure_module(info), detail=False)
                descriptions.append(desc)

        if self._mcp_adapter:
            descriptions.append(self._generate_mcp_desc(detail=False))

        result = "\n".join(descriptions)
        self._desc_cache = result
        return result

    def generate_openai_tools(self, tool_filter: str = "all") -> list[dict]:
        """
        Generate OpenAI Tools JSON Schema (for Native Function Calling)

        Args:
            tool_filter: tool filtering strategy
                - "all": all tools (opt-in; largest schema payload)
                - "baseline": high-frequency tools only (files, system, search, memory, MCP)
                - "high": DEFAULT — high+medium frequency tools incl. all mandatory framework namespaces
                - List[str]: specify namespace list (e.g. ["filesystem", "git"])

        Returns:
            List of tool definitions in OpenAI format:
            [
                {
                    "type": "function",
                    "function": {
                        "name": "namespace.function_name",
                        "description": "Function description",
                        "parameters": {
                            "type": "object",
                            "properties": {...},
                            "required": [...]
                        }
                    }
                }
            ]
        """
        # Check cache (key uses repr() to handle both str and list tool_filter)
        cache_key = repr(tool_filter)
        if cache_key in self._openai_tools_cache:
            return list(self._openai_tools_cache[cache_key])

        # Define high-frequency and medium-frequency tool namespaces.
        # "high" (the default filter) MUST include every mandatory framework
        # namespace (system, filesystem, collaboration, delegate_task, ...) plus
        # the commonly-enabled plugin namespaces — otherwise agents lose tools
        # they rely on. Service-level namespaces (asr_tts, agent_factory, ...)
        # are curated out to keep the per-request schema lean.
        HIGH_FREQ_NAMESPACES = {
            "filesystem",
            "ctx",
            "notes",
            "system",
            "websearch",
            "bocha_search",
            "long_memory",
            "memory",
            "help",
            "im",
            "collaboration",
            "agent_setup",
            "delegate_task",
            "workspace",
            "task_watch",
            "reminder",
            "choice_tools",
            "followup_tools",
            "goal",
            "agent_mode",
            "plugin_admin",
            "mcp_query",
            "vision",
            "translate_tool",
            "external_api",
            "whisper_transcribe",
            "sequential_think",
            "token_analytics",
            "api_browser",
        }
        MEDIUM_FREQ_NAMESPACES = {
            "git",
            "api_process",
            "media",
            "feishu_send",
            "telegram_send",
            "email_assistant",
            "quick_note",
            "scheduled_tasks",
            "web_automation",
            # Agent Web renders interactive HTML below the reply, and the host
            # routes form submissions back to the agent — without this the
            # namespace is missing from the default "high" schema entirely.
            "visualization",
            # Same trap for the screen-capture tool: "high" is a whitelist, so a
            # namespace missing from this set is registered but never reaches the
            # model's schema — the tool looks present in the UI and is uncallable.
            "screenshot",
            "browser",  # Shared Agent Web Chromium (distinct from the API browser).
        }

        # Determine which namespaces to include
        if tool_filter == "all":
            # All tools (default, backward compatible)
            included_namespaces = None  # None means include all
        elif tool_filter == "baseline":
            # Baseline: high-frequency tools + MCP only
            included_namespaces = HIGH_FREQ_NAMESPACES
        elif tool_filter == "high":
            # High-frequency + medium-frequency tools
            included_namespaces = HIGH_FREQ_NAMESPACES | MEDIUM_FREQ_NAMESPACES
        elif isinstance(tool_filter, list):
            # Custom namespace list
            included_namespaces = set(tool_filter)
        else:
            logger.warning(f"Unknown tool_filter: {tool_filter}, using 'all'")
            included_namespaces = None

        tools = []

        # Iterate over all registered tool sets
        with self._lock:
            for namespace, info in self._tools.items():
                # Apply filter
                if included_namespaces is not None and namespace not in included_namespaces:
                    continue

                # Injection-level gate: "hidden" namespaces are registered (so the
                # agent can still call them by name if needed) but kept OUT of the
                # LLM-facing tool schema to save per-turn input tokens. This is the
                # per-agent manual control lever: set tool_levels[ns]="hidden" in
                # config.json to drop that namespace's schema from every API call.
                # core/extended are both injected (they only differ in description
                # verbosity below).
                if info["level"] == "hidden":
                    continue

                module = self._ensure_module(info)
                if module is None:
                    continue
                level = info["level"]
                seen_funcs = set()  # Dedup: skip aliases

                # Get both functions and methods (supports modules and class instances)
                members = list(inspect.getmembers(module, inspect.isfunction)) + list(
                    inspect.getmembers(module, inspect.ismethod)
                )

                for name, func in members:
                    # The built-in help provider is this registry, not a toolbox
                    # of callable registration and configuration methods.
                    if module is self and name != "get_tool_help":
                        continue
                    # Skip private methods and already-seen function objects
                    if name.startswith("_"):
                        continue
                    if id(func) in seen_funcs:
                        continue
                    seen_funcs.add(id(func))

                    # Generate schema for a single tool
                    try:
                        # Decide description verbosity based on tool level
                        if level == "core":
                            # Core tools: detailed description (full docstring)
                            description = self._extract_function_description(func)
                        else:
                            # Extended tools: brief summary (first line only)
                            doc = inspect.getdoc(func)
                            if doc:
                                description = doc.strip().splitlines()[0]
                            else:
                                description = f"Tool function (use help.get_tool_help('{namespace}') for details)"

                        schema = {
                            "type": "function",
                            "function": {
                                "name": f"{namespace}__{name}",  # Use double underscore as namespace separator
                                "description": description,
                                "parameters": self._extract_parameters_schema(func),
                            },
                        }
                        # Core keeps clipped param docs (models + tests rely on them).
                        # Extended/MCP drop param prose — names/types/required stay.
                        tools.append(
                            _compact_openai_tool(
                                schema,
                                strip_param_desc=(level != "core"),
                                fn_desc_max=_FN_DESC_MAX if level == "core" else _FN_DESC_MAX_EXTENDED,
                            )
                        )
                    except Exception as e:
                        logger.warning(f"Failed to generate schema for {namespace}.{name}: {e}")

        # MCP tools (always included, since they are external services)
        if self._mcp_adapter:
            try:
                with self._lock:
                    mcp_tools = self._mcp_adapter.get_all_tools()
                tools.extend(
                    _compact_openai_tool(t, strip_param_desc=True, fn_desc_max=_FN_DESC_MAX_EXTENDED) for t in mcp_tools
                )
            except Exception as e:
                logger.warning(f"Failed to get MCP tools: {e}")

        # Cache the result for this tool_filter
        self._openai_tools_cache[cache_key] = list(tools)
        logger.info(f"Generated {len(tools)} tool definitions (filter: {tool_filter})")
        return tools

    def _extract_function_description(self, func) -> str:
        """Extract function description (from docstring)"""
        doc = inspect.getdoc(func)
        if not doc:
            return "No description available"

        # Use first line as short description
        first_line = doc.strip().splitlines()[0]
        return first_line

    def _parse_docstring_params(self, func) -> dict[str, str]:
        """
        Extract parameter descriptions from a function's docstring.
        Supports common docstring styles: Google, NumPy, Sphinx.

        Args:
            func: Python function object

        Returns:
            Mapping of parameter name -> description text
        """
        docstring = inspect.getdoc(func)
        if not docstring:
            return {}

        param_descriptions = {}

        # Google Style: "Args:" or "Arguments:"
        # Example:
        # Args:
        #     path: file path.
        #     start_line: starting line number (1-based), default 1.
        google_match = re.search(r"(?:Args?|Arguments?):\s*\n((?:[ \t]+\w+.*\n?)*)", docstring, re.MULTILINE)
        if google_match:
            args_block = google_match.group(1)
            # Split parameter block: each parameter starts with "indent + param_name:"
            current_param = None
            current_desc_lines = []

            for line in args_block.split("\n"):
                # Check if this is a parameter definition line (indent + param_name + colon)
                param_match = re.match(r"^[ \t]+(\w+)\s*:\s*(.*)$", line)
                if param_match:
                    # Save the previous parameter
                    if current_param:
                        param_descriptions[current_param] = " ".join(current_desc_lines).strip()
                    # Start new parameter
                    current_param = param_match.group(1)
                    current_desc_lines = [param_match.group(2)] if param_match.group(2) else []
                elif current_param and line.strip():
                    # Continue description (deeper indentation)
                    current_desc_lines.append(line.strip())

            # Save the last parameter
            if current_param:
                param_descriptions[current_param] = " ".join(current_desc_lines).strip()

            return param_descriptions

        # NumPy Style: "Parameters" or "Parameters\n----------"
        # Example:
        # Parameters
        # ----------
        # path : str
        #     file path
        numpy_match = re.search(
            r"Parameters?\s*\n\s*-{3,}\s*\n((?:.*\n?)*?)(?=\n\s*(?:Returns?|Yields?|Raises?|Examples?|Notes?|See Also|References)\s*\n|\Z)",
            docstring,
            re.MULTILINE,
        )
        if numpy_match:
            params_block = numpy_match.group(1)
            # Match parameter block: param name (possibly with type) + indented description
            for match in re.finditer(r"^(\w+)\s*:.*?\n((?:[ \t]+.+\n?)*)", params_block, re.MULTILINE):
                param_name = match.group(1).strip()
                description = match.group(2).strip()
                # Clean up extra whitespace
                description = re.sub(r"\s+", " ", description)
                param_descriptions[param_name] = description
            return param_descriptions

        # Sphinx Style: ":param name: description" or ":type name: type"
        # Example:
        # :param path: file path
        # :type path: str
        sphinx_params = re.findall(r":param\s+(\w+)\s*:\s*(.+?)(?=\n|$)", docstring)
        if sphinx_params:
            for param_name, description in sphinx_params:
                param_descriptions[param_name.strip()] = description.strip()
            return param_descriptions

        return {}

    def _extract_parameters_schema(self, func) -> dict:
        """
        Extract JSON Schema from function signature

        Args:
            func: Python function object

        Returns:
            JSON Schema object for function parameters
        """
        sig = inspect.signature(func)
        properties = {}
        required = []

        # Get type annotations (cached; same helper as call())
        try:
            hints = _cached_type_hints(func)
        except Exception:
            hints = {}

        # Extract parameter descriptions from docstring
        param_descriptions = self._parse_docstring_params(func)

        for param_name, param in sig.parameters.items():
            # Skip self and cls
            if param_name in ["self", "cls"]:
                continue

            # Extract parameter type
            param_type = hints.get(param_name, param.annotation)
            if param_type == inspect.Parameter.empty:
                # No type annotation, default to string
                param_schema = {"type": "string"}
            else:
                param_schema = self._python_type_to_json_schema(param_type)

            # Add parameter description (prefer docstring description, fallback to default)
            param_schema["description"] = param_descriptions.get(param_name, f"Parameter {param_name}")

            properties[param_name] = param_schema

            # Check if required (parameters without default values)
            if param.default == inspect.Parameter.empty:
                required.append(param_name)

        return {"type": "object", "properties": properties, "required": required}

    def _python_type_to_json_schema(self, py_type) -> dict:
        """
        Convert Python type annotation to JSON Schema type

        Args:
            py_type: Python type annotation

        Returns:
            JSON Schema type definition
        """
        import types as _types
        from typing import get_args, get_origin

        # Basic type mapping
        if py_type is str:
            return {"type": "string"}
        elif py_type is int:
            return {"type": "integer"}
        elif py_type is float:
            return {"type": "number"}
        elif py_type is bool:
            return {"type": "boolean"}

        # Complex types (List, Dict, Optional, etc.)
        origin = get_origin(py_type)

        # List type
        if origin is list:
            args = get_args(py_type)
            if args:
                item_schema = self._python_type_to_json_schema(args[0])
                return {"type": "array", "items": item_schema}
            else:
                return {"type": "array", "items": {"type": "string"}}

        # Dict type
        elif origin is dict:
            return {"type": "object"}

        # Optional / union type. Both spellings must be handled: `typing.Optional[X]`
        # has origin `typing.Union`, but PEP 604 `X | None` has origin
        # `types.UnionType`. Matching only the former silently degraded every
        # `float | None` / `list[str] | None` parameter to {"type": "string"} —
        # the model then passed a quoted number for numeric args, and a bare
        # string where an array was expected. First non-None member wins.
        elif origin is Union or origin is _types.UnionType:
            args = get_args(py_type)
            # Filter out NoneType
            non_none_args = [arg for arg in args if arg is not type(None)]
            if non_none_args:
                return self._python_type_to_json_schema(non_none_args[0])

        # Any or other unknown types, default to string
        return {"type": "string"}

    def _generate_single_tool_desc(self, namespace: str, tool_set: object, detail: bool) -> str:
        lines = []
        doc = inspect.getdoc(tool_set) or ""
        if detail:
            lines.append(f"### Tool set: `{namespace}`")
            if doc:
                lines.append(f"  **Description**: {doc.strip()}")
            seen_funcs = set()  # Dedup: skip aliases (multiple names pointing to the same function object)
            for name, func in inspect.getmembers(tool_set, inspect.isfunction):
                if name.startswith("_"):
                    continue
                if id(func) in seen_funcs:
                    continue
                seen_funcs.add(id(func))
                try:
                    sig = inspect.signature(func)
                    f_doc = inspect.getdoc(func) or "No description"
                    lines.append(f"\n  **Tool: `{namespace}.{name}{sig}`**")
                    lines.append(f"    - **Description**: {f_doc.splitlines()[0]}")
                except (ValueError, TypeError):
                    pass
            lines.append("-" * 20)
        else:
            summary = doc.splitlines()[0] if doc else "Extended tool set"
            # List function names so the agent knows the tool set's capabilities
            func_names = []
            seen_funcs = set()
            for name, func in inspect.getmembers(tool_set, inspect.isfunction):
                if name.startswith("_"):
                    continue
                if id(func) in seen_funcs:
                    continue
                seen_funcs.add(id(func))
                func_names.append(name)
            funcs_str = ", ".join(f"`{n}`" for n in func_names) if func_names else "None"
            lines.append(
                f"- **`{namespace}`**: {summary}. Contains: {funcs_str} (call `help.get_tool_help(namespace='{namespace}')` for details)"
            )
        return "\n".join(lines)

    def _generate_mcp_desc(self, detail: bool, filter_server: str | None = None) -> str:
        lines = []
        if detail:
            lines.append("### MCP External Tool Set (detailed)")
            for tool in self._mcp_adapter.get_all_tools():
                f = tool["function"]
                if filter_server and not f["name"].startswith(filter_server):
                    continue
                lines.append(f"\n  **Tool: `{f['name']}`**")
                lines.append(f"    - **Description**: {f.get('description', 'None')}")
                lines.append(f"    - **Parameters**: {json.dumps(f.get('parameters', {}), ensure_ascii=False)}")
            lines.append("-" * 20)
        else:
            # Dynamically list all connected MCP server names
            server_names = (
                list(self._mcp_adapter._tools_cache.keys()) if hasattr(self._mcp_adapter, "_tools_cache") else []
            )
            servers_str = ", ".join(server_names) if server_names else "None"
            lines.append(
                f"- **`mcp_tools`**: External MCP service integration. Available servers: {servers_str}. Call `help.get_tool_help(namespace='mcp__<server_name>')` for details"
            )
        return "\n".join(lines)

    def _build_bare_name_index(self) -> dict[str, list[tuple[str, str]]]:
        """Map bare function name -> [(namespace, level), ...] across registered tools."""
        index: dict[str, list[tuple[str, str]]] = {}
        with self._lock:
            items = list(self._tools.items())
        for namespace, info in items:
            module = self._ensure_module(info)
            if module is None:
                continue
            level = info.get("level") or "extended"
            members = list(inspect.getmembers(module, inspect.isfunction)) + list(
                inspect.getmembers(module, inspect.ismethod)
            )
            seen: set[int] = set()
            for name, func in members:
                if name.startswith("_") or id(func) in seen:
                    continue
                seen.add(id(func))
                index.setdefault(name, []).append((namespace, level))
        return index

    def _bare_name_index_cached(self) -> dict[str, list[tuple[str, str]]]:
        if self._bare_name_index is None:
            self._bare_name_index = self._build_bare_name_index()
        return self._bare_name_index

    def resolve_bare_tool_name(self, bare_name: str) -> str | None:
        """
        Resolve a bare tool name (e.g. ``memory_write``) to ``namespace.function``.

        Rules:
        1. Preferred namespaces from ``_BARE_TOOL_PREFERRED_NS`` if that ns has the fn
        2. Unique match across the registry
        3. On collisions: prefer ``_BARE_NAME_NS_PRIORITY``, then ``core`` level
        """
        bare = (bare_name or "").strip()
        if not bare or "." in bare or "__" in bare:
            return None

        index = self._bare_name_index_cached()
        candidates = list(index.get(bare) or [])
        if not candidates:
            return None

        preferred = _BARE_TOOL_PREFERRED_NS.get(bare)
        if preferred:
            cand_ns = {ns for ns, _ in candidates}
            for ns in preferred:
                if ns in cand_ns:
                    return f"{ns}.{bare}"

        if len(candidates) == 1:
            return f"{candidates[0][0]}.{bare}"

        # Collision: priority list, then core level, then alphabetical ns for stability.
        priority = {ns: i for i, ns in enumerate(_BARE_NAME_NS_PRIORITY)}

        def _sort_key(item: tuple[str, str]) -> tuple[int, int, str]:
            ns, level = item
            return (
                priority.get(ns, 10_000),
                0 if level == "core" else 1,
                ns,
            )

        candidates.sort(key=_sort_key)
        best_ns, _ = candidates[0]
        # If top-two share the same priority tier and level, treat as ambiguous.
        if len(candidates) > 1:
            a, b = candidates[0], candidates[1]
            if _sort_key(a)[:2] == _sort_key(b)[:2] and a[0] not in priority and b[0] not in priority:
                return None
        return f"{best_ns}.{bare}"

    def resolve_namespace_default_call(self, ns: str) -> str | None:
        """If *ns* is a registered namespace, default to search/query/run.

        Cheap models (Ling/Qwen) emit ``<tool_call>websearch`` without ``.search``.
        """
        name = (ns or "").strip()
        if not name or "." in name or "__" in name:
            return None
        with self._lock:
            info = self._tools.get(name)
        if not info:
            return None
        module = self._ensure_module(info)
        if module is None:
            return None
        for cand in ("search", "query", "run", "get_tool_help"):
            fn = getattr(module, cand, None)
            if callable(fn):
                return f"{name}.{cand}"
        return None

    def resolve_tool_alias(self, tool_name: str, args: dict[str, Any] | None = None) -> str | None:
        """Map invented names (``shell``, ``grep``, ``system.shell``) to a real tool."""
        raw = (tool_name or "").strip()
        if not raw or raw.startswith("mcp__"):
            return None
        keys = [raw]
        if "." not in raw and "__" in raw:
            ns, fn = raw.split("__", 1)
            keys.append(f"{ns}.{fn}")
        if " " in raw and "." not in raw and "__" not in raw:
            parts = raw.split()
            if len(parts) == 2:
                keys.append(f"{parts[0]}.{parts[1]}")
                keys.append(f"{parts[0]}_{parts[1]}")
                keys.append("".join(parts))
        hit = None
        for key in keys:
            hit = _TOOL_NAME_ALIASES.get(key) or _TOOL_NAME_ALIASES.get(key.lower())
            if hit:
                break
        if hit == "websearch.search" and isinstance(args, dict):
            if args.get("pattern") and not args.get("query") and not args.get("queries"):
                return "filesystem.search_files"
        return hit

    async def call(self, tool_name: str, args: str | dict[str, Any]) -> Any:
        """
        Dispatch a tool call

        Args:
            tool_name: full tool name (namespace.function)
            args: parameter dict (new format) or JSON string (legacy format compatibility)
        """
        tc_log = get_tool_call_debug_logger()

        # Compatibility: if a JSON string is passed, parse it automatically
        if isinstance(args, str):
            args_preview = args[:300] if args else ""
            tc_log.info("[registry.call] tool_name=%r, args_json=%s", tool_name, args_preview)
            try:
                args = json.loads(args) if args else {}
            except json.JSONDecodeError:
                tc_log.warning(
                    "[registry.call] Invalid JSON args for tool %r: %s", tool_name, args[:200] if args else ""
                )
                return "Error: Invalid JSON arguments."
        else:
            tc_log.info("[registry.call] tool_name=%r, args_dict=%r", tool_name, args)

        args = args or {}

        # Translate aliases (shell) and bare names (memory_write) before plan-gate.
        if (
            tool_name
            and not tool_name.startswith("mcp__")
            and tool_name
            not in (
                "event_pipeline",
                "help.get_tool_help",
            )
        ):
            resolved_early = self.resolve_tool_alias(tool_name, args if isinstance(args, dict) else None)
            if not resolved_early and "." not in tool_name and "__" not in tool_name:
                resolved_early = self.resolve_bare_tool_name(tool_name)
                if not resolved_early:
                    resolved_early = self.resolve_namespace_default_call(tool_name)
            if resolved_early:
                ns0, fn0 = resolved_early.split(".", 1)
                tc_log.info(
                    "[registry.call] Bare tool name resolved: %r -> %s__%s",
                    tool_name,
                    ns0,
                    fn0,
                )
                tool_name = f"{ns0}__{fn0}"

        # Plan-mode gate (defense-in-depth; schema is also filtered)
        try:
            from opensquad.agent_mode import (
                MODE_PLAN,
                get_current_mode,
                is_tool_blocked_in_plan,
                plan_block_message,
            )

            # Always allow the mode-switch request tool
            canon = tool_name.replace(".", "__") if "." in tool_name and "__" not in tool_name else tool_name
            if get_current_mode() == MODE_PLAN and canon not in (
                "agent_mode__request_switch",
                "agent_mode.request_switch",
            ):
                if is_tool_blocked_in_plan(tool_name, args if isinstance(args, dict) else None):
                    tc_log.warning("[registry.call] Blocked in Plan mode: %s", tool_name)
                    return plan_block_message(tool_name)
        except Exception as e:
            logger.debug("[registry.call] Plan gate skipped: %s", e)

        if tool_name in ("help.get_tool_help", "help__get_tool_help"):
            return self.get_tool_help(args.get("namespace", "") if isinstance(args, dict) else "")

        # Synthetic internal tool — never meant to be called by LLM.
        # Pipeline events are delivered automatically by the runner.
        if tool_name in ("event_pipeline", "system__event_pipeline"):
            return "Note: event_pipeline is an internal mechanism. External events are delivered automatically. No action needed."

        if tool_name.startswith("mcp__") and self._mcp_adapter:
            # Use async MCP call with real asyncio timeout control
            tc_log.debug("[registry.call] Routing to MCP adapter: %r", tool_name)
            with self._lock:
                adapter = self._mcp_adapter
            return await adapter.call_tool_async(tool_name, args)

        # Support both formats: namespace.function (XML) and namespace__function (Native FC).
        if "." in tool_name:
            ns, fn = tool_name.split(".", 1)
        elif "__" in tool_name:
            # Native Function Calling format: namespace__function
            ns, fn = tool_name.split("__", 1)
            tc_log.debug("[registry.call] Converted Native FC format: %s -> %s.%s", tool_name, ns, fn)
        else:
            # Bare name was not resolvable in the early pass (unknown / ambiguous).
            candidates = self._bare_name_index_cached().get(tool_name) or []
            if len(candidates) > 1:
                opts = ", ".join(f"{ns}__{tool_name}" for ns, _ in candidates)
                tc_log.warning(
                    "[registry.call] Ambiguous bare tool name %r. Candidates: %s",
                    tool_name,
                    opts,
                )
                return f"Error: Ambiguous tool name {tool_name}. Use one of: {opts}"
            tc_log.warning(
                "[registry.call] INVALID FORMAT: tool_name=%r has neither '.' nor '__'. Registered namespaces: %s",
                tool_name,
                list(self._tools.keys()),
            )
            return f"Error: Invalid format {tool_name}"

        with self._lock:
            if ns not in self._tools:
                tc_log.warning("[registry.call] Namespace %r not found. Available: %s", ns, list(self._tools.keys()))
                return f"Error: Namespace {ns} not found"

            module_info = self._tools[ns]

        module = self._ensure_module(module_info)
        if module is None:
            return f"Error: Module for namespace {ns} failed to load"

        func = getattr(module, fn, None)
        if not func:
            tc_log.warning("[registry.call] Function %r not found in namespace %r", fn, ns)
            return f"Error: Function {fn} not found"

        args = _apply_arg_aliases(func, args if isinstance(args, dict) else {})
        args = _filter_call_args(func, args if isinstance(args, dict) else {})

        try:
            import asyncio
            import functools
            from typing import get_args, get_origin

            # Parameter type conversion (XML format compatibility)
            # Read function type annotations, auto-convert strings to target types
            try:
                hints = _cached_type_hints(func)  # PERF-13: cached (was get_type_hints)
                converted_args = {}
                for key, value in args.items():
                    if key in hints:
                        expected_type = hints[key]
                        origin = get_origin(expected_type)

                        # 1. If List[str] expected and a string is passed, auto-split
                        if origin is list:
                            type_args = get_args(expected_type)
                            if type_args and type_args[0] is str and isinstance(value, str):
                                # Separator priority: semicolon > comma
                                # This handles cases where content itself contains commas
                                if ";" in value:
                                    # Use semicolon separator (content may contain commas)
                                    converted_args[key] = [s.strip() for s in value.split(";") if s.strip()]
                                    tc_log.debug(
                                        "[registry.call] Auto-convert %r: str -> List[str] (semicolon, %d items)",
                                        key,
                                        len(converted_args[key]),
                                    )
                                else:
                                    # Use comma separator (normal case)
                                    converted_args[key] = [s.strip() for s in value.split(",") if s.strip()]
                                    tc_log.debug(
                                        "[registry.call] Auto-convert %r: str -> List[str] (comma, %d items)",
                                        key,
                                        len(converted_args[key]),
                                    )
                            else:
                                converted_args[key] = value

                        # 2. If int expected and a string is passed, auto-convert to integer
                        elif expected_type is int and isinstance(value, str):
                            try:
                                converted_args[key] = int(value)
                                tc_log.debug(
                                    "[registry.call] Auto-convert %r: str '%s' -> int %d",
                                    key,
                                    value,
                                    converted_args[key],
                                )
                            except ValueError:
                                tc_log.warning(
                                    "[registry.call] Failed to convert %r='%s' to int, using original value", key, value
                                )
                                converted_args[key] = value

                        # 3. If float expected and a string is passed, auto-convert to float
                        elif expected_type is float and isinstance(value, str):
                            try:
                                converted_args[key] = float(value)
                                tc_log.debug(
                                    "[registry.call] Auto-convert %r: str '%s' -> float %f",
                                    key,
                                    value,
                                    converted_args[key],
                                )
                            except ValueError:
                                tc_log.warning(
                                    "[registry.call] Failed to convert %r='%s' to float, using original value",
                                    key,
                                    value,
                                )
                                converted_args[key] = value

                        # 4. If bool expected and a string is passed, auto-convert to bool
                        elif expected_type is bool and isinstance(value, str):
                            # Support multiple boolean representations
                            if value.lower() in ("true", "1", "yes", "on"):
                                converted_args[key] = True
                                tc_log.debug("[registry.call] Auto-convert %r: str '%s' -> bool True", key, value)
                            elif value.lower() in ("false", "0", "no", "off", ""):
                                converted_args[key] = False
                                tc_log.debug("[registry.call] Auto-convert %r: str '%s' -> bool False", key, value)
                            else:
                                tc_log.warning(
                                    "[registry.call] Ambiguous bool value %r='%s', defaulting to True", key, value
                                )
                                converted_args[key] = True  # Non-empty string defaults to True

                        else:
                            converted_args[key] = value
                    else:
                        converted_args[key] = value
                args = converted_args
            except Exception as type_conv_err:
                tc_log.warning(
                    "[registry.call] Type conversion failed for %s.%s: %s (using original args)", ns, fn, type_conv_err
                )

            if asyncio.iscoroutinefunction(func):
                result = await func(**args)
            else:
                # Synchronous tools must be run in a thread pool to avoid blocking the event loop
                # (some tools internally use time.sleep / subprocess.run and other blocking calls;
                #  running them directly on the event loop thread causes WebSocket heartbeat timeouts)
                loop = asyncio.get_event_loop()
                ctx = contextvars.copy_context()
                partial_fn = functools.partial(func, **args)
                result = await loop.run_in_executor(None, ctx.run, partial_fn)
            tc_log.debug("[registry.call] OK: %s.%s -> result_len=%d", ns, fn, len(str(result)))
            return result
        except Exception as e:
            tc_log.warning("[registry.call] Exception in %s.%s: %s", ns, fn, e)
            return f"Error: {e!s}"

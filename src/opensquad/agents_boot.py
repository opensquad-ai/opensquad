"""
agents/boot.py - Generic Agent Launcher (config-driven)

Usage:
    python agents/boot.py --agent-dir agents/ultimate/
    python agents/boot.py --agent-dir agents/coder/

Three customizable parts of an Agent:
    1. context.py  -- Lifecycle hooks (init initialization + before_input dynamic injection)
    2. config.json -- Model config (api_key, model, base_url) + connection config
    3. tools config -- Tool imports and registration (config.json tools field + custom registration in init)

Each boot.py process = one independent Agent (independent global state).
"""

import argparse
import asyncio
import importlib
import importlib.util
import json
import logging
import os
import sys
import time
import warnings
from typing import Any

# Suppress noisy warnings globally
warnings.filterwarnings("ignore", category=ResourceWarning)
warnings.filterwarnings("ignore", message="The executor did not finishing joining")
if sys.platform == "win32":
    # Silence asyncio logs which often report "closed pipe" errors on exit
    logging.getLogger("asyncio").setLevel(logging.CRITICAL)

# -- Global anyio patch (Python 3.12+) --
# DISABLED: the patch in anyio_patches.py breaks anyio.connect_tcp() used by
# httpx for ALL LLM API calls (CancelledError leaks out of connect_tcp's
# move_on_after scope). The patch was meant to fix a leak of
# _num_cancels_requested on timeout, but it caused a much more severe bug:
# every chat() call fails immediately with CancelledError, the runner task
# is interrupted and restarted with initial_query=None, silently dropping
# every user message. The runner now has its own CancelledError safety net
# at the chat() call site (runner.py) — that handles the timeout-leak case
# without breaking normal network calls.
# See: anyio_patches.py for the original rationale (kept for reference).
# try:
#     from opensquad.anyio_patches import apply as _apply_anyio_patches
#
#     _apply_anyio_patches()
# except Exception:
#     pass  # Not fatal if patch fails — runner has its own safety net

# Project root (one level up from this file)
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

# -- Workspace initialization (must come before any syscfg-related code) --
# Load the user's last selected workspace and set it in syscfg so that all
# subsequent paths (including api_process cwd) point to the correct workspace
try:
    from opensquad.system_config import syscfg as _syscfg_early
    from opensquad.workspace_utils import load_last_workspace as _load_last_ws

    # Prefer explicit env from the launcher (authoritative for this process).
    _ws_env = os.environ.get("OPENSQUAD_WORKSPACE", "").strip() or os.environ.get("OPENSQUAD_USER_DATA", "").strip()
    if _ws_env and os.path.isdir(_ws_env):
        _syscfg_early.set_workspace(_ws_env)
        print(f"[Boot] Workspace (from env): {_ws_env}")
    else:
        _last_ws = _load_last_ws()
        if _last_ws and os.path.exists(_last_ws):
            _syscfg_early.set_workspace(_last_ws)
            print(f"[Boot] Workspace: {_last_ws}")
        else:
            print(f"[Boot] Workspace: {_syscfg_early.get_workspace()} (default)")
except Exception as _ws_err:
    print(f"[Boot] Warning: failed to load last workspace: {_ws_err}")

import contextlib

from opensquad import ToolRegistry, bus
from opensquad._context import AgentContext, set_current_context
from opensquad.agent_boot_phases import AgentBootPhases
from opensquad.event_pipeline import event_pipeline
from opensquad.input_hub import input_hub
from opensquad.log_setup import setup_logging as _setup_logging
from opensquad.message_queue import message_queue
from opensquad.message_router import message_router
from opensquad.sleep_controller import sleep_controller
from opensquad.system_config import syscfg
from opensquad.xml_parser import StreamingTagParser

logger = logging.getLogger(__name__)

# References to long-lived background tasks that must not be GC'd (MCP init
# runs fully in the background since the chat-ready rework).
_background_mcp_tasks: list[asyncio.Task] = []


# ---------------------------------------------------------------------------
# Model card hot-reload helpers (used by Runner for dynamic model switching)
# ---------------------------------------------------------------------------


def resolve_provider(model_cfg: dict) -> str:
    """Normalise the API protocol string from a model config dict.

    Applies the same smart auto-detection rules used at boot time:
    if api_protocol is generic `openai` / `openai_compat` but the model name
    contains `claude` or `gemini`, auto-switch the protocol to claude/google.
    """
    provider = model_cfg.get("api_protocol", "openai")
    model_name = model_cfg.get("model_name", "").lower()
    if provider in ("openai", "openai_compat") and ("claude" in model_name or "anthropic" in model_name):
        return "claude"
    if provider in ("openai", "openai_compat") and "gemini" in model_name:
        return "google"
    return provider


def create_chat_api_from_config(model_cfg: dict, system_prompt: str, stream_parser=None):
    """Factory: create the correct ChatAPI/ClaudeAPI/GoogleAPI from *model_cfg*.

    Used by Runner's hot-reload path when the provider class changes (e.g.
    switching from an OpenAI-compatible card to a Claude card).  The returned
    instance has an empty conversation history -- the caller is responsible for
    transferring `req` / state from the old instance.
    """
    provider = resolve_provider(model_cfg)
    is_image = model_cfg.get("is_image", False)
    is_video = model_cfg.get("is_video", False)
    if stream_parser is None:
        stream_parser = StreamingTagParser({})

    if provider in ("claude", "anthropic"):
        from opensquad.claude_api import ClaudeAPI

        return ClaudeAPI(
            api_key=model_cfg.get("api_key", ""),
            base_url=model_cfg.get("base_url", ""),
            model=model_cfg.get("model_name", ""),
            prompt=system_prompt,
            stream_parser=stream_parser,
            token_max=model_cfg.get("token_max", 100000),
            temperature=model_cfg.get("temperature", 0.3),
            is_img_model=is_image,
            is_audio_model=model_cfg.get("is_audio_model", False),
            is_video_model=is_video,
            use_file_api=model_cfg.get("use_file_api", False),
            file_api_size_threshold=model_cfg.get("file_api_size_threshold", 4 * 1024 * 1024),
            max_video_frames=min(model_cfg.get("max_video_frames", 8), 20),
            top_k=model_cfg.get("top_k", 0),
            is_think=model_cfg.get("is_think", False),
            thinking_budget_tokens=model_cfg.get("thinking_budget_tokens", 10000),
            reasoning_effort=model_cfg.get("reasoning_effort", "high"),
        )
    elif provider in ("google", "gemini"):
        from opensquad.google_api import GoogleAPI

        return GoogleAPI(
            api_key=model_cfg.get("api_key", ""),
            base_url=model_cfg.get("base_url", ""),
            model=model_cfg.get("model_name", ""),
            prompt=system_prompt,
            stream_parser=stream_parser,
            token_max=model_cfg.get("token_max", 1000000),
            temperature=model_cfg.get("temperature", 0.3),
            is_img_model=is_image,
            is_audio_model=model_cfg.get("is_audio_model", False),
            is_video_model=is_video,
            use_file_api=model_cfg.get("use_file_api", False),
            file_api_size_threshold=model_cfg.get("file_api_size_threshold", 4 * 1024 * 1024),
            is_image_output=model_cfg.get("is_image_output", False),
            top_k=model_cfg.get("top_k", 0),
        )
    else:
        from opensquad.chat_api import ChatAPI

        chat_cls = ChatAPI
        if provider in ("openai_responses", "responses"):
            from opensquad.responses_api import ResponsesAPI

            chat_cls = ResponsesAPI

        return chat_cls(
            api_key=model_cfg.get("api_key", ""),
            base_url=model_cfg.get("base_url", ""),
            model=model_cfg.get("model_name", ""),
            prompt=system_prompt,
            stream_parser=stream_parser,
            token_max=model_cfg.get("token_max", 100000),
            temperature=model_cfg.get("temperature", 0.3),
            is_img_model=is_image,
            is_audio_model=model_cfg.get("is_audio_model", False),
            is_video_model=is_video,
            use_file_api=model_cfg.get("use_file_api", False),
            file_api_size_threshold=model_cfg.get("file_api_size_threshold", 4 * 1024 * 1024),
            is_audio_output=model_cfg.get("is_audio_output", False),
            audio_output_voice=model_cfg.get("audio_output_voice", "alloy"),
            frequency_penalty=model_cfg.get("frequency_penalty", 0.0),
            presence_penalty=model_cfg.get("presence_penalty", 0.0),
            enable_repetition_check=model_cfg.get("enable_repetition_check", False),
            is_think=model_cfg.get("is_think", False),
            reasoning_effort=model_cfg.get("reasoning_effort", "high"),
            is_image_output=model_cfg.get("is_image_output", False),
            image_size=model_cfg.get("image_size"),
            image_steps=model_cfg.get("image_steps"),
            image_cfg_scale=model_cfg.get("image_cfg_scale"),
        )


# ---------------------------------------------------------------------------
# Agent template auto-copy mechanism
# ---------------------------------------------------------------------------
def ensure_agent_in_workspace(agent_name: str) -> str:
    """
    Ensure the agent exists in the workspace. If not, automatically copy the template
    from the installation directory.

    Args:
        agent_name: Agent name (e.g. "ultimate")

    Returns:
        Full path to the agent in the workspace

    Raises:
        FileNotFoundError: If the agent also does not exist in the installation directory
    """
    import shutil

    # Workspace agent path
    workspace_agent_dir = syscfg.workspace_agents_dir(agent_name)

    # If it already exists, return directly
    if os.path.exists(workspace_agent_dir):
        logger.info(f"[Boot] Agent '{agent_name}' found in workspace: {workspace_agent_dir}")
        return workspace_agent_dir

    # Not found, try to copy from the installation directory
    _builtin_root = syscfg.get_builtin_root()
    if _builtin_root is None:
        _builtin_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    builtin_agent_dir = os.path.join(_builtin_root, "agents", agent_name)

    if not os.path.exists(builtin_agent_dir):
        raise FileNotFoundError(
            f"Agent '{agent_name}' not found in workspace or installation directory.\n"
            f"  Workspace: {workspace_agent_dir}\n"
            f"  Builtin: {builtin_agent_dir}"
        )

    logger.info(f"[Boot] Agent '{agent_name}' not found in workspace. Copying from installation directory...")
    logger.info(f"  Source: {builtin_agent_dir}")
    logger.info(f"  Target: {workspace_agent_dir}")

    try:
        # Ensure parent directory exists
        os.makedirs(os.path.dirname(workspace_agent_dir), exist_ok=True)

        # Copy the entire agent directory
        shutil.copytree(builtin_agent_dir, workspace_agent_dir)

        logger.info(f"[Boot] Agent '{agent_name}' successfully copied to workspace")
        return workspace_agent_dir

    except Exception as e:
        logger.error(f"[Boot] Failed to copy agent '{agent_name}' to workspace: {e}")
        raise


# ---------------------------------------------------------------------------
# Tool module mapping: config.json tools string -> actual module path
# ---------------------------------------------------------------------------
TOOL_MODULES = {
    # --- Core framework tools (remain built-in for now) ---
    "system": "opensquad.tools.system",
    "ctx": "opensquad.tools.context_manager",
    "notes": "opensquad.tools.notes",
    "filesystem": "opensquad.tools.filesystem",
    "im": "opensquad.tools.im",
    "agent_setup": "opensquad.tools.agent_setup",
    "long_memory": "opensquad.tools.long_memory",
    "collaboration": "opensquad.tools.collaboration",
    "window_card": "opensquad.tools.window_card",
    "invite": "opensquad.tools.invite",
    "browser": "opensquad.tools.browser",
    "delegate_task": "opensquad.tools.delegate",
    "workspace": "opensquad.tools.workspace",
    "task_watch": "opensquad.tools.task_watch",
    "scheduled_tasks": "opensquad.tools.scheduled_tasks",
    "agent_mode": "opensquad.tools.agent_mode_tools",
    "choice_tools": "opensquad.tools.choice_tools",
    "followup_tools": "opensquad.tools.followup_tools",
    "goal": "opensquad.tools.goal_tools",
    # --- Plugin-owned tools: resolved via PluginManager, not direct import here ---
    # websearch        -> plugins/websearch/
    # vision           -> plugins/vision/
    # sequential_think -> plugins/sequential_think/
    # media            -> plugins/media/
    # whisper_transcribe -> plugins/whisper/
    # mcp_query        -> plugins/mcp_query/
    # feishu_send      -> plugins/feishu/          (Phase 1)
    # telegram_send    -> plugins/telegram/        (Phase 1)
}

# Core-level tools get detailed docs in prompts; extended-level get summary only
CORE_TOOLS = {
    "system",
    "filesystem",
    "im",
    "long_memory",
    "collaboration",
    "agent_mode",
    "choice_tools",
    "followup_tools",
    "goal",
}

# Mandatory tools: automatically injected into every agent regardless of config.json tools list.
# These are the built-in core tools shown in the UI as "系统内置".
MANDATORY_TOOLS = {
    "system",
    "ctx",
    "notes",
    "filesystem",
    "agent_setup",
    "im",
    "collaboration",
    # Cross-machine join. Mandatory on purpose: it is the same communication
    # surface as `im`, and gating it behind config.json's tools list meant every
    # agent that existed before it was added never saw pair_with_node /
    # join_by_invite — the skill loaded, the tools it told the agent to call did
    # not (see tests/test_invite.py).
    "invite",
    # The built-in browser, for the same reason: the tools drive a page the user can watch in
    # the panel, and an agent that cannot see them would fall back to its own headless browser
    # (or to nothing).
    "browser",
    "delegate_task",
    "workspace",
    "task_watch",
    "scheduled_tasks",
    "agent_mode",
    "choice_tools",
    "followup_tools",
    "goal",
}

BOOT_PHASES = AgentBootPhases(
    tool_modules=TOOL_MODULES,
    mandatory_tools=MANDATORY_TOOLS,
    core_tools=CORE_TOOLS,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
# Apply rotating file handler via unified log_setup
_setup_logging(logging.getLogger(), "agent_run.log")
# Suppress httpx verbose HTTP request logging (noisy proxy calls)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


# ===================================================================
# Part 1: context.py -- Lifecycle hooks
# ===================================================================


def load_context_module(agent_dir: str):
    """
    Load the context.py module from the agent directory (optional).

    context.py can define two functions:
        init(agent_context)           -- Called once at startup for custom initialization
        before_input(agent_context)   -- Called before each LLM call; returns a dict of dynamic variables

    Returns the loaded module, or None if it does not exist.
    """
    context_path = os.path.join(agent_dir, "context.py")
    if not os.path.exists(context_path):
        return None

    try:
        spec = importlib.util.spec_from_file_location("agent_context_module", context_path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    except Exception as e:
        logging.error(f"[Boot] Failed to load context.py: {e}")
        return None


# ===================================================================
# Part 2: config.json -- Config loading and prompt building
# ===================================================================


def load_config(agent_dir: str) -> dict:
    """Load config.json from the agent directory (supports BOM) and validate schema."""
    config_path = os.path.join(agent_dir, "config.json")
    if not os.path.exists(config_path):
        raise FileNotFoundError(f"Config not found: {config_path}")
    with open(config_path, encoding="utf-8-sig") as f:
        raw = json.load(f)

    from opensquad.agent_config_schema import apply_config_defaults

    apply_config_defaults(raw)

    # Config Validation: validate config.json schema at boot time
    from opensquad.config_schema import ConfigValidationError, validate_agent_config

    try:
        validated = validate_agent_config(raw)
    except ConfigValidationError:
        raise

    # Inherit api_key from model card when config has _card reference but empty api_key.
    # This ensures users who configure their key in the model card (via UI or file edit)
    # don't need to also manually set it in every agent's config.json.
    model = validated.get("model", {})
    card_name = model.get("_card", "")
    api_key = model.get("api_key", "")
    if card_name and not api_key:
        try:
            from opensquad.model_switch import resolve_card

            card = resolve_card(card_name)
            card_api_key = card.get("api_key", "").strip()
            if card_api_key:
                validated["model"]["api_key"] = card_api_key
                logger.info(
                    "[Boot] Inherited api_key from model card '%s' for agent '%s'",
                    card_name,
                    validated.get("agent_name", "?"),
                )
        except Exception as exc:
            logger.debug(
                "[Boot] Could not resolve model card '%s' to inherit api_key: %s",
                card_name,
                exc,
            )

    return validated


def _resolve_tool_format(config: dict) -> str:
    """
    Return the tool call format based on config.model.tool_call_mode and model capabilities.

    Returns:
        "fc"  -- Use Native Function Calling (corresponds to *_fc.md template)
        "xml" -- Use XML tool calls (corresponds to *_xml.md template)
    """
    model_cfg = config.get("model", {})
    mode = model_cfg.get("tool_call_mode", "native")
    if mode == "native":
        return "fc"
    elif mode == "xml":
        return "xml"
    else:  # auto -- query model capabilities database
        declared_fc = model_cfg.get("supports_function_calling")
        if declared_fc is not None:
            return "fc" if bool(declared_fc) else "xml"
        from opensquad.model_capabilities import get_model_capability

        provider = model_cfg.get("api_protocol", "openai_compat")
        model_name = model_cfg.get("model_name", "")
        cap = get_model_capability(model_name, provider)
        # Default to function calling (fc) when model is not in DB — most modern models support it
        if not cap:
            return "fc"
        return "fc" if cap.supports_function_calling else "xml"


def build_system_prompt(config: dict, agent_dir: str) -> str:
    """
    Build the system prompt:
    1. Read base.md (general engine rules)
    2. Read role.md (role card)
    3. Inject role.md content into the {{EXPERT_ROLE_CARD}} placeholder
    4. Collaboration protocol is injected per-turn via {{TEAM_COLLAB_CARDS}}
       in context_base.py (not here).
    """
    prompt_cfg = config.get("prompt", {})
    model_cfg = config.get("model", {})
    is_think = model_cfg.get("is_think", False)

    _builtin_root = syscfg.get_builtin_root()
    if _builtin_root is None:
        _builtin_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    elif os.path.basename(_builtin_root).lower() == "opensquad":
        _builtin_root = os.path.dirname(_builtin_root)

    prompt_root = os.path.join(_builtin_root, "src", "opensquad", "prompts")
    legacy_prompt_root = os.path.join(_builtin_root, "src", "prompts")
    older_legacy_prompt_root = os.path.join(_builtin_root, "prompts")
    frozen_prompt_root = os.path.join(_builtin_root, "opensquad", "prompts")
    if not os.path.isdir(prompt_root):
        if os.path.isdir(frozen_prompt_root):
            prompt_root = frozen_prompt_root
        elif os.path.isdir(legacy_prompt_root):
            prompt_root = legacy_prompt_root
        elif os.path.isdir(older_legacy_prompt_root):
            prompt_root = older_legacy_prompt_root
    # Keep explicit templates and older installed bundles compatible.
    base_rel = prompt_cfg.get("base")
    prefix = "base" if is_think else "thought"
    compact_path = os.path.join(prompt_root, "compact.md")
    if base_rel:
        base_path = os.path.join(_builtin_root, base_rel)
    elif prompt_cfg.get("compact", True) and os.path.isfile(compact_path):
        base_path = compact_path
    else:
        base_path = os.path.join(prompt_root, f"{prefix}_{_resolve_tool_format(config)}.md")

    logger.info(f"[Boot] is_think={is_think}, base prompt: {base_path}")
    if not os.path.exists(base_path):
        raise FileNotFoundError(f"Base prompt not found: {base_path}")
    from opensquad.prompt_includes import read_prompt_with_includes

    # Includes resolve relative to the directory containing the entry template
    # (src/prompts/ or the bundled prompts/ root).
    base_prompt = read_prompt_with_includes(base_path, os.path.dirname(base_path))

    if base_path == compact_path:

        def part(name: str) -> str:
            return read_prompt_with_includes(os.path.join(prompt_root, "parts", name), prompt_root)

        base_prompt = base_prompt.replace("{{INITIATIVE_RULES}}", part(f"mode_{prefix}_2.11_initiative_boundaries.md"))
        base_prompt = base_prompt.replace(
            "{{AUTH_RULES}}", part(f"mode_{prefix}_2.18_high-risk_operation_authorization.md")
        )
        xml = _resolve_tool_format(config) == "xml"
        base_prompt = base_prompt.replace("{{CALL_RULES}}", part("tool_xml_2.1_tool_call_format.md") if xml else "")
        if not prompt_cfg.get("select_tools", True):
            base_prompt = base_prompt.replace("{{TASK_TOOLS}}", "{{TOOL_DESCRIPTIONS}}" if xml else "")

    # role.md path (relative to agent directory)
    role_file = prompt_cfg.get("role", "role.md")
    role_path = os.path.join(agent_dir, role_file)
    role_content = ""
    if os.path.exists(role_path):
        with open(role_path, encoding="utf-8") as f:
            role_content = f.read()

    # Inject role card
    system_prompt = base_prompt.replace("{{EXPERT_ROLE_CARD}}", role_content)

    # Collaboration protocol is injected per-turn via {{TEAM_COLLAB_CARDS}} by
    # context_base.py; nothing to do here at boot time.

    # Inject MCP usage guide (full examples are per-turn when servers exist)
    mcp_cfg = config.get("mcp", {})
    if mcp_cfg.get("enabled", True):
        system_prompt = system_prompt.replace("{{MCP_GUIDE}}", "")
        logger.info("[Boot] MCP enabled (usage guide loaded on demand)")
    else:
        system_prompt = system_prompt.replace("{{MCP_GUIDE}}", "(MCP service is not enabled.)")
        system_prompt = system_prompt.replace("{{MCP_CURRENT_STATE}}", "(MCP service is not enabled.)")

    # Realtime / mouthpiece voice: rules once in system prompt; user turns only carry <realtime_voice>.
    voice_cfg = config.get("voice") or {}
    if isinstance(voice_cfg, dict) and (
        any(voice_cfg.get(k) for k in ("asr_card", "tts_card", "realtime_card"))
        or (
            voice_cfg.get("base_url")
            and voice_cfg.get("api_key")
            and any(voice_cfg.get(k) for k in ("asr_model", "tts_model", "realtime_model"))
        )
    ):
        system_prompt = system_prompt.rstrip() + "\n\n" + _VOICE_REALTIME_PROMPT_SECTION
        logger.info("[Boot] Realtime voice prompt section injected")

    return system_prompt


_VOICE_REALTIME_PROMPT_SECTION = """## Realtime voice mode

When a user message is wrapped in `<realtime_voice id="...">...</realtime_voice>` (or `<realtime_voice>...</realtime_voice>`), it is a live voice utterance from the Agent Web voice UI. Your reply will be spoken aloud by TTS.

Rules for these turns:
1. Answer normally: use tools if needed, reply in the user's language, keep it speakable and reasonably concise.
2. Plain speech only: no emoji, emoticons, markdown, or decorative symbols (no *, **, #, backticks, _, ~, |, decorative brackets, ★, •, →, etc.). TTS would read them aloud. Use plain sentences and commas/periods only.
3. If you deliberately choose not to speak this turn, reply with ONLY `[VOICE_NO_REPLY]` and nothing else.
4. Do not mention the realtime_voice tag, VoiceAsk, or mouthpiece in a normal answer.
"""


# ===================================================================
# Part 3: Tool registration
# ===================================================================


def register_builtin_tools_sync(config: dict, registry: ToolRegistry, agent_dir: str) -> None:
    """
    Synchronous version: register only built-in tool modules from TOOL_MODULES.
    Plugin-owned tools are intentionally excluded here and loaded by plugin_manager.
    Safe to call from a synchronous context (e.g. do_plugin_reload).
    registry.register is idempotent -- already-registered tools are silently overwritten
    with the same module reference, so calling this during hot-reload is safe.
    """
    BOOT_PHASES.register_builtin_tools(config, registry, agent_dir)


async def register_tools(config: dict, registry: ToolRegistry, agent_dir: str) -> ToolRegistry:
    """
    Dynamically import and register tool modules based on the tools list in config.json.
    Two registration methods are supported:
        1. config.json tools field -- declarative (string list mapped to built-in modules)
        2. context.py init()       -- programmatic (call registry.register directly in init)

    MCP initialization is intentionally deferred to a background task in main() so
    Gateway WS registration and the Runner can start without waiting on slow MCP
    servers (e.g. Playwright npx bootstrap).
    """
    BOOT_PHASES.register_builtin_tools(config, registry, agent_dir)
    return registry


async def _initialize_mcp_background(
    config: dict,
    registry: ToolRegistry,
    agent_dir: str,
    agent_logger: logging.Logger,
    runner: Any | None = None,
) -> None:
    """Load MCP tools in the background; hot-reload runner plugin tools when done."""
    try:
        await BOOT_PHASES.initialize_runtime_infrastructure(config, registry, agent_dir)
        agent_logger.info("[Boot] MCP runtime ready (background)")
        if runner is not None and getattr(runner, "_plugin_manager", None):
            pm = runner._plugin_manager
            # reload_plugins() re-registers tools for any newly loaded plugin
            # itself, so a second register_tools_to_agent() here would be a
            # full redundant re-registration of every plugin tool (main boot
            # already registered them in initialize_plugin_runtime).
            pm.reload_plugins(
                registry=runner.tool_registry,
                agent_id=runner._agent_id,
                agent_tool_names=runner._agent_tool_names,
            )
        # Log final tool inventory after MCP + plugin hot-reload completes.
        # This is the definitive list — if a namespace is missing here, the
        # agent will not see that tool at runtime.
        registry.log_inventory(agent_logger)
    except Exception as exc:
        agent_logger.warning(f"[Boot] MCP background init failed: {exc}")


async def _prewarm_chat_api(chat_api: Any, agent_logger: logging.Logger) -> None:
    """Build the LLM client/tokenizer in the background so the first chat is fast."""
    try:
        warmup = getattr(chat_api, "warmup", None)
        if callable(warmup):
            await asyncio.to_thread(warmup)
            agent_logger.info("[Boot] ChatAPI warmup complete")
    except Exception as exc:
        agent_logger.warning(f"[Boot] ChatAPI warmup skipped: {exc}")


async def _prewarm_tokenizer(agent_logger: logging.Logger) -> None:
    """Preload the jieba dictionary in the background (first load costs ~1.3s).

    The tokenizer is used by memory/audio tooling on the first chat turn; loading
    it during boot (which runs before the user usually sends a message) removes
    that latency from the first-round reply. Runs in a thread so the CPU-bound
    dictionary build never blocks the event loop.
    """
    try:
        await asyncio.to_thread(_init_jieba_sync)
        agent_logger.info("[Boot] jieba tokenizer prewarmed")
    except Exception as exc:
        agent_logger.debug(f"[Boot] jieba prewarm skipped: {exc}")


def _init_jieba_sync() -> None:
    import jieba

    jieba.initialize()  # builds the prefix dict (~1.3s first time, cached after)


async def _prewarm_tool_schema(tool_registry: Any, agent_logger: logging.Logger) -> None:
    """Pre-generate OpenAI tool schemas + prompt descriptions in the background.

    The first turn would otherwise pay a one-time 1-3s cost importing the lazy
    built-in tool modules and building the schema. Warming the caches right
    after agent_ready moves that cost out of the first-round TTFT critical
    path. Runs in a thread so the GIL-bound imports never block the event loop.
    """
    try:
        await asyncio.to_thread(tool_registry.generate_openai_tools, "high")
        await asyncio.to_thread(tool_registry.generate_tool_descriptions)
        agent_logger.info("[Boot] Tool schema prewarmed")
    except Exception as exc:
        agent_logger.warning(f"[Boot] Tool schema prewarm skipped: {exc}")


async def _initialize_extension_runtime_background(
    config: dict,
    agent_dir: str,
    data_dir: str,
    tool_registry: ToolRegistry,
    early_runner: Any,
    agent_name: str,
    agent_logger: logging.Logger,
    boot_main_t0: float,
    agent_id: str,
    agent_context: Any,
) -> None:
    """Load plugins/skills/memory/context after the chat entrypoint is live."""
    try:
        # Plugin loading: import/scan/manifest IO runs on a worker thread;
        # on_load + registration stay on the event loop (plugins call
        # asyncio.get_running_loop() inside on_load). The earlier coarse
        # asyncio.to_thread of the WHOLE phase was reverted for that reason.
        plugin_runtime = await BOOT_PHASES.initialize_plugin_runtime(
            config=config,
            agent_dir=agent_dir,
            project_root=syscfg.get_workspace(),
            data_dir=data_dir,
            tool_registry=tool_registry,
            early_runner=early_runner,
            agent_name=agent_name,
            agent_logger=agent_logger,
            boot_main_t0=boot_main_t0,
        )
        if agent_context is not None:
            agent_context.plugin_manager = plugin_runtime.plugin_manager
            agent_context.memory_manager = plugin_runtime.memory_manager
        context_runtime = await BOOT_PHASES.initialize_context_runtime(
            config=config,
            agent_dir=agent_dir,
            agent_id=agent_id,
            agent_name=agent_name,
            chat_api=early_runner.chat_api,
            tool_registry=tool_registry,
            input_hub=input_hub,
            project_root=syscfg.get_workspace(),
            memory_manager=plugin_runtime.memory_manager,
            load_context_module=load_context_module,
            agent_logger=agent_logger,
        )
        BOOT_PHASES.finalize_runner_runtime(
            early_runner=early_runner,
            hooks=context_runtime.hooks,
            memory_manager=plugin_runtime.memory_manager,
            boot_main_t0=boot_main_t0,
            agent_id=agent_id,
            agent_logger=agent_logger,
        )
        # P0-3: long-memory init (GIL-heavy scipy import) starts AFTER chat-ready
        # so it neither blocks boot nor steals the GIL from plugin loading.
        try:
            BOOT_PHASES.start_long_memory_background(
                config=config,
                data_dir=data_dir,
                project_root=syscfg.get_workspace(),
                agent_name=agent_name,
                agent_logger=agent_logger,
                early_runner=early_runner,
            )
        except Exception as _mem_e:
            agent_logger.warning(f"[Boot] Long-memory background spawn failed: {_mem_e}")
        try:
            from opensquad.model_switch import init as _model_switch_init

            _model_switch_init(early_runner, os.path.join(agent_dir, "config.json"))
        except Exception as _e:
            agent_logger.warning(f"[Boot] model_switch coordinator re-init failed: {_e}")
        agent_logger.info("[Boot] Extension runtime ready (background)")
    except Exception as exc:
        agent_logger.exception("[Boot] Extension runtime init failed: %s", exc)


# ===================================================================
# Connections and routing
# ===================================================================


async def setup_response_router(logger: logging.Logger):
    """
    Response router -- listens to Runner output and prints it to the console.
    Does not auto-forward to group chat (AI must explicitly call im.send_message).
    """

    def on_ai_response(data):
        try:
            content = ""
            content = data.get("data", "") or data.get("content", "") if isinstance(data, dict) else str(data)
            if not content:
                return
            print(f"\n[AI Reply]: {content[:100]}...")
        except Exception as e:
            logger.error(f"[Router] Error: {e}")

    bus.subscribe("to_user", on_ai_response)
    bus.subscribe("to_user_final", on_ai_response)
    bus.subscribe("to_user_end_task", on_ai_response)


# ===================================================================
# Main entry point
# ===================================================================


async def main(agent_dir: str, override_port: int | None = None):
    """
    Main entry point: three-part initialization flow
    1. Load config.json (Part 2)
    2. Register tools (Part 3)
    3. Load context.py and call init (Part 1)
    4. Pass the before_input hook to AgentRunner
    """
    # An agent is the process most likely to be running code older than the working tree — it is
    # started once and then kept alive for days — so it stamps itself too.
    try:
        from opensquad import build_info

        build_info.log_build(logger, what=f"agent {os.path.basename(os.path.normpath(agent_dir))}")
    except Exception:  # noqa: BLE001 - a stamp must never stop an agent from booting
        pass

    # If the path is relative and contains no path separator, it may be an agent name
    # e.g.: --agent-dir ultimate  or  --agent-dir agents/ultimate
    if not os.path.isabs(agent_dir):
        # Try to extract the agent name
        parts = agent_dir.replace("\\", "/").split("/")
        if "agents" in parts:
            # Path format: agents/ultimate
            agent_name = parts[-1]
        else:
            # Direct name: ultimate
            agent_name = parts[-1] if len(parts) == 1 else parts[-1]

        # Ensure the agent exists in the workspace (auto-copy if not)
        try:
            agent_dir = ensure_agent_in_workspace(agent_name)
        except FileNotFoundError:
            # If auto-copy fails, fall back to the provided path
            logger.warning(f"[Boot] Could not auto-copy agent, using provided path: {agent_dir}")
            agent_dir = os.path.abspath(agent_dir)
    else:
        agent_dir = os.path.abspath(agent_dir)

    # 0. Configure independent log file for each agent
    # Log path: agents/{agent_name}/data/logs/agent.log
    agent_name = os.path.basename(agent_dir)
    agent_log_dir = os.path.join(agent_dir, "data", "logs")
    os.makedirs(agent_log_dir, exist_ok=True)

    # Reconfigure root logger to write to the agent-specific log directory
    _setup_logging(
        logging.getLogger(),
        "agent.log",  # Every agent uses agent.log
        force=True,
        log_dir=agent_log_dir,  # Specify the agent-specific directory
    )

    boot_main_t0 = time.perf_counter()
    config = load_config(agent_dir)

    agent_id = config.get("agent_id", "unknown")
    agent_name = config.get("agent_name", "Unknown")
    agent_logger = logging.getLogger(f"Agent[{agent_id}]")
    agent_logger.info(f"[BootPerf] boot_main_start=0ms agent_id={agent_id}")

    # Expose config to plugins/tools (ASR/TTS Translate card resolution, etc.)
    try:
        from opensquad import agent_runtime_context as _arc
        from plugins.step_voice import step_voice_tools as _sv_tools

        _arc.set_context(config=config, agent_id_value=agent_id, agent_dir_value=agent_dir)
        _sv_tools.set_agent_config(config)
    except Exception as e:
        agent_logger.debug("[Boot] agent_runtime_context / asr_tts inject skipped: %s", e)

    # Auto-enable ASR/TTS Translate plugin when voice is configured (cards or inline)
    voice_cfg = config.get("voice") or {}
    if isinstance(voice_cfg, dict) and (
        any(voice_cfg.get(k) for k in ("asr_card", "tts_card", "realtime_card"))
        or (
            voice_cfg.get("base_url")
            and voice_cfg.get("api_key")
            and any(voice_cfg.get(k) for k in ("asr_model", "tts_model", "realtime_model"))
        )
    ):
        tools_list = list(config.get("tools") or [])
        changed = False
        if "asr_tts" not in tools_list:
            tools_list.append("asr_tts")
            changed = True
        # Migrate legacy plugin id → generic name
        if "step_voice" in tools_list:
            tools_list = [t for t in tools_list if t != "step_voice"]
            if "asr_tts" not in tools_list:
                tools_list.append("asr_tts")
            changed = True
        if changed:
            config["tools"] = tools_list
            agent_logger.info("[Boot] Auto-enabled asr_tts plugin (voice config present)")

    # ── Phase 1b: Create AgentContext ──
    agent_ctx = AgentContext(
        event_bus=bus,
        input_hub=input_hub,
        message_queue=message_queue,
        state_manager=None,
        session_manager=None,
        sleep_controller=sleep_controller,
        event_pipeline=event_pipeline,
        message_router=message_router,
        agent_id=agent_id,
        agent_name=agent_name,
        config_path=os.path.join(agent_dir, "config.json"),
        agent_dir=agent_dir,
    )
    set_current_context(agent_ctx)

    # Allow overriding port config via command-line argument
    if override_port:
        if "web_server" not in config:
            config["web_server"] = {"enabled": True}
        config["web_server"]["port"] = override_port
        agent_logger.info(f"[Boot] Port overridden by command line: {override_port}")

    # Gateway default config: auto-enable and use default URL if not configured
    gw = config.get("gateway")
    if not isinstance(gw, dict):
        config["gateway"] = {"enabled": True, "url": syscfg.gateway_register_url()}
    else:
        if not gw.get("url"):
            gw["url"] = syscfg.gateway_register_url()
        if "enabled" not in gw:
            gw["enabled"] = True

    agent_logger.info(f"Booting agent: {agent_name} ({agent_id})")

    # 0. Bind the event loop
    bus.set_loop(asyncio.get_running_loop())

    # 0.0.1 Register event loop with task_supervisor (for background monitor)
    from opensquad.task_supervisor import task_supervisor

    task_supervisor.set_event_loop(asyncio.get_running_loop())

    # 0.0.2 Start lightweight health-check HTTP server (P0-2: Launcher probes this for hang detection)
    from opensquad.health_server import start_health_server

    _health_port = start_health_server()
    agent_logger.info(f"[Boot] Health server on port {_health_port}")

    # P0-2: Runtime infrastructure init (InputHub + isolated session/state runtime)
    runtime_artifacts = await BOOT_PHASES.initialize_agent_runtime(
        config=config,
        agent_dir=agent_dir,
        input_hub=input_hub,
        agent_logger=agent_logger,
    )
    data_dir = runtime_artifacts.data_dir

    # P0-2: Write health port to runtime registry so Launcher can discover it quickly
    try:
        import json as _json

        _runtime_dir = syscfg.workspace_metadata_dir("runtime")
        os.makedirs(_runtime_dir, exist_ok=True)
        _registry_file = os.path.join(_runtime_dir, f"agent_{agent_id}.json")
        if os.path.isfile(_registry_file):
            with open(_registry_file, encoding="utf-8") as _f:
                _reg = _json.load(_f)
        else:
            _reg = {}
        _reg["health_port"] = _health_port
        with open(_registry_file, "w", encoding="utf-8") as _f:
            _json.dump(_reg, _f, ensure_ascii=False, indent=2)
        agent_logger.info(f"[Boot] Health port {_health_port} registered")
    except Exception as _e:
        agent_logger.warning(f"[Boot] Failed to register health port: {_e}")

    # 1. Build system prompt (config.json + role.md)
    system_prompt = build_system_prompt(config, agent_dir)

    # 2. Initialize ChatAPI (LLM)
    chat_runtime = BOOT_PHASES.initialize_chat_runtime(
        config=config,
        system_prompt=system_prompt,
        history_dir=runtime_artifacts.history_dir,
        agent_logger=agent_logger,
    )
    chat_api = chat_runtime.chat_api
    agent_ctx.chat_api = chat_api
    provider = chat_runtime.provider
    model_cfg = chat_runtime.model_cfg

    # 3. Start connections ASAP (Web/Bridge/Gateway) to minimize time-to-chat-ready.
    # Heavy tool/plugin/MCP initialization continues in background after chat entrypoint is up.
    await BOOT_PHASES.setup_connections(config, agent_logger, data_dir)
    agent_logger.info(
        f"[BootPerf] phase_ready_chat={int((time.perf_counter() - boot_main_t0) * 1000)}ms agent_id={agent_id}"
    )

    # 4. Register tools (config.json tools field + MCP)
    tool_registry = ToolRegistry()
    agent_ctx.tool_registry = tool_registry
    await register_tools(config, tool_registry, agent_dir)

    # 3.05 Inject runtime config for the built-in `delegate_task` tool.
    disabled_tools = {str(name) for name in config.get("disabled_tools", []) if name}
    if "delegate_task" not in disabled_tools:
        BOOT_PHASES.initialize_delegate_tool(
            provider=provider,
            model_cfg=model_cfg,
            system_prompt=system_prompt,
            tool_registry=tool_registry,
            agent_logger=agent_logger,
        )

    # 3.05 ═══ Start Runner EARLY (before slow plugins) so urgent commands are never lost ═══
    # The GatewayAdapter has already connected by now and messages are arriving via
    # input_hub.  The Runner's main loop is the only consumer of input_hub — if it hasn't
    # started yet, commands like __NEW_SESSION__ pile up in the urgent queue and get lost
    # on agent restart.  We create the Runner with plugin_manager=None and later inject
    # the real one after plugins finish loading (hot-reload will pick up new tools).
    early_runner_artifacts = BOOT_PHASES.start_early_runner(
        chat_api=chat_api,
        tool_registry=tool_registry,
        agent_id=agent_id,
        config=config,
        agent_dir=agent_dir,
        vision_config=chat_runtime.vision_config,
        boot_main_t0=boot_main_t0,
        agent_logger=agent_logger,
        agent_context=agent_ctx,
        session_manager=runtime_artifacts.session_manager,
        state_manager=runtime_artifacts.state_manager,
    )
    _early_runner = early_runner_artifacts.runner
    _runner_task = early_runner_artifacts.runner_task

    # Prewarm the built-in tool schemas IMMEDIATELY (chat-ready is already
    # live): if the user sends the first message before the extension phase
    # finishes, _setup_prompt would otherwise import all lazy tool modules and
    # build schemas on the event loop (1-3s). Plugin schemas are rebuilt after
    # extensions finish (_post_extension prewarms again; the registry cache is
    # invalidated on register, so the second run covers plugin tools).
    asyncio.create_task(_prewarm_tool_schema(tool_registry, agent_logger))

    # Register model-switch ASAP — early runner already consumes WS commands.
    # Waiting until after plugins/MCP used to leave `_runner is None` when boot
    # was cancelled mid-way (UI: switch snaps back to default after ~1s).
    try:
        from opensquad.model_switch import init as _model_switch_init

        _model_switch_init(_early_runner, os.path.join(agent_dir, "config.json"))
        agent_logger.warning(
            "[Boot] model_switch coordinator ready (early) config=%s",
            os.path.join(agent_dir, "config.json"),
        )
    except Exception as _e:
        agent_logger.warning(f"[Boot] model_switch early init failed: {_e}")

    asyncio.create_task(_prewarm_chat_api(chat_api, agent_logger))
    # P2-7: create the extension task FIRST so plugin/skill loading (sync,
    # GIL-bound) runs before the MCP background task's import thread starts —
    # creating MCP first let its ~1s SDK import steal the GIL from plugin
    # loading (plugins 406ms -> 1.5s) and delayed agent registration.
    extension_task = asyncio.create_task(
        _initialize_extension_runtime_background(
            config=config,
            agent_dir=agent_dir,
            data_dir=data_dir,
            tool_registry=tool_registry,
            early_runner=_early_runner,
            agent_name=agent_name,
            agent_logger=agent_logger,
            boot_main_t0=boot_main_t0,
            agent_id=agent_id,
            agent_context=agent_ctx,
        )
    )
    mcp_task = asyncio.create_task(
        _initialize_mcp_background(
            config,
            tool_registry,
            agent_dir,
            agent_logger,
            runner=_early_runner,
        )
    )
    # MCP stays fully in the background: chat-ready must not wait for MCP
    # servers (playwright npx cold start measured ~6.6s). Keep a reference so
    # the task is not GC'd, and log completion/errors instead of awaiting.
    _background_mcp_tasks.append(mcp_task)

    def _on_mcp_done(t: asyncio.Task) -> None:
        if t.cancelled():
            agent_logger.warning("[Boot] MCP background init cancelled")
        elif t.exception():
            agent_logger.warning(f"[Boot] MCP background init failed: {t.exception()}")
        else:
            agent_logger.info("[Boot] MCP background init finished")

    mcp_task.add_done_callback(_on_mcp_done)

    # Ready-stage notifications: chat-ready was already signaled by the runner
    # (agent_ready). Extensions (plugins/skills) and MCP finishing are reported
    # separately so the UI can show "tools loading" instead of silent waiting.
    from opensquad.events import bus as _boot_bus

    def _emit_ready_stage(stage: str) -> None:
        try:
            _boot_bus.emit("agent_ready_stage", {"agent_id": agent_id, "stage": stage})
        except Exception:
            pass

    extension_task.add_done_callback(lambda _t: _emit_ready_stage("extensions_ready"))
    mcp_task.add_done_callback(lambda _t: _emit_ready_stage("full_ready"))

    # 5. Start response router
    await setup_response_router(agent_logger)

    # 5.5 Boot report
    # The agent always says something when it comes up: an unfinished task recorded by the
    # runner is resumed, and with nothing to resume a [BOOT_ONLINE] note asks it to report
    # in. Both are pushed as normal inputs (same channel as [RECOVERY_MODE]) so the user sees
    # the restart happened instead of a silently idle agent — see opensquad/task_recovery.py.
    from opensquad.task_recovery import boot_online

    boot_online(agent_dir, push=input_hub.push, agent_name=agent_name)

    # 6. CLI listener
    async def cli_loop():
        loop = asyncio.get_event_loop()
        while True:
            try:
                text = await loop.run_in_executor(None, input, "")
                if text and text.strip():
                    input_hub.push(text, source="cli")
            except (EOFError, KeyboardInterrupt, asyncio.CancelledError):
                break

    asyncio.create_task(cli_loop())

    # 8. Startup info
    print("\n" + "=" * 50)
    print(f"Agent Started: {agent_name} ({agent_id})")
    print(f"  Type: {config.get('agent_type', 'unknown')}")
    if config.get("web_server", {}).get("enabled"):
        web_port = config["web_server"].get("port", syscfg.port("agent_web_server"))
        print(f"  Web: http://localhost:{web_port}")
    if config.get("gateway", {}).get("enabled"):
        print(f"  Gateway ID: {agent_id}")
    if config.get("group_chat", {}).get("enabled"):
        print("  Group Chat: Enabled")
    print("  Extensions (plugins/skills/memory) loading in background")
    print("=" * 50 + "\n")

    # 9. Extensions finish in the background — the early runner is already live
    # and can process chat while plugins/skills load (now off the event loop).
    # The group-chat bridge, jieba and tool-schema prewarm run AFTER the
    # extension phase completes so "plugins before bridge" ordering is kept
    # without blocking the main coroutine on extension completion.
    async def _post_extension():
        try:
            await extension_task
        except Exception as _ext_e:
            agent_logger.warning(f"[Boot] Extension task failed: {_ext_e}")
        # P0-2: jieba dictionary build is GIL-bound (~1.3s). Starting it only
        # after plugins/skills finish avoids GIL contention with plugin imports;
        # it still completes long before the user's first chat.
        asyncio.create_task(_prewarm_tokenizer(agent_logger))
        asyncio.create_task(_prewarm_tool_schema(tool_registry, agent_logger))
        # Start group-chat bridge after plugin init (MCP runs fully in the
        # background now, so the bridge no longer waits for MCP servers).
        BOOT_PHASES.start_group_chat_bridge(config, agent_logger, data_dir)

    asyncio.create_task(_post_extension())

    await BOOT_PHASES.await_runner_shutdown(
        early_runner=_early_runner,
        runner_task=_runner_task,
        session_manager=runtime_artifacts.session_manager,
    )


def _agent_lock_path(agent_dir: str) -> str:
    return os.path.join(agent_dir, "data", "agents_boot.lock")


def _agent_pid_alive(pid: int) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        import psutil

        return bool(psutil.pid_exists(int(pid)))
    except ImportError:
        pass
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False
    except Exception:
        return False


def _lock_owner_is_this_agent(pid: int, agent_dir: str) -> bool:
    """True only when *pid* is an agents_boot for *this* agent-dir.

    A recycled Windows PID (notepad, leftover python, …) must not block
    auto-start. If we cannot inspect the command line, treat as stale.
    """
    try:
        import psutil

        proc = psutil.Process(int(pid))
        cmd = " ".join(proc.cmdline()).lower()
    except Exception:
        return False
    needle = os.path.normcase(os.path.abspath(agent_dir)).lower()
    if needle and needle in os.path.normcase(cmd):
        return True
    base = os.path.basename(agent_dir).lower()
    looks_boot = "agents_boot" in cmd or "--service agent" in cmd or "--agent-dir" in cmd
    return looks_boot and base in cmd


def _acquire_agent_lock(agent_dir: str) -> bool:
    """Single-instance guard for one agent-dir across Python installs.

    A second launcher from another environment (uv-tools vs anaconda3) can
    spawn a duplicate ``agents_boot`` for the same agent-dir; both then fight
    over the same gateway registration and the UI shows a "重连中" reconnect
    loop. An atomic O_EXCL lockfile keyed on the agent-dir lets only ONE boot
    process proceed; the duplicate exits immediately.
    """
    lock_path = _agent_lock_path(agent_dir)
    try:
        os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    except OSError:
        pass
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
        return True
    except FileExistsError:
        try:
            with open(lock_path, encoding="utf-8") as f:
                owner = int(f.read().strip() or "0")
        except Exception:
            owner = 0
        if owner and _agent_pid_alive(owner) and _lock_owner_is_this_agent(owner, agent_dir):
            print(
                f"[agents_boot] Another agent process (pid {owner}) already boots "
                f"{agent_dir}; exiting (single-instance guard).",
                flush=True,
            )
            return False
        # Stale lock (owner crashed, PID recycled, or not this agent) — take over.
        try:
            os.remove(lock_path)
        except OSError:
            pass
        return _acquire_agent_lock(agent_dir)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Boot an AI agent from config")
    parser.add_argument("--agent-dir", required=True, help="Path to agent directory containing config.json")
    parser.add_argument("--port", type=int, help="Override web server port")
    args = parser.parse_args()

    if not _acquire_agent_lock(args.agent_dir):
        sys.exit(0)

    with contextlib.suppress(KeyboardInterrupt, SystemExit):
        asyncio.run(main(args.agent_dir, override_port=args.port))

    # Best-effort release of the lockfile on normal exit.
    try:
        os.remove(_agent_lock_path(args.agent_dir))
    except OSError:
        pass

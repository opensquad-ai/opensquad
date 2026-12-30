"""ContextBuilder — Extracted from AgentRunner (P1-1).

Responsible for building the system prompt and dynamic context prefix
for each conversation turn. This was previously part of AgentRunner._setup_prompt(),
which was ~200 lines and made the runner class too large.

The stable prompt belongs to the chat API. Runtime state and tool hints belong to the current turn.
"""

import asyncio
import logging
import os
import re
from typing import Any

from opensquad.context_base import inject_standard
from opensquad.prompt_includes import is_scheduled_task_turn, load_prompt_part
from opensquad.prompt_tools import PromptWindow, select_tools, tool_directory, tool_signatures
from opensquad.skill_loader import build_skills_prompt, get_loaded_skills
from opensquad.tool_call_strategy import XMLToolCallStrategy

logger = logging.getLogger(__name__)


# ── Module-level helpers (moved from runner.py) ──


def build_context_prefix(dynamic_parts: dict) -> str:
    """
    Assemble the dynamic variable dict into a system context block prepended to the user message.
    Empty values are skipped automatically to avoid extra blank blocks.
    Fixed order: RUNTIME_STATE -> TASK_STATE -> MEMORY_CONTEXT -> other custom keys
    """
    _ORDER = [
        ("RUNTIME_STATE", "Runtime State"),
        ("TASK_STATE", "Task Plan"),
        ("MEMORY_CONTEXT", "Long-term Memory (Recalled This Round)"),
        ("MCP_CURRENT_STATE", "MCP Service Status"),
    ]
    _known_keys = {k for k, _ in _ORDER}

    sections = []
    for key, label in _ORDER:
        val = dynamic_parts.get(key, "")
        if val and str(val).strip():
            sections.append(f"### {label}\n\n{val}")

    # Append unknown custom keys (from before_input hook)
    for key, val in dynamic_parts.items():
        if key not in _known_keys and val and str(val).strip():
            sections.append(f"### {key}\n\n{val}")

    if not sections:
        return ""

    body = "\n\n---\n\n".join(sections)
    return f"[System Context - Updated Each Round]\n\n{body}\n\n[/System Context]\n\n"


def collect_on_demand_prompt_parts(
    *,
    mode: str = "",
    goal_active: bool = False,
    scheduled_turn: bool = False,
    mcp_connected: bool = False,
) -> dict[str, str]:
    """Load mode/MCP rulebooks only when that mode is actually active.

    Kept out of the cached system prompt so the prefix stays stable across turns.
    """
    parts: dict[str, str] = {}

    def _load(key: str, rel: str) -> None:
        try:
            text = load_prompt_part(rel)
        except Exception as exc:
            logger.debug("[ContextBuilder] skip prompt part %s: %s", rel, exc)
            return
        if text:
            parts[key] = text

    if goal_active:
        _load("GOAL_MODE_RULES", "parts/common_2.20_goal_mode.md")
    if (mode or "").strip().lower() == "plan":
        _load("PLAN_WORKFLOW_RULES", "parts/common_2.21_plan_workflow.md")
    if scheduled_turn:
        _load("SCHEDULED_TASK_RULES", "parts/common_2.22_scheduled_task_mode.md")
    if mcp_connected:
        _load("MCP_USAGE_GUIDE", "parts/common_3.2_mcp_guide_full.md")
    return parts


def build_dynamic_mcp_state(mcp_adapter) -> str:
    """Build dynamic MCP state text reflecting currently available MCP servers and tools."""
    try:
        servers = mcp_adapter.list_servers()
        if not servers:
            return ""

        lines = ["### Active MCP Services", ""]
        for server_name, info in servers.items():
            connected = info.get("connected", False)
            tool_count = info.get("tool_count", 0)
            tools = info.get("tools", [])
            status_mark = "[OK]" if connected else "[FAIL]"
            lines.append(f"**{status_mark} {server_name}**")
            lines.append(f"- Status: {'Connected' if connected else 'Disconnected'}")
            lines.append(f"- Available tools: {tool_count}")
            if tools and len(tools) <= 10:
                lines.append(f"- Tool list: {', '.join(tools)}")
            elif tools:
                lines.append(f"- Tool list: {', '.join(tools[:5])}... ({tool_count} total)")
            lines.append("")
        lines.append("---")
        lines.append("[Tip] To add a new MCP service, call `mcp_query.add_server`")
        return "\n".join(lines)
    except Exception as e:
        logger.error(f"[ContextBuilder] Error building MCP state: {e}")
        return ""


# ── ContextBuilder class ──


class ContextBuilder:
    """Builds system prompt and dynamic context for each turn.

    A session keeps one immutable system prompt until context compression.
    """

    _REPETITION_REMINDER = (
        "\n\n[STRICT OPERATIONAL RULES]\n"
        "Do NOT repeat previous sentences or conversational filler. Respect the current mode. "
        "Only when execution is permitted, use system.start_job for background work and "
        "pass a short description to run_session_job and start_job."
    )

    def __init__(
        self,
        chat_api,
        tool_call_strategy,
        task_manager,
        plugin_manager=None,
        hooks: dict | None = None,
        memory_manager=None,
        config_path: str = "",
    ):
        self.chat_api = chat_api
        self.tool_call_strategy = tool_call_strategy
        self.task_manager = task_manager
        self.plugin_manager = plugin_manager
        self.hooks = hooks or {}
        self.memory_manager = memory_manager
        self.config_path = config_path

        # Prompt snapshot / cache state (moved from AgentRunner)
        # Parallel sessions are independent: keep these per-session instead of
        # letting one pane's prompt snapshot suppress another pane's first emit.
        self._has_prompt_snapshot_by_sid: set[str] = set()

    def _state_sid(self, chat_api=None) -> str:
        """Best-effort session id for per-session prompt cache state."""
        api = chat_api if chat_api is not None else self.chat_api
        try:
            provider = getattr(api, "_sid_provider", None)
            if provider:
                return str(provider() or "").strip()
        except Exception:
            pass
        return ""

    async def build(
        self,
        last_user_input: str,
        current_input_source: str,
        current_turn: int,
        current_round: int,
        *,
        chat_api=None,
        current_channel: str = "",
    ) -> tuple[str, str, dict[str, Any], bool]:
        """Build the system prompt and dynamic context for this turn.

        Returns:
            system_prompt: The final system prompt string
            dynamic_prefix: The dynamic context prefix to prepend to user message
            llm_params: Dict with "tools" and "tool_choice" for the LLM call
            is_changed: Whether the system prompt changed vs previous turn
        """
        api = chat_api if chat_api is not None else self.chat_api
        sid = self._state_sid(api)
        summary = getattr(api, "_latest_summary", "") or ""
        window = getattr(api, "_prompt_window", None)
        if not isinstance(window, PromptWindow) or (window.sid, window.summary) != (sid, summary):
            window = PromptWindow(sid, summary)
            api._prompt_window = window

        base = api.get_template()
        selective = "{{TASK_TOOLS}}" in base
        xml = isinstance(self.tool_call_strategy, XMLToolCallStrategy)
        dynamic_parts: dict[str, Any] = {}
        # Always refresh the live registry. The static prompt is assembled only on a cache miss.
        llm_params = self.tool_call_strategy.prepare_llm_call(
            "" if window.prompt else base.replace("{{TASK_TOOLS}}", "")
        )
        final = window.prompt or llm_params["system_prompt"]
        if not window.prompt:
            preload = None
            if self.config_path and os.path.isfile(self.config_path):
                try:
                    from opensquad.json_cache import load_json_cached

                    preload = (load_json_cached(self.config_path) or {}).get("prompt_preload")
                except Exception as exc:
                    logger.debug("[ContextBuilder] Cannot load skill settings: %s", exc)
            if "{{SKILLS_INSTRUCTIONS}}" in final:
                final = final.replace("{{SKILLS_INSTRUCTIONS}}", build_skills_prompt(get_loaded_skills(), preload))
            final = final.replace("{{TASK_STATE}}", "").replace("{{MCP_CURRENT_STATE}}", "")

        # Server status and mode-specific guides never invalidate the system prefix.
        try:
            from opensquad.tools.mcp_adapter import get_mcp_adapter

            mcp_adapter = get_mcp_adapter()
            mcp_state = build_dynamic_mcp_state(mcp_adapter) if mcp_adapter else ""
        except Exception as e:
            logger.debug(f"[ContextBuilder] Failed to get MCP state: {e}")
            mcp_state = ""

        if mcp_state:
            dynamic_parts["MCP_CURRENT_STATE"] = mcp_state

        # Layer 2: Standard injection (parallelize independent state queries)
        from opensquad import state_manager as _state_module

        current_state, current_wake = await asyncio.gather(
            _state_module.state_manager.get_state(),
            _state_module.state_manager.get_wake_mode(),
        )
        from opensquad.agent_mode import apply_plan_gate_to_llm_params, get_current_mode
        from opensquad.goal_mode import get_goal, goal_prompt_section

        mode = get_current_mode()
        try:
            goal_section = goal_prompt_section(get_goal())
        except Exception as exc:
            logger.warning("[ContextBuilder] goal_mode injection error: %s", exc)
            goal_section = ""
        scheduled = is_scheduled_task_turn(last_user_input)
        if selective and xml:
            # An unsupported native provider can fall back to XML after boot.
            if not window.prompt and "<tool_call>" not in final:
                final += "\n" + load_prompt_part("parts/tool_xml_2.1_tool_call_format.md")
            llm_params["tools"] = self.tool_call_strategy.tool_registry.generate_openai_tools(
                tool_filter=self.tool_call_strategy.tool_filter
            )
        # The selector and help-based expansion can only see tools allowed by the mode.
        apply_plan_gate_to_llm_params(llm_params, mode)
        if selective:
            window.xml = xml
            selected = select_tools(
                window,
                llm_params.get("tools") or [],
                last_user_input or "",
                channel=current_channel or current_input_source or "",
                goal=bool(goal_section),
                scheduled=scheduled,
            )
            dynamic_parts["TOOL_DIRECTORY"] = tool_directory(window)
            if xml:
                dynamic_parts["TOOL_SIGNATURES"] = tool_signatures(selected, xml=True)
            llm_params["tools"] = None if xml else selected
        context = {
            "query": last_user_input,
            "compact_workspace": selective,
            "include_collab_cards": not selective or "collaboration" in window.active,
            "source": current_input_source,
            "channel": current_channel,
            "chat_api": api,
            "tool_registry": getattr(self, "_tool_registry", None),
            "task_manager": self.task_manager,
            "memory_manager": self.memory_manager,
            "recent_messages": api.req[-4:] if api.req else [],
            "current_state": current_state,
            "current_wake": current_wake,
        }

        try:
            system_vars, standard_dynamic_vars = inject_standard(context)
            for key, value in system_vars.items():
                placeholder = "{{" + key + "}}"
                if key in ("AGENT_WORKSPACE", "TEAM_COLLAB_CARDS"):
                    dynamic_parts[key] = value
                    if not window.prompt:
                        final = final.replace(placeholder, "")
                elif not window.prompt:
                    if placeholder in final:
                        final = final.replace(placeholder, str(value))
                    else:
                        final += f"\n\n## {key}\n{value}"
            dynamic_parts.update(standard_dynamic_vars)
        except Exception as e:
            logger.error(f"[ContextBuilder] Standard context injection error: {e}")

        # Layer 3: Custom hook (before_input)
        before_input = self.hooks.get("before_input")
        if before_input:
            try:
                if asyncio.iscoroutinefunction(before_input):
                    custom_vars = await before_input(context)
                else:
                    custom_vars = before_input(context)
                if isinstance(custom_vars, dict):
                    for key, value in custom_vars.items():
                        placeholder = "{{" + key + "}}"
                        if not window.prompt and placeholder in final:
                            final = final.replace(placeholder, f"(See {key} in current turn context.)")
                        dynamic_parts[key] = value
            except Exception as e:
                logger.error(f"[ContextBuilder] before_input hook error: {e}")

        # Plugin hook: on_before_prompt
        if self.plugin_manager and not window.prompt:
            try:
                _hook_ctx = await self.plugin_manager.run_hook(
                    "on_before_prompt",
                    {
                        "prompt": final,
                        "agent_id": getattr(self, "_agent_id", ""),
                    },
                )
                final = _hook_ctx.get("prompt", final)
            except Exception as e:
                logger.warning(f"[ContextBuilder] on_before_prompt hook error: {e}")

        # Agent Plan/Build mode instructions + tool schema gate
        try:
            from opensquad.agent_mode import MODE_PLAN, mode_prompt_section

            mode_section = mode_prompt_section(
                mode,
                visual=not selective or "visualization" in window.active,
                followups=not selective
                or any(t.get("function", {}).get("name") == "followup_tools__suggest_followups" for t in selected),
            )
            if window.text_only:
                dynamic_parts["ANSWER_ONLY"] = (
                    "Answer only. Do not inspect or change anything. Use IM only to deliver a group or DM reply."
                )
            if mode_section:
                dynamic_parts["AGENT_MODE"] = mode_section

            # Plan-mode execution-intent nudge: when the user's request contains
            # execution verbs but the agent is still in Plan (read-only), push it
            # to request a switch to Build instead of probing files forever.
            # (Fix for the observed 172-round identical read-only loop.)
            if mode == MODE_PLAN and not window.text_only:
                _query = str(last_user_input or "").strip()
                _EXEC_HINTS = (
                    "启动",
                    "运行",
                    "执行",
                    "部署",
                    "安装",
                    "修改",
                    "创建",
                    "删除",
                    "测试",
                    "重启",
                    "搭建",
                    "实现",
                    "编写",
                    "生成报告",
                    "优化并实施",
                )
                _hits = [k for k in _EXEC_HINTS if k in _query]
                if _hits and "PLAN_EXECUTION_NUDGE" not in dynamic_parts:
                    dynamic_parts["PLAN_EXECUTION_NUDGE"] = (
                        f"[Plan-mode nudge] 用户请求包含执行类意图（{'、'.join(_hits[:4])}）。"
                        f"若理解已足够，请立即调用 agent_mode__request_switch(target_mode='build') "
                        f"请求切换模式并等待批准，而不要继续重复只读调查；若需求不清，先提出澄清问题。"
                    )
        except Exception as e:
            logger.warning(f"[ContextBuilder] agent_mode injection error: {e}")

        if goal_section:
            dynamic_parts["ACTIVE_GOAL"] = goal_section
        try:
            dynamic_parts.update(
                collect_on_demand_prompt_parts(
                    mode=mode,
                    goal_active=bool(goal_section),
                    scheduled_turn=scheduled,
                    mcp_connected=bool(mcp_state) and (not selective or "mcp_query" in window.active),
                )
            )
            if selective and not window.text_only:
                if "visualization" in window.active or re.search(
                    r"表单|交互窗口|窗口卡片|选项卡片|\bform\b", last_user_input or "", re.I
                ):
                    dynamic_parts["INTERACTIVE_UI"] = load_prompt_part(
                        "parts/common_2.26_agent_web_interactive_html.md"
                    )
                if re.search(
                    r"发[送给].*文件|分发|传[送输].*文件|send file|file transfer", last_user_input or "", re.I
                ):
                    dynamic_parts["FILE_TRANSFER"] = load_prompt_part("parts/common_2.12_file_transfer_distribution.md")
        except Exception as e:
            logger.debug(f"[ContextBuilder] on-demand prompt parts error: {e}")

        if not window.prompt:
            if not selective and not final.endswith(self._REPETITION_REMINDER):
                final += self._REPETITION_REMINDER
            window.prompt = final
        # Change detection
        prev_prompt = api.get_system_prompt()
        is_changed = final != prev_prompt
        if is_changed:
            api.update_system_prompt(final)

        # Build dynamic prefix
        dynamic_prefix = build_context_prefix(dynamic_parts)

        return (
            final,
            dynamic_prefix,
            {
                "tools": llm_params.get("tools"),
                "tool_choice": llm_params.get("tool_choice", "auto"),
            },
            is_changed,
        )

    def mark_snapshot_emitted(self, sid: str | None = None):
        """Mark that the prompt snapshot has been emitted for a session."""
        self._has_prompt_snapshot_by_sid.add(sid if sid is not None else self._state_sid())

    def reset_prompt_snapshot(self, sid: str | None = None):
        """Force the next prompt build to emit a fresh snapshot for a session."""
        self._has_prompt_snapshot_by_sid.discard(sid if sid is not None else self._state_sid())

    @property
    def has_prompt_snapshot(self) -> bool:
        """Whether a prompt snapshot was emitted for the current session."""
        return self._state_sid() in self._has_prompt_snapshot_by_sid

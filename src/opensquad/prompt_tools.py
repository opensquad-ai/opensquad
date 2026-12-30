"""Select tool *descriptions* for one request, within the configured tool and mode filters."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from opensquad.agent_mode import filter_tools_for_mode, get_current_mode

_CORE = {
    "help__get_tool_help",
    "workspace__get_current",
    "agent_mode__request_switch",
    "system__set_state",
    "choice_tools__propose_options",
    "followup_tools__suggest_followups",
}
# These are implementation helpers in the built-in Python modules, not model actions.
_INTERNAL = {
    "filesystem__set_config_path",
    "filesystem__set_allowed_dirs",
    "filesystem__set_session_cwd",
    "filesystem__set_session_cwd_for",
    "filesystem__add_allowed_dir",
    "system__get_tool_call_context",
    "system__reset_tool_call_context",
    "system__set_tool_call_context",
    "system__sanitize_library_path",
    "system__emit_job_event",
    "system__abort_all_tool_processes",
    "agent_setup__utf8_text_kwargs",
    "delegate_task__set_chat_api_cfg",
    "delegate_task__get_chat_api_cfg",
    "delegate_task__init_delegate_tool",
    "scheduled_tasks__get_task_manager",
    "scheduled_tasks__set_agent_id",
    "feishu_send__set_agent_id",
    "telegram_send__set_agent_id",
    "asr_tts__set_agent_config",
    "step_voice__set_agent_config",
    "mcp_query__get_mcp_adapter",
    "choice_tools__coerce_options_arg",
    "choice_tools__normalize_options_list",
}
_RULES = (
    (
        "filesystem",
        r"文件|读写|目录|文档|保存|写入|路径|附件|表格|\b(files?|folders?|directories|directory|save|read|write|xlsx|pdf)\b|\.\w{1,6}\b",
    ),
    (
        "filesystem system",
        r"项目(?!代号|名称|编号)|代码|开发|编程|实现|函数|修复|重构|编译|构建|部署|测试|调试|报错|脚本|仓库|依赖|安装|终端|命令|运行|启动|进程|执行|\b(code|project|build|test\w*|debug|fix|refactor|shell|command|run|git|bug|deploy|install|script|python|npm|repo)\b",
    ),
    ("system", r"时间|几点|日期|系统信息|操作系统|后台任务|休眠|\b(time|date|os|jobs?)\b"),
    ("workspace", r"工作区|工作空间|切换目录|\bworkspaces?\b"),
    (
        "browser",
        r"浏览器|打开网页|网页|网站|点击|填表|登录|标签页|滚动|页面|接管|接手|表单|https?://|\b(browser|navigate|click|website|webpage|tabs?|scroll|login|computer use)\b",
    ),
    (
        "websearch bocha_search",
        r"检索|搜[索一下]|联网|查[找询一下]|查资料|新闻|最新|天气|https?://|\b(search|fetch|news|research|look up|weather)\b",
    ),
    (
        "collaboration task_watch im",
        r"协作|团队|分工|看板|任务进度|子任务|验收|派单|审批|多[个名]?智能体|分配任务|collab|kanban|teammates?|multi.agent",
    ),
    (
        "im",
        r"群聊|群组|[进建发到]群|私信|私聊|发消息|转发|发送.{0,16}文件|send file|group_id|direct message|\[dm\]|\[group ",
    ),
    ("delegate_task", r"委派|子智能体|子代理|委托|并行处理|delegate|sub.agent|subagent"),
    ("invite", r"邀请[码链]|配对|\binvite\b"),
    (
        "ctx memory long_memory notes",
        r"记忆|记住|回忆|历史|上次|会话|笔记|便签|备忘|之前的|\b(memory|remember|recall|notes?|sessions?|history)\b",
    ),
    ("reminder scheduled_tasks", r"提醒|定时|计划任务|周期|每[周天日月]|闹钟|schedule|remind|cron"),
    ("agent_setup", r"技能|插件|skills?|plugins?"),
    ("mcp_query mcp", r"\bmcp\b|外部工具"),
    (
        "visualization",
        r"可视化|图表|交互式|表单|交互窗口|窗口卡片|选项卡片|仪表盘|流程图|架构图|visualiz|chart|dashboard",
    ),
    ("vision screenshot", r"截图|图像|图片|看图|识图|\b(image|screenshot|photo)\b"),
    ("asr_tts step_voice whisper_transcribe", r"语音|音频|朗读|转录|转写|\b(audio|speech|transcrib\w*)\b"),
    ("telegram_send", r"电报|telegram"),
    ("feishu_send", r"飞书|feishu|lark"),
)
# Match an instruction, not incidental words inside a filename or a quote.
_TEXT_ONLY = re.compile(
    r"(?:^|[，。！？、；,;.!?\n])\s*(?:请)?(?:"
    r"(?:暂时|现在|先)?(?:不要|不|禁止|无需)(?:调用?|使用)(?:任何)?工具|"
    r"(?:暂时|现在|先)?(?:不要|不)(?:做|执行|进行)任何操作|"
    r"只根据(?:本次|当前)对话回答|"
    r"(?:please )?(?:do not|don't|never) (?:call|use) (?:any )?tools|no tool calls"
    r")\s*(?=$|[，。！？、；,;.!?\n])",
    re.I,
)
_FORMAT_REQUEST = re.compile(r"(?:返回|输出|转[为成]|提取|return|output|convert|extract).{0,64}(?:json|yaml|csv)", re.I)
_INLINE_DATA = re.compile(
    r"以下|下列|上述|给定|这些|(?:given|following|these)\b|[\[{].{1,256}[}\]]|[，,、\n][^，,、\n]+[，,、\n]",
    re.I,
)
_FOLLOWUP = re.compile(
    r"^(继续|接着|再试|好的?|可以|确认|同意|批准|下一步|照做|接下来|然后|完成它|go ahead|continue|retry|yes\b|ok\b|next\b)",
    re.I,
)


def _name(tool: dict) -> str:
    return (tool.get("function") or {}).get("name", "")


def _namespace(name: str) -> str:
    # MCP keys are mcp__server__function. Discovery is per server.
    return name.rsplit("__", 1)[0]


@dataclass
class PromptWindow:
    """Owned by one chat API. Drop on session change or context compression."""

    sid: str
    summary: str
    prompt: str = ""
    xml: bool = False
    text_only: bool = False
    query: str = field(default="", repr=False)
    active: set[str] = field(default_factory=set)
    catalog: list[dict] = field(default_factory=list)
    selected: list[dict] = field(default_factory=list)
    discovered: set[str] = field(default_factory=set)


def select_tools(
    window: PromptWindow,
    tools: list[dict],
    query: str,
    *,
    channel: str = "",
    goal: bool = False,
    scheduled: bool = False,
) -> list[dict]:
    """Maintain registry order and never add a tool missing from the gated list."""
    in_chat = channel.lower() in {"im", "group", "dm", "group_chat", "chatpro_group", "chatpro_dm"}
    in_chat = in_chat or bool(re.search(r"\[(?:Group |DM\])", query, re.I))
    catalog = [t for t in tools if _name(t) not in _INTERNAL]
    available = {_namespace(_name(t)) for t in catalog}
    wanted = set()
    for namespaces, pattern in _RULES:
        if re.search(pattern, query, re.I):
            wanted.update(namespaces.split())
    if in_chat:
        wanted.add("im")
    if goal:
        wanted.add("goal")
    if scheduled:
        wanted.add("scheduled_tasks")
    if _FOLLOWUP.search(query.strip()):
        wanted.update(window.active | window.discovered)
    # The parallel runner rebuilds the context before *each* model step,
    # including steps following a tool result. Keep a lookup until the
    # next user request, and always intersect with the current catalog.
    if query == window.query:
        wanted.update(window.discovered)
    else:
        window.discovered.clear()
        window.query = query
    names = set(re.findall(r"[a-z][a-z0-9_-]*", query.lower()))
    names.update(_namespace(name) for name in tuple(names) if "__" in name)
    wanted.update(ns for ns in available if ns.lower() in names)
    # Expose a named MCP server, or let the model inspect the directory
    # and request one. Mentioning MCP must not import every remote server.
    wanted.update(ns for ns in available if ns.startswith("mcp__") and ns[5:].lower() in names)
    # A requested JSON/CSV output format does not imply file access.
    # Keep real actions (e.g. "read sales.csv and return JSON") discoverable.
    window.text_only = bool(_TEXT_ONLY.search(query)) or (
        not wanted and bool(_FORMAT_REQUEST.search(query)) and bool(_INLINE_DATA.search(query))
    )
    if window.text_only:
        window.active.clear()
        window.discovered.clear()
        # A group/DM reply itself is delivered via im.send_message.
        window.catalog = [t for t in catalog if in_chat and _name(t) == "im__send_message"]
        return window.catalog
    window.catalog = catalog
    window.active = available & wanted
    # A narrow custom filter can remove discovery itself. Keep its tools reachable.
    if any(_name(t) == "help__get_tool_help" for t in catalog):
        selected = [t for t in catalog if _name(t) in _CORE or _namespace(_name(t)) in window.active]
    else:
        selected = catalog
    # Keep the provider's token cache warm on repeated tool steps. Registry
    # reloads replace schema objects and therefore invalidate this selection.
    previous = window.selected
    if len(previous) != len(selected) or any(a is not b for a, b in zip(previous, selected, strict=True)):
        window.selected = selected
    return window.selected


def scoped_tool_help(api: Any, tool_name: str, args: dict) -> str | None:
    """Resolve a real help invocation within this session's filtered catalog.

    None delegates ordinary calls and non-selective templates to the registry.
    Only a dispatched help call can expand the next request. Text resembling a
    call in a user message or a tool result has no effect.
    """
    if tool_name not in ("help.get_tool_help", "help__get_tool_help"):
        return None
    window = getattr(api, "_prompt_window", None)
    if not isinstance(window, PromptWindow) or not window.catalog:
        return None
    ns = str(args.get("namespace") or "").strip()
    if not ns:
        return tool_directory(window) or "No tool directory available."
    matches = [t for t in window.catalog if _namespace(_name(t)) == ns]
    allowed = filter_tools_for_mode(matches, get_current_mode())
    if not allowed:
        return f"Namespace {ns!r} is unavailable. Choose from: {tool_directory(window)}"
    window.discovered.add(ns)
    return tool_signatures(allowed, xml=window.xml)


def tools_for_request(api: Any, selected: list[dict] | None, *, first: bool) -> list[dict] | None:
    """Keep tools discovered during this turn available on subsequent steps."""
    window = getattr(api, "_prompt_window", None)
    if first or not selected or not isinstance(window, PromptWindow) or not window.catalog:
        return selected
    if window.discovered - window.active:
        original = {_name(t) for t in selected}
        selected = [t for t in window.catalog if _name(t) in original or _namespace(_name(t)) in window.discovered]
    return filter_tools_for_mode(selected, get_current_mode())


def tool_directory(window: PromptWindow) -> str:
    if not any(_name(t) == "help__get_tool_help" for t in window.catalog):
        return ""
    return ", ".join(sorted({_namespace(_name(t)) for t in window.catalog}))


def tool_signatures(tools: list[dict], *, xml: bool) -> str:
    """Render the same gated signatures for discovery and XML tool calls."""
    lines = []
    for tool in tools:
        fn = tool["function"]
        name = fn["name"]
        if xml and not name.startswith("mcp__"):
            name = name.replace("__", ".", 1)
        params = fn.get("parameters") or {}
        required = params.get("required") or ()
        args = ", ".join(k if k in required else k + "?" for k in params.get("properties", {}))
        lines.append(f"{name}({args}) — {fn.get('description', '')[:160]}")
    return "\n".join(lines)

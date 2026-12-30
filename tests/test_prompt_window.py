"""Prompt contracts at the model boundary, including native and XML tool discovery."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from opensquad import agent_mode, agents_boot, context_builder, goal_mode
from opensquad.context_builder import ContextBuilder
from opensquad.prompt_tools import PromptWindow, scoped_tool_help, select_tools, tool_directory, tools_for_request
from opensquad.registry import ToolRegistry
from opensquad.tool_call_strategy import NativeToolCallStrategy, XMLToolCallStrategy


def schema(*names):
    return [{"type": "function", "function": {"name": name, "description": "test"}} for name in names]


def names(tools):
    return [t["function"]["name"] for t in tools]


class Chat:
    def __init__(self, template):
        self.template = template
        self.sid = "one"
        self.req = []
        self._latest_summary = ""
        self.updates = []

    def _sid_provider(self):
        return self.sid

    def get_template(self):
        return self.template

    def update_system_prompt(self, text):
        self.updates.append(text)

    def get_system_prompt(self):
        return self.updates[-1] if self.updates else ""


@pytest.fixture
def catalog():
    return schema(
        "help__get_tool_help",
        "agent_mode__request_switch",
        "system__run_session_job",
        "filesystem__read_file",
        "filesystem__delete_file",
        "filesystem__set_config_path",
        "browser__browser_snapshot",
        "im__send_message",
        "collaboration__board_list",
        "visualization__create",
        "parcel__lookup",
        "goal__update_progress",
        "scheduled_tasks__list_tasks",
        "mcp__calendar__list",
        "mcp__weather__search",
    )


@pytest.fixture
def runtime(monkeypatch, catalog):
    from opensquad.tools import mcp_adapter

    monkeypatch.setattr(agent_mode, "get_current_mode", lambda: "build")
    monkeypatch.setattr(goal_mode, "get_goal", lambda: None)
    monkeypatch.setattr(mcp_adapter, "get_mcp_adapter", lambda: None)
    state = SimpleNamespace(project="first", profile="profile-one", skills="skill-one", hook_calls=0)
    monkeypatch.setattr(context_builder, "get_loaded_skills", lambda: [])
    monkeypatch.setattr(context_builder, "build_skills_prompt", lambda *a: state.skills)

    def inject(context):
        return {
            "AGENT_WORKSPACE": state.project,
            "AGENT_PROFILE": state.profile,
            "CONTEXT_SUMMARY": context["chat_api"]._latest_summary,
            "TEAM_COLLAB_CARDS": "team catalog" if context.get("include_collab_cards") else "",
        }, {"RUNTIME_STATE": context["source"]}

    async def plugin(name, data):
        state.hook_calls += 1
        return {"prompt": data["prompt"] + f"\nhook {state.hook_calls}"}

    monkeypatch.setattr(context_builder, "inject_standard", inject)
    registry = SimpleNamespace(generate_openai_tools=lambda **kwargs: catalog)
    state.strategy = NativeToolCallStrategy(registry)
    state.registry = registry
    state.plugin = SimpleNamespace(run_hook=plugin)
    return state


@pytest.mark.parametrize("is_think", [False, True])
@pytest.mark.parametrize("fmt", ["native", "xml"])
def test_default_template_is_compact_but_preserves_contracts(tmp_path, monkeypatch, is_think, fmt):
    monkeypatch.setattr(agents_boot.syscfg, "get_builtin_root", lambda: str(Path(__file__).resolve().parents[1]))
    (tmp_path / "role.md").write_text("ROLE_TEST", encoding="utf8")
    config = {"model": {"is_think": is_think, "tool_call_mode": fmt}}
    prompt = agents_boot.build_system_prompt(config, str(tmp_path))
    legacy = agents_boot.build_system_prompt({**config, "prompt": {"compact": False}}, str(tmp_path))
    assert len(prompt) * 3 < len(legacy)
    for marker in (
        "ROLE_TEST",
        "explicit user",
        "Safety & Privacy",
        "collab_id",
        "task_assign",
        "<to_user>",
        "project_dir",
        "{{TASK_TOOLS}}",
        "{{CONTEXT_SUMMARY}}",
    ):
        assert marker in prompt
    assert ("<tool_call>" in prompt) == (fmt == "xml")
    assert "{{include:" not in prompt
    unfiltered = agents_boot.build_system_prompt({**config, "prompt": {"select_tools": False}}, str(tmp_path))
    assert "{{TASK_TOOLS}}" not in unfiltered
    assert ("{{TOOL_DESCRIPTIONS}}" in unfiltered) == (fmt == "xml")


def test_custom_template_wins(tmp_path, monkeypatch):
    monkeypatch.setattr(agents_boot.syscfg, "get_builtin_root", lambda: str(tmp_path))
    (tmp_path / "own.md").write_text("Custom {{EXPERT_ROLE_CARD}}", encoding="utf8")
    (tmp_path / "role.md").write_text("role", encoding="utf8")
    assert agents_boot.build_system_prompt({"prompt": {"base": "own.md"}}, str(tmp_path)) == "Custom role"


@pytest.mark.asyncio
async def test_system_stable_across_modes_workspace_hooks_skills_and_compression(runtime, monkeypatch):
    api = Chat("{{TASK_TOOLS}}\n{{AGENT_PROFILE}}\n{{SKILLS_INSTRUCTIONS}}\n{{CONTEXT_SUMMARY}}\n{{NOTE}}")
    builder = ContextBuilder(
        api,
        runtime.strategy,
        None,
        plugin_manager=runtime.plugin,
        hooks={"before_input": lambda c: {"NOTE": c["query"]}},
    )
    a, first, params, changed = await builder.build("你好", "web", 1, 1)
    assert changed and "first" in first and "你好" in first
    assert "first" not in a and "你好" not in a and "team catalog" not in first
    assert "filesystem__read_file" not in names(params["tools"])
    runtime.project, runtime.profile, runtime.skills = "second", "profile-two", "skill-two"
    monkeypatch.setattr(agent_mode, "get_current_mode", lambda: "plan")
    b, second, params, changed = await builder.build("协作开发并运行测试", "cli", 2, 1)
    assert b == a and not changed and api.updates == [a] and runtime.hook_calls == 1
    assert "second" in second and "cli" in second and "team catalog" in second
    assert "PLAN_EXECUTION_NUDGE" in second and "PLAN_WORKFLOW_RULES" in second
    assert "filesystem__read_file" in names(params["tools"])
    assert "system__run_session_job" not in names(params["tools"])
    assert "filesystem__delete_file" not in names(params["tools"])
    assert "skill-one" in b and "profile-one" in b and "skill-two" not in b
    api._latest_summary = "compressed context"
    c, *_ = await builder.build("继续", "web", 3, 1)
    assert c != a and "compressed context" in c and "profile-two" in c and "skill-two" in c
    d, *_ = await builder.build("打开浏览器", "web", 4, 1)
    assert c == d and len(api.updates) == runtime.hook_calls == 2


@pytest.mark.asyncio
async def test_parallel_sessions_do_not_inherit_prompts_or_discovered_tools(runtime):
    a, b = Chat("A {{TASK_TOOLS}}"), Chat("B {{TASK_TOOLS}}")
    a._latest_summary = "private-summary"
    b.sid = "two"
    builder = ContextBuilder(a, runtime.strategy, None)
    one, _, params, _ = await builder.build("查看网页", "web", 1, 1)
    scoped_tool_help(a, "help__get_tool_help", {"namespace": "parcel"})
    two, _, other, _ = await builder.build("继续", "web", 1, 1, chat_api=b)
    assert "private-summary" in one and "private-summary" not in two
    assert "browser__browser_snapshot" not in names(other["tools"])
    assert "parcel__lookup" not in names(tools_for_request(b, other["tools"], first=False))
    assert "parcel__lookup" in names(tools_for_request(a, params["tools"], first=False))
    a.sid = "three"
    a._latest_summary = ""
    third, _, params, _ = await builder.build("继续", "web", 1, 1)
    assert "private-summary" not in third and "browser__browser_snapshot" not in names(params["tools"])


@pytest.mark.asyncio
async def test_xml_keeps_signatures_in_turn_and_guide_only_when_relevant(runtime):
    api = Chat("static {{TASK_TOOLS}}")
    builder = ContextBuilder(api, XMLToolCallStrategy(runtime.registry), None)
    first, prefix, params, _ = await builder.build("你好", "web", 1, 1)
    assert params["tools"] is None and "browser.browser_snapshot" not in prefix and "INTERACTIVE_UI" not in prefix
    second, prefix, params, _ = await builder.build("网页表单", "web", 2, 1)
    assert first == second and "browser.browser_snapshot" not in second
    assert "browser.browser_snapshot" in prefix and "INTERACTIVE_UI" in prefix and params["tools"] is None
    assert "parcel.lookup" in scoped_tool_help(api, "help.get_tool_help", {"namespace": "parcel"})


def test_discovery_is_per_turn_ordered_and_mode_filtered(catalog, monkeypatch):
    monkeypatch.setattr(agent_mode, "_mode_provider", lambda: "build")
    window = PromptWindow("sid", "")
    api = SimpleNamespace(_prompt_window=window)
    tools = select_tools(window, catalog, "你好")
    assert "parcel__lookup" not in names(tools)
    assert scoped_tool_help(api, "parcel__lookup", {}) is None
    assert "unavailable" in scoped_tool_help(api, "help__get_tool_help", {"namespace": "unknown"})
    assert "parcel__lookup" in scoped_tool_help(api, "help__get_tool_help", {"namespace": "parcel"})
    assert "system__run_session_job" in scoped_tool_help(api, "help__get_tool_help", {"namespace": "system"})
    expanded = tools_for_request(api, tools, first=False)
    assert names(expanded) == [*names(tools), "system__run_session_job", "parcel__lookup"]
    monkeypatch.setattr("opensquad.prompt_tools.get_current_mode", lambda: "plan")
    assert "system__run_session_job" not in names(tools_for_request(api, tools, first=False))
    assert "run_session_job" not in scoped_tool_help(api, "help__get_tool_help", {"namespace": "system"})
    assert "parcel__lookup" in names(select_tools(window, catalog, "继续。"))
    assert "parcel__lookup" not in names(select_tools(window, catalog, "谢谢"))
    assert not window.discovered


def test_routing_filters_and_recovery(catalog):
    win = PromptWindow("test", "")
    assert "im__send_message" in names(select_tools(win, catalog, "你好", channel="chatpro_dm"))
    assert "collaboration__board_list" in names(select_tools(win, catalog, "查询协作看板"))
    assert "goal__update_progress" in names(select_tools(win, catalog, "next", goal=True))
    assert "scheduled_tasks__list_tasks" in names(select_tools(win, catalog, "run", scheduled=True))
    assert "filesystem__set_config_path" not in names(select_tools(win, catalog, "编写代码"))
    assert "mcp__weather__search" not in names(select_tools(win, catalog, "MCP calendar"))
    assert "mcp__calendar__list" in names(select_tools(win, catalog, "MCP calendar"))
    assert "parcel__lookup" in names(select_tools(win, catalog, "请用parcel__lookup"))
    filtered = schema("custom__read")
    assert select_tools(win, filtered, "你好") == filtered and tool_directory(win) == ""


def test_registry_only_advertises_public_help():
    registry = ToolRegistry()
    registry.register(SimpleNamespace(hidden_fn=lambda: None), "invisible", level="hidden")
    assert names(registry.generate_openai_tools()) == ["help__get_tool_help"]
    assert "invisible" not in registry.get_tool_help()
    assert "hidden_fn" not in registry.get_tool_help("invisible")


@pytest.mark.asyncio
async def test_parallel_runner_rebuild_between_help_and_tool_call(runtime):
    api = Chat("stable {{TASK_TOOLS}}")
    builder = ContextBuilder(api, runtime.strategy, None)
    first, _, params, _ = await builder.build("取件凭证", "cli", 1, 1)
    assert "parcel__lookup" not in names(params["tools"])
    scoped_tool_help(api, "help__get_tool_help", {"namespace": "parcel"})
    for step in (2, 3):
        system, _, params, _ = await builder.build("取件凭证", "cli", step, 1)
        assert system == first
        assert "parcel__lookup" in names(params["tools"])
    _, _, params, _ = await builder.build("你好", "cli", 1, 2)
    assert "parcel__lookup" not in names(params["tools"])


@pytest.mark.asyncio
async def test_xml_fallback_honors_filter_and_teaches_format(runtime):
    registry = ToolRegistry()
    registry.register(SimpleNamespace(lookup=lambda: None), "browser")
    registry.register(SimpleNamespace(read_file=lambda: None), "filesystem")
    api = Chat("native template {{TASK_TOOLS}}")
    strategy = XMLToolCallStrategy(registry, tool_filter=["help", "browser"])
    builder = ContextBuilder(api, strategy, None)
    prompt, prefix, params, _ = await builder.build("读文件，然后打开网页", "web", 1, 1)
    assert "<tool_call>" in prompt and "browser.lookup" in prefix
    assert "filesystem" not in prefix and params["tools"] is None
    assert "unavailable" in scoped_tool_help(api, "help.get_tool_help", {"namespace": "filesystem"})


@pytest.mark.parametrize(
    "query", ["查看文件有什么风险，暂时不做任何操作。", "请不要调用工具。", "Explain deployment. No tool calls."]
)
def test_explicit_text_only_request_drops_calls_but_keeps_im_delivery(catalog, query):
    window = PromptWindow("sid", "")
    select_tools(window, catalog, "修复文件")
    window.discovered.add("browser")
    assert select_tools(window, catalog, query) == []
    assert not window.catalog and not window.discovered
    assert names(select_tools(window, catalog, query, channel="chatpro_group")) == ["im__send_message"]
    assert "filesystem__read_file" in names(select_tools(window, catalog, "在文件中写入“不要调用工具”"))
    assert "filesystem__read_file" not in names(select_tools(window, catalog, "项目代号是什么？"))


@pytest.mark.asyncio
async def test_tool_guides_follow_available_tools_without_altering_system(runtime):
    runtime.registry.generate_openai_tools = lambda **kwargs: schema(
        "help__get_tool_help", "followup_tools__suggest_followups", "visualization__create"
    )
    api = Chat("static {{TASK_TOOLS}}")
    builder = ContextBuilder(api, runtime.strategy, None)
    system, prefix, _, _ = await builder.build("可视化", "web", 1, 1)
    assert "VISUAL AIDS" in prefix and "FOLLOW-UP SUGGESTIONS" in prefix
    second, prefix, params, _ = await builder.build("只根据本次对话回答，暂时不做任何操作。", "web", 1, 2)
    assert system == second and not params["tools"]
    assert "ANSWER_ONLY" in prefix and "VISUAL AIDS" not in prefix and "FOLLOW-UP SUGGESTIONS" not in prefix


def test_structured_output_uses_inline_data_without_blocking_external_inputs(catalog):
    window = PromptWindow("sid", "")
    for question in (
        "有4张工单，A和C未处理、B已完成、D受阻。请统计并返回只含三个字段的JSON。",
        "Extract the following as JSON: Alice, 45, Berlin",
    ):
        assert select_tools(window, catalog, question) == []
    assert "filesystem__read_file" in names(select_tools(window, catalog, "读取以下文件 sales.csv，返回JSON"))
    assert "browser__browser_snapshot" in names(select_tools(window, catalog, "打开网页，提取以下字段，输出CSV"))
    assert "help__get_tool_help" in names(select_tools(window, catalog, "return JSON"))


def test_repeated_steps_reuse_schema_list_until_registry_refresh(catalog):
    window = PromptWindow("test", "")
    first = select_tools(window, catalog, "浏览器")
    assert select_tools(window, catalog, "浏览器") is first
    replacement = [dict(t) for t in catalog]
    assert select_tools(window, replacement, "浏览器") is not first


def test_provider_counts_zero_tools_after_a_large_request(catalog):
    from opensquad._provider_base import ProviderAPIBase
    from opensquad.runner import AgentRunner

    api = ProviderAPIBase()
    api._init_provider_base()
    api.encoding = SimpleNamespace(encode=lambda s: list(s))
    api.req = [{"role": "system", "content": "stable system"}]
    runner = SimpleNamespace(chat_api=api, _current_tools=catalog)
    messages = api.get_current_token_count([])
    for tools in (catalog, catalog[:3], [], catalog[:1], [], catalog):
        # Mirror chat(): assign the outgoing schemas before the compression check.
        api._last_tools = tools
        assert AgentRunner._tools_for_token_stats(runner) is tools
        assert api.get_current_token_count(tools) == messages + api._count_tools_tokens(tools)
        assert api.get_current_token_count() == api._count_tokens(api.req, tools)
    api._last_tools = runner._current_tools = None
    api._prompt_window = PromptWindow("test", "", xml=True)
    assert AgentRunner._tools_for_token_stats(runner) == []

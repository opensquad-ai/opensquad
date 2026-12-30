"""Unit tests for ChatAPI pure-logic methods.

Tests cover: add_user_message, add_tool_result, _is_tool_result_msg,
_build_conv_text, _prepare_messages entry logic.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest


@pytest.fixture
def chat():
    """Create a minimal ChatAPI instance for testing."""
    from opensquad.chat_api import ChatAPI

    return ChatAPI(
        api_key="test-key",
        model="gpt-4",
        base_url="https://api.openai.com/v1",
        prompt="You are a helpful assistant.",
        reduction_strategy="start",
    )


def _client(create):
    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)), close=AsyncMock())


async def _reply(*, interrupted=False):
    yield SimpleNamespace(
        choices=[SimpleNamespace(delta=SimpleNamespace(content="done"), finish_reason="stop")],
    )
    if interrupted:
        raise RuntimeError("429 rate limit")


@pytest.mark.asyncio
async def test_model_switch_wakes_rate_limited_stream_with_new_client_and_same_turn(chat, monkeypatch):
    started = asyncio.Event()

    async def limited(**kwargs):
        started.set()
        raise RuntimeError("429 rate limit")

    old = _client(AsyncMock(side_effect=limited))
    new = _client(AsyncMock(return_value=_reply()))
    chat.client = old
    chat.printer = Mock()
    monkeypatch.setattr(chat, "_build_client", lambda: new)
    monkeypatch.setattr(chat, "_count_tokens", lambda *_: 3)
    tools = [{"type": "function", "function": {"name": "lookup"}}]
    pending = asyncio.create_task(chat.chat("continue", tools=tools))
    await asyncio.wait_for(started.wait(), timeout=2)
    await chat.reload_model({"model_name": "DeepSeek-Flash", "temperature": 0.75})
    await asyncio.wait_for(pending, timeout=2)
    old.chat.completions.create.assert_awaited_once()
    new.chat.completions.create.assert_awaited_once()
    sent = new.chat.completions.create.await_args.kwargs
    assert sent["model"] == "DeepSeek-Flash" and sent["temperature"] == 0.75
    assert sent["tools"] == tools
    assert sent["messages"] == old.chat.completions.create.await_args.kwargs["messages"]
    assert sum(m["role"] == "user" and m["content"] == "continue" for m in chat.req) == 1


@pytest.mark.asyncio
async def test_rate_limit_after_content_does_not_repeat_a_partial_turn(chat, monkeypatch):
    create = AsyncMock(return_value=_reply(interrupted=True))
    chat.client = _client(create)
    chat.printer = Mock()
    monkeypatch.setattr(chat, "_count_tokens", lambda *_: 3)
    await asyncio.wait_for(chat.chat("continue"), timeout=2)
    create.assert_awaited_once()


class TestLazyInitialization:
    """ChatAPI should defer OpenAI SDK / tiktoken work until first use."""

    def test_init_does_not_build_client_or_encoding(self):
        from opensquad.chat_api import ChatAPI

        api = ChatAPI(
            api_key="test-key",
            model="gpt-4",
            base_url="https://api.openai.com/v1",
            prompt="You are a helpful assistant.",
        )
        assert api.client is None
        assert api._encoding is None

    def test_ensure_client_builds_only_on_demand(self, monkeypatch):
        import opensquad.chat_api as chat_api_module
        from opensquad.chat_api import ChatAPI

        built = []

        class FakeAsyncOpenAI:
            def __init__(self, **kwargs):
                built.append(kwargs)

        monkeypatch.setattr(chat_api_module, "_get_async_openai", lambda: FakeAsyncOpenAI)
        monkeypatch.setattr(chat_api_module, "_make_llm_http_client", lambda timeout: object())

        api = ChatAPI.__new__(ChatAPI)
        api.client = None
        api.api_key = "k"
        api.base_url = "https://example.com"
        api.timeout = 30.0

        first = api._ensure_client()
        second = api._ensure_client()

        assert first is second
        assert api.client is first
        assert len(built) == 1

    def test_encoding_is_lazy(self, monkeypatch):
        import opensquad.chat_api as chat_api_module
        from opensquad.chat_api import ChatAPI

        loaded = []
        fake_encoding = object()

        class FakeTiktoken:
            def encoding_for_model(self, model):
                loaded.append(model)
                return fake_encoding

        monkeypatch.setattr(chat_api_module, "_get_tiktoken", lambda: FakeTiktoken())

        api = ChatAPI.__new__(ChatAPI)
        api._encoding = None
        api.model = "gpt-4"

        assert api.encoding is fake_encoding
        assert api.encoding is fake_encoding
        assert loaded == ["gpt-4"]

    def test_warmup_builds_client_encoding_and_token_cache(self):
        from opensquad.chat_api import ChatAPI

        api = ChatAPI.__new__(ChatAPI)
        api.client = None
        api._client_lock = None
        api._encoding = None
        api.model = "gpt-4"
        api._last_tools = None
        token_calls = []

        api._build_client = lambda: object()
        api._build_encoding = lambda: object()
        api.get_current_token_count = lambda tools: token_calls.append(tools) or 42

        api.warmup()

        assert api.client is not None
        assert api._encoding is not None
        assert token_calls == [None]


class TestAddUserMessage:
    """Test add_user_message — adding user messages to conversation history."""

    def test_add_text_message(self, chat):
        result = chat.add_user_message("Hello")
        assert result is not False
        assert len(chat.req) == 2  # system + user
        assert chat.req[-1]["role"] == "user"
        assert chat.req[-1]["content"] == "Hello"

    def test_skip_empty_message(self, chat):
        result = chat.add_user_message("")
        assert result is False
        assert len(chat.req) == 1  # only system

    def test_add_text_with_image(self, chat):
        chat.is_img_model = True
        result = chat.add_user_message("Check this", image_path=["/nonexistent.png"])
        assert result is not False
        assert chat.req[-1]["role"] == "user"
        assert len(chat.req[-1]["content"]) >= 1  # at least text portion

    def test_increment_request_count(self, chat):
        count_before = chat.total_requests
        chat.add_user_message("Test")
        assert chat.total_requests == count_before + 1

    def test_empty_message_no_increment(self, chat):
        count_before = chat.total_requests
        chat.add_user_message("")
        assert chat.total_requests == count_before


class TestAddToolResult:
    """Test add_tool_result — adding tool call/result pairs."""

    def test_add_tool_result_appends_messages(self, chat):
        chat.add_user_message("Do something")
        chat.add_tool_result("read_file", {"path": "/test"}, "file contents")
        assert len(chat.req) == 4  # system + user + assistant + tool

    def test_tool_result_role_is_tool(self, chat):
        chat.add_user_message("Do something")
        chat.add_tool_result("read", {"path": "/test"}, "output")
        assert chat.req[-1]["role"] == "tool"
        assert chat.req[-1]["name"] == "read"

    def test_generates_tool_call_id(self, chat):
        chat.add_user_message("Do something")
        chat.add_tool_result("read", {"path": "/test"}, "output")
        assistant = chat.req[-2]
        assert "tool_calls" in assistant
        assert assistant["tool_calls"][0]["id"].startswith("call_")

    def test_amends_existing_assistant(self, chat):
        chat.add_user_message("Do something")
        chat.add_assistant_message("Let me check")
        chat.add_tool_result("read", {"path": "/test"}, "output")
        assistant = chat.req[-2]
        assert "tool_calls" in assistant
        assert assistant["tool_calls"][0]["function"]["name"] == "read"


class TestIsToolResultMsg:
    """Test _is_tool_result_msg — detecting tool result message format."""

    @staticmethod
    def _target(msg: dict) -> bool:
        from opensquad.chat_api import ChatAPI

        return ChatAPI._is_tool_result_msg(msg)

    def test_tool_result_true(self):
        assert self._target({"role": "tool", "tool_call_id": "call_1"}) is True

    def test_user_message_false(self):
        assert self._target({"role": "user", "content": "hi"}) is False

    def test_assistant_without_tool_calls_false(self):
        assert self._target({"role": "assistant", "content": "ok"}) is False

    def test_empty_dict(self):
        assert self._target({}) is False


class TestBuildConvText:
    """Test _build_conv_text — building conversation summary text."""

    @staticmethod
    def _target(messages, budget_chars=5000):
        from opensquad.chat_api import ChatAPI

        chat = object.__new__(ChatAPI)
        return ChatAPI._build_conv_text(chat, messages, budget_chars)

    def test_empty_messages(self):
        assert self._target([]) == ""

    def test_user_message_included(self, chat):
        chat.add_user_message("Hello")
        result = self._target(chat.req)
        assert "Hello" in result

    def test_system_message_included(self, chat):
        """_build_conv_text includes ALL roles including system."""
        chat.add_user_message("Hello")
        result = self._target(chat.req)
        assert "You are a helpful assistant" in result

    def test_respects_budget(self):
        from opensquad.chat_api import ChatAPI

        msgs = [
            {"role": "user", "content": "A" * 1000},
            {"role": "assistant", "content": "B" * 1000},
        ]
        result = ChatAPI._build_conv_text(object.__new__(ChatAPI), msgs, budget_chars=500)
        assert len(result) <= 2000  # includes "user: " and "assistant: " prefixes


# ── _prepare_messages (entry logic only) ────────────────────────────────


class TestPrepareMessages:
    """Test _prepare_messages — context compression trigger logic.

    These tests verify the entry/early-return paths only, not the full compression.
    """

    def test_returns_req_when_below_threshold(self, chat):
        chat.add_user_message("Hello")
        result = chat._prepare_messages()
        assert result == chat.req

    def test_early_return_for_few_messages(self, chat):
        chat.token_max = 100
        for _i in range(100):
            chat._prepare_messages()
        pass  # just verifies no exception

    def test_system_message_preserved(self, chat):
        system = chat.req[0]
        result = chat._prepare_messages()
        assert result[0] == system

    def test_large_window_does_not_compress_at_128k(self, chat, monkeypatch):
        """A 1M model must not be compacted at the common 128k card default."""
        chat.token_max = 1_000_000
        for i in range(10):
            chat.add_user_message(f"message {i}")
            chat.add_assistant_message(f"reply {i}")

        monkeypatch.setattr(chat, "get_current_token_count", lambda tools: 200_000)
        monkeypatch.setattr(chat, "_generate_summary", lambda msgs: "summary")
        monkeypatch.setattr(chat, "_count_tokens", lambda msgs, tools=None: 20_000)

        result = chat._prepare_messages()

        assert result == chat.req
        assert chat._auto_compressed is False


class TestDeepSeekPromptCache:
    def test_official_url(self):
        from opensquad.chat_api import apply_deepseek_prompt_cache, wants_deepseek_prompt_cache

        assert wants_deepseek_prompt_cache(True, "https://api.deepseek.com/v1", "deepseek-chat")
        params = apply_deepseek_prompt_cache(
            {},
            prompt_cache=True,
            base_url="https://api.deepseek.com/v1",
            model="deepseek-chat",
        )
        assert params["extra_body"]["chat_template_kwargs"]["cache"]["use"] is True

    def test_ark_model_name_without_deepseek_host(self):
        from opensquad.chat_api import apply_deepseek_prompt_cache, wants_deepseek_prompt_cache

        assert wants_deepseek_prompt_cache(
            True,
            "https://ark.cn-beijing.volces.com/api/v3",
            "deepseek-v4-pro",
        )
        params = apply_deepseek_prompt_cache(
            {},
            prompt_cache=True,
            base_url="https://ark.cn-beijing.volces.com/api/v3",
            model="deepseek-v4-pro",
        )
        assert params["extra_body"]["chat_template_kwargs"]["cache"]["use"] is True

    def test_opt_out_and_non_deepseek(self):
        from opensquad.chat_api import apply_deepseek_prompt_cache, wants_deepseek_prompt_cache

        assert not wants_deepseek_prompt_cache(False, "https://api.deepseek.com/v1", "deepseek-chat")
        assert not wants_deepseek_prompt_cache(True, "https://api.openai.com/v1", "gpt-4")
        params = apply_deepseek_prompt_cache(
            {"model": "gpt-4"},
            prompt_cache=True,
            base_url="https://api.openai.com/v1",
            model="gpt-4",
        )
        assert "extra_body" not in params

    def test_chat_api_default_enables_cache_flag(self, chat):
        assert chat._enable_prompt_cache is True

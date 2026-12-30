"""Intercept the actual provider request without contacting any model."""

import asyncio
import copy
from types import SimpleNamespace as NS

import pytest

from opensquad.chat_api import ChatAPI
from opensquad.claude_api import ClaudeAPI
from opensquad.google_api import GoogleAPI


class RequestCaptured(BaseException):
    """Escape SDK retry loops the instant the request reaches our fake client."""


@pytest.mark.parametrize("provider", [ChatAPI, ClaudeAPI, GoogleAPI])
@pytest.mark.parametrize("vision", [True, False])
def test_native_turn_only_passes_the_screenshot_once_to_vision_models(provider, vision):
    api = provider.__new__(provider)
    image = {"mimeType": "image/png", "data": "cGFnZS1waXhlbHM="}
    req = [{"role": "user", "content": "look"}, {"role": "assistant", "content": "calling tool"}]
    if provider is ChatAPI:
        req[-1]["tool_calls"] = [{"id": "id1", "type": "function", "function": {"name": "shot", "arguments": "{}"}}]
        req.append({"role": "tool", "tool_call_id": "id1", "content": "captured"})
    else:
        block = (
            {"type": "tool_result", "content": "captured", "tool_use_id": "id1"}
            if provider is ClaudeAPI
            else {"type": "functionResponse", "response": {"name": "shot", "response": {"content": "captured"}}}
        )
        req.append({"role": "user", "content": [block]})
    before = copy.deepcopy(req)
    sent = {}

    def capture(*args, **kwargs):
        sent["payload"] = args[0] if args else kwargs["messages"]
        raise RequestCaptured

    api.req = req
    api._prepare_messages = lambda: req
    api._sid_provider = api._user_id_provider = api.stream_parser = None
    api.model = "vision-test"
    api.base_url = "http://localhost"
    api.temperature = api.top_k = api.presence_penalty = api.frequency_penalty = 0
    api._prev_reasoning_content = ""
    api._stream_options_rejected = api.is_think = api._enable_prompt_cache = False
    api.is_audio_output = api.is_image_output = False
    api.is_img_model = vision
    api._ensure_client = lambda: NS(chat=NS(completions=NS(create=capture)))
    api.client = NS(messages=NS(stream=capture))
    api._genai = NS(
        GenerationConfig=lambda **kw: kw,
        GenerativeModel=lambda **kw: NS(start_chat=lambda **kw: NS(send_message=capture)),
    )
    with pytest.raises(RequestCaptured):
        asyncio.run(api.chat("", image_b64_list=[image], skip_add_user=True))
    assert req == before
    assert str(sent["payload"]).count(image["data"]) == int(vision)
    assert "captured" in str(sent["payload"])
    if not vision:
        return
    if provider is ChatAPI:
        assert sent["payload"][-2]["role"] == "tool"
        assert sent["payload"][-1]["content"][-1]["image_url"]["url"] == "data:image/png;base64," + image["data"]
    elif provider is GoogleAPI:
        assert "functionResponse" in sent["payload"][0]
        assert sent["payload"][-1]["inline_data"]["data"] == image["data"]
    else:
        assert sent["payload"][-1]["content"][0]["type"] == "tool_result"
        assert sent["payload"][-1]["content"][-1]["source"]["data"] == image["data"]

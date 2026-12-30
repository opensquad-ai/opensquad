"""Session-scoped runner properties shared by the serial and parallel loops."""

from typing import Any

from opensquad.session_parallel import TurnLocal, get_turn_local


class TurnState:
    """Resolve the active task's context on access, with a serial fallback."""

    _root_tl: TurnLocal
    _root_chat_api: Any

    def _active_tl(self) -> TurnLocal:
        tl = get_turn_local()
        return tl if tl is not None else self._root_tl

    @property
    def chat_api(self):
        api = self._active_tl().chat_api
        return api if api is not None else self._root_chat_api

    @chat_api.setter
    def chat_api(self, value):
        tl = get_turn_local()
        if tl is not None:
            tl.chat_api = value
            return
        self._root_chat_api = value
        self._root_tl.chat_api = value

    @property
    def _turn_sid(self) -> str:
        return self._active_tl().sid or getattr(self, "_fallback_turn_sid", "")

    @_turn_sid.setter
    def _turn_sid(self, value: str):
        self._active_tl().sid = value or ""
        if get_turn_local() is None:
            self._fallback_turn_sid = value or ""

    @property
    def _current_images(self):
        return self._active_tl().images

    @_current_images.setter
    def _current_images(self, value):
        self._active_tl().images = value if value is not None else []

    @property
    def _current_attachments(self):
        return self._active_tl().attachments

    @_current_attachments.setter
    def _current_attachments(self, value):
        self._active_tl().attachments = value if value is not None else []

    @property
    def _current_channel(self):
        return self._active_tl().channel

    @_current_channel.setter
    def _current_channel(self, value):
        self._active_tl().channel = value or ""

    @property
    def _current_source_chat_id(self):
        return self._active_tl().source_chat_id

    @_current_source_chat_id.setter
    def _current_source_chat_id(self, value):
        self._active_tl().source_chat_id = value or ""

    @property
    def _current_user_id(self):
        return self._active_tl().user_id

    @_current_user_id.setter
    def _current_user_id(self, value):
        self._active_tl().user_id = value or ""

    @property
    def _current_input_source(self):
        return self._active_tl().input_source

    @_current_input_source.setter
    def _current_input_source(self, value):
        self._active_tl().input_source = value or "unknown"

    @property
    def _current_turn(self):
        return self._active_tl().turn

    @_current_turn.setter
    def _current_turn(self, value):
        self._active_tl().turn = int(value or 0)

    @property
    def _current_round(self):
        return self._active_tl().round

    @_current_round.setter
    def _current_round(self, value):
        self._active_tl().round = int(value or 0)

    @property
    def _workflow_started_ms(self):
        return self._active_tl().workflow_started_ms

    @_workflow_started_ms.setter
    def _workflow_started_ms(self, value):
        self._active_tl().workflow_started_ms = float(value or 0)

    @property
    def _turn_started_ms(self):
        return self._active_tl().turn_started_ms

    @_turn_started_ms.setter
    def _turn_started_ms(self, value):
        self._active_tl().turn_started_ms = float(value or 0)

    @property
    def _current_tools(self):
        return self._active_tl().current_tools

    @_current_tools.setter
    def _current_tools(self, value):
        self._active_tl().current_tools = value

    @property
    def _current_tool_choice(self):
        return self._active_tl().current_tool_choice

    @_current_tool_choice.setter
    def _current_tool_choice(self, value):
        self._active_tl().current_tool_choice = value or "auto"

    @property
    def _last_user_input(self):
        return self._active_tl().last_user_input

    @_last_user_input.setter
    def _last_user_input(self, value):
        self._active_tl().last_user_input = value or ""

    # ── Per-turn counters ───────────────────────────────────────────────
    # These three were the last bare ``self._x`` per-turn fields: every
    # concurrent session in this process shared them, so pane A resetting a
    # streak while pane B was mid-turn silently discarded B's count (the exact
    # lost-update shape of a shared counter across ``await`` points). They now
    # follow the same ContextVar proxy as the other per-turn state above.
    @property
    def _auth_fallback_used(self) -> bool:
        return self._active_tl().auth_fallback_used

    @_auth_fallback_used.setter
    def _auth_fallback_used(self, value) -> None:
        self._active_tl().auth_fallback_used = bool(value)

    @property
    def _format_error_streak(self) -> int:
        return self._active_tl().format_error_streak

    @_format_error_streak.setter
    def _format_error_streak(self, value) -> None:
        self._active_tl().format_error_streak = int(value or 0)

    @property
    def _repetition_rewind_count(self) -> int:
        return self._active_tl().repetition_rewind_count

    @_repetition_rewind_count.setter
    def _repetition_rewind_count(self, value) -> None:
        self._active_tl().repetition_rewind_count = int(value or 0)

    @property
    def _tool_result_images(self):
        return self._active_tl().tool_result_images

    @_tool_result_images.setter
    def _tool_result_images(self, value):
        self._active_tl().tool_result_images = value if value is not None else []

    @property
    def _tool_result_image_paths(self):
        return self._active_tl().tool_result_image_paths

    @_tool_result_image_paths.setter
    def _tool_result_image_paths(self, value):
        self._active_tl().tool_result_image_paths = value if value is not None else []

    @property
    def _dynamic_context_prefix(self):
        return self._active_tl().dynamic_context_prefix

    @_dynamic_context_prefix.setter
    def _dynamic_context_prefix(self, value):
        self._active_tl().dynamic_context_prefix = value or ""

    @property
    def _streamed_user_text(self):
        return self._active_tl().streamed_user_text

    @_streamed_user_text.setter
    def _streamed_user_text(self, value):
        self._active_tl().streamed_user_text = value if value is not None else []

    @property
    def _streamed_user_tag(self):
        return self._active_tl().streamed_user_tag

    @_streamed_user_tag.setter
    def _streamed_user_tag(self, value):
        self._active_tl().streamed_user_tag = value

    @property
    def _current_group_id(self):
        return self._active_tl().group_id

    @_current_group_id.setter
    def _current_group_id(self, value):
        self._active_tl().group_id = value or ""

    @property
    def _in_task(self):
        return self._active_tl().in_task

    @_in_task.setter
    def _in_task(self, value):
        self._active_tl().in_task = bool(value)

    @property
    def _awaiting_user_reply(self):
        return self._active_tl().awaiting_user_reply

    @_awaiting_user_reply.setter
    def _awaiting_user_reply(self, value):
        self._active_tl().awaiting_user_reply = bool(value)

    @property
    def _last_user_msg_from_to_user(self):
        return self._active_tl().last_user_msg_from_to_user

    @_last_user_msg_from_to_user.setter
    def _last_user_msg_from_to_user(self, value):
        self._active_tl().last_user_msg_from_to_user = bool(value)

    @property
    def _auto_continue_retries(self):
        return self._active_tl().auto_continue_retries

    @_auto_continue_retries.setter
    def _auto_continue_retries(self, value):
        self._active_tl().auto_continue_retries = int(value or 0)

    @property
    def _tool_result_generated(self):
        return self._active_tl().tool_result_generated

    @_tool_result_generated.setter
    def _tool_result_generated(self, value):
        self._active_tl().tool_result_generated = bool(value)

    @property
    def _parallel_scheduled_mode(self):
        return self._active_tl().parallel_scheduled_mode

    @_parallel_scheduled_mode.setter
    def _parallel_scheduled_mode(self, value):
        self._active_tl().parallel_scheduled_mode = bool(value)

    @property
    def _sched_any_tool(self):
        return self._active_tl().sched_any_tool

    @_sched_any_tool.setter
    def _sched_any_tool(self, value):
        self._active_tl().sched_any_tool = bool(value)

    @property
    def _sched_continue_count(self):
        return self._active_tl().sched_continue_count

    @_sched_continue_count.setter
    def _sched_continue_count(self, value):
        self._active_tl().sched_continue_count = int(value or 0)

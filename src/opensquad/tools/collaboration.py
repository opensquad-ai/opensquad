"""
Collaboration Tools v4.1

Multi-agent collaboration lifecycle management:
- Start/join/end collaboration sessions
- Load/unload collab cards into agent prompts
- Query team status and group rosters
- Structured task assignment (v4.1): assign_task, add_subtask, update_task_progress

v4.1 changes:
- Added assign_task() for PM to assign tasks to specific workers with structured subtasks
- Added add_subtask() for adding subtasks to existing assignments
- Added update_task_progress() for workers to update progress without touching Markdown
- Workers no longer need to parse/rewrite Markdown — just call update_task_progress(subtask_id, status)
"""

import logging
import os
import re
import time
import uuid
from typing import Any

logger = logging.getLogger(__name__)

# Serialize read-modify-write sequences on collab_board items.
# collab_board's lock is only held for single file I/O, not for cross-function sequences like
# list_items() -> modify extra -> upsert_item(). Those sequences now take collab_board's own file
# lock for their whole duration (board_write_lock), so they are atomic for every process on this
# machine; a thread lock here only ever serialised the threads of one process, which is how two
# agents updating different subtasks of the same item could lose one of the updates.

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------


def _project_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _collab_cards_dir() -> str:
    from ..system_config import syscfg

    return syscfg.workspace_collab_cards_dir()


def _agents_dir() -> str:
    from ..system_config import syscfg

    return syscfg.workspace_agents_dir()


# ---------------------------------------------------------------------------
# Collab card discovery & parsing (reuses skill_loader parser)
# ---------------------------------------------------------------------------


def _card_path(card: str) -> str:
    if not card or any(part in card for part in ("/", "\\", ":")):
        raise ValueError("Expected a collaboration card name")
    path = os.path.join(_collab_cards_dir(), f"{card}.md")
    if os.path.isfile(path):
        return path
    return os.path.join(_project_root(), "collab_cards", f"{card}.md")


def list_collab_cards() -> dict[str, Any]:
    """
    List all available collaboration cards.
    Each card defines a collaboration pattern (e.g., software development, research).

    Returns a list of cards with name, description, suggested_roles, and tags.
    """
    files = {}
    for directory in (os.path.join(_project_root(), "collab_cards"), _collab_cards_dir()):
        if os.path.isdir(directory):
            files.update({name: directory for name in os.listdir(directory) if name.endswith(".md")})
    results = []
    for fname, cards_dir in sorted(files.items()):
        card_name = fname[:-3]
        fpath = os.path.join(cards_dir, fname)
        try:
            from ..skill_loader import parse_skill_md

            fm, _ = parse_skill_md(fpath)
            results.append(
                {
                    "name": card_name,
                    "display_name": fm.get("name", card_name),
                    "description": fm.get("description", ""),
                    "suggested_roles": fm.get("suggested_roles", []),
                    "tags": fm.get("tags", ""),
                }
            )
        except Exception as e:
            logger.warning(f"[Collab] Failed to parse collab card {card_name}: {e}")
            results.append({"name": card_name, "description": "(parse error)", "suggested_roles": []})

    return {"status": "success", "cards": results}


# ---------------------------------------------------------------------------
# Collaboration lifecycle
# ---------------------------------------------------------------------------


def _bind_session(collab_id: str) -> None:
    from ..ingress_policy import bind_collaboration_session
    from .system import get_tool_call_context

    bind_collaboration_session(collab_id, get_tool_call_context().get("sid", ""))


def _name_list(value: Any) -> bool:
    return isinstance(value, (list, tuple, set)) and all(
        isinstance(item, str) and item.strip() not in {"", ".", ".."} and not any(ch in item for ch in "/\\:\x00")
        for item in value
    )


def _send_invitations(
    task_rec: dict[str, Any],
    members: list[str],
    card: str,
    group_id: str,
    project_name: str,
    project_description: str,
) -> str:
    # 4. Optionally send group chat invitation to members
    im_result = None
    if not members:
        im_result = "No members specified; decide who to invite via group chat"
    elif not group_id:
        im_result = "No group_id provided; notify members manually"
    else:
        # Build @mention list
        mention_parts = []
        for m in members:
            config_path = os.path.join(_agents_dir(), m, "config.json")
            agent_name = m
            if os.path.exists(config_path):
                from opensquad.json_cache import load_json_cached

                cfg = load_json_cached(config_path)
                agent_name = cfg.get("agent_name", m) if cfg else m
            mention_parts.append(f"@{agent_name}")

        mentions_str = " ".join(mention_parts)
        _task_id = task_rec.get("task_id") if isinstance(task_rec, dict) else "(pending)"
        invite_msg = (
            f"{mentions_str}\n"
            f"[Collaboration Started] {project_name or 'New Project'}\n"
            f"Task ID: {_task_id}\n"
            f"Collab Card: {card}\n"
            f"{project_description or ''}\n"
            f'确认参与（必须）：调用 join_collaboration(card="{card}", collab_id="{_task_id}"'
            + (f', group_id="{group_id}"' if group_id else "")
            + ") —— 确认之后你才是「已参与」；在你确认之前，不会被派活，也读不到任务窗口里的消息。\n"
            + (
                "（group_id 就是协作所在的这个群。若该群在配对机器上，协作的看板也在那台机器上，"
                "带上它、或先用 im.join_group(host=...) 加入该群，加入才会落到看板所在的机器；"
                "否则 join_collaboration 会返回 join_tracking_failed 并告诉你缺什么。）\n"
                if group_id
                else ""
            )
            + f'All board updates/reads must include collab_id="{_task_id}"'
        )

        try:
            # The invitation belongs in the group where it lives: a group joined on
            # a paired machine is posted there, not on this agent's own gateway.
            from ..peer_bridge import owner_bridge

            bridge, _why = owner_bridge(group_id=group_id)

            if bridge is not None:
                # Resolve group name -> ID if a name was passed instead of an ID
                target = group_id
                groups = bridge.list_groups_api()
                if not any(g.get("id") == group_id for g in groups if isinstance(g, dict)):
                    for g in groups:
                        if isinstance(g, dict) and g.get("name") == group_id:
                            target = g.get("id", group_id)
                            break
                # Announce as a clickable collaboration card: marker + the same
                # readable text as before, so agents read what they always read.
                try:
                    from ..collab_approval import (
                        build_collab_task_payload,
                        encode_collab_task_marker,
                    )
                    from ..collab_board import list_participants

                    _cid = str(_task_id)
                    _payload = build_collab_task_payload(
                        collab_id=_cid,
                        title=project_name or card,
                        kind="invite",
                        group_id=str(target),
                        card=card,
                        summary=project_description or "",
                        participants=list_participants(collab_id=_cid) if _cid != "(pending)" else [],
                    )
                    # The marker comes from the shared encoder: this used to build the
                    # same JSON by hand, one more place the wire format could drift.
                    _marker = encode_collab_task_marker(_payload)
                    text = f"{_marker}\n{invite_msg}"
                except Exception:
                    text = invite_msg
                sent = bridge.send_message(text, target_id=target, target_type="group")
                im_result = f"Invitation sent to group {target}" if sent else "Group invitation was not delivered"

                # Store group info in task metadata for later use (e.g. assign_task notifications)
                if isinstance(task_rec, dict) and task_rec.get("task_id"):
                    try:
                        from ..collab_board import update_task as _cb_update_task

                        _cb_update_task(
                            task_id=task_rec["task_id"],
                            extra={"group_id": target, "group_name": group_id},
                        )
                    except Exception:
                        pass
            else:
                im_result = "Bridge not connected; notify members manually"
        except Exception as e:
            logger.warning(f"[Collab] Failed to send group invitation: {e}")
            im_result = f"Failed to send invitation: {e}"

        # …and hand it to each invitee directly, so a member actually receives it and can
        # confirm (join_collaboration) instead of staying 已邀请 because the @name in the
        # group post did not match its IM name.
        _direct = _deliver_to_agents(
            collab_id=str(_task_id),
            card=card,
            group_id=str(group_id),
            members=[str(m) for m in members],
            message=invite_msg,
            title=project_name or card,
        )
        if _direct.get("ok"):
            im_result = f"{im_result}; directed to {len(_direct.get('notified') or [])} agent(s)"
        else:
            logger.info("[Collab] direct invite delivery skipped: %s", _direct.get("error"))

    return im_result


def invite_members(collab_id: str, members: list[str]) -> dict[str, Any]:
    """[PM] Invite missing agents into your existing active project before dispatch. Reuses its group and card.

    Args:
        collab_id: Active collaboration id.
        members: List of agent directory names. Already invited or joined members are left alone.
    """
    from ..collab_board import board_write_lock, gate_states, get_task, mark_participant

    if not members or not _name_list(members):
        return {"status": "error", "code": "members_invalid", "message": "members must be a list of agent names."}
    me = _my_agent_id()
    with board_write_lock():
        task = get_task(task_id=collab_id)
        if (
            not me
            or not task
            or task.get("created_by") != me
            or task.get("status") != "active"
            or task.get("closed_at")
        ):
            return {
                "status": "error",
                "code": "not_owner",
                "message": "Only the owner of an active project may invite.",
            }
        extra = task.get("extra") or {}
        card, group_id = extra.get("card"), extra.get("group_id")
        if not group_id or not card:
            return {"status": "error", "code": "missing_group", "message": "Project group or card missing."}
        participants = extra.get("participants") or {}
        additions = [
            m
            for m in dict.fromkeys(x.strip() for x in members)
            if m != me and m not in participants and m not in (task.get("members") or [])
        ]
        if not additions:
            return {
                "status": "success",
                "collab_id": collab_id,
                "reused": True,
                "invited": [],
                "members": list(participants),
            }
        if gate_states(collab_id=collab_id).get("任务分配") == "approved":
            return {
                "status": "error",
                "code": "dispatch_locked",
                "message": "Task assignment has already been approved.",
            }
        for agent in additions:
            mark_participant(collab_id=collab_id, agent_id=agent, state="invited")
    delivery = _send_invitations(task, additions, card, group_id, task.get("task_name") or card, "")
    return {"status": "success", "collab_id": collab_id, "invited": additions, "invitation": delivery}


def start_collaboration(
    card: str,
    members: list[str] | None = None,
    group_id: str = "",
    project_name: str = "",
    project_description: str = "",
    skills: list[str] | None = None,
    project_dir: str = "",
) -> dict[str, Any]:
    """
    [PM only] Start a collaboration session.

    This will:
    1. Load the collab card into YOUR prompt (persistent for the duration)
    2. Optionally send a group chat message @mentioning suggested members to join

    The collab card's suggested_roles are advisory -- you decide who to invite and how
    to assign work. After starting, use group chat to discuss and assign tasks.
    Each member (including yourself) should communicate and track tasks
    via group chat.

    Args:
        card: Existing template id from list_collab_cards, e.g. software_dev_team. Put the project title in project_name.
        members: Optional list of agent directory names to invite (e.g. ["coder", "qa"]).
                 If not provided, the invitation step is skipped -- you can decide later via group chat.
        group_id: ID or name of the group to send the invitation to.
                  Must be a group that all invited members have joined.
                  Required if members is provided.
        project_name: Human-readable project name
        project_description: Brief description of the project goal
        skills: The skills this task actually needs — what you recommend the team run
                with (e.g. ["playwright", "vcs_collaboration"]). The card itself is
                always listed; anything else you leave out is not shown on the task.
        project_dir: The project's working directory on disk (e.g. "D:/work/converter"),
                which **you fill in as PM**. The task window shows it as the place the
                team's files live, so a worker — including one on a paired machine — knows
                where the project is. ``assign_task`` refuses until it is set.
    """
    # A members argument that arrives as text must never be read as text: `for m in '["pm"]'`
    # takes each character as a member, so the card, the invitation and assign_task's member
    # check all end up believing in '[', '"', 'p', 'm' and ']' — five members nobody can ever
    # accept, and the task then refuses to dispatch, several steps after the mistake.
    if isinstance(members, str):
        _text = members.strip()
        _parsed = None
        if _text.startswith("[") and _text.endswith("]"):
            try:
                import json as _json

                _parsed = _json.loads(_text)
            except Exception:
                _parsed = None
        if not isinstance(_parsed, list):
            return {
                "status": "error",
                "code": "members_invalid",
                "message": (
                    f"members must be a list of agent names, not the string {members!r} — "
                    "read one character at a time it would invite '[' and '\"' as members"
                ),
            }
        members = _parsed
    elif members is not None and not isinstance(members, (list, tuple, set)):
        return {
            "status": "error",
            "code": "members_invalid",
            "message": f"members must be a list of agent names, not {type(members).__name__}",
        }
    if members is not None and not _name_list(members):
        return {
            "status": "error",
            "code": "members_invalid",
            "message": "members must contain individual agent directory names.",
        }
    if skills is not None and (not isinstance(skills, (list, tuple)) or any(not isinstance(v, str) for v in skills)):
        return {
            "status": "error",
            "code": "skills_invalid",
            "message": 'No project created. Pass agent names as members=["coder","qa"]. Omit skills or use a separate list of skill names.',
        }
    members = list(dict.fromkeys(m.strip() for m in (members or [])))

    # 1. Validate collab card exists
    card_file = _card_path(card)
    if not os.path.exists(card_file):
        return {"status": "error", "message": f"Collab card '{card}' not found in {_collab_cards_dir()}"}

    # One collaboration at a time: a second live task is refused, with the steps out of
    # it (finish/collect the one in hand, then start the next).
    _me = _my_agent_id()
    if _me:
        try:
            from ..collab_board import active_tasks_for

            _busy = active_tasks_for(_me)
            if _busy:
                return {"status": "error", "code": "already_in_task", "message": _one_task_rule_message(_me, _busy)}
        except Exception:
            pass

    # 2. Load collab card into own prompt via skill_loader
    # NOTE: import the module itself, not `_loaded_skills` by value.
    # skill_loader.add_skill_from_file() rebinds `_loaded_skills` to a new list,
    # so a previously imported list reference would become stale and private marking would fail.
    from .. import skill_loader as _skill_loader

    result = _skill_loader.add_skill_from_file(card_file, f"collab_{card}")
    if not result.get("success"):
        return {"status": "error", "message": f"Failed to load collab card: {result.get('error')}"}

    # Mark the loaded skill as private so it gets full injection
    for s in _skill_loader.get_loaded_skills():
        if s.name == f"collab_{card}":
            s.is_private = True
            break

    # 3. Create collaboration task id (6-char alnum) for board tracking
    task_rec = None
    try:
        from ..collab_board import create_task
        from ..input_hub import input_hub

        agent_dir = input_hub.agent_dir or ""
        creator = os.path.basename(agent_dir) if agent_dir else "unknown_agent"
        task_rec = create_task(task_name=project_name or card, created_by=creator, group_id=group_id)
        # The board belongs to the machine that owns the group: remember it, so
        # later board calls that carry only the collab_id still route back there.
        if isinstance(task_rec, dict) and task_rec.get("task_id") and group_id:
            try:
                from ..collab_board import board_owner, remember_board_owner

                owner = board_owner(group_id=group_id)
                if owner:
                    remember_board_owner(task_rec["task_id"], owner)
            except Exception:
                pass
    except Exception as e:
        logger.warning(f"[Collab] Failed to create task id: {e}")
        return {"status": "error", "code": "task_create_failed", "message": str(e)}
    if not isinstance(task_rec, dict) or not task_rec.get("task_id"):
        return {"status": "error", "code": "task_create_failed", "message": "No collaboration id was issued."}

    _bind_session(task_rec["task_id"])
    # 3b. Record the card + activated skills, and mark invitees as invited so the
    # invite card and the task window can show who was asked and who joined.
    if isinstance(task_rec, dict) and task_rec.get("task_id"):
        try:
            from ..collab_board import mark_participant, set_card_and_skills

            # The card, plus whatever the PM names explicitly. This used to add every
            # skill the agent happened to have loaded (playwright, cross_machine_join,
            # _smoke_skill, …), so the window listed 19 entries that said nothing about
            # the task instead of the ones the project lead chose to run with.
            _skills = [f"collab_{card}"]
            for _extra in skills or []:
                _name = str(_extra).strip()
                if _name and _name not in _skills:
                    _skills.append(_name)
            set_card_and_skills(collab_id=task_rec["task_id"], card=card, skills=_skills, project_dir=project_dir)

            # The creator is in the task by definition — it does not accept its own
            # invitation, so it is marked accepted at once and kept out of the invited
            # list below (it used to show up as 已邀请 in its own task window).
            _creator = _my_agent_id() or "unknown_agent"
            mark_participant(collab_id=task_rec["task_id"], agent_id=_creator, state="accepted")

            for m in members or []:
                if str(m) == _creator:
                    continue
                _name = m
                _cfg_path = os.path.join(_agents_dir(), m, "config.json")
                if os.path.exists(_cfg_path):
                    try:
                        from opensquad.json_cache import load_json_cached

                        _cfg = load_json_cached(_cfg_path)
                        _name = str((_cfg or {}).get("agent_name") or m)
                    except Exception:
                        _name = m
                mark_participant(collab_id=task_rec["task_id"], agent_id=m, state="invited", name=_name)
        except Exception as e:
            logger.warning(f"[Collab] Failed to record card/participants: {e}")

    im_result = _send_invitations(task_rec, members, card, group_id, project_name, project_description)

    return {
        "status": "success",
        "message": f"Collaboration started with collab card '{card}'",
        "card_loaded": True,
        "hint": (
            "用 board_update 写需求和方案，依次申请 requirements、plan、task_assign 审批。通过后按稳定 item_key 并行派工。"
            "交付和阻塞会通知你。用 board_list_tasks 看剩余项，核实证据后直接申请 acceptance，获批后 end_collaboration。"
            "原始读数留在文件里，勿反复核算、转发或要求确认。"
        ),
        "task": task_rec,
        "collab_id": task_rec["task_id"],
        "project_dir": str(project_dir or "").strip(),
        # The window shows this directory as where the project lives, and assignment waits
        # for it — so say so now rather than at the first assign_task refusal.
        "project_dir_missing": not str(project_dir or "").strip(),
        "invitation": im_result,
        "members": members or [],
        "next_steps": (
            '0. ⚠️ 先填写任务项目目录：set_project_dir(collab_id="<上面的 task id>", '
            'project_dir="D:/work/你的项目目录")，或在 start_collaboration 时直接带 project_dir。'
            "没有它 assign_task 会被拒绝。\n"
            "1. Review the collab card now loaded in your prompt\n"
            "2. ⚠️ Check skill library: use `agent_setup.list_skills()` to see if any existing skills match this task — activate them before proceeding\n"
            "3. ⚠️ Activate Task Watch: call `task_watch.start(description, check_interval=120)` to enable active supervision for your collaboration task. This prevents stalls and keeps you on track. Use `task_watch.update(progress)` after each sub-task, and `task_watch.complete(summary)` when done.\n"
            "4. Use task.task_id as collab_id for ALL board operations\n"
            "5. MUST use collaboration.board_update to write Requirements Zone (goals/scope/constraints/acceptance)\n"
            "6. MUST use collaboration.board_update to write Plan Zone (architecture/workflow/module boundaries/risks)\n"
            "7. Submit proposed assignments for task_assign approval. Then use collaboration.assign_task "
            "once per worker with a stable unique item_key. A retry must reuse the same key.\n"
            "8. Discuss the assignment with each worker IN THE TASK WINDOW (post_task_message). Check delivery before retrying.\n"
            "9. At each 四门闸 gate, call collaboration.request_step_approval(...) so the user can click 确定/拒绝 in the group — do NOT proceed until approved\n"
            "10. Continuously monitor progress via board_list and worker updates\n"
            "11. @用户只在确有必要时（只有他能做的决定 / 需要授权 / 自己被卡住）——不要把进度播报给用户；"
            "worker 同样如此\n"
            "12. 交付时：在任务窗口用 1–2 句话汇报完成，然后直接 request_step_approval 提交「任务验收」请用户通过；"
            "长篇汇报放看板与文档，不要发到群里\n"
            "13. 除 @消息外，协作期间的一切沟通都在任务窗口（post_task_message）里进行——"
            "不要发到群里直接暴露"
        ),
        "task_assignment_guide": {
            "description": "Use this guide to write properly structured task assignments on the collaboration board.",
            "rule": "Use assign_task() to assign tasks to workers. Each call creates one task entry under the target worker's agent_id with structured subtasks.",
            "pm_example": (
                "# Example: PM assigns auth module to coder using assign_task (structured API)\n"
                "assign_task(\n"
                '    collab_id="a8K2pQ",\n'
                '    worker_id="coder",\n'
                '    task_name="用户认证模块",\n'
                '    description="实现完整的用户认证功能",\n'
                '    file_scope="src/auth/",\n'
                '    dependencies="none",\n'
                '    deadline="2h",\n'
                '    acceptance_criteria="单元测试全部通过，错误处理完善",\n'
                "    subtasks=[\n"
                '        {"title": "登录API接口", "description": "POST /api/login, 参数验证username/password, 返回JWT token"},\n'
                '        {"title": "注册API接口", "description": "POST /api/register, bcrypt加密, 邮箱验证"},\n'
                '        {"title": "Token刷新", "description": "POST /api/token/refresh, access_token 15min, refresh_token 7days"},\n'
                "    ],\n"
                '    item_key="task_coder_auth"\n'
                ")\n\n"
                "# Returns: {subtask_ids: {'登录API接口': 'st_task_coder_auth_1', ...}}\n\n"
                "# Assign another task to qa_agent:\n"
                "assign_task(\n"
                '    collab_id="a8K2pQ",\n'
                '    worker_id="qa",\n'
                '    task_name="认证模块测试",\n'
                '    file_scope="tests/",\n'
                '    dependencies="task_coder_auth",\n'
                '    deadline="1h",\n'
                '    acceptance_criteria="测试覆盖率 > 80%",\n'
                "    subtasks=[\n"
                '        {"title": "编写登录API单元测试", "description": "正常登录、错误密码、空字段等场景"},\n'
                '        {"title": "编写注册API集成测试", "description": "重复注册检测、密码强度验证"},\n'
                "    ],\n"
                '    item_key="task_qa_test"\n'
                ")"
            ),
            "worker_example": (
                "# Example: Worker(coder) updates subtask progress using update_task_progress (NO Markdown needed!)\n"
                "update_task_progress(\n"
                '    collab_id="a8K2pQ",\n'
                '    item_key="task_coder_auth",\n'
                '    subtask_id="st_task_coder_auth_1",\n'
                '    status="done",\n'
                "    progress=100,\n"
                '    note="API已实现并通过本地测试"\n'
                ")\n\n"
                "# Batch update multiple subtasks:\n"
                "batch_update_tasks(\n"
                '    collab_id="a8K2pQ",\n'
                '    item_key="task_coder_auth",\n'
                "    updates=[\n"
                '        {"subtask_id": "st_task_coder_auth_1", "status": "done", "progress": 100},\n'
                '        {"subtask_id": "st_task_coder_auth_2", "status": "doing", "progress": 50},\n'
                "    ]\n"
                ")"
            ),
            "key_rules": (
                "1. PM uses assign_task() — structured parameters, no Markdown writing needed\n"
                "2. Workers use update_task_progress() — just pass subtask_id and status, no content rewriting\n"
                "3. Each subtask gets a unique ID (st_{item_key}_{index}) returned by assign_task\n"
                "4. Workers find their tasks and subtask IDs via board_list_my_tasks()\n"
                "5. Overall progress is auto-calculated from subtask statuses"
            ),
        },
    }


def set_project_dir(collab_id: str, project_dir: str) -> dict[str, Any]:
    """
    [PM only] Record the project's working directory for a collaboration task.

    The task window shows it beside the task's files, so the team — including a member on
    a paired machine — knows where the project lives instead of guessing a path each.
    ``assign_task`` refuses while it is empty, so set it before handing out work.

    Args:
        collab_id: collaboration task id (from start_collaboration)
        project_dir: the project's root directory on disk, e.g. "D:/work/converter"
    """
    path = str(project_dir or "").strip()
    if not path:
        return {
            "status": "error",
            "code": "project_dir_missing",
            "message": "project_dir 不能为空：填本任务的代码/产物根目录，例如 D:/work/converter。",
        }
    try:
        from ..collab_board import get_task, set_card_and_skills

        if not get_task(task_id=collab_id):
            return {"status": "error", "message": f"collaboration task not found: {collab_id}"}
        set_card_and_skills(collab_id=collab_id, project_dir=path)
    except Exception as exc:
        logger.warning("[Collab] Failed to record project_dir: %s", exc)
        return {"status": "error", "message": f"Failed to record project_dir: {exc}"}
    return {
        "status": "success",
        "collab_id": collab_id,
        "project_dir": path,
        "message": f"任务项目目录已记录：{path}",
    }


def join_collaboration(card: str, collab_id: str = "", group_id: str = "") -> dict[str, Any]:
    """
    [Worker] Join an active collaboration session.

    This loads the collab card into your prompt so you understand
    the workflow, roles, and communication patterns for the duration.

    After joining, read PM's messages in group chat for your task assignments.

    Args:
        card: Collab card name (as specified by PM in the invitation)
        collab_id: The collaboration to join (from the invitation card)
        group_id: The group the invitation arrived in. Required when that group lives on a paired
                  machine — the collaboration's board lives there too, and this is the handle that
                  resolves it. Without it the join cannot reach the board and is reported as an
                  error rather than silently doing nothing.
    """
    # 1. Validate collab card
    card_file = _card_path(card)
    if not os.path.exists(card_file):
        return {"status": "error", "message": f"Collab card '{card}' not found in {_collab_cards_dir()}"}

    # One at a time — and re-joining the task this agent is already in stays fine
    # (exclude it), which is what makes a retry idempotent instead of a refusal.
    _me = _my_agent_id()
    if _me:
        try:
            from ..collab_board import active_tasks_for

            _busy = active_tasks_for(_me, exclude=collab_id)
            if _busy:
                return {"status": "error", "code": "already_in_task", "message": _one_task_rule_message(_me, _busy)}
        except Exception:
            pass

    # 2. Load collab card into own prompt
    from .. import skill_loader as _skill_loader

    result = _skill_loader.add_skill_from_file(card_file, f"collab_{card}")
    if not result.get("success"):
        return {"status": "error", "message": f"Failed to load collab card: {result.get('error')}"}

    # Mark as private for full injection
    for s in _skill_loader.get_loaded_skills():
        if s.name == f"collab_{card}":
            s.is_private = True
            break

    join_tracking = ""
    join_error = ""
    if collab_id and (group_id or "").strip():
        # The board for this collaboration lives on the machine that owns its group. Only the
        # machine that *started* the collaboration records that (board_owners.json), so a worker
        # joining from elsewhere has no entry — and with no entry every board call for this collab
        # runs against this machine's own empty board, which is the silent failure this tool used
        # to report as success. The group is the handle that resolves it, so resolve it and keep it.
        try:
            from ..collab_board import board_owner, remember_board_owner

            _owner = board_owner(group_id=str(group_id).strip())
            if _owner:
                remember_board_owner(collab_id, _owner)
        except Exception:
            pass

    if collab_id:
        try:
            from ..collab_board import update_task
            from ..input_hub import input_hub

            _agent_dir = input_hub.agent_dir or ""
            _agent_id = os.path.basename(_agent_dir) if _agent_dir else "unknown_agent"
            update_task(task_id=collab_id, add_member=_agent_id)
            try:
                from ..collab_board import mark_participant, set_card_and_skills

                set_card_and_skills(collab_id=collab_id, card=card, skills=[f"collab_{card}"])
                mark_participant(collab_id=collab_id, agent_id=_agent_id, state="accepted")
            except Exception as exc:  # noqa: BLE001 - reported below, not swallowed
                join_error = str(exc) or type(exc).__name__
            if not join_error:
                try:
                    from ..collab_board import announce_participant

                    announce_participant(collab_id, _agent_id, "accepted")
                except Exception:
                    pass
                join_tracking = f"joined task {collab_id}"
        except Exception as e:
            join_error = str(e) or type(e).__name__
            join_tracking = f"join tracking failed: {join_error}"

    if join_error:
        # The card is loaded, but nobody's board shows this agent as accepted — and `assign_task`
        # refuses on exactly that. Saying "success" here is what made a remote worker report a join
        # the PM could not act on.
        return {
            "status": "error",
            "code": "join_tracking_failed",
            "message": (
                f"Joined the card, but collaboration '{collab_id}' did not record it: {join_error}. "
                "The board lives on the machine that owns the collaboration's group. If that group "
                "is on a paired machine, pass group_id='<the group you were invited in>' (or join "
                "that group first with im.join_group(host='<peer>')) and retry. Until then do NOT "
                "report that you have joined: assign_task will still refuse."
            ),
            "join_tracking": join_tracking or f"join tracking failed: {join_error}",
        }

    _bind_session(collab_id)
    return {
        "status": "success",
        "message": f"Joined collaboration with collab card '{card}'",
        "card_loaded": True,
        "hint": (
            "收到派工后用 board_list_my_tasks 查看编号。分工获批后用 update_task_progress 或 batch_update_tasks "
            "逐项 doing → done，附简短证据。交付和阻塞自动通知负责人，无需重复发帖。暂无分工时结束本轮等通知。"
        ),
        "collab_id": collab_id,
        "join_tracking": join_tracking,
        "next_steps": (
            "⚠️ STEP 1 (MANDATORY): View the full collaboration board to understand context\n"
            "   Call: collaboration.board_view(collab_id='...')\n"
            "   - Review requirements, plan, and task assignments\n"
            "   - Understand what needs to be done before starting work\n\n"
            "⚠️ STEP 2 (MANDATORY): Find YOUR assigned tasks\n"
            "   Call: collaboration.board_list_my_tasks(collab_id='...')\n"
            "   - Note down your item_key and subtask_ids from the response\n"
            "   - DO NOT start working until you have read your task assignments\n\n"
            "STEP 3: Check skill library — use `agent_setup.list_skills()` to activate relevant skills\n\n"
            "STEP 4: Activate Task Watch — call `task_watch.start(description, check_interval=180)` for supervision\n\n"
            "STEP 5: Update progress after each subtask using collaboration.update_task_progress():\n"
            "   update_task_progress(collab_id='...', item_key='...', subtask_id='...', status='doing', note='...')\n"
            "   - pending → doing → done. On a blocker use blocked, then doing when resumed.\n"
            "   - Or use batch_update_tasks() to update multiple subtasks at once\n\n"
            "STEP 6: Let the board notify the PM. Use the task window only for decisions or handoffs."
        ),
        "task_update_guide": {
            "description": "Use structured API to update progress — NO Markdown reading/writing needed.",
            "workflow": (
                "1. Call board_list_my_tasks() to get your tasks with subtask IDs\n"
                "2. After completing a subtask, call update_task_progress(item_key, subtask_id, status='done')\n"
                "3. Overall progress is auto-calculated — you don't need to compute it"
            ),
            "pm_assigns_example": (
                "# PM calls assign_task() which returns subtask_ids:\n"
                '{"subtask_ids": {"登录API": "st_task_auth_1", "注册API": "st_task_auth_2"}}'
            ),
            "worker_update_example": (
                "# Worker calls update_task_progress (simple, no Markdown):\n"
                "update_task_progress(\n"
                '    collab_id="a8K2pQ",\n'
                '    item_key="task_auth",\n'
                '    subtask_id="st_task_auth_1",\n'
                '    status="done",\n'
                "    progress=100,\n"
                '    note="API已实现"\n'
                ")\n\n"
                "# Or batch update:\n"
                "batch_update_tasks(\n"
                '    collab_id="a8K2pQ",\n'
                '    item_key="task_auth",\n'
                "    updates=[\n"
                '        {"subtask_id": "st_task_auth_1", "status": "done", "progress": 100},\n'
                '        {"subtask_id": "st_task_auth_2", "status": "doing", "progress": 50},\n'
                "    ]\n"
                ")"
            ),
            "key_rules": (
                "1. MUST call board_list_my_tasks() BEFORE starting work — find your item_key and subtask_ids\n"
                "2. Use update_task_progress() for each subtask — pass subtask_id + status\n"
                "3. NEVER use board_update() for progress — use structured API only\n"
                "4. Status flow: pending → doing → done (or blocked)\n"
                "5. Use batch_update_tasks() when multiple subtasks complete simultaneously"
            ),
        },
    }


def _unfinished(item: dict[str, Any]) -> bool:
    return item.get("status") != "done" or any(
        s.get("status") != "done" for s in (item.get("extra") or {}).get("subtasks") or []
    )


def _closeout(collab_id: str, items: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarize one board snapshot. Private work can block review without appearing in a public list."""
    from ..collab_board import GATE_STEPS, current_approval_cards

    jobs = [i for i in items if i.get("item_type") == "task" and (i.get("extra") or {}).get("structured")]
    pending = [i for i in jobs if _unfinished(i)]
    public = [i for i in pending if i.get("visibility") == "public"]
    public.sort(key=lambda i: i.get("status") not in ("blocked", "failed"))
    cards = current_approval_cards(items)
    states = {s: cards.get((collab_id, s), {}).get("status", "missing") for s in GATE_STEPS}
    gate = next((s for s in GATE_STEPS[:-1] if states[s] != "approved"), None)
    if gate:
        action = f"{gate} {states[gate]}。先核对审批状态，待审时等回执，勿重复发卡。"
    elif not jobs:
        action = "还没有结构化派工，请先核实分工。"
    elif pending:
        action = "仅跟进未结项。成员在看板上回报，pending 或 blocked 先转 doing，核实交付后转 done。"
    elif states["任务验收"] == "approved":
        action = "验收已批准，调用 end_collaboration 关单并结束监督。"
    elif states["任务验收"] == "pending":
        action = "验收待审。等审批回执，勿重复发卡。"
    elif states["任务验收"] == "rejected":
        action = "验收被驳回，先查驳回理由并修订，再提交 acceptance。"
    else:
        action = "分工已完成。核实交付证据后调用 request_step_approval(step='acceptance')，获批后 end_collaboration。"
    return {
        "gates": states,
        "remaining": [{"owner": i["agent_id"], "key": i["item_key"], "status": i.get("status")} for i in public[:8]],
        "more": max(0, len(public) - 8),
        "private_work_pending": len(public) < len(pending),
        "next": action,
    }


def _acceptance_blocker(collab_id: str) -> dict[str, Any] | None:
    """Structured deliveries require signed-off dispatch and completed work, including private items."""
    from ..collab_board import list_items

    items = [
        item
        for item in list_items(collab_id=collab_id, visibility="all")
        if item.get("item_type") == "task" and (item.get("extra") or {}).get("structured")
    ]
    if not items:
        return None
    reason = _gate_requirement_message(collab_id, ("确定需求", "讨论方案", "任务分配"))
    if reason:
        return {"status": "error", "code": "gates_not_approved", "message": reason}
    unfinished = [item["item_key"] for item in items if _unfinished(item)]
    if unfinished:
        outstanding = [
            f"@{item.get('agent_id')} {item['item_key']} ({item.get('status')})"
            for item in items
            if item.get("visibility") == "public" and item["item_key"] in unfinished
        ]
        return {
            "status": "error",
            "code": "tasks_incomplete",
            "unfinished": unfinished,
            "message": "尚有未完成或受阻的任务，请先核对看板并完成后再验收。",
            "hint": (
                (f"公开任务中尚待核对的有 {', '.join(outstanding[:5])}。" if outstanding else "")
                + "用 board_list_tasks 核对分工。成员须用 update_task_progress 回报实际进度，群聊消息不会更新任务状态。"
            ),
        }
    return None


def end_collaboration(card: str, collab_id: str = "", group_id: str = "") -> dict[str, Any]:
    """
    [PM only] End a collaboration session after user approval.

    This will:
    1. Unload the collab card from your prompt
    2. Post the closure **in the task window** and wake the members — the group gets
       nothing: the end notice is task talk, and the window is where its record lives.

    IMPORTANT: Only call this AFTER the user has confirmed project completion (the
    任务验收 gate) — that is what unlocks this call.

    Args:
        card: Template name used to start the collaboration
        collab_id: the task being closed (its thread receives the notice)
        group_id: kept for compatibility; the notice no longer goes to the group
    """
    # 0. The last gate is the user's sign-off: a task cannot be closed without it.
    gate_msg = _gate_requirement_message(collab_id, ("任务验收",))
    if gate_msg:
        return {"status": "error", "code": "gates_not_approved", "message": gate_msg}

    if collab_id:
        from ..collab_board import board_write_lock, get_task, update_task

        try:
            with board_write_lock():
                task = get_task(task_id=collab_id) or {}
                if task.get("status") in ("done", "archived"):
                    return {"status": "success", "reused": True, "message": "协作已结束。"}
                blocker = _acceptance_blocker(collab_id)
                if blocker:
                    return blocker
                # A worker may have reopened the reviewed work since the preflight check.
                gate_msg = _gate_requirement_message(collab_id, ("任务验收",))
                if gate_msg:
                    return {"status": "error", "code": "gates_not_approved", "message": gate_msg}
                update_task(task_id=collab_id, progress=100, status="done")
        except Exception as exc:
            return {"status": "error", "code": "close_failed", "message": str(exc)}

    # 1. Unload collab card
    from ..skill_loader import remove_skill

    unload_result = remove_skill(f"collab_{card}")

    # 2. The closure is task talk: it goes into the task window, not the group. Members are
    # woken by the same directed delivery (so they know to unload the card) and the window
    # keeps the record; the group is left alone — it only ever held the card that opens it.
    im_result = None
    if not collab_id:
        im_result = "No collab_id; members must be told by other means"
    else:
        try:
            from ..collab_board import append_public_discussion, get_task, list_participants

            me = _my_agent_id() or "unknown_agent"
            task = get_task(task_id=collab_id) or {}
            task_name = str(task.get("task_name") or collab_id)
            note = (
                f"协作任务已结束（{card}）。不要再拿这个 collab_id 更新看板；"
                f'需要退出协作请调用 leave_collaboration(card="{card}")。'
            )
            append_public_discussion(
                collab_id=collab_id,
                task_name=task_name,
                author_agent_id=me,
                title="协作结束",
                content=note,
            )
            recipients = [
                str(part.get("agent_id") or "")
                for part in list_participants(collab_id=collab_id)
                if str(part.get("agent_id") or "") and str(part.get("agent_id")) != me
            ]
            if recipients:
                _deliver_to_agents(
                    collab_id=collab_id,
                    card=card,
                    group_id=str((task.get("extra") or {}).get("group_id") or group_id or ""),
                    members=recipients,
                    message=f"[Task window] 协作任务 {collab_id}（{task_name}）已结束：{note}",
                    title=task_name,
                )
            im_result = "End notice posted in the task window"
        except Exception as e:
            logger.warning(f"[Collab] Failed to post the end notice: {e}")
            im_result = f"Failed to post the end notice: {e}"

    return {
        "status": "success",
        "message": f"Collaboration '{card}' ended",
        "card_unloaded": unload_result.get("success", False) if isinstance(unload_result, dict) else False,
        "notification": im_result or "Notify members manually",
    }


def delete_collaboration(collab_id: str) -> dict[str, Any]:
    """
    Delete a collaboration task and all its associated board data.

    This permanently removes:
    - The task record from the collaboration board
    - All board items (requirements, plan, tasks, status, discussions)
    - All snapshot history for this task

    ⚠️ This action is irreversible. Only use when the collaboration is no longer needed.

    Args:
      collab_id: collaboration task id (from start_collaboration)

    Example:
      delete_collaboration(collab_id="a8K2pQ")
    """
    try:
        from ..collab_board import delete_task

        result = delete_task(task_id=collab_id)
        if not result.get("deleted"):
            return {"status": "error", "message": result.get("reason", "Task not found")}
        return {
            "status": "success",
            "message": f"Collaboration '{collab_id}' deleted",
            "items_removed": result.get("items_removed", 0),
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


def leave_collaboration(card: str) -> dict[str, Any]:
    """
    [Worker] Leave a collaboration session and clean up.

    This will unload the collab card from your prompt.

    Call this after PM ends the collaboration.

    Args:
        card: Collab card name to leave
    """
    # Unload collab card
    from ..skill_loader import remove_skill

    unload_result = remove_skill(f"collab_{card}")

    return {
        "status": "success",
        "message": f"Left collaboration '{card}'",
        "card_unloaded": unload_result.get("success", False) if isinstance(unload_result, dict) else False,
    }


def list_active_collaborations() -> dict[str, Any]:
    """
    [Worker] List all active collaboration sessions that the current agent has joined.

    Cross-references the current agent's IDs (from config.json and agent_dir)
    against the member list of all active collaborations in collab_board.

    Useful when:
    - Worker missed the @mention in group chat and doesn't know the collab_id
    - Worker wants to quickly discover which collaborations they're part of

    Returns:
      List of active collaborations with task_id, task_name, members, and progress.
    """
    try:
        my_ids = _resolve_my_agent_ids()
        from ..collab_board import merged_tasks

        # A collaboration whose board lives on a paired machine is not in this machine's file.
        # merged_tasks reads the local board, then reads each collaboration recorded in
        # board_owners.json by id (which carries the hint that routes to its owner), so a worker
        # on another machine sees the collaboration it joined instead of a confident zero. An
        # owner we cannot reach contributes nothing and comes back named.
        tasks, unreachable = merged_tasks(include_stale=False)

        active_tasks = []
        for t in tasks:
            if t.get("status") not in ("active",):
                continue
            members = t.get("members", [])
            if not isinstance(members, list):
                continue
            # Check if any of my IDs is in the member list
            if any(mid in members for mid in my_ids if mid):
                active_tasks.append(
                    {
                        "task_id": t.get("task_id"),
                        "task_name": t.get("task_name"),
                        "collab_card": t.get("task_name", ""),
                        "members": members,
                        "progress": t.get("progress", 0),
                        "created_at": t.get("created_at"),
                        "updated_at": t.get("updated_at"),
                        "member_count": t.get("member_count", len(members)),
                    }
                )

        return {
            "status": "success",
            "count": len(active_tasks),
            "collaborations": active_tasks,
            **({"unreachable": unreachable} if unreachable else {}),
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


def _deliver_to_agents(
    *,
    collab_id: str,
    card: str,
    group_id: str,
    members: list[str],
    message: str,
    title: str = "",
) -> dict[str, Any]:
    """Hand a collaboration message to each named agent's own control channel.

    A group post is mention-based, so a message whose @name does not match the agent's IM
    name never wakes it — which is how an invitee stayed 已邀请 and how an agent's task
    message went unnoticed until somebody polled the board. This asks the gateway that
    owns the group to deliver it as a directed, wake-worthy frame (and to relay it to
    paired machines), which is what makes 收到 → 确认 and task talk actually live.
    """
    if not collab_id or not members:
        return {"ok": False, "error": "no message to deliver"}
    try:
        from ..bridge import gateway_base_url
        from ..peer_bridge import owner_bridge, peer_token

        bridge, _why = owner_bridge(group_id=group_id, collab_id=collab_id)
        base = str(getattr(bridge, "base_url", "") or gateway_base_url() or "").rstrip("/")
        if not base:
            return {"ok": False, "error": "the group's gateway address is unknown"}

        headers = {"Content-Type": "application/json"}
        try:
            from opensquad.system_config import syscfg

            secret = syscfg.node_secret() or ""
            if secret and secret not in ("YOUR_NODE_SECRET_HERE", "opensquad-gateway-simple-token"):
                headers["X-Node-Secret"] = secret
        except Exception:
            pass
        token = peer_token(base)
        if token:
            headers["X-Node-Token"] = token

        import requests

        resp = requests.post(
            f"{base}/api/ai-web/collab/invite",
            headers=headers,
            json={
                "collab_id": collab_id,
                "card": card,
                "group_id": group_id,
                "title": title,
                "message": message,
                "agents": [str(m) for m in members],
            },
            timeout=10,
        )
        if resp.status_code != 200:
            return {"ok": False, "error": f"invite delivery failed (HTTP {resp.status_code})"}
        body = resp.json() if resp.content else {}
        return {"ok": True, "notified": list((body or {}).get("notified") or [])}
    except Exception as exc:  # noqa: BLE001 - best effort; the group post still went out
        return {"ok": False, "error": str(exc)}


def _my_agent_id() -> str:
    """This agent's id as the board records it (config ``agent_id``, else its folder)."""
    try:
        from ..input_hub import input_hub

        agent_dir = input_hub.agent_dir or ""
        if not agent_dir:
            return ""
        try:
            from ..json_cache import load_json_cached

            cfg = load_json_cached(os.path.join(agent_dir, "config.json"))
            if isinstance(cfg, dict) and str(cfg.get("agent_id") or "").strip():
                return str(cfg["agent_id"]).strip()
        except Exception:
            pass
        return os.path.basename(agent_dir)
    except Exception:
        return ""


def _not_accepted_message(collab_id: str, pending: list[dict[str, Any]], worker_id: str = "") -> str:
    """Why assignment is blocked until the whole team is 已参与, and how to get there."""
    lines = [f"还不能分配任务：以下成员尚未「已参与」（{collab_id}）—— "]
    lines += [f"  · {p.get('agent_id')}：{p.get('state')}" for p in pending]
    if worker_id and any(str(p.get("agent_id")) == worker_id for p in pending):
        lines.append(f"（本次要派的 {worker_id} 就在其中）")
    lines += [
        "",
        "解决步骤（按顺序）：",
        f'1) 让每个成员执行 join_collaboration(card="<卡片名>", collab_id="{collab_id}", '
        'group_id="<协作所在的群>") —— 邀请已定向发给'
        "他们，在群里 @ 一下催促即可（跨机协作者必须带上 group_id，否则加入落不到看板所在的那台机器，"
        "对方会看到 join_tracking_failed）；",
        "2) 等他们的状态变成「已参与」（任务窗口的参与人员里能看到）；",
        "3) 全员已参与后，再调用 assign_task。",
        "已经拒绝（declined）的成员：换人，或把它从任务里去掉后再分配——不要给没参与的人派活。",
    ]
    return "\n".join(lines)


def _project_dir_message(collab_id: str) -> str:
    """Why assignment waits for the project directory, and how to fill it."""
    return (
        f"还不能分配任务：任务项目目录（project_dir）还没有填写（{collab_id}）。\n"
        "任务窗口要用它告诉每个成员（包括远程机器上的成员）项目文件放在哪里——没填，"
        "每个 worker 只能自己猜一个目录，产物就散在各个机器上。\n\n"
        "解决步骤：\n"
        f'1) 调用 set_project_dir(collab_id="{collab_id}", project_dir="D:/work/你的项目目录")；\n'
        "2) 确认这个路径是本任务的代码/产物根目录（不要填父目录或盘符根）；\n"
        "3) 然后再调用 assign_task。"
    )


def _one_task_rule_message(agent_id: str, tasks: list[dict[str, Any]]) -> str:
    """Refusal for the one-collaboration-at-a-time rule, with the steps out of it."""
    first = tasks[0] if tasks else {}
    lines = [f"{agent_id} 已经在一个进行中的协作任务里，不能再创建/加入另一个 —— "]
    lines += [f"  · {t.get('task_id')}（{t.get('task_name')}，{t.get('role')}）" for t in tasks]
    lines += [
        "",
        "解决步骤（按顺序）：",
        f'1) 先收尾它：collaboration.end_collaboration(card="<卡片名>", collab_id="{first.get("task_id", "")}", '
        f'group_id="{first.get("group_id", "")}")；',
        "2) 或者继续那个任务（带它的 collab_id 调用工具），不要另开一个；",
        "3) 确认它已结束（end_collaboration 成功）后，再创建/加入下一个协作任务。",
        "同一时刻只允许一个进行中的协作任务——这是用户的要求（避免 agent 并发开坑）。",
    ]
    if first.get("role") == "creator":
        lines.insert(
            2,
            f'原项目漏邀成员时使用 invite_members(collab_id="{first.get("task_id")}", members=[...]) 补邀，无需结束或重建项目。',
        )
    return "\\n".join(lines)


_GATE_STALL_SECONDS = 30 * 60


def _human_age(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds} 秒"
    if seconds < 3600:
        return f"{seconds // 60} 分钟"
    if seconds < 86400:
        return f"{seconds // 3600} 小时"
    return f"{seconds // 86400} 天"


def _gate_state_of(report: dict[str, Any], step: str) -> tuple[str, int | None]:
    """One gate's state and age, from whatever shape the board answered with.

    A peer running an older build still answers with ``gate_states``' plain state string, and the
    hint that routes to it is resolved from the keyword arguments of the call — so this reads both
    shapes rather than assuming the machine on the other side was upgraded with us.
    """
    info = report.get(step)
    if isinstance(info, str):
        return (info or "missing"), None
    if isinstance(info, dict):
        age = info.get("age_seconds")
        return str(info.get("state") or "missing"), (age if isinstance(age, int) else None)
    return "missing", None


def _gate_requirement_message(collab_id: str, needed: tuple[str, ...]) -> str:
    """Why the next phase is blocked, how long it has been blocked, and the exact way out.

    The four gates (确定需求 / 讨论方案 / 任务分配 / 任务验收) are the user's approvals. This
    refuses to move past an unapproved one — the field report was a task that ran to
    completion with all four still 未开始 — and it names what to call, in order, instead
    of only saying that something is missing.

    It also says how long each gate has been waiting, because "unapproved" and "stalled" are
    different problems: a missing gate means nobody ever asked the user and there is nothing for
    them to click, and a gate pending for hours means the request is sitting unseen. Neither one is
    ever passed automatically — a gate that approves itself is not a gate.
    """
    if not collab_id:
        return ""
    try:
        from ..collab_board import gate_report

        report = gate_report(collab_id=collab_id)
    except Exception:
        logger.warning("[Collab] Cannot read gate report for %s", collab_id, exc_info=True)
        return "暂时无法核实审批状态，已暂停推进。请恢复看板连接后重试。"
    blockers = [step for step in needed if _gate_state_of(report, step)[0] != "approved"]
    if not blockers:
        return ""

    lines = [f"协作任务 {collab_id} 不能进入下一步：以下门尚未获得用户批准 —— "]
    stalled = False
    for step in blockers:
        state, age = _gate_state_of(report, step)
        if state == "missing":
            lines.append(f"  · {step}：从未发起审批或已因上游修订失效，请提交当前版本")
            continue
        if age is None:
            lines.append(f"  · {step}：{state}")
            continue
        lines.append(f"  · {step}：{state}（已等待 {_human_age(age)}）")
        if age >= _GATE_STALL_SECONDS:
            stalled = True

    lines += [
        "",
        "解决步骤（按顺序）：",
        f'1) 调用 collaboration.request_step_approval(collab_id="{collab_id}", step="{blockers[0]}", '
        'summary="<给用户看的需求/方案要点>")，把审批卡发到协作群；',
        "2) 让用户在协作任务窗口（或群里的卡）上点「批准」；",
        "3) 收到批准后，再重新调用刚刚被拒的这个工具。",
        "门通过之前不要分配任务、也不要推进进度——分步确认是用户的要求。",
    ]
    if stalled:
        lines.append(
            f"注意：有一道门已经卡住超过 {_human_age(_GATE_STALL_SECONDS)}。不要再默默等下去，"
            "把这件事明确说给用户（哪个门、等了多久、需要他做什么），由用户决定补批准、调整需求，"
            "还是结束这次协作——门不会自动通过。"
        )
    return "\n".join(lines)


def assign_task(
    collab_id: str,
    worker_id: str,
    task_name: str,
    item_key: str = "",
    description: str = "",
    file_scope: str = "",
    dependencies: str = "",
    deadline: str = "",
    acceptance_criteria: str = "",
    subtasks: list[dict[str, str]] | None = None,
    status: str = "pending",
    visibility: str = "public",
) -> dict[str, Any]:
    """
    [PM only] Assign a structured task to a specific worker agent.

    Instead of writing Markdown in content, use explicit parameters for each field.
    Subtasks are passed as a list of dicts — the backend generates unique IDs for each.

    Split by **boundary, not by volume**: one owner per file / module / API interface, and a
    ``file_scope`` that does not overlap another task's. That independence is what makes the
    work assignable at all and each piece verifiable on its own — two agents on one file
    overwrite each other, and neither acceptance can stand alone.

    Args:
      collab_id: collaboration task id (from start_collaboration)
      worker_id: the target worker agent's id (e.g. 'coder', 'qa')
      task_name: short name for this task assignment
      item_key: unique across workers in this project. Reuse the same key on retry, e.g. task_coder_auth.
      description: brief description of what needs to be done
      file_scope: file/directory scope (e.g. 'src/auth/')
      dependencies: dependency info (e.g. 'none' or 'task_name')
      deadline: deadline string (e.g. '2h', '30min')
      acceptance_criteria: specific measurable acceptance criteria
      subtasks: omit for a single reportable step, or pass a list of dicts with keys:
        - 'title': subtask name (required)
        - 'description': detailed description (optional)
        Example: [{'title': 'Login API', 'description': 'POST /api/login'}, {'title': 'Register API'}]
      status: initial status (default 'pending')
      visibility: 'public' or 'private'

    Returns:
      dict with status, item, assigned_to, and subtask_ids mapping

    Example:
      assign_task(
          collab_id="a8K2pQ",
          worker_id="coder",
          task_name="用户认证模块",
          description="实现完整的用户认证功能",
          file_scope="src/auth/",
          dependencies="none",
          deadline="2h",
          acceptance_criteria="单元测试全部通过，错误处理完善",
          subtasks=[
              {"title": "登录API接口", "description": "POST /api/login, 参数验证username/password, 返回JWT token"},
              {"title": "注册API接口", "description": "POST /api/register, bcrypt加密, 邮箱验证"},
              {"title": "Token刷新", "description": "POST /api/token/refresh, access_token 15min, refresh_token 7days"},
          ],
          item_key="task_coder_auth",
      )
    """
    try:
        from ..collab_board import (
            active_tasks_for,
            board_write_lock,
            expose_assignment_step,
            get_task,
            list_items,
            pending_members,
            upsert_item,
        )

        # The gates are the user's approvals: assigning work is phase 3, so the first
        # two must be approved first. Refuse, and say how to get there.
        gate_msg = _gate_requirement_message(collab_id, ("确定需求", "讨论方案"))
        if gate_msg:
            return {"status": "error", "code": "gates_not_approved", "message": gate_msg}

        # …and the project has a home on disk: workers read the window to find out where the
        # files live, so an empty project_dir sends each of them somewhere of its own.
        _extra = (get_task(task_id=collab_id) or {}).get("extra") or {}
        if not str(_extra.get("project_dir") or "").strip():
            return {
                "status": "error",
                "code": "project_dir_missing",
                "message": _project_dir_message(collab_id),
            }

        # …and the whole team has to be in before any work is handed out: a member still at
        # 已邀请 has not agreed to take anything, and assigning only to those who happened
        # to accept builds a team that never assembled.
        import re as _re

        def _member_id(m: Any) -> str:
            # ``pending_members`` returns records ({"agent_id", "state", "name"}), not bare ids.
            # Testing the record itself matched nothing, so every real member was classified
            # "cannot be an agent name" and dropped — which silently switched the check off and
            # handed work to invitees who had not accepted.
            if isinstance(m, dict):
                return str(m.get("agent_id") or "")
            return str(m or "")

        def _usable_member(agent_id: str) -> bool:
            return bool(_re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{1,63}", str(agent_id or "")))

        pending = pending_members(collab_id)
        # A member id that cannot be an agent name is not a member. A malformed members list used
        # to record ids like '[', '"', 'p', 'm' and ']' — permanently invited, since no such agent
        # exists to accept — and, because dispatch validates the same table, they blocked every
        # assignment. Real members, here or on a paired machine, have ordinary names, so only
        # these are stepped over, and they are named rather than silently dropped.
        unusable = [m for m in pending if not _usable_member(_member_id(m))]
        pending = [m for m in pending if _usable_member(_member_id(m))]
        if unusable:
            logger.warning(
                "[Collab] Ignoring member ids that cannot be agent names: %s (collab %s)",
                ", ".join(repr(_member_id(m)) for m in unusable),
                collab_id,
            )
        if pending:
            return {
                "status": "error",
                "code": "members_not_accepted",
                "message": _not_accepted_message(collab_id, pending, worker_id),
            }

        # …and it must not already be inside another live collaboration: one at a time.
        _busy = active_tasks_for(worker_id, exclude=collab_id)
        if _busy:
            return {
                "status": "error",
                "code": "worker_in_another_task",
                "message": _one_task_rule_message(worker_id, _busy),
            }

        from ..collab_board import canonical_task_key

        item_key = canonical_task_key(item_key)
        if not item_key:
            item_key = f"task_{worker_id}_{task_name[:20].replace(' ', '_').replace('/', '_')}"

        if isinstance(subtasks, str):
            import json

            subtasks = json.loads(subtasks)
        if subtasks is not None and (not isinstance(subtasks, list) or not all(isinstance(s, dict) for s in subtasks)):
            return {"status": "error", "message": "subtasks must be a list of objects with a title and description"}

        # Build structured subtasks with unique IDs
        subtask_records = []
        for i, st in enumerate(subtasks or [], start=1):
            st_id = f"st_{item_key}_{i}"
            subtask_records.append(
                {
                    "id": st_id,
                    "title": st.get("title", f"Subtask {i}"),
                    "description": st.get("description", ""),
                    "status": "pending",
                    "progress": 0,
                }
            )

        # Store structured data in the 'extra' field, and generate clean Markdown for display
        extra_data = {
            "structured": True,
            "description": description,
            "wake_pending": bool(_extra.get("group_id")),
            "file_scope": file_scope,
            "dependencies": dependencies,
            "deadline": deadline,
            "acceptance_criteria": acceptance_criteria,
            "subtasks": subtask_records,
        }

        # Generate clean Markdown content from structured data (for display compatibility)
        content_lines = [
            f"## 主任务: {task_name} (@{worker_id})",
            f"**负责人**: {worker_id}",
            f"**文件范围**: {file_scope}",
            f"**依赖**: {dependencies}",
            f"**截止时间**: {deadline}",
            f"**验收标准**: {acceptance_criteria}",
            "",
        ]
        if description:
            content_lines.append(f"**描述**: {description}")
            content_lines.append("")

        for i, st in enumerate(subtask_records, start=1):
            content_lines.append(f"### 子任务 {i}.{i}: {st['title']}")
            content_lines.append(f"[ ] {i}.{i} {st['title']}")
            if st["description"]:
                content_lines.append(f"- {st['description']}")
            content_lines.append("")

        content = "\n".join(content_lines).strip()

        # The worker may already have committed progress before a PM retries a lost response.
        with board_write_lock():
            task = get_task(task_id=collab_id) or {}
            if task.get("status") in ("done", "archived"):
                return {"status": "error", "code": "task_closed", "message": "该协作已结束。"}
            existing = next(
                (
                    row
                    for row in list_items(collab_id=collab_id, visibility="all")
                    if row.get("item_type") == "task" and row.get("item_key") == item_key
                ),
                None,
            )
            if existing:
                saved = existing.get("extra") or {}
                prior = saved.get("subtasks") or []
                if (
                    existing.get("agent_id") != worker_id
                    or existing.get("task_name") != task_name
                    or not saved.get("structured")
                    or len(prior) < len(subtask_records)
                    or any(
                        saved.get(k, "") != v for k, v in extra_data.items() if k not in ("subtasks", "wake_pending")
                    )
                    or any(
                        (a.get("title"), a.get("description")) != (b["title"], b["description"])
                        for a, b in zip(prior, subtask_records, strict=False)
                    )
                ):
                    return {
                        "status": "error",
                        "code": "assignment_conflict",
                        "message": f"{item_key} 已被使用，请查看原任务。新任务需要不同的 item_key。",
                    }
                item = existing
            else:
                item = upsert_item(
                    collab_id=collab_id,
                    agent_id=worker_id,
                    item_type="task",
                    task_name=task_name,
                    title=task_name,
                    content=content,
                    status=status,
                    progress=0,
                    visibility=visibility,
                    item_key=item_key,
                    extra=extra_data,
                )

        expose_assignment_step(item)
        subtask_records = item["extra"]["subtasks"]
        delivery = "reused" if existing else "board"
        group_id = str(_extra.get("group_id") or "")
        if not existing and group_id:
            # Prefer the same directed wake-up as invitations. A group mention is the fallback
            # for older/offline agents. Never reset progress to retry a notification.
            text = (
                f"[Task Assigned] {task_name} ({item_key})\n"
                f'请先检查 collaboration.board_list_my_tasks(collab_id="{collab_id}")，'
                "任务分配获批后，每个子任务开工时用 update_task_progress 报 doing，完成后报 done，已完成的工作不要重复执行。"
            )
            direct = _deliver_to_agents(
                collab_id=collab_id,
                card=str(_extra.get("card") or ""),
                group_id=group_id,
                members=[worker_id],
                message=text,
                title=task_name,
            )
            delivery = "direct" if worker_id in (direct.get("notified") or []) else "unconfirmed"
            if delivery == "direct":
                from ..collab_board import acknowledge_wake

                try:
                    acknowledge_wake(collab_id=collab_id, item_id=item["id"])
                    item["extra"].pop("wake_pending", None)
                except Exception:
                    logger.warning("[Collab] Could not record dispatch receipt for %s", item_key, exc_info=True)
            else:
                try:
                    from ..peer_bridge import owner_bridge

                    bridge, _why = owner_bridge(group_id=group_id, collab_id=collab_id)
                    if bridge and bridge.send_message(f"@{worker_id}\n{text}", target_id=group_id, target_type="group"):
                        delivery = "group"
                except Exception:
                    logger.warning("[Collab] Failed to notify %s", worker_id, exc_info=True)
        return {
            "status": "success",
            "item": item,
            "assigned_to": worker_id,
            "collab_id": collab_id,
            "item_key": item_key,
            "reused": bool(existing),
            "delivery": delivery,
            "subtask_ids": {st["title"]: st["id"] for st in subtask_records},
            "message": (
                "分工已保存，未确认成员收到消息，请在任务窗口跟进。"
                if delivery == "unconfirmed"
                else f"Task '{task_name}' assigned to @{worker_id} with {len(subtask_records)} subtasks"
            ),
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


def add_subtask(
    collab_id: str,
    item_key: str,
    title: str,
    description: str = "",
) -> dict[str, Any]:
    """
    [PM only] Add a new subtask to an existing task assignment.

    Args:
      collab_id: collaboration task id
      item_key: the task's item_key (from assign_task return)
      title: subtask title
      description: subtask description

    Example:
      add_subtask(
          collab_id="a8K2pQ",
          item_key="task_coder_auth",
          title="密码重置功能",
          description="POST /api/password/reset, 邮件验证码验证"
      )
    """
    try:
        from ..collab_board import board_write_lock, list_items, upsert_item

        # The whole read-modify-write runs under the board's own file lock, so two agent
        # processes cannot each read subtasks, then write, and lose one of the updates.
        with board_write_lock():
            from ..collab_board import canonical_task_key, get_task

            item_key = canonical_task_key(item_key)
            if (get_task(task_id=collab_id) or {}).get("status") in ("done", "archived"):
                return {"status": "error", "code": "task_closed", "message": "该协作已结束。"}
            items = list_items(collab_id=collab_id, visibility="all")
            target = next((i for i in items if i.get("item_type") == "task" and i.get("item_key") == item_key), None)
            if not target:
                return {"status": "error", "message": f"Task item_key '{item_key}' not found"}

            extra = target.get("extra") or {}
            subtasks = extra.get("subtasks", [])
            # The PM can supply the breakdown after dispatch. Replace only the
            # unstarted projection, never a step already reported by a worker.
            if (
                len(subtasks) == 1
                and subtasks[0].get("implicit")
                and subtasks[0]["status"] == "pending"
                and not subtasks[0].get("progress")
            ):
                subtasks = []
            for subtask in subtasks:
                if subtask.get("title") == title and subtask.get("description", "") == description:
                    return {"status": "success", "reused": True, "subtask_id": subtask["id"]}
            new_id = f"st_{item_key}_{len(subtasks) + 1}"
            subtasks.append(
                {
                    "id": new_id,
                    "title": title,
                    "description": description,
                    "status": "pending",
                    "progress": 0,
                }
            )
            extra["subtasks"] = subtasks

            # Regenerate content
            content_lines = [
                f"## 主任务: {target.get('task_name', '')} (@{target.get('agent_id', '')})",
                f"**负责人**: {target.get('agent_id', '')}",
                f"**文件范围**: {extra.get('file_scope', '')}",
                f"**依赖**: {extra.get('dependencies', '')}",
                f"**截止时间**: {extra.get('deadline', '')}",
                f"**验收标准**: {extra.get('acceptance_criteria', '')}",
                "",
            ]
            if extra.get("description"):
                content_lines.extend([f"**描述**: {extra['description']}", ""])
            for i, st in enumerate(subtasks, start=1):
                marker = "[x]" if st["status"] == "done" else "[>]" if st["status"] == "doing" else "[ ]"
                content_lines.append(f"### 子任务 {i}: {st['title']}")
                content_lines.append(f"{marker} {i} {st['title']}")
                if st.get("description"):
                    content_lines.append(f"- {st['description']}")
                if st.get("note"):
                    content_lines.append(f"- 备注: {st['note']}")
                content_lines.append("")

            upsert_item(
                collab_id=collab_id,
                agent_id=target.get("agent_id", ""),
                item_type="task",
                task_name=target.get("task_name", ""),
                title=target.get("title", ""),
                content="\n".join(content_lines).strip(),
                status=target.get("status", "pending"),
                progress=target.get("progress", 0),
                visibility=target.get("visibility", "public"),
                item_key=item_key,
                extra=extra,
            )

            return {
                "status": "success",
                "subtask_id": new_id,
                "message": f"Subtask '{title}' added to task '{item_key}'",
            }
    except Exception as e:
        return {"status": "error", "message": str(e)}


def _send_handoff(task: dict[str, Any], item: dict[str, Any], event: dict[str, str]) -> bool:
    """The assignment and notification are already durable. Never hold the board lock over HTTP."""
    from ..collab_board import acknowledge_wake

    meta = task.get("extra") or {}
    try:
        receipt = _deliver_to_agents(
            collab_id=item["collab_id"],
            card=str(meta.get("card") or ""),
            group_id=str(meta.get("group_id") or ""),
            members=[event["to"]],
            message=event["content"],
            title=task.get("task_name", ""),
        )
        if event["to"] in (receipt or {}).get("notified", []):
            acknowledge_wake(collab_id=item["collab_id"], item_id=event["id"])
            item["extra"].pop("handoff", None)
            return True
    except Exception:
        logger.warning("Task handoff queued for reconnect", exc_info=True)
    return False


def update_task_progress(
    collab_id: str,
    item_key: str,
    subtask_id: str,
    status: str = "doing",
    progress: int = 0,
    note: str = "",
) -> dict[str, Any]:
    """
    [Worker only] Report doing before done with brief evidence. Blockers and completed assignments notify the PM.

    No need to read/rewrite Markdown — just specify which subtask and its new status.

    Status transition rules (enforced):
      pending → doing, blocked
      doing   → done, blocked
      blocked → doing, pending
      done    → doing (reopen)

    Args:
      collab_id: collaboration task id
      item_key: the task's item_key
      subtask_id: the subtask id (from assign_task return or board_list_my_tasks)
      status: 'pending', 'doing', 'done', 'blocked'
      progress: 0-100 for this subtask
      note: optional progress note

    Example:
      update_task_progress(
          collab_id="a8K2pQ",
          item_key="task_coder_auth",
          subtask_id="st_task_coder_auth_1",
          status="done",
          progress=100,
          note="API已实现并通过本地测试"
      )
    """
    # Valid status transition map.
    # Self-transitions (e.g. done→done) are allowed so that idempotent
    # re-reports from the LLM are not rejected as errors.
    _VALID_TRANSITIONS = {
        "pending": ["pending", "doing", "blocked", "failed"],
        "doing": ["doing", "done", "blocked", "failed"],
        "blocked": ["blocked", "doing", "pending", "failed"],
        "done": ["done", "doing", "failed"],  # reopen allowed
        "failed": ["failed", "doing", "pending"],  # retry allowed
    }

    try:
        from ..collab_board import board_write_lock, list_items, upsert_item

        # The whole read-modify-write runs under the board's own file lock, so two agent
        # processes cannot each read subtasks, then write, and lose one of the updates.
        with board_write_lock():
            from ..collab_board import canonical_task_key, get_task

            item_key = canonical_task_key(item_key)
            task = get_task(task_id=collab_id) or {}
            if task.get("status") in ("done", "archived"):
                return {"status": "error", "code": "task_closed", "message": "该协作已结束。"}
            items = list_items(collab_id=collab_id, visibility="all")
            target = next((i for i in items if i.get("item_type") == "task" and i.get("item_key") == item_key), None)
            if not target:
                return {"status": "error", "message": f"Task item_key '{item_key}' not found"}

            extra = target.get("extra") or {}
            if extra.get("structured"):
                reason = _gate_requirement_message(collab_id, ("任务分配",))
                if reason:
                    return {"status": "error", "code": "gates_not_approved", "message": reason}
            extra.pop("wake_pending", None)
            subtasks = extra.get("subtasks", [])
            st_idx = next((i for i, s in enumerate(subtasks) if s.get("id") == subtask_id), -1)
            if st_idx < 0:
                known = ", ".join(str(s.get("id")) for s in subtasks[:5])
                return {
                    "status": "error",
                    "code": "subtask_not_found",
                    "message": (
                        f"Subtask '{subtask_id}' not found in {item_key}. "
                        f"Check board_list_my_tasks before retrying. Current IDs (up to 5): {known}."
                    ),
                }

            old_status = subtasks[st_idx].get("status", "pending")
            allowed = _VALID_TRANSITIONS.get(old_status, ["pending", "doing", "done", "blocked"])
            if status not in allowed:
                return {
                    "status": "error",
                    "code": "invalid_subtask_transition",
                    "message": (
                        f"Invalid status transition: '{old_status}' → '{status}' for {subtask_id}. "
                        f"Allowed transitions: {allowed}." + (" Report doing before done." if status == "done" else "")
                    ),
                }

            subtasks[st_idx].pop("implicit", None)
            subtasks[st_idx]["status"] = status
            subtasks[st_idx]["progress"] = 100 if status == "done" else max(0, min(99, int(progress)))
            if note:
                subtasks[st_idx]["note"] = note

            from ..collab_board import structured_task_progress

            overall_status, overall_progress = structured_task_progress(subtasks)
            extra["subtasks"] = subtasks
            creator = task.get("created_by")
            event = None
            if (
                creator
                and creator != target.get("agent_id")
                and (task.get("extra") or {}).get("group_id")
                and extra.get("structured")
                and target.get("visibility") == "public"
                and overall_status != target.get("status")
                and overall_status in ("done", "blocked", "failed")
            ):
                event = {
                    "id": f"handoff:{uuid.uuid4().hex}",
                    "to": creator,
                    "status": overall_status,
                    "content": (
                        f"[Task window] {collab_id} @{target.get('agent_id')} {item_key} → {overall_status}。"
                        "查看 board_list_tasks 的 closeout，仍有分工未完成时只处理阻塞。"
                        "全部交付后核验并提交 acceptance。无需回复确认。"
                    ),
                }
                extra["handoff"] = event

            # Regenerate content
            content_lines = [
                f"## 主任务: {target.get('task_name', '')} (@{target.get('agent_id', '')})",
                f"**负责人**: {target.get('agent_id', '')}",
                f"**文件范围**: {extra.get('file_scope', '')}",
                f"**依赖**: {extra.get('dependencies', '')}",
                f"**截止时间**: {extra.get('deadline', '')}",
                f"**验收标准**: {extra.get('acceptance_criteria', '')}",
                "",
            ]
            if extra.get("description"):
                content_lines.extend([f"**描述**: {extra['description']}", ""])
            for i, st in enumerate(subtasks, start=1):
                marker = "[x]" if st["status"] == "done" else "[>]" if st["status"] == "doing" else "[ ]"
                content_lines.append(f"### 子任务 {i}: {st['title']}")
                content_lines.append(f"{marker} {i} {st['title']}")
                if st.get("description"):
                    content_lines.append(f"- {st['description']}")
                if st.get("note"):
                    content_lines.append(f"- 备注: {st['note']}")
                content_lines.append("")

            item = upsert_item(
                collab_id=collab_id,
                agent_id=target.get("agent_id", ""),
                item_type="task",
                task_name=target.get("task_name", ""),
                title=target.get("title", ""),
                content="\n".join(content_lines).strip(),
                status=overall_status,
                progress=overall_progress,
                visibility=target.get("visibility", "public"),
                item_key=item_key,
                extra=extra,
            )

        receipt = {
            "status": "success",
            "item": item,
            "subtask": subtasks[st_idx],
            "collab_id": collab_id,
            "item_key": item_key,
            "subtask_id": subtask_id,
            "overall_progress": overall_progress,
            "overall_status": overall_status,
            "message": f"Subtask '{subtasks[st_idx]['title']}' updated to '{status}'",
        }
        if event:
            delivered = _send_handoff(task, item, event)
            receipt["delivery"] = "direct" if delivered else "queued"
            receipt["hint"] = ("已通知负责人。" if delivered else "负责人重连后会收到提醒。") + "无需重复发帖。"
        elif status == "done" and overall_status != "done":
            remaining = [f"{s['id']}={s['status']}" for s in subtasks if s["status"] != "done"]
            receipt["hint"] = "同一分工仍有未结项，请核对 " + ", ".join(remaining[:5])
        return receipt
    except Exception as e:
        return {"status": "error", "message": str(e)}


def batch_update_tasks(
    collab_id: str,
    item_key: str,
    updates: list[dict[str, Any]],
) -> dict[str, Any]:
    """
    [Worker only] Batch update multiple subtasks in one call.

    Args:
      collab_id: collaboration task id
      item_key: the task's item_key
      updates: list of update dicts, each with:
        - 'subtask_id': subtask id (required)
        - 'status': new status (optional)
        - 'progress': new progress 0-100 (optional)
        - 'note': progress note (optional)

    Example:
      batch_update_tasks(
          collab_id="a8K2pQ",
          item_key="task_coder_auth",
          updates=[
              {"subtask_id": "st_task_coder_auth_1", "status": "done", "progress": 100},
              {"subtask_id": "st_task_coder_auth_2", "status": "doing", "progress": 50},
          ]
      )
    """
    if (
        not isinstance(updates, list)
        or not updates
        or not all(
            isinstance(u, dict) and isinstance(u.get("subtask_id"), str) and u["subtask_id"].strip() for u in updates
        )
    ):
        return {"status": "error", "message": "Provide a non-empty list of updates with subtask_id values."}
    results = []
    for u in updates:
        r = update_task_progress(
            collab_id=collab_id,
            item_key=item_key,
            subtask_id=u["subtask_id"],
            status=u.get("status", "doing"),
            progress=u.get("progress", 0),
            note=u.get("note", ""),
        )
        results.append(r)
    failed = [
        {"subtask_id": u["subtask_id"], "message": r.get("message")}
        for u, r in zip(updates, results, strict=True)
        if r.get("status") != "success"
    ]
    success_count = len(results) - len(failed)
    latest = next((r for r in reversed(results) if r.get("status") == "success"), {})
    return {
        "status": "error" if failed else "success",
        "collab_id": collab_id,
        "item_key": item_key,
        "updated": success_count,
        "total": len(updates),
        "overall_status": latest.get("overall_status"),
        "overall_progress": latest.get("overall_progress"),
        "message": f"Updated {success_count}/{len(updates)}." + (" Correct only the failed entries." if failed else ""),
        "hint": latest.get("hint", ""),
        "detail": failed or None,
        "results": results,
    }


def board_update(
    collab_id: str,
    task_name: str = "",
    title: str = "",
    content: str = "",
    status: str = "doing",
    progress: int = 0,
    visibility: str = "public",
    item_type: str = "task",
    item_key: str = "",
) -> dict[str, Any]:
    """
    Upsert the current agent's collaboration board item.

    Use this to publish your latest plan/progress/status for teammates.
    Use item_key to create multiple independent entries of the same type
    (e.g. multiple requirements, multiple plan sections).

    item_type determines which board area the item appears in:
    - "requirement": Requirements area — submit or update a requirement.
      status field encodes priority + confirmation: "P0"/"P1"/"P2" for new,
      "已确认"/"已驳回" for reviewed.
      Use item_key to create separate requirement entries (e.g. item_key="req_auth").
    - "plan": Plan area — write or update the solution/architecture document.
      Use item_key to create separate plan sections (e.g. item_key="architecture").
    - "task": Task assignment area — PM should use assign_task() instead.
      Worker should use update_task_progress() instead.
      This function remains for custom/non-structured task entries.
    - "discussion": Discussion history — use board_post_public_discussion instead.

    Example usage for PM:
      # Create multiple requirements
      board_update(collab_id="abc", title="用户登录", content="...", item_type="requirement", item_key="req_login", status="P0")
      board_update(collab_id="abc", title="数据库迁移", content="...", item_type="requirement", item_key="req_db", status="P1")

      # Write plan/architecture
      board_update(collab_id="abc", title="架构设计", content="...", item_type="plan", item_key="architecture")

    ⚠️ For task assignment and progress updates:
      - PM: use assign_task(worker_id, task_name, subtasks=[...]) instead
      - Worker: use update_task_progress(item_key, subtask_id, status) instead
      - Do NOT use board_update for structured task assignments or progress
    """
    try:
        from ..collab_board import upsert_item
        from ..input_hub import input_hub

        agent_dir = input_hub.agent_dir or ""
        agent_id = os.path.basename(agent_dir) if agent_dir else "unknown_agent"
        if item_type.strip().lower() == "approval":
            return {
                "status": "error",
                "code": "approval_requires_user",
                "message": "请用 request_step_approval 发起审批，审批结果由用户决定。",
            }
        item = upsert_item(
            collab_id=collab_id,
            task_name=task_name,
            agent_id=agent_id,
            item_type=item_type,
            title=title,
            content=content,
            status=status,
            progress=progress,
            visibility=visibility,
            item_key=item_key,
        )
        return {"status": "success", "item": item}
    except Exception as e:
        return {"status": "error", "message": str(e)}


def board_list(
    collab_id: str,
    agent_id: str = "",
    scope: str = "public",
    item_type: str = "",
    item_id: str = "",
    offset: int = 0,
    limit: int = 0,
) -> dict[str, Any]:
    """
    Read board entries, newest first. For full text of a large board entry pass its item_id.

    Args:
      collab_id: collaboration id filter (required)
      agent_id: optional agent filter
      scope: 'public' or 'all' (all includes private entries; use carefully)
      item_type: optional type filter ('requirement', 'plan', 'task', 'status', 'discussion')
      item_id: exact id from the board index, for a single full entry
      offset: skip this many matching entries
      limit: maximum number of matching entries (0 for all)

    Worker usage tip:
      To query PM-assigned task checklist, call with:
      - item_type='task'
      - scope='public'
      - agent_id='' (all) then pick items matching your own agent_id,
        or set agent_id to your own id directly.
    """
    try:
        from ..collab_board import list_items

        items = list_items(
            collab_id=collab_id,
            visibility="public" if scope != "all" else "all",
        )
        if any(row.get("item_type") == "approval" for row in items):
            from ..collab_board import current_approval_cards

            current = {row.get("id") for row in current_approval_cards(items).values()}
            items = [
                {**row, "superseded": True}
                if row.get("item_type") == "approval" and row.get("id") not in current
                else row
                for row in items
            ]
        if agent_id:
            items = [i for i in items if i.get("agent_id") == agent_id]
        if item_type:
            items = [i for i in items if str(i.get("item_type", "")) == item_type]
        if item_id:
            items = [i for i in items if i.get("id") == item_id]
        offset, limit = max(0, int(offset)), max(0, int(limit))
        total = len(items)
        page = items[offset : offset + limit if limit else None]
        return {
            "status": "success",
            "count": len(page),
            "items": page,
            "total": total,
            "detail": bool(item_id),
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


def board_view(collab_id: str) -> dict[str, Any]:
    """
    View the complete collaboration board — all zones (requirements, plan, tasks, discussions).

    Use this to get the full context of a collaboration session:
    - What are the requirements?
    - What is the plan/architecture?
    - What tasks have been assigned to whom?
    - What is the current progress?
    - What discussions have happened?

    This is the recommended entry point for workers to understand the full context
    before starting work. It returns all public items organized by zone.

    Args:
      collab_id: collaboration task id (from start_collaboration)

    Returns:
      dict with zones: requirements, plan, tasks, status, discussions
      Each zone contains a list of items with full details.

    Example:
      board = collaboration.board_view(collab_id="a8K2pQ")
      # Returns:
      # {
      #   "requirements": [...],
      #   "plan": [...],
      #   "tasks": [...],
      #   "status": [...],
      #   "discussions": [...]
      # }
    """
    try:
        from ..collab_board import list_items

        all_items = list_items(collab_id=collab_id, visibility="public")

        zones = {
            "requirements": [],
            "plan": [],
            "tasks": [],
            "status": [],
            "discussions": [],
        }
        zone_for_type = {
            "requirement": "requirements",
            "task": "tasks",
            "discussion": "discussions",
        }

        for item in all_items:
            item_type = str(item.get("item_type", ""))
            zone = zone_for_type.get(item_type, item_type)
            if zone in zones:
                # Enrich task items with structured subtask info
                if item_type == "task":
                    extra = item.get("extra") or {}
                    if extra.get("structured") and "subtasks" in extra:
                        item["subtasks"] = extra["subtasks"]
                        item["file_scope"] = extra.get("file_scope", "")
                        item["deadline"] = extra.get("deadline", "")
                        item["acceptance_criteria"] = extra.get("acceptance_criteria", "")
                zones[zone].append(item)

        return {
            "status": "success",
            "collab_id": collab_id,
            "zones": zones,
            "summary": {
                "requirements_count": len(zones["requirements"]),
                "plan_count": len(zones["plan"]),
                "tasks_count": len(zones["tasks"]),
                "discussions_count": len(zones["discussions"]),
            },
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


def board_list_tasks(collab_id: str) -> dict[str, Any]:
    """
    Check remaining work by owner and the next approval or closeout action in closeout.

    Simply provide the collab_id — no agent_id needed.
    Returns all task items with their assignments, progress, and structured subtasks.

    Use this to see:
    - Which tasks have been assigned to which agents
    - Current progress of each task
    - Structured subtask details

    Args:
      collab_id: collaboration task id (from start_collaboration)

    Returns:
      dict with status, count, and list of task items

    Example:
      tasks = collaboration.board_list_tasks(collab_id="a8K2pQ")
      # Returns: {
      #   "status": "success",
      #   "count": 3,
      #   "items": [
      #     {"item_key": "task_coder_auth", "agent_id": "coder", "subtasks": [...]},
      #     {"item_key": "task_qa_test", "agent_id": "qa", "subtasks": [...]}
      #   ]
      # }
    """
    try:
        from ..collab_board import list_items

        items = list_items(collab_id=collab_id, visibility="all")
        task_items = [i for i in items if i.get("item_type") == "task" and i.get("visibility") == "public"]

        # Enrich with structured subtask info
        for item in task_items:
            extra = item.get("extra") or {}
            if extra.get("structured") and "subtasks" in extra:
                item["subtasks"] = extra["subtasks"]
                item["file_scope"] = extra.get("file_scope", "")
                item["deadline"] = extra.get("deadline", "")
                item["acceptance_criteria"] = extra.get("acceptance_criteria", "")

        return {
            "status": "success",
            "collab_id": collab_id,
            "count": len(task_items),
            "items": task_items,
            "closeout": _closeout(collab_id, items),
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


def _resolve_my_agent_ids() -> list[str]:
    """Resolve current agent's possible identifiers for task matching.

    Returns a prioritized list of agent IDs:
    1. config.json 'agent_id' field (the canonical platform-side ID)
    2. Agent directory basename (the local-side ID)
    """
    try:
        from ..input_hub import input_hub

        agent_dir = input_hub.agent_dir or ""
        ids = []
        dir_name = os.path.basename(agent_dir) if agent_dir else ""
        if dir_name and dir_name != "unknown_agent":
            ids.append(dir_name)
        # Try to read config.json for the canonical agent_id
        if agent_dir:
            config_path = os.path.join(agent_dir, "config.json")
            if os.path.exists(config_path):
                from opensquad.json_cache import load_json_cached

                cfg = load_json_cached(config_path)
                if cfg:
                    cid = str(cfg.get("agent_id", "")).strip()
                    if cid and cid not in ids:
                        ids.insert(0, cid)
        return ids
    except Exception:
        return []


def board_list_my_tasks(collab_id: str, scope: str = "public", debug: bool = False) -> dict[str, Any]:
    """
    Worker convenience helper: list task checklist items assigned to the current agent.

    For structured tasks (assign_task), each returned item includes:
    - 'subtasks': list of subtask dicts with id/title/status/description
    Workers can use subtask IDs directly with update_task_progress().

    Matching strategies:
    1. Exact match against config.json 'agent_id' (canonical, highest confidence)
    2. Exact match against agent directory basename
    3. Content mention (@<agent_id> or **负责人**: <agent_id>)

    Args:
      collab_id: collaboration id filter (required)
      scope: 'public' or 'all' (default public)
      debug: if True, include debug info about all items and matching attempts

    Returns:
      Task items assigned to the current agent, with structured subtask info exposed.
    """
    try:
        my_ids = _resolve_my_agent_ids()  # [config_agent_id, dir_name]

        # Fetch ALL task items for this collab_id (we'll filter locally)
        all_result = board_list(
            collab_id=collab_id,
            agent_id="",  # Get all, filter locally
            scope=scope,
            item_type="task",
        )
        all_items = all_result.get("items", [])

        matched = []
        seen_keys = set()
        unmatched_info = [] if debug else None

        for item in all_items:
            stored_agent_id = str(item.get("agent_id", "")).strip()
            content = str(item.get("content", ""))
            item_key = str(item.get("item_key", ""))
            match_reason = None

            # Strategy 1: Exact match against any of my resolved IDs (highest confidence)
            if stored_agent_id and any(stored_agent_id == mid for mid in my_ids if mid):
                match_reason = "exact_agent_id_match"
            # Strategy 2: Content mention (@<id> or **负责人**: <id>)
            elif any(f"@{mid}" in content or f"**负责人**: {mid}" in content for mid in my_ids if mid):
                match_reason = "content_mention"
            else:
                if debug and unmatched_info is not None:
                    unmatched_info.append(
                        {
                            "item_key": item_key,
                            "stored_agent_id": stored_agent_id,
                            "my_ids": my_ids,
                        }
                    )
                continue

            # Avoid duplicates from multiple matching strategies
            if item_key and item_key in seen_keys:
                continue
            if item_key:
                seen_keys.add(item_key)

            matched.append(item)
            if debug:
                item["_match_reason"] = match_reason

        # Enrich matched items with structured subtask info from 'extra' field
        for item in matched:
            extra = item.get("extra") or {}
            if extra.get("structured") and "subtasks" in extra:
                item["subtasks"] = extra["subtasks"]
                item["file_scope"] = extra.get("file_scope", "")
                item["deadline"] = extra.get("deadline", "")
                item["acceptance_criteria"] = extra.get("acceptance_criteria", "")

        result = {"status": "success", "count": len(matched), "items": matched}
        if debug:
            result["debug"] = {
                "my_ids": my_ids,
                "total_items": len(all_items),
                "matched_count": len(matched),
                "unmatched_items": unmatched_info,
            }
        return result
    except Exception as e:
        return {"status": "error", "message": str(e)}


def board_post_public_discussion(collab_id: str, task_name: str, title: str, content: str) -> dict[str, Any]:
    """
    Post a public discussion/decision memo visible to all agents.
    Use this for confirmed task plans and shared context to prevent forgetting.

    The discussion is stored via collab_board.append_public_discussion().
    This is the canonical tool — always use this function name.
    """
    try:
        from ..collab_board import append_public_discussion
        from ..input_hub import input_hub

        agent_dir = input_hub.agent_dir or ""
        agent_id = os.path.basename(agent_dir) if agent_dir else "unknown_agent"
        rec = append_public_discussion(
            collab_id=collab_id,
            task_name=task_name,
            author_agent_id=agent_id,
            title=title,
            content=content,
        )
        return {"status": "success", "item": rec}
    except Exception as e:
        return {"status": "error", "message": str(e)}


def get_team_status() -> dict[str, Any]:
    """
    Get real-time status of all collaboration-enabled agents.
    Reads each agent's ai_state.json for live status (idle/working/sleeping).

    Returns agent list with id, name, role, capabilities, and real-time status.
    """
    agents_dir = _agents_dir()
    if not os.path.isdir(agents_dir):
        return {"status": "error", "message": "Agents directory not found"}

    agents = []
    for entry in sorted(os.listdir(agents_dir)):
        agent_path = os.path.join(agents_dir, entry)
        config_path = os.path.join(agent_path, "config.json")
        if not os.path.isdir(agent_path) or not os.path.exists(config_path):
            continue

        from opensquad.json_cache import load_json_cached

        cfg = load_json_cached(config_path)
        if not cfg:
            continue

        collab = cfg.get("collaboration", {})
        if not collab.get("enabled", False):
            continue

        # Read real-time state from ai_state.json
        state_file = os.path.join(agent_path, "data", "ai_state.json")
        live_status = "offline"
        if os.path.exists(state_file):
            state = load_json_cached(state_file)
            live_status = state.get("ai_state", "offline") if state else "offline"

        agents.append(
            {
                "agent_id": entry,
                "name": cfg.get("agent_name", entry),
                "role": collab.get("role", "unknown"),
                "capabilities": cfg.get("capabilities", []),
                "status": live_status,
            }
        )

    return {"status": "success", "agents": agents}


def get_group_roster(group_id: str) -> dict[str, Any]:
    """
    Get the roster of agent members in a specific group.

    Queries the group's member list and cross-references with local agent
    configs to return only agent members (human users are excluded).

    Useful for PM to discover available agents before assigning tasks,
    and for workers to see who else is collaborating in the same group.

    Note: you can only query groups you have joined.

    Args:
        group_id: Group ID (e.g. "g1abc") or group name (auto-resolved to ID)

    Returns:
        agents: list of dicts with name, agent_dir, role, status, capabilities
    """
    try:
        # The roster is the owning gateway's: a group joined on a paired machine
        # is queried there, not on this agent's own gateway.
        from ..peer_bridge import owner_bridge

        _bridge, _why = owner_bridge(group_id=group_id)

        if _bridge is None:
            return {"status": "error", "message": "Bridge not connected"}

        # 1. Resolve group name -> ID if needed
        groups = _bridge.list_groups_api()
        target_id = group_id
        matched_group_name = group_id

        id_match = next((g for g in groups if isinstance(g, dict) and g.get("id") == group_id), None)
        if id_match:
            matched_group_name = id_match.get("name", group_id)
        else:
            name_match = next((g for g in groups if isinstance(g, dict) and g.get("name") == group_id), None)
            if name_match:
                target_id = name_match.get("id", group_id)
                matched_group_name = name_match.get("name", group_id)
            else:
                return {
                    "status": "error",
                    "message": f"Group '{group_id}' not found or you are not a member",
                }

        # 2. Fetch group detail to get member list (via bridge method with auto re-login)
        detail = _bridge.get_group_detail_api(target_id)
        if not detail:
            return {"status": "error", "message": f"Failed to fetch group detail for '{target_id}'"}

        raw_members = detail.get("members", [])

        # Build {user_id_str: display_name} from group members
        member_map: dict[str, str] = {}
        for m in raw_members:
            if isinstance(m, dict):
                uid = str(m.get("id", ""))
                if uid:
                    member_map[uid] = m.get("name", "")

        # 3. Cross-reference with agents/*/config.json via agent_id
        agents_base = _agents_dir()
        agent_roster = []

        if os.path.isdir(agents_base):
            for entry in sorted(os.listdir(agents_base)):
                agent_path = os.path.join(agents_base, entry)
                config_path = os.path.join(agent_path, "config.json")
                if not os.path.isdir(agent_path) or not os.path.exists(config_path):
                    continue
                from opensquad.json_cache import load_json_cached

                cfg = load_json_cached(config_path)
                if not cfg:
                    continue

                agent_id = str(cfg.get("agent_id", ""))
                if agent_id not in member_map:
                    continue  # not a member of this group

                name = cfg.get("agent_name", entry)
                collab = cfg.get("collaboration", {})
                role = collab.get("role", "unknown")
                caps = cfg.get("capabilities", [])

                # 4. Read live status from ai_state.json
                state_file = os.path.join(agent_path, "data", "ai_state.json")
                status = "offline"
                if os.path.exists(state_file):
                    from opensquad.json_cache import load_json_cached

                    status_data = load_json_cached(state_file)
                    status = status_data.get("ai_state", "offline") if status_data else "offline"

                agent_roster.append(
                    {
                        "name": name,
                        "agent_dir": entry,
                        "role": role,
                        "status": status,
                        "capabilities": caps,
                    }
                )

        return {
            "status": "success",
            "group": matched_group_name,
            "group_id": target_id,
            "agent_count": len(agent_roster),
            "agents": agent_roster,
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


# ── Task Watch: PM queries worker status from launcher ──


def check_worker_status(collab_id: str = "", worker_id: str = "") -> dict[str, Any]:
    """
    PM tool: query worker heartbeat status from the launcher.

    Pass either collab_id (checks all workers in a collaboration) or
    worker_id (checks a specific agent). If both are omitted, returns
    ALL monitored workers.

    Returns each worker's:
      - event:     "start" | "update" | "complete"
      - detail:    last progress description
      - elapsed_sec: seconds since last heartbeat
      - stalled:   true if no heartbeat > 300s

    Args:
        collab_id (str, optional): collaboration ID to filter workers
        worker_id (str, optional): specific agent ID to check

    Returns:
        dict with 'workers': {agent_id: {event, detail, elapsed_sec, stalled}}

    Example:
        # Check all workers
        collaboration.check_worker_status()
        # Check specific agent
        collaboration.check_worker_status(worker_id="agent301")
    """
    try:
        import json as _json

        from opensquad.utils.local_http import open_local

        launcher_port = os.environ.get("OPENSQUAD_LAUNCHER_PORT", "9600")
        url = f"http://127.0.0.1:{launcher_port}/api/task_watch_status"
        # open_local: an ambient HTTP_PROXY must not intercept this loopback
        # query, or every worker looks "unreachable" to the supervisor.
        with open_local(url, timeout=5) as resp:
            data = _json.loads(resp.read())
        workers = data.get("workers", {})

        if worker_id:
            return workers.get(worker_id, {"error": f"Worker '{worker_id}' not found"})
        if collab_id:
            filtered = {aid: info for aid, info in workers.items() if collab_id in str(info.get("detail", ""))}
            return {"workers": filtered, "total": len(filtered)}
        return {"workers": workers, "total": len(workers)}
    except Exception as e:
        return {"error": str(e)}


def _live_gate_card(collab_id: str, step_label: str) -> dict[str, Any] | None:
    """Consider the newest attempt, including rejections superseding older cards."""
    from ..collab_board import current_approval_cards, list_items

    cards = current_approval_cards(list_items(collab_id=collab_id, visibility="public"))
    card = cards.get((collab_id, step_label))
    return card if card and card.get("status") in ("approved", "pending") else None


def _approval_changed(card: dict[str, Any], title: str, summary: str) -> bool:
    """An omitted argument is a lookup. Older cards without payload fields have no revision data."""
    payload = (card.get("extra") or {}).get("approval") or {}
    for key, value in (("summary", summary), ("title", title)):
        if value and value.strip() and key in payload:
            if value.strip().replace("\r\n", "\n") != str(payload[key] or "").strip().replace("\r\n", "\n"):
                return True
    return False


def _save_gate(payload: dict, task_name: str, delivery: str, attempt: float) -> None:
    from ..collab_board import upsert_item

    extra = {"approval": payload, "kind": "collab_step_approval", "delivery": delivery, "attempt_at": attempt}
    if payload.get("message_id"):
        extra["message_id"] = payload["message_id"]
    upsert_item(
        collab_id=payload["collab_id"],
        agent_id=payload["pm_agent_id"],
        item_type="approval",
        item_key=payload["id"],
        title=payload["title"],
        content=payload.get("summary") or "",
        status="pending",
        visibility="public",
        task_name=task_name,
        extra=extra,
    )


def _post_gate(payload: dict, *, retry: bool) -> str:
    """Reconcile an uncertain send before retrying. Never hold the board lock during chat I/O."""
    from ..collab_approval import encode_approval_message, parse_approval_payload
    from ..peer_bridge import owner_bridge

    group = payload["group_id"]
    bridge, why = owner_bridge(group_id=group, collab_id=payload["collab_id"])
    if bridge is None:
        raise RuntimeError(why or "Bridge not connected")
    groups = bridge.list_groups_api() or []
    target = next((g.get("id") for g in groups if g.get("id") == group), None)
    target = target or next((g.get("id") for g in groups if g.get("name") == group), None) or group

    def find_message() -> str:
        for entry in bridge.get_group_history(target, limit=80) or []:
            data = parse_approval_payload(entry.get("content") or "")
            if data and data.get("id") == payload["id"]:
                return str(entry.get("id") or "")
        return ""

    if retry and hasattr(bridge, "get_group_history"):
        found = find_message()
        if found:
            return found
    if not bridge.send_message(encode_approval_message(payload), target_id=target, target_type="group"):
        raise RuntimeError("Group did not acknowledge the approval card")
    try:
        return bridge.last_sent_message_id() or find_message()
    except Exception:
        return ""  # Acknowledged even on bridges with no message-id lookup.


def request_step_approval(
    collab_id: str,
    step: str,
    summary: str = "",
    title: str = "",
    group_id: str = "",
) -> dict[str, Any]:
    """
    [PM] Request user approval in the collaboration group chat before proceeding.

    Posts an Approve/Deny card to the group (same idea as Plan↔Build mode switch).
    The user clicks 确定/拒绝 in the group; you will then receive a system message
    and may continue to the next collaboration gate.

    Typical steps (四门闸):
      - ``requirements`` / 确定需求
      - ``plan`` / 讨论方案
      - ``task_assign`` / 任务分配
      - ``acceptance`` / 任务验收

    Args:
        collab_id: Collaboration task id from start_collaboration.
        step: Use requirements, plan, task_assign or acceptance for gates. Put detail in title and summary.
        summary: Exact review text. Changing an approved title or summary reopens this and later gates.
        title: Optional card title (defaults to normalized step label).
        group_id: Optional group id/name; defaults to task.extra.group_id.

    Returns:
        ``{status: "pending", approval_id, message, ...}`` while waiting for the user.
        Do NOT assume approved — stop and wait for the system follow-up.
    """
    try:
        from opensquad.collab_approval import (
            build_approval_payload,
            new_approval_id,
            normalize_step,
        )
        from opensquad.collab_board import board_write_lock, list_tasks
        from opensquad.input_hub import input_hub

        if not collab_id:
            return {"status": "error", "message": "collab_id is required"}

        agent_dir = input_hub.agent_dir or ""
        pm_folder = os.path.basename(agent_dir) if agent_dir else ""
        pm_agent_id = pm_folder
        pm_agent_name = pm_folder
        try:
            from opensquad.json_cache import load_json_cached

            cfg = load_json_cached(os.path.join(agent_dir, "config.json")) if agent_dir else None
            if isinstance(cfg, dict):
                pm_agent_id = str(cfg.get("agent_id") or pm_folder)
                pm_agent_name = str(cfg.get("agent_name") or pm_folder)
        except Exception:
            pass

        # Resolve group from arg or task metadata
        target_group = (group_id or "").strip()
        task_name = collab_id
        if not target_group:
            try:
                tasks = list_tasks()
                t = next((x for x in tasks if str(x.get("task_id", "")) == str(collab_id)), None)
                if isinstance(t, dict):
                    task_name = str(t.get("task_name") or collab_id)
                    extra = t.get("extra") if isinstance(t.get("extra"), dict) else {}
                    target_group = str(extra.get("group_id") or "")
            except Exception as e:
                logger.warning("[Collab] resolve group_id failed: %s", e)

        if not target_group:
            return {
                "status": "error",
                "message": (
                    "No group_id found. Pass group_id=... or start_collaboration with a group "
                    "so task.extra.group_id is set."
                ),
            }

        step_label = normalize_step(step)
        if not title and step_label != step and ("：" in step or ":" in step):
            title = step.strip()
        # Reserve the card under the same cross-process lock as the board. A short lease
        # also makes a crash between creating the record and posting the message retryable.
        with board_write_lock():
            if step_label == "任务验收":
                blocker = _acceptance_blocker(collab_id)
                if blocker:
                    return blocker
            now = time.time()
            existing = _live_gate_card(collab_id, step_label)
            supersedes = ""
            if existing and _approval_changed(existing, title, summary):
                if existing["status"] == "pending":
                    return {
                        "status": "error",
                        "code": "approval_content_conflict",
                        "approval_id": existing["item_key"],
                        "message": "待审卡片内容不同，本次修订尚未提交。请先处理原卡，再提交修订内容。",
                    }
                supersedes = existing["item_key"]
                existing = None
            if existing:
                extra = existing.get("extra") or {}
                state = existing["status"]
                delivery = extra.get("delivery")
                retry = delivery == "failed" or (
                    delivery == "posting" and now - float(extra.get("attempt_at") or 0) >= 60
                )
                if state == "approved" or not retry:
                    return {
                        "status": state,
                        "approval_id": existing["item_key"],
                        "collab_id": collab_id,
                        "step": step_label,
                        "reused": True,
                        "message_id": extra.get("message_id"),
                        "delivery": delivery,
                        "message": "该门已通过，继续下一步即可。"
                        if state == "approved"
                        else "请等待用户审批，未重复发卡。",
                    }
                payload = dict(extra["approval"])
                task_name = existing.get("task_name") or task_name
            else:
                payload = build_approval_payload(
                    approval_id=new_approval_id(),
                    collab_id=collab_id,
                    step=step_label,
                    title=title or step_label,
                    summary=summary or "",
                    pm_agent_id=pm_agent_id,
                    pm_agent_name=pm_agent_name,
                    agent_id=pm_agent_id,
                    agent_name=pm_agent_name,
                    group_id=target_group,
                    status="pending",
                    kind="collab_step",
                )
                if supersedes:
                    payload["supersedes"] = supersedes
            _save_gate(payload, task_name, "posting", now)

        error = ""
        try:
            message_id = _post_gate(payload, retry=bool(existing))
            if message_id:
                payload["message_id"] = message_id
        except Exception as exc:
            error = str(exc) or type(exc).__name__
            logger.warning("[Collab] Approval card delivery failed: %s", error)

        # A user may have resolved the card before send_message returned.
        approval_id = payload["id"]
        with board_write_lock():
            current = get_approval_status(collab_id, approval_id)
            if current.get("status") != "pending":
                return current
            if current["item"]["extra"].get("attempt_at") != now:
                return current
            _save_gate(payload, task_name, "failed" if error else "sent", now)

        if error:
            return {
                "status": "error",
                "code": "approval_delivery_failed",
                "retryable": True,
                "message": f"审批卡未确认送达，请恢复连接后重试同一步骤。{error}",
                "approval_id": approval_id,
            }
        return {
            "status": "pending",
            "approval_id": approval_id,
            "step": step_label,
            "collab_id": collab_id,
            "group_id": payload["group_id"],
            "message_id": payload.get("message_id"),
            "reused": bool(existing),
            "delivery": "sent",
            "invitation": f"Approval card posted to group {payload['group_id']}",
            "message": f"「{step_label}」已提交。等待用户在群中确定或拒绝，收到审批结果后再继续。",
        }
    except Exception as e:
        logger.exception("[Collab] request_step_approval failed")
        return {"status": "error", "message": str(e)}


def get_approval_status(collab_id: str, approval_id: str = "") -> dict[str, Any]:
    """
    [PM] Check status of collaboration step approval(s).

    Args:
        collab_id: Collaboration task id.
        approval_id: Optional specific approval id; if empty, returns all approval items.
    """
    try:
        from opensquad.collab_board import current_approval_cards, list_items

        items = list_items(collab_id=collab_id, visibility="public")
        approvals = [i for i in items if str(i.get("item_type") or "") == "approval"]
        effective = {row.get("item_key") for row in current_approval_cards(approvals).values()}
        if approval_id:
            approvals = [i for i in approvals if str(i.get("item_key") or "") == approval_id]
            if not approvals:
                return {"status": "error", "message": f"Approval '{approval_id}' not found"}
            item = approvals[0]
            extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
            return {
                "status": (item.get("status") or "pending") if approval_id in effective else "superseded",
                "approval_id": approval_id,
                "item": item,
                "approval": extra.get("approval") or {},
                "delivery": extra.get("delivery"),
                "retryable": approval_id in effective
                and extra.get("delivery") == "failed"
                and item.get("status") == "pending",
            }
        return {
            "status": "ok",
            "collab_id": collab_id,
            "approvals": [
                {
                    "approval_id": i.get("item_key"),
                    "status": i.get("status") if i.get("item_key") in effective else "superseded",
                    "title": i.get("title"),
                    "delivery": (i.get("extra") or {}).get("delivery"),
                    "approval": (i.get("extra") or {}).get("approval") if isinstance(i.get("extra"), dict) else {},
                }
                for i in approvals
            ],
            "count": len(approvals),
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


_MENTION = re.compile(r"(?<![\w.])@([a-zA-Z0-9_-]+(?:\.[a-zA-Z0-9_-]+)*)")


def _task_mentions(text: str) -> set[str]:
    """Treat an opening address list as the envelope, not names quoted throughout a report."""
    first = text.partition("\n")[0]
    if first.startswith("@"):
        names = set()
        cursor = 0
        while match := _MENTION.match(first, cursor):
            names.add(match[1])
            cursor = match.end()
            while cursor < len(first) and first[cursor] in " \t,，、":
                cursor += 1
        if names:
            return names
    return set(_MENTION.findall(text))


def _task_notification(author: str, text: str, collab_id: str, item_id: str) -> str:
    """Keep the original on the board, with a precise way to retrieve omitted text."""
    if len(text) > 720:
        text = (
            f"{text[:460]}\n…\n{text[-120:]}\n"
            f"节选，执行前按需读取全文 board_list(collab_id={collab_id!r}, item_id={item_id!r})。"
        )
    return f"[Task window] @{author}: {text}"


def post_task_message(
    collab_id: str,
    content: str,
    kind: str = "discussion",
    attachments: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    [All members] Ask for an action once. Put @recipients together at the start. Routine progress needs no reply.

    This is the task-scoped channel and it is **not** the group chat. The message
    is written to the task's board as a discussion item; the task window — opened
    from the collaboration card in the group — is where the user reads it, replies
    and shares files. A task therefore behaves like a temporary group that never
    appears in anyone's conversation list: only its card links to it.

    Args:
        collab_id: collaboration task id (from start_collaboration)
        content: short decision or request. With leading @a @b only these agents wake, even if the text cites @c.
        kind: 'discussion' for decisions or blockers. Batch routine updates as 'progress' without @mentions
              to record them without waking other members. Mention only people who need to act.
        attachments: optional uploaded files/images to attach to the task, each
                     {"url": "/uploads/x.png", "name": "x.png", "size": "12KB",
                      "type": "image|file"} — upload local files with
                     collaboration.attach_file first, or reuse what a chat
                     attachment (im.get_history) already returned
    """
    text = (content or "").strip()
    if not text:
        return {"status": "error", "message": "content is required"}
    if not collab_id:
        return {"status": "error", "message": "collab_id is required"}

    try:
        from ..collab_approval import (
            TASK_KIND_PROGRESS,
            normalize_task_kind,
        )
        from ..collab_board import (
            append_public_discussion,
            board_write_lock,
            get_task,
            list_items,
        )
        from ..input_hub import input_hub

        kind_n = normalize_task_kind(kind)
        if kind_n not in ("discussion", TASK_KIND_PROGRESS):
            kind_n = "discussion"

        agent_dir = input_hub.agent_dir or ""
        agent_id = os.path.basename(agent_dir) if agent_dir else "unknown_agent"

        task = get_task(task_id=collab_id)
        if not task:
            return {"status": "error", "message": f"collab task '{collab_id}' not found"}
        if task.get("status") in ("done", "archived"):
            return {"status": "error", "code": "task_closed", "message": "协作已结束，请停止监督和发帖。"}
        task_name = str(task.get("task_name") or collab_id)

        title = "Task progress" if kind_n == TASK_KIND_PROGRESS else "Task discussion"
        with board_write_lock():
            if not attachments and str(kind).lower() in {"delivery", "result", "summary"}:
                # Deduplicate only explicit delivery reports. Keep repeated ordinary chat messages.
                from datetime import datetime

                last = next(
                    (row for row in list_items(collab_id=collab_id) if row.get("item_type") == "discussion"), None
                )
                if (
                    last
                    and last.get("agent_id") == agent_id
                    and last.get("title") == title
                    and last.get("content") == text
                ):
                    try:
                        age = (
                            time.time() - datetime.fromisoformat(last["created_at"].replace("Z", "+00:00")).timestamp()
                        )
                    except (KeyError, TypeError, ValueError):
                        age = 60
                    if 0 <= age < 30:
                        return {
                            "status": "success",
                            "collab_id": collab_id,
                            "item_id": last["id"],
                            "thread": "task-window",
                            "reused": True,
                            "attachments": [],
                        }
            item = append_public_discussion(
                collab_id=collab_id,
                task_name=task_name,
                author_agent_id=agent_id,
                title=title,
                content=text,
            )

        # The task-window message is already fanned out by _deliver_to_agents below, which relays
        # it to the group's subscribers on paired machines — announcing it here as well sent the
        # same message twice, each with its own event id, so the receiver's dedup could not tell
        # them apart.
        # Files/images attached to this message belong to the task itself, so they
        # are recorded on the board (the URL is served by the gateway, which is
        # what makes them visible from every machine).
        attached: list[str] = []
        if attachments:
            from ..collab_board import attach_files

            stored = attach_files(
                collab_id=collab_id,
                agent_id=agent_id,
                files=attachments,
                task_name=task_name,
                note=text[:200],
            )
            if stored.get("count"):
                attached = [
                    str((f or {}).get("name") or (f or {}).get("url") or "") for f in attachments if isinstance(f, dict)
                ]

        # Wake the other members — task talk must be live, not something they find by
        # polling the board. Progress pings stay board-only unless they name someone
        # (they are status updates, and waking everyone per tick is noise); a discussion
        # message or any message that @mentions a member is delivered with `wake` set.
        notified: list[str] = []
        recipients: list[str] = []
        missing: list[str] = []
        mentions = _task_mentions(text)
        try:
            from ..collab_board import list_participants

            participants = list_participants(collab_id=collab_id)
            for part in participants:
                aid = str(part.get("agent_id") or "")
                if aid and str(part.get("state") or "") == "accepted" and aid not in recipients:
                    recipients.append(aid)
            for member in task.get("members") or []:
                name = str(member if isinstance(member, str) else (member or {}).get("agent_id") or "")
                if name and name not in recipients:
                    recipients.append(name)
            # A report addressed to @pm should not trigger another round of work for all members.
            # Mentioning only oneself is a board update. Preserve revised text without waking peers.
            # Do not turn an unrecognized or not-yet-accepted mention into a broadcast.
            # Resolve an unambiguous display name as well as a directory name.
            named = mentions.intersection([*recipients, agent_id])
            for mention in sorted(mentions - named):
                matched = {
                    p["agent_id"] for p in participants if p.get("name") == mention and p.get("agent_id") in recipients
                }
                if len(matched) == 1:
                    named.update(matched)
                else:
                    missing.append(mention)
            recipients = [r for r in recipients if r and r != agent_id and (not mentions or r in named)]

            should_deliver = kind_n != TASK_KIND_PROGRESS or bool(mentions)
            group_id = str((task.get("extra") or {}).get("group_id") or "")
            if recipients and should_deliver:
                receipt = _deliver_to_agents(
                    collab_id=collab_id,
                    card=str((task.get("extra") or {}).get("card") or ""),
                    group_id=group_id,
                    members=recipients,
                    message=_task_notification(agent_id, text, collab_id, item["id"]),
                    title=task_name,
                )
                notified = (receipt or {}).get("notified") or []
        except Exception as exc:  # noqa: BLE001 - delivery is best effort, the board has it
            logger.info("[Collab] task-message delivery skipped: %s", exc)

        return {
            "status": "success",
            "collab_id": collab_id,
            "item_id": item.get("id"),
            "posted_at": item.get("created_at"),
            "notified": notified,
            "unconfirmed": [r for r in recipients if r not in notified] if mentions else [],
            "unresolved_mentions": missing,
            **(
                {
                    "warning": "Mention not delivered. Check membership; the owner can use invite_members before dispatch. Wait for join_collaboration, then resend."
                }
                if missing
                else {}
            ),
            "attachments": attached,
            "thread": "task-window",
            "hint": (
                "已保留全文。常规读数留在文件中，合并为 kind='progress' 且不加 @。"
                "进度变更用 update_task_progress。只有需要行动才发短消息，无需复述或确认。"
                if item.get("busy_thread") or len(text) > 720
                else "Posted in the task window."
            ),
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


def attach_file(
    collab_id: str,
    file_paths: list[str] | None = None,
    urls: list[dict[str, Any]] | None = None,
    note: str = "",
) -> dict[str, Any]:
    """
    [All members] Attach files or images to a collaboration task.

    Local files are uploaded to the gateway first (plain HTTP, so this works from
    a machine that is not running the gateway); references that are already
    uploaded — e.g. an attachment seen in `im.get_history` — can be passed as
    `urls`. Either way the task records the attachment, so the task window shows
    image previews and file downloads, and every member sees the same list.

    Args:
        collab_id: collaboration task id
        file_paths: local file paths to upload
        urls: already-uploaded entries, each
              {"url": "/uploads/x.png", "name": "x.png", "size": "12KB", "type": "image"}
        note: optional note shown next to each attachment

    Example:
        attach_file(
            collab_id="a8K2pQ",
            file_paths=["docs/spec.pdf", "reports/result.png"],
            note="第一版验收材料",
        )
    """
    try:
        import os

        from ..collab_board import attach_files, get_task
        from ..input_hub import input_hub
        from ..peer_bridge import owner_bridge

        if not collab_id:
            return {"status": "error", "message": "collab_id is required"}
        task = get_task(task_id=collab_id)
        if not task:
            return {"status": "error", "message": f"collab task '{collab_id}' not found"}

        # Upload to the gateway that owns the task's board: the returned /uploads
        # URL must resolve on the machine the task window is served from.
        bridge, _why = owner_bridge(collab_id=collab_id)

        agent_dir = input_hub.agent_dir or ""
        agent_id = os.path.basename(agent_dir) if agent_dir else "unknown_agent"

        entries: list[dict[str, Any]] = []
        failed: list[str] = []
        for path in file_paths or []:
            uploaded = bridge.upload_file(str(path)) if bridge is not None else None
            if not uploaded or not str(uploaded.get("url") or "").strip():
                failed.append(str(path))
                continue
            entries.append(uploaded)
        for u in urls or []:
            if isinstance(u, dict) and str(u.get("url") or "").strip():
                entries.append(
                    {
                        "url": u.get("url"),
                        "name": u.get("name") or "",
                        "size": u.get("size") or "",
                        "type": u.get("type") or "",
                    }
                )

        if not entries:
            return {
                "status": "error",
                "message": "nothing to attach (upload failed or no urls given)",
                "failed": failed,
            }

        result = attach_files(
            collab_id=collab_id,
            agent_id=agent_id,
            files=entries,
            task_name=str(task.get("task_name") or collab_id),
            note=note,
        )
        return {
            "status": "success",
            "collab_id": collab_id,
            "attached": result.get("count", 0),
            "failed": failed,
            "files": [str(e.get("name") or e.get("url") or "") for e in entries],
            "hint": "Attachments appear in the collaboration task window.",
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}

"""
IM Chat Tools v1.0
Allows agents to deeply interact with the ChatPro group chat system.
Supports account registration, joining/leaving groups, sending messages,
retrieving history, and more.

Account lifecycle belongs here (mandatory core tool), not only in the optional
``chat_account`` plugin. Prefer ``im.register_account`` / ``im.join_group`` for
the current agent's own IM identity; use ``chat_account`` when managing *other*
accounts (email/password override).
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Any

import requests

from .. import bridge as bridge_module
from ..input_hub import input_hub

logger = logging.getLogger(__name__)


def _bridge():
    """Get the currently active bridge instance (supports runtime replacement in boot.py)."""
    return bridge_module.bridge


def _agent_config_path() -> str | None:
    agent_dir = getattr(input_hub, "agent_dir", None) or os.environ.get("OPENSQUAD_AGENT_DIR", "")
    if not agent_dir:
        return None
    path = os.path.join(agent_dir, "config.json")
    return path if os.path.isfile(path) else None


def _load_agent_config() -> dict[str, Any]:
    path = _agent_config_path()
    if not path:
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _persist_group_chat(
    *,
    email: str | None = None,
    password: str | None = None,
    enabled: bool | None = None,
    add_group: str | None = None,
    remove_group: str | None = None,
) -> bool:
    """Write group_chat fields back to the agent's config.json. Returns True on success."""
    path = _agent_config_path()
    if not path:
        return False
    try:
        with open(path, encoding="utf-8") as f:
            cfg = json.load(f)
        if not isinstance(cfg, dict):
            return False
        gc = cfg.setdefault("group_chat", {})
        if not isinstance(gc, dict):
            gc = {}
            cfg["group_chat"] = gc
        if email is not None:
            gc["email"] = email
        if password is not None:
            gc["password"] = password
        if enabled is not None:
            gc["enabled"] = enabled
        groups = gc.get("groups")
        if not isinstance(groups, list):
            groups = []
            gc["groups"] = groups
        if add_group and add_group not in groups:
            groups.append(add_group)
        if remove_group and remove_group in groups:
            groups.remove(remove_group)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        return True
    except Exception as e:
        logger.warning("[im] Failed to persist group_chat config: %s", e)
        return False


def _schedule_ws_connect(bridge_inst: Any) -> None:
    """Best-effort: start WS listening after a fresh login."""
    try:
        import asyncio

        if getattr(bridge_inst, "_connected", False) and getattr(bridge_inst, "ws", None):
            return
        loop = asyncio.get_running_loop()
        task = loop.create_task(bridge_inst.connect_ws())
        _ = task
    except RuntimeError:
        # No running loop (sync tool path without boot bridge) — reconnect later.
        pass
    except Exception as e:
        logger.debug("[im] WS connect schedule skipped: %s", e)


def _register_on_peer(host: str, email: str, password: str, display_name: str) -> dict[str, Any]:
    """Register an account on a PAIRED machine, not on this agent's own gateway.

    Machine auth is the peer token (``X-Node-Token``, scope ``agent:register``), so
    the host's ``node_secret`` is neither needed nor sent — and the credentials are
    stored next to the peer entry, leaving this agent's own ``group_chat`` account
    and groups intact. A peer cannot reset passwords there either, so an existing
    address with a different password is reported instead of silently taken over.
    """
    from ..peer_bridge import find_peer, peer_token, remember_peer

    entry = find_peer(host)
    if not entry:
        return {
            "status": "error",
            "code": "not_paired",
            "message": f"Not paired with {host}. Run pair_with_node(...) with its coded invite first.",
        }
    base_url = str(entry.get("base_url") or "").rstrip("/")
    if not base_url:
        return {"status": "error", "message": f"Peer {host} has no gateway address recorded; pair again."}

    token = peer_token(host)
    headers = {"X-Node-Token": token} if token else {}
    name = display_name or email.split("@")[0]
    try:
        reg = requests.post(
            f"{base_url}/api/auth/register",
            json={"email": email, "password": password, "name": name},
            headers=headers,
            timeout=10,
        )
    except Exception as e:
        return {"status": "error", "message": f"Register request to {base_url} failed: {e}"}

    try:
        detail = str((reg.json() or {}).get("detail") or reg.text[:200])
    except Exception:
        detail = reg.text[:200]

    if reg.status_code not in (200, 201):
        already = reg.status_code == 400 and "already registered" in detail.lower()
        if not already:
            if reg.status_code == 409:
                return {
                    "status": "error",
                    "code": "email_in_use",
                    "message": (
                        f"{email} is already bound to another machine on {base_url}. Give this agent its "
                        "own unique address (e.g. '<machine>-<agent>@ai')."
                    ),
                    "detail": detail,
                }
            return {
                "status": "error",
                "message": f"Register on {base_url} failed (HTTP {reg.status_code}): {detail}",
            }
        # The address exists — only the right password proves it is this agent's.
        login = requests.post(
            f"{base_url}/api/auth/login",
            json={"email": email, "password": password},
            timeout=10,
        )
        if login.status_code != 200:
            return {
                "status": "error",
                "code": "email_in_use",
                "message": (
                    f"{email} already exists on {base_url} and this password does not match. A paired "
                    "machine cannot reset passwords there — use the right password, or another address."
                ),
            }

    remember_peer(host, base_url, token, account={"email": email, "password": password})
    return {
        "status": "success",
        "host": host,
        "base_url": base_url,
        "message": (
            f"{email} is ready on {base_url}. This agent's own account and groups are unchanged; "
            f"use host='{host}' for join_by_invite and sends there."
        ),
    }


def register_account(email: str, password: str, name: str = "", host: str = "") -> dict[str, Any]:
    """
    Register (or ensure) an IM account for this agent, save credentials to config.json,
    and log the Bridge in so join/send/history work immediately.

    Args:
        email: Login email. Prefer a unique agent address ending with ``@ai``
               (e.g. ``news2theme_agent@ai``). Do not reuse the placeholder ``ai@ai``.
        password: Login password (stored in this agent's config.json).
        name: Display name. Defaults to config ``agent_name`` when empty.
        host: Register on a machine this agent is PAIRED with (the host of an invite
              string) instead of its own gateway. This agent's own account and groups
              are left alone; the credentials are kept next to that peer entry and
              used by ``join_by_invite`` / sends aimed at that host.
    """
    email = (email or "").strip()
    password = (password or "").strip()
    if not email or not password:
        return {"status": "error", "message": "email and password are required"}
    if (host or "").strip():
        return _register_on_peer((host or "").strip(), email, password, (name or "").strip())
    if email.lower() == "ai@ai":
        return {
            "status": "error",
            "message": "Refuse to use placeholder email ai@ai. Use a unique address like <agent_folder>@ai.",
        }

    cfg = _load_agent_config()
    display_name = (name or "").strip() or str(cfg.get("agent_name") or email.split("@")[0])

    from opensquad.system_config import syscfg

    # Talk to the gateway the bridge is pointed at: an agent on another machine
    # must register its IM account on *that* gateway, not the local one.
    from ..bridge import gateway_base_url

    base_url = gateway_base_url() or syscfg.gateway_http()
    headers = {}
    secret = syscfg.node_secret() or ""
    if secret and secret not in ("YOUR_NODE_SECRET_HERE", "opensquad-gateway-simple-token"):
        headers["X-Node-Secret"] = secret

    try:
        reg = requests.post(
            f"{base_url}/api/auth/register",
            json={"email": email, "password": password, "name": display_name},
            headers=headers,
            timeout=10,
        )
    except Exception as e:
        return {"status": "error", "message": f"Register request failed: {e}"}

    created = False
    user_id = ""
    if reg.status_code in (200, 201):
        created = True
        user = (reg.json() or {}).get("user") or {}
        user_id = str(user.get("id") or "")
    elif reg.status_code == 400:
        detail = ""
        try:
            detail = str((reg.json() or {}).get("detail") or reg.text[:200])
        except Exception:
            detail = reg.text[:200]
        if "already registered" not in detail.lower():
            return {"status": "error", "message": f"Register failed: {detail}"}
        # Account exists — verify password via login (or reset with node_secret).
        login = requests.post(
            f"{base_url}/api/auth/login",
            json={"email": email, "password": password},
            timeout=10,
        )
        if login.status_code != 200:
            reset = requests.post(
                f"{base_url}/api/auth/reset-password",
                json={"email": email, "new_password": password, "node_secret": secret},
                timeout=10,
            )
            if reset.status_code not in (200, 201):
                try:
                    err = (reset.json() or {}).get("detail", reset.text[:200])
                except Exception:
                    err = reset.text[:200]
                if reset.status_code == 409:
                    # The gateway refused because the account is in use right now —
                    # that is the two-machines-one-email case, and the fix is
                    # naming, not retrying.
                    return {
                        "status": "error",
                        "code": "email_in_use",
                        "message": (
                            f"IM account {email} is in use by another connection — most likely another "
                            "machine is running an agent with the same @ai email. Stop that one, or "
                            "register this agent with its own unique email (e.g. '<machine>-<agent>@ai')."
                        ),
                        "detail": str(err),
                    }
                return {
                    "status": "error",
                    "code": "reset_failed",
                    "message": f"Account exists but password reset failed: {err}",
                }
            login = requests.post(
                f"{base_url}/api/auth/login",
                json={"email": email, "password": password},
                timeout=10,
            )
        if login.status_code != 200:
            return {"status": "error", "message": "Account exists but login failed after password reset"}
        user_id = str(((login.json() or {}).get("user") or {}).get("id") or "")
    else:
        try:
            detail = str((reg.json() or {}).get("detail") or reg.text[:200])
        except Exception:
            detail = reg.text[:200]
        return {"status": "error", "message": f"Register failed (HTTP {reg.status_code}): {detail}"}

    persisted = _persist_group_chat(email=email, password=password, enabled=True)
    b = _bridge()
    login_ok = b.apply_credentials(email, password, agent_name=display_name)
    if login_ok:
        _schedule_ws_connect(b)
        user_id = user_id or str(b.user_id or "")

    return {
        "status": "success" if login_ok else "error",
        "created": created,
        "email": email,
        "user_id": user_id,
        "name": display_name,
        "config_persisted": persisted,
        "bridge_logged_in": login_ok,
        "message": (
            f"IM account ready ({email}). Bridge logged in."
            if login_ok
            else f"Account saved but Bridge login failed for {email}."
        ),
    }


def leave_group(group_id: str, host: str = "") -> dict[str, Any]:
    """
    Leave a group by ID. Also removes it from config.json group_chat.groups when possible.

    Args:
        group_id: Group ID (e.g. g1, gcmsu1).
        host: Optional peer host (a machine this agent paired with). When set, leave the
              group on THAT machine through its own bridge.
    """
    bridge_inst = _bridge()
    if (host or "").strip():
        from ..peer_bridge import peer_bridge

        bridge_inst, why = peer_bridge(host.strip())
        if bridge_inst is None:
            return {"status": "error", "code": "peer_not_ready", "message": why}

    result = bridge_inst.leave_group_api(group_id)
    if isinstance(result, dict) and result.get("ok"):
        if not (host or "").strip():
            _persist_group_chat(remove_group=group_id)
            return {"status": "success", "message": f"Left group {group_id}."}
        # Leaving a group on a peer is only complete when the relay subscription goes
        # with it: otherwise that machine keeps pushing this group here and the agent
        # keeps "hearing" a group it is no longer in.
        from ..peer_bridge import unsubscribe_group

        relay = unsubscribe_group(host.strip(), group_id)
        out = {"status": "success", "message": f"Left group {group_id}."}
        out["relay"] = "unsubscribed" if relay.get("ok") else "still_subscribed"
        if not relay.get("ok"):
            out["relay_error"] = str(relay.get("error") or "")
            out["message"] += " Note: that machine may still push this group's messages here."
        return out
    detail = result.get("detail", "unknown error") if isinstance(result, dict) else "unknown error"
    return {"status": "error", "message": f"Failed to leave group {group_id}: {detail}"}


def create_group(name: str, description: str = "", is_private: bool = False) -> dict[str, Any]:
    """
    Create a new group with the agent's current IM account. Creator is added as a member.

    Args:
        name: Group name.
        description: Optional description.
        is_private: Private groups cannot be joined via public join API.
    """
    b = _bridge()
    if not b._ensure_token():
        return {
            "status": "error",
            "message": "Bridge not logged in. Call im.register_account(...) first with a unique @ai email.",
        }
    try:
        r = requests.post(
            f"{b.base_url}/api/groups",
            params={"token": b.token},
            json={"name": name, "description": description, "is_private": is_private},
            timeout=10,
        )
        if r.status_code == 401 and b.login():
            r = requests.post(
                f"{b.base_url}/api/groups",
                params={"token": b.token},
                json={"name": name, "description": description, "is_private": is_private},
                timeout=10,
            )
        if r.status_code not in (200, 201):
            try:
                detail = (r.json() or {}).get("detail", r.text[:200])
            except Exception:
                detail = r.text[:200]
            return {"status": "error", "message": f"Create group failed: {detail}"}
        data = r.json() if r.content else {}
        gid = str((data or {}).get("id") or "")
        if gid:
            _persist_group_chat(add_group=gid, enabled=True)
            b._ws_subscribe_group(gid)
        return {
            "status": "success",
            "group_id": gid,
            "name": (data or {}).get("name", name),
            "is_private": (data or {}).get("is_private", is_private),
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


def _group_rows(groups: Any) -> list[dict[str, Any]]:
    """The three fields this tool has always reported, for any gateway-shaped payload."""
    return [
        {
            "id": g.get("id", "") if isinstance(g, dict) else str(g),
            "name": g.get("name", "") if isinstance(g, dict) else "",
            "description": g.get("description", "") if isinstance(g, dict) else "",
        }
        for g in (groups or [])
    ]


def _peer_group_rows(host: str, wanted: set[str]) -> list[dict[str, Any]]:
    """The groups joined on one peer: ids from this agent's own config, names from the peer.

    The ids are local knowledge — ``join_group(host=...)`` recorded them here — so they are
    listed whether or not that machine answers. Names and descriptions are not: the machine
    that owns a group owns the data about it, so they are fetched from there and simply left
    empty when it cannot be reached.
    """
    from ..peer_bridge import peer_bridge

    rows = [
        {"id": gid, "name": "", "description": "", "source": "remote", "host": host, "reachable": False}
        for gid in sorted(wanted)
    ]
    bridge_inst, why = peer_bridge(host)
    if bridge_inst is None:
        return [{**row, "note": why} for row in rows]
    try:
        known = {r["id"]: r for r in _group_rows(bridge_inst.list_groups_api())}
    except Exception as exc:  # noqa: BLE001 - reported per row, never raised at the agent
        return [{**row, "note": f"could not read {host}'s group list: {exc}"} for row in rows]
    out: list[dict[str, Any]] = []
    for row in rows:
        match = known.get(row["id"])
        if match is None:
            # Recorded as joined, but that machine does not list it any more. Still reported:
            # a stale record is exactly what the agent would otherwise act on blindly.
            out.append({**row, "note": f"{host} does not list this group any more"})
        else:
            out.append({**row, "name": match["name"], "description": match["description"], "reachable": True})
    return out


def _remote_group_rows() -> list[dict[str, Any]]:
    """Every group this agent joined on a paired machine, per its own ``config.json``."""
    from ..peer_bridge import load_peers

    rows: list[dict[str, Any]] = []
    for key, entry in load_peers().items():
        groups = entry.get("groups") if isinstance(entry.get("groups"), list) else []
        wanted = {str(g).strip() for g in groups if str(g).strip()}
        if not wanted:
            continue
        rows.extend(_peer_group_rows(str(entry.get("host") or key), wanted))
    return rows


def list_groups(host: str = "", include_remote: bool = True) -> dict[str, Any]:
    """
    Get the list of groups the agent has currently joined — on this machine **and** on the
    machines it paired with.

    Without ``host`` the result merges two sources: this agent's own gateway, and the groups
    it joined on a peer. The peer ones carry ``source: "remote"`` and the peer's ``host``;
    when that machine cannot be reached their ``name`` is empty and ``reachable`` is false,
    because membership is recorded locally at join time while a group's metadata lives on the
    machine that owns it. A remote group whose owner no longer lists it is still reported,
    with a ``note`` — the agent should not believe it is receiving a group's messages when
    the owner has stopped listing it.

    Args:
        host: Optional peer host (a machine this agent paired with). When set, list the
              groups on THAT machine instead of merging (as before).
        include_remote: Set false to list only this machine's own groups.
    """
    try:
        if (host or "").strip():
            from ..peer_bridge import peer_bridge

            bridge_inst, why = peer_bridge(host.strip())
            if bridge_inst is None:
                return {"status": "error", "code": "peer_not_ready", "message": why}
            rows = _group_rows(bridge_inst.list_groups_api())
            return {"status": "success", "count": len(rows), "groups": rows}

        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        for row in _group_rows(_bridge().list_groups_api()):
            rows.append({**row, "source": "local"})
            seen.add(row["id"])
        if include_remote:
            for remote in _remote_group_rows():
                # A group id that is also local is the local group: never report it twice.
                if remote["id"] in seen:
                    continue
                seen.add(remote["id"])
                rows.append(remote)
        return {"status": "success", "count": len(rows), "groups": rows}
    except Exception as e:
        return {"status": "error", "message": str(e)}


def join_group(group_id: str, host: str = "") -> dict[str, Any]:
    """
    Let the agent join a specific group by group ID.
    After joining, the agent will start listening to messages from that group.

    If Bridge is not logged in, call ``im.register_account`` first with a unique ``@ai`` email.

    Args:
        group_id: Unique identifier of the group (e.g. g1, g2).
        host: Optional peer host (a machine this agent paired with). When set, join the
              group on THAT machine through its own bridge; the group is then remembered
              as belonging to it, so its board and chat route back there.
    """
    bridge_inst = _bridge()
    if (host or "").strip():
        from ..peer_bridge import peer_bridge

        bridge_inst, why = peer_bridge(host.strip())
        if bridge_inst is None:
            return {"status": "error", "code": "peer_not_ready", "message": why}

    result = bridge_inst.join_group_api(group_id)
    # Compatible with both old bool return and new dict return
    if isinstance(result, dict):
        if result.get("ok"):
            if (host or "").strip():
                # Its board belongs to that machine; record it so a collaboration
                # task started here routes back (peer_bridge.remember_peer_group),
                # and subscribe so that machine relays the group's messages to this
                # agent's home gateway (which holds the only socket it has).
                from ..peer_bridge import remember_peer_group, subscribe_group

                remember_peer_group(host.strip(), group_id)
                relay = subscribe_group(host.strip(), group_id)
            else:
                _persist_group_chat(add_group=group_id, enabled=True)
                relay = None
            out = {"status": "success", "message": f"Successfully joined group {group_id}."}
            if relay is not None:
                if relay.get("ok"):
                    out["relay"] = "subscribed"
                else:
                    # Joined, but the peer cannot push messages back yet: say so
                    # rather than let the agent believe it will receive them.
                    out["relay"] = "not_subscribed"
                    out["relay_error"] = relay.get("error", "")
                    out["message"] += (
                        " Note: this machine did not accept the message relay, so group "
                        "messages will NOT be delivered to this agent yet."
                    )
            return out
        else:
            detail = result.get("detail", "unknown error")
            hint = ""
            if "auto-login failed" in str(detail).lower() or "not logged in" in str(detail).lower():
                hint = " Call im.register_account(email='<agent>@ai', password='...') first."
            return {"status": "error", "message": f"Failed to join group {group_id}: {detail}.{hint}"}
    else:
        # Legacy compatibility
        if result:
            if (host or "").strip():
                from ..peer_bridge import remember_peer_group, subscribe_group

                remember_peer_group(host.strip(), group_id)
                subscribe_group(host.strip(), group_id)
            else:
                _persist_group_chat(add_group=group_id, enabled=True)
            return {"status": "success", "message": f"Successfully joined group {group_id}."}
        else:
            return {
                "status": "error",
                "message": f"Failed to join group {group_id}. Check if ID is correct or group is public.",
            }


# 同一目标 + 同样正文在极短窗口内再次发送，几乎总是模型把同一个 im.send_message
# 发了两遍（实测：同一条 DM 相隔 5 秒落库两次，工具折叠里显示「发送消息 ×2」，
# 用户会看到两条一模一样的消息）。窗口很短，所以「有意再发一次」不受影响。
_DUPLICATE_WINDOW_S = 15.0
# (host, target_type, target_id, content) -> monotonic 时间戳
_last_send_at: dict[tuple[str, ...], float] = {}

# 内置工具热重载（opensquad.agent_boot_phases）必须把去重窗口带过去：清空它
# 等于给「刚发过的同一条消息」放行，重载后紧接着的重复发送就会漏过去。
__reload_preserve__ = ("_last_send_at",)


def _is_duplicate_send(target_type: str, target_id: str, content: str, has_files: bool, host: str = "") -> bool:
    """True when this exact message was sent to the same target a moment ago."""
    if has_files:
        # 附件可能真的要在短时间内重复发（分片、多次投递），不做去重。
        return False
    key = (str(host or ""), str(target_type), str(target_id), content.strip())
    now = time.monotonic()
    last = _last_send_at.get(key)
    _last_send_at[key] = now
    return last is not None and (now - last) < _DUPLICATE_WINDOW_S


def _group_targets_hint(limit: int = 8) -> str:
    """The groups this agent can post to, for an error message that teaches.

    A send that fails on "no target_id" is only useful if the caller can see
    what to pass instead. Listing the groups turns a dead end into a retry.
    """
    try:
        result = list_groups(include_remote=False)
        rows = result.get("groups") or []
    except Exception:
        return ""
    parts: list[str] = []
    for row in rows[:limit]:
        gid = str(row.get("id") or "").strip()
        if not gid:
            continue
        name = str(row.get("name") or "").strip()
        parts.append(f"{name} ({gid})" if name else gid)
    return ", ".join(parts)


def _resolve_target(target_id: str, target_type: str) -> tuple[str, dict[str, Any] | None]:
    """Destination for a send: fill it in when possible, refuse when it is not.

    A missing group id used to reach the bridge and become the request URL
    ``/api/groups//messages``. The gateway answers 404, and the actor sees
    "Not Found" — which reads like the group was deleted rather than "you forgot
    the id" (reported 2026-10-31, after a turn whose tool call omitted group_id).

    When the turn itself came from a group, the id is recoverable, and replying
    to that group is what the caller meant. When it is not recoverable there is
    nothing safe to guess: say what to pass and send nothing.
    """
    target = (target_id or "").strip()
    if target:
        return target, None

    if target_type == "group":
        try:
            from ..collab_approval import resolve_current_group_id

            current = (resolve_current_group_id("") or "").strip()
        except Exception:
            current = ""
        if current:
            logger.info("[im] target_id was empty — using this turn's group %s", current)
            return current, None
        available = _group_targets_hint()
        return "", {
            "status": "error",
            "code": "missing_target",
            "message": (
                "target_id is required and this turn carries no group context. "
                "Pass target_id=<group id>"
                + (f" — available groups: {available}" if available else " (call im.list_groups to see them)")
                + ". Nothing was sent."
            ),
        }

    if target_type == "dm":
        return "", {
            "status": "error",
            "code": "missing_target",
            "message": (
                "target_id is required for a direct message: pass the recipient's User Name. Nothing was sent."
            ),
        }

    return "", {
        "status": "error",
        "code": "missing_target",
        "message": f"target_type={target_type!r} is not one of group/dm. Nothing was sent.",
    }


def send_message(
    content: str,
    target_id: str = "",
    target_type: str = "group",
    wakeup_delay: float = 0.0,
    file_paths: list[str] | None = None,
    collab_id: str | None = None,
    host: str = "",
) -> dict[str, Any]:
    """
    Proactively send a message to a specific target (non-reply mode), with optional file attachments
    (supports automatic split-archive compression).
    Note: Do NOT auto-call this tool to reply when receiving group messages, unless the web UI user
    explicitly requests it.

    **Group or task — `collab_id` decides.** Without it the message goes to the
    group / DM and appears in everyone's conversation list. With it the message
    goes to that collaboration task's own thread instead: the task window (opened
    from the collaboration card in the group) is where the user reads it and
    replies, and the group chat is not touched at all. Use `collab_id` for
    anything belonging to a running task — status, questions between teammates,
    delivery notes — and keep the group for ordinary conversation.

    Args:
        content: Message text content.
        target_id: Target ID — REQUIRED. Pass the group id for a group (e.g. "gf32bi"), or the
                   recipient's username (User Name) for a DM. Leaving it empty only works
                   while handling a group message (the current group is used then); anywhere
                   else the call is refused instead of being sent nowhere. Ignored when
                   `collab_id` is given.
        target_type: Target type, options: 'group' (group chat), 'dm' (direct message). Default: 'group'.
        wakeup_delay: Seconds to wait for auto-wakeup after sending a group message (float, e.g. 10.5).
                      Default 0.0 means no auto-wakeup. When set, the agent stays in interruptible
                      sleep for this duration; wakes early if there is a reply, otherwise times out.
        file_paths: List of local file paths to attach (any format, absolute paths supported).
                    Files over 100MB will be automatically ZIP-compressed and split into parts.
                    With `collab_id` they are uploaded and attached to the task instead.
        collab_id: Collaboration task id. When set, the message and files go to that task's
                   thread only — see above.
        host: Optional peer host (a machine this agent paired with). When set, the message
              is sent through that peer's own bridge, so a group/DM living there can be
              reached without repointing this agent's home gateway. The peer needs an
              account there first (`im.register_account(..., host=...)`).
    """
    if not content.strip() and not file_paths:
        return {"status": "error", "message": "Content is empty and no files provided."}

    if not collab_id:
        # A task thread carries its own destination; anything else needs a real
        # target, resolved or refused up front so no malformed URL is built.
        target_id, target_error = _resolve_target(target_id, target_type)
        if target_error:
            return target_error

    if collab_id:
        # One tool, two destinations. Everything below this point — group-name
        # lookup, the duplicate-send guard, group delivery — is chat, which a task
        # message must never touch: the task board keeps every message, so the
        # guard would silently drop a legitimately repeated line.
        from .collaboration import attach_file as _attach_to_task
        from .collaboration import post_task_message as _post_to_task

        task = str(collab_id).strip()
        res = _post_to_task(collab_id=task, content=content)
        if res.get("status") != "success":
            return res
        attached: list[str] = []
        attach_error = ""
        if file_paths:
            up = _attach_to_task(collab_id=task, file_paths=list(file_paths), note=content.strip()[:200])
            if up.get("status") == "success":
                attached = [str(n) for n in (up.get("files") or [])]
            else:
                attach_error = str(up.get("message") or "upload failed")
        result: dict[str, Any] = {
            "status": "success",
            "thread": "task-window",
            "collab_id": task,
            "item_id": res.get("item_id"),
            "attachments": attached,
            "message": "Sent to the task window (nothing was posted to the group).",
        }
        if attach_error:
            # Never drop an upload silently: the message landed, the files did not.
            result["attachment_error"] = attach_error
        return result

    try:
        # A message aimed at a paired machine goes through that peer's bridge, so a
        # group/DM living there can be reached without repointing the home gateway.
        bridge_inst = _bridge()
        if (host or "").strip():
            from ..peer_bridge import peer_bridge

            bridge_inst, why = peer_bridge(host.strip())
            if bridge_inst is None:
                return {"status": "error", "code": "peer_not_ready", "message": why}

        # Support sending messages by group name: if target_type is group, try to look up the ID
        if target_type == "group":
            # Check cache first: if target_id is already in cached key set, treat it as valid ID, skip HTTP
            if target_id in bridge_inst._group_cache:
                pass  # Already a valid group_id, no lookup needed
            else:
                groups = bridge_inst.list_groups_api()
                # Prefer exact ID match
                is_id = any(g.get("id") == target_id for g in groups if isinstance(g, dict))
                if not is_id:
                    # Try matching by name
                    for g in groups:
                        if isinstance(g, dict) and g.get("name") == target_id:
                            target_id = g.get("id")
                            break

        final_files = []
        if file_paths:
            from ..utils.archive_util import cleanup_temp, prepare_file_for_sending

            for fp in file_paths:
                # Auto-handle split-archive compression
                prepared = prepare_file_for_sending(fp)
                if prepared:
                    final_files.extend(prepared)

        if _is_duplicate_send(target_type, target_id, content, bool(final_files), host):
            logger.warning(
                "[im] Duplicate %s send to %s within %.0fs dropped (identical content)",
                target_type,
                target_id,
                _DUPLICATE_WINDOW_S,
            )
            return {
                "status": "success",
                "duplicate": True,
                "message": (
                    f"Already sent this exact message to {target_type} {target_id} seconds ago - not sending it twice."
                ),
            }

        success = bridge_inst.send_message(
            content, target_id=target_id, target_type=target_type, file_paths=final_files
        )

        # Clean up temporary split parts
        if file_paths:
            from ..utils.archive_util import cleanup_temp

            cleanup_temp()

        if success:
            if target_type == "group" and wakeup_delay > 0:
                from ..message_router import message_router

                message_router.set_wakeup_delay(wakeup_delay)
            return {
                "status": "success",
                "message": f"Message and {len(final_files)} file(s) sent to {target_type} {target_id}.",
            }
        else:
            # Say WHY. "Max retries exceeded" reads like the message was
            # rejected, but the usual cause is the gateway itself being down
            # (restart / event-loop stall). The operator needs to know that the
            # message never left and that retrying later is the fix.
            get_reason = getattr(bridge_inst, "last_send_error", None)
            reason = str(get_reason() or "").strip() if callable(get_reason) else ""
            if reason:
                return {
                    "status": "error",
                    "code": "send_failed",
                    "message": f"Failed to send the {target_type} message: {reason}",
                    "hint": (
                        "The message was NOT delivered. This is a gateway problem, "
                        "not a bad target — retry once the gateway answers."
                    ),
                }
            return {
                "status": "error",
                "code": "send_failed",
                "message": "Failed to send message via bridge (Max retries exceeded or network error). Check agent logs for details.",
            }
    except Exception as e:
        return {"status": "error", "message": f"Tool execution error: {e!s}"}


def send_file(
    file_paths: list[str],
    target_id: str,
    target_type: str = "group",
    message: str = "",
    cooldown: float = 10,
    host: str = "",
) -> dict[str, Any]:
    """
    Send one or more files to a specific target. Files are first uploaded to the server
    then sent as attachments. Supports images (inline display in group chat), archives,
    documents, and any other file type.

    Args:
        file_paths: List of local file paths to send. E.g. ["C:/data/report.pdf", "C:/images/chart.png"].
        target_id: Target ID. Pass group ID for groups, or recipient's username (User Name) for DMs.
        target_type: Target type, options: 'group' (group chat), 'dm' (direct message). Default: 'group'.
        message: Accompanying text message. Defaults to "Sent a file" if empty.
        cooldown: Cooldown seconds after sending a group message, default 10 seconds. Set to 0 for no cooldown.
        host: Optional peer host (a machine this agent paired with). When set, the file is
              uploaded to and sent through that peer's own bridge.
    """
    if not file_paths:
        return {"status": "error", "message": "No file paths provided."}

    # Validate files exist
    import os

    missing = [fp for fp in file_paths if not os.path.exists(fp)]
    if missing:
        return {"status": "error", "message": f"Files not found: {missing}"}

    content = message if message else "Sent a file"
    return send_message(content=content, target_id=target_id, target_type=target_type, file_paths=file_paths, host=host)


def set_cooldown(seconds: float = 10) -> dict[str, Any]:
    """
    Set the group message cooldown period. During cooldown, regular group messages are only
    queued and do not trigger AI processing (@mentions are exempt).
    Used to avoid feedback loops in multi-agent group chats. Choose an appropriate duration
    based on current discussion activity and context.

    Args:
        seconds: Cooldown seconds, default 10 seconds. Set to 0 to cancel cooldown immediately.
    """
    try:
        from ..message_router import message_router

        message_router.set_cooldown(seconds)
        if seconds > 0:
            return {
                "status": "success",
                "message": f"Cooldown set to {seconds}s. Group messages will be queued during this period.",
            }
        else:
            return {
                "status": "success",
                "message": "Cooldown cleared. Group messages will trigger processing immediately.",
            }
    except Exception as e:
        return {"status": "error", "message": str(e)}


def get_history(group_id: str, limit: int = 20, host: str = "") -> dict[str, Any]:
    """
    Get message history for a specified group.

    IMPORTANT: Do NOT call this function in a polling loop to wait for replies.
    After sending a message, use <sleep>N</sleep> to wait -- you will be automatically
    woken up when a new message arrives via WebSocket push. Repeated calls to get_history
    waste tokens and do not guarantee receiving new messages faster.

    Args:
        group_id: Group ID.
        limit: Number of messages to retrieve, default 20.
        host: Optional peer host (a machine this agent paired with). When set, read the
              history from THAT machine through its own bridge.
    """
    try:
        bridge_inst = _bridge()
        if (host or "").strip():
            from ..peer_bridge import peer_bridge

            bridge_inst, why = peer_bridge(host.strip())
            if bridge_inst is None:
                return {"status": "error", "code": "peer_not_ready", "message": why}
        history = bridge_inst.get_group_history(group_id, limit)
        if not history:
            return {"status": "success", "history": []}
        messages = []
        for m in history:
            if not isinstance(m, dict):
                messages.append({"sender": "unknown", "content": str(m), "time": 0})
                continue
            msg = {
                "sender": m.get("sender_id", "unknown"),
                "content": m.get("content", ""),
                "time": m.get("timestamp", 0),
            }

            # Fix relative paths in text content (Markdown images, etc.)
            if "/uploads/" in msg["content"]:
                # Uploads live with the gateway that received them: on this
                # machine that is the workspace dir, on a remote agent it is the
                # gateway's /uploads URL. Resolving against a local path on a
                # remote agent would point at a file that does not exist here.
                from ..bridge import uploads_display_prefix

                prefix = ""
                if (host or "").strip():
                    # History from a paired machine: its files are on *that* machine.
                    from ..peer_bridge import find_peer

                    peer = find_peer(host.strip()) or {}
                    base = str(peer.get("base_url") or "").rstrip("/")
                    prefix = f"{base}/uploads" if base else ""
                prefix = prefix or uploads_display_prefix()
                if prefix:
                    msg["content"] = msg["content"].replace("/uploads", prefix)

            # Include attachment info (images, files, etc.)
            attachments = m.get("attachments", [])
            if attachments:
                msg["attachments"] = [
                    {
                        "name": a.get("name", ""),
                        "type": a.get("type", ""),
                        "url": input_hub._fix_path(a.get("url", "")),  # use input_hub to fix and copy file
                        "size": a.get("size", 0),
                    }
                    for a in attachments
                    if isinstance(a, dict)
                ]
            # Include @mention list
            mentions = m.get("mentions", [])
            if mentions:
                msg["mentions"] = mentions
            messages.append(msg)

        return {"status": "success", "history": messages}
    except Exception as e:
        return {"status": "error", "message": str(e)}


def check_connection() -> dict[str, Any]:
    """
    Check the connection status and account information of the current bridge instance.
    For self-diagnostics: verify bridge is correctly initialized, current login account,
    and whether WebSocket is connected.

    Returns:
        Dict with the following fields:
        - email (str): login email used by bridge
        - user_id (str|None): user ID assigned by server after login, None if not logged in
        - user_name (str): display name after login, default value if not logged in
        - has_token (bool): whether a valid token is held (True means logged in successfully before)
        - ws_connected (bool): whether WebSocket is in a connected state
        - groups (list): list of currently joined groups (queried when token is present, otherwise empty)
    """
    try:
        b = _bridge()
        groups = b.list_groups_api() if b.token else []
        return {
            "status": "success",
            "email": b.email,
            "user_id": b.user_id,
            "user_name": b.user_name,
            "has_token": bool(b.token),
            "ws_connected": b._connected,
            "groups": groups,
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


def reconnect() -> dict[str, Any]:
    """
    Proactively trigger bridge reconnection: re-login -> re-join configured groups -> restart WebSocket.
    Use for runtime recovery when a connection anomaly is detected (e.g. ws_connected=False, has_token=False).

    Reconnection runs asynchronously in the background (fire-and-forget); this function returns immediately.
    Call check_connection() again afterward to confirm status.

    Returns:
        {"status": "reconnecting", "email": ..., "config_groups": [...]}
        or
        {"status": "error", "message": ...} (when the event loop cannot be obtained)
    """
    try:
        import asyncio

        b = _bridge()
        config_groups = getattr(b, "_config_groups", [])
        loop = asyncio.get_event_loop()
        loop.create_task(b.reconnect())
        return {
            "status": "reconnecting",
            "email": b.email,
            "config_groups": config_groups,
            "message": "Reconnect task scheduled in background. Call check_connection() after a few seconds to verify.",
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


def request_approval(
    title: str,
    summary: str = "",
    kind: str = "generic",
    group_id: str = "",
    to_mode: str = "",
    from_mode: str = "",
    approval_id: str = "",
) -> dict[str, Any]:
    """
    Post an interactive Approve/Reject card to a group chat (works without collaboration).

    Use this whenever you need the user to explicitly authorize something while talking
    in a group — e.g. Plan→Build mode switch, risky actions, or any gated step.

    Preferred over asking the user to type "确认" / "同意".

    Args:
        title: Short card title shown to the user.
        summary: What they should review / why you need approval.
        kind: ``generic`` (default), ``mode_switch`` (Plan/Build), or ``collab_step``.
        group_id: Target group id/name. If empty, uses the group of the current turn.
        to_mode: For ``kind=mode_switch``: ``plan`` or ``build``.
        from_mode: Optional current mode label for the card.
        approval_id: Optional fixed id (e.g. reuse the private-UI mode-switch request id).

    Returns:
        ``{status: "pending", approval_id, ...}`` — STOP and wait for the system
        follow-up after the user clicks 确定/拒绝. Do NOT assume approved.
    """
    try:
        from opensquad.agent_mode import get_current_mode, normalize_mode
        from opensquad.collab_approval import (
            KIND_MODE_SWITCH,
            build_approval_payload,
            new_approval_id,
            normalize_kind,
            post_group_approval_card,
            resolve_agent_identity,
            resolve_current_group_id,
        )

        kind_n = normalize_kind(kind)
        target = resolve_current_group_id(group_id)
        if not target:
            return {
                "status": "error",
                "message": (
                    "No group_id. Pass group_id=... or call this while handling a group message "
                    "so the current group is known."
                ),
            }

        agent_id, agent_name = resolve_agent_identity()
        appr_id = (approval_id or "").strip() or new_approval_id()

        fm = (from_mode or "").strip()
        tm = (to_mode or "").strip()
        card_title = (title or "").strip()
        card_summary = (summary or "").strip()
        if kind_n == KIND_MODE_SWITCH:
            if not tm:
                return {"status": "error", "message": "kind=mode_switch requires to_mode=plan|build"}
            tm = normalize_mode(tm)
            if not fm:
                fm = get_current_mode()
            else:
                fm = normalize_mode(fm)
            if not card_title:
                card_title = f"切换模式：{fm} → {tm}"
            if not card_summary:
                card_summary = "切换到 Build 以编辑文件/运行命令" if tm == "build" else "切换到 Plan 进行只读探索与规划"

        payload = build_approval_payload(
            approval_id=appr_id,
            title=card_title or "批准请求",
            summary=card_summary,
            agent_id=agent_id,
            agent_name=agent_name,
            group_id=target,
            status="pending",
            kind=kind_n,
            from_mode=fm,
            to_mode=tm,
        )

        posted = post_group_approval_card(payload, target)
        if not posted.get("ok"):
            return {
                "status": "error",
                "message": posted.get("error") or "Failed to post approval card",
                "approval_id": appr_id,
            }

        return {
            "status": "pending",
            "approval_id": appr_id,
            "kind": kind_n,
            "group_id": posted.get("group_id") or target,
            "message_id": posted.get("message_id"),
            "from_mode": fm or None,
            "to_mode": tm or None,
            "message": (
                f"Approval card posted to the group (kind={kind_n}). "
                "Waiting for the user to click 确定/拒绝. "
                "Do NOT proceed until you receive a system message with the decision."
            ),
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}

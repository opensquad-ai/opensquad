"""Operator notes: one store, three scopes, shared by the agent tool and the UI.

The feature exists so a user can jot something on an agent row or a group row
and the agent can still see it. That means the store must:
  - keep scopes apart (a group note must not surface on an agent),
  - survive a rewrite without truncating the file (atomic replace),
  - be reachable from both the tool namespace and the REST routes.
"""

from __future__ import annotations

import json
import os

import pytest

from opensquad.tools import notes as notes_mod


@pytest.fixture()
def store(tmp_path, monkeypatch):
    from opensquad.system_config import syscfg

    monkeypatch.setattr(syscfg, "workspace_data_dir", lambda name: str(tmp_path / name))
    return tmp_path / "notes" / "notes.json"


def test_create_and_list(store):
    created = notes_mod.create_note("买咖啡豆", scope="user")
    assert created["success"] is True
    note = created["note"]
    assert note["content"] == "买咖啡豆"
    assert note["scope"] == "user"
    assert note["done"] is False

    listed = notes_mod.list_notes(scope="user")
    assert listed["total"] == 1
    assert listed["notes"][0]["id"] == note["id"]
    assert json.loads(store.read_text(encoding="utf-8"))[0]["id"] == note["id"]


def test_scopes_are_isolated(store):
    notes_mod.create_note("全局", scope="user")
    notes_mod.create_note("某 agent", scope="agent:game_designer")
    notes_mod.create_note("某群", scope="group:g1")

    assert notes_mod.list_notes(scope="agent:game_designer")["total"] == 1
    assert notes_mod.list_notes(scope="group:g1")["total"] == 1
    assert notes_mod.list_notes(scope="user")["total"] == 1
    # No scope filter means "everything", used by the search box.
    assert notes_mod.list_notes(scope="")["total"] == 3


def test_empty_content_is_rejected(store):
    assert notes_mod.create_note("   ")["success"] is False
    assert notes_mod.list_notes()["total"] == 0


def test_content_is_capped(store):
    out = notes_mod.create_note("x" * 10_000)
    assert out["success"] is True
    assert len(out["note"]["content"]) == notes_mod.MAX_CONTENT


def test_tags_accept_string_or_list(store):
    a = notes_mod.create_note("一", tags="甲, 乙")["note"]
    b = notes_mod.create_note("二", tags=["丙", " 丁 "])["note"]
    assert a["tags"] == ["甲", "乙"]
    assert b["tags"] == ["丙", "丁"]


def test_search_hits_content_and_tags(store):
    notes_mod.create_note("周三交美术资产", tags=["里程碑"])
    notes_mod.create_note("别的")
    assert notes_mod.search_notes("美术")["total"] == 1
    assert notes_mod.search_notes("里程碑")["total"] == 1
    assert notes_mod.search_notes("不存在")["total"] == 0


def test_search_respects_scope(store):
    notes_mod.create_note("美术", scope="agent:a")
    notes_mod.create_note("美术", scope="group:g")
    assert notes_mod.search_notes("美术", scope="group:g")["total"] == 1


def test_update_marks_done_and_edits(store):
    note = notes_mod.create_note("待办")["note"]
    out = notes_mod.update_note(note["id"], done=True)
    assert out["success"] is True
    assert out["note"]["done"] is True

    edited = notes_mod.update_note(note["id"], content="改过了", tags=["x"])
    assert edited["note"]["content"] == "改过了"
    assert edited["note"]["tags"] == ["x"]

    # The only note was just ticked off, so the "not done" view is empty.
    assert notes_mod.list_notes(include_done=False)["total"] == 0
    assert notes_mod.list_notes(include_done=True)["total"] == 1


def test_update_and_delete_missing_note(store):
    assert notes_mod.update_note("nope", done=True)["success"] is False
    assert notes_mod.delete_note("nope")["success"] is False


def test_delete_removes_only_that_note(store):
    a = notes_mod.create_note("A")["note"]
    b = notes_mod.create_note("B")["note"]
    assert notes_mod.delete_note(a["id"])["success"] is True
    remaining = notes_mod.list_notes()["notes"]
    assert [n["id"] for n in remaining] == [b["id"]]


def test_a_torn_write_cannot_erase_the_file(store):
    """Atomic replace: the old file must survive a failing serialisation."""
    notes_mod.create_note("保底")
    good = store.read_text(encoding="utf-8")

    class Boom:
        def __init__(self, *a, **k):
            raise RuntimeError("disk full")

    original = notes_mod.tempfile.mkstemp
    notes_mod.tempfile.mkstemp = Boom  # type: ignore[assignment]
    try:
        with pytest.raises(RuntimeError):
            notes_mod.create_note("写不进去")
    finally:
        notes_mod.tempfile.mkstemp = original  # type: ignore[assignment]
    assert store.read_text(encoding="utf-8") == good


def test_notes_tools_are_exposed_and_named_distinctly():
    from opensquad.registry import ToolRegistry
    from opensquad.tools import notes as mod

    reg = ToolRegistry()
    reg.register(mod, "notes", level="core")
    names = {t["function"]["name"] for t in reg.generate_openai_tools("high")}
    assert {
        "notes__add_note",
        "notes__list_notes_recent",
        "notes__search_notes_by_keyword",
        "notes__update_note_fields",
        "notes__remove_note",
    } <= names


def test_notes_is_mandatory_for_every_agent():
    from opensquad import agents_boot

    assert agents_boot.TOOL_MODULES.get("notes") == "opensquad.tools.notes"
    assert "notes" in agents_boot.MANDATORY_TOOLS


def test_rest_routes_exist_for_the_drawer():
    # Source scan: importing the gateway route module pulls FastAPI app wiring
    # that is not on sys.path in a unit-test run.
    import pathlib

    route_file = (
        pathlib.Path(__file__).resolve().parents[1] / "src/opensquad/gateway/backend/app/ai_web/routes/_main.py"
    )
    src = route_file.read_text(encoding="utf-8")
    for route in (
        '@router.get("/notes")',
        '@router.post("/notes")',
        '@router.post("/notes/{note_id}/update")',
        '@router.delete("/notes/{note_id}")',
    ):
        assert route in src, route


def test_the_store_is_a_single_workspace_file(store):
    notes_mod.create_note("x")
    assert os.path.isfile(store)
    assert os.path.dirname(str(store)).endswith("notes")


# ── images ──────────────────────────────────────────────────────────────────
# A screenshot with no caption is a legitimate note, but the value ends up in
# an <img src>: anything that is not a plain /uploads/<image file> must be
# dropped before it can reach the browser.


def test_create_note_with_images_only(store):
    out = notes_mod.create_note("", scope="user", images=["/uploads/ab12cd34.png"])
    assert out["success"] is True
    note = out["note"]
    assert note["content"] == ""
    assert note["images"] == ["/uploads/ab12cd34.png"]


def test_bare_filename_is_normalised_to_uploads_url(store):
    out = notes_mod.create_note("图", images=["ab12cd34.jpg", "uploads/cd34ef56.webp"])
    assert out["note"]["images"] == ["/uploads/ab12cd34.jpg", "/uploads/cd34ef56.webp"]


def test_non_image_and_traversal_paths_are_dropped(store):
    out = notes_mod.create_note(
        "x",
        images=[
            "/uploads/../../etc/passwd",
            "/uploads/notes.json",
            "C:/Windows/System32/evil.exe",
            "https://evil.example/a.png",
            "/uploads/sub/nested.png",
            "/uploads/ok.png",
        ],
    )
    assert out["note"]["images"] == ["/uploads/ok.png"]


def test_images_are_capped(store):
    out = notes_mod.create_note("多图", images=[f"/uploads/p{i}.png" for i in range(20)])
    assert len(out["note"]["images"]) == notes_mod.MAX_IMAGES == 8


def test_image_only_note_cannot_be_emptied_by_an_update(store):
    note = notes_mod.create_note("", images=["/uploads/a.png"])["note"]
    rejected = notes_mod.update_note(note["id"], content="", images=[])
    assert rejected["success"] is False
    kept = notes_mod.update_note(note["id"], images=["/uploads/b.png"])
    assert kept["note"]["images"] == ["/uploads/b.png"]


def test_tool_surface_accepts_images(store):
    out = notes_mod.add_note("工具图", images="/uploads/tool.png")
    assert out["note"]["images"] == ["/uploads/tool.png"]
    updated = notes_mod.update_note_fields(out["note"]["id"], images=["/uploads/t2.png"])
    assert updated["note"]["images"] == ["/uploads/t2.png"]

"""Kanban dashboard plugin: ``GET /board`` sends a preview of each card's body.

The list carried every card's whole text, so one read of a board with years of
finished work was megabytes that no list view shows. These pin that the default
is short AND says so, that ``body=full`` still gives every word, and that
``/tasks/:id`` is untouched.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


def _load_plugin_router():
    repo_root = Path(__file__).resolve().parents[2]
    plugin_file = repo_root / "plugins" / "kanban" / "dashboard" / "plugin_api.py"
    spec = importlib.util.spec_from_file_location("hermes_kanban_plugin_body_preview_test", plugin_file)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod.router


@pytest.fixture
def client(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()

    app = FastAPI()
    app.include_router(_load_plugin_router(), prefix="/api/plugins/kanban")
    return TestClient(app)


LONG = "# Plan\n" + "word " * 400 + "\nproblem-key: demo:thing"


def _add(client, **fields):
    r = client.post("/api/plugins/kanban/tasks", json={"title": "card", **fields})
    assert r.status_code == 200, r.text
    return r.json()["task"]["id"]


def _card(client, task_id, query=""):
    r = client.get("/api/plugins/kanban/board" + query)
    assert r.status_code == 200, r.text
    return next(t for c in r.json()["columns"] for t in c["tasks"] if t["id"] == task_id)


def test_the_list_sends_a_preview_and_says_so(client):
    card = _card(client, _add(client, body=LONG))
    assert card["body"] == LONG[:200]
    assert card["body_truncated"] is True
    assert card["body_key"]


def test_a_short_or_empty_body_is_sent_whole(client):
    for body in ("short", "x" * 200, "", None):
        card = _card(client, _add(client, body=body))
        assert (card["body"] or "") == (body or "")
        assert card["body_truncated"] is False


def test_body_full_sends_every_word(client):
    card = _card(client, _add(client, body=LONG), "?body=full")
    assert card["body"] == LONG
    assert "body_truncated" not in card


def test_one_card_still_has_its_whole_text(client):
    task_id = _add(client, body=LONG)
    task = client.get(f"/api/plugins/kanban/tasks/{task_id}").json()["task"]
    assert task["body"] == LONG
    assert "body_truncated" not in task


def test_the_key_changes_with_the_text_behind_the_preview(client):
    task_id = _add(client, body=LONG)
    before = _card(client, task_id)
    assert _card(client, task_id)["body_key"] == before["body_key"]
    r = client.patch(f"/api/plugins/kanban/tasks/{task_id}", json={"body": LONG + "!"})
    assert r.status_code == 200, r.text
    after = _card(client, task_id)
    assert after["body"] == before["body"]
    assert after["body_key"] != before["body_key"]


def test_an_unknown_form_is_refused_not_guessed(client):
    assert client.get("/api/plugins/kanban/board?body=all").status_code == 422


@pytest.mark.parametrize("form", ["preview", "full"])
def test_the_answer_is_byte_for_byte_what_the_generic_encoder_sent(client, form):
    from fastapi.encoders import jsonable_encoder
    from fastapi.responses import JSONResponse

    odd = ["é ü 漢字 🦉 \u202e", "tab\tquote\" back\\slash </script>", "line\r\nend\u2028\u2029\x00\x07", "", None, LONG + "🦉" * 300]
    ids = [_add(client, title=f"odd {i} 🦉", body=b, priority=i, tenant="ü" if i % 2 else None) for i, b in enumerate(odd)]
    _add(client, title="child", parents=ids[:2])
    r = client.patch(f"/api/plugins/kanban/tasks/{ids[2]}", json={"status": "done", "result": "klaar ✓", "summary": "é" * 300})
    assert r.status_code == 200, r.text

    plugin = sys.modules["hermes_kanban_plugin_body_preview_test"]
    for _ in range(5):  # ``now`` and the ages tick each second: compare two reads of the same second
        data = plugin.get_board(tenant=None, include_archived=False, board=None, workflow_template_id=None, current_step_key=None, body=form)
        got = client.get(f"/api/plugins/kanban/board?body={form}")
        if got.json()["now"] == data["now"]:
            break
    assert got.content == JSONResponse(jsonable_encoder(data)).body
    assert got.headers["content-type"] == "application/json"

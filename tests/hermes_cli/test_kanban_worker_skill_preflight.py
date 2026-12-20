"""A card that pins a skill the assignee's seat cannot load is refused before dispatch spawns a
worker, instead of crashing its managed worker on every spawn (t_6b8fd394: 39 crashes booked as
infrastructure, so the card never spent its retry budget).

The refusal mirrors the owner's own preload: a pin that loads NOTHING is refused, a pin that loads
SOMETHING runs with what it has."""
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def dispatch_profile(tmp_path, monkeypatch):
    from hermes_cli import kanban_db as kb, kanban_db_dispatch as dispatch

    root = tmp_path / ".hermes"
    profile = root / "profiles" / "worker"
    profile.mkdir(parents=True)
    (root / "config.yaml").write_text("model:\n  default: launch-model\n", encoding="utf-8")
    (profile / ".env").write_text("", encoding="utf-8")
    (profile / "config.yaml").write_text(
        "model:\n  provider: custom\n  base_url: https://llm.example.test/v1\n", encoding="utf-8")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(root))
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.setattr(dispatch, "_memory_pressure_level", lambda: "normal")
    monkeypatch.setattr(dispatch, "_restart_safe_worker_argv", lambda task, command: command)
    spawned = []
    monkeypatch.setattr("subprocess.Popen", lambda command, **kw: spawned.append(command) or SimpleNamespace(pid=424242))
    kb.create_board("work")
    return profile, spawned


def _seat_skill(profile, name):
    """A skill in the seat's own skills dir, the way a role skill is installed."""
    skill_dir = profile / "skills" / "role" / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: \"Seat skill {name}.\"\n---\n\nBody.\n", encoding="utf-8")
    return skill_dir


def _card(**kw):
    return SimpleNamespace(**{"id": "t_x", "assignee": "worker", "skills": [], **kw})


def test_unloadable_skill_refused_before_spawn_with_task_log(dispatch_profile):
    from hermes_cli import kanban as cli
    from hermes_cli import kanban_db as kb, kanban_db_dispatch as dispatch
    from hermes_cli.kanban_db_connect import connect_closing

    profile, spawned = dispatch_profile
    _seat_skill(profile, "role-shipper")
    with connect_closing(board="work") as conn:
        task_id = kb.create_task(conn, title="pins a skill", assignee="worker", board="work",
                                 skills=["role-storage"], model_override="seat-model")
        result = dispatch.dispatch_once(conn, board="work")
        task = kb.get_task(conn, task_id)
        events = kb.list_events(conn, task_id)
        runs = kb.list_runs(conn, task_id)
    assert not spawned and not result.spawned
    assert task.status == "ready" and task.worker_pid is None
    assert "Skill role-storage cannot be loaded for profile worker" in task.last_failure_error
    assert any(e.kind == "spawn_failed" and "role-storage" in e.payload["error"] for e in events)
    assert len(runs) == 1 and runs[0].outcome == "spawn_failed"
    assert "role-storage" in cli.run_slash(f"--board work log {task_id}")


def test_a_refusal_spends_the_card_budget_not_the_hosts(dispatch_profile):
    """The refused spawn is the CARD's failure: it counts, so the breaker can stop the card.

    Booked as an infrastructure failure it would never count, and the card would be re-spawned
    every cooldown forever -- the 39-crash loop this preflight ends."""
    from hermes_cli import kanban_db as kb, kanban_db_dispatch as dispatch
    from hermes_cli.kanban_db_connect import connect_closing

    profile, spawned = dispatch_profile
    _seat_skill(profile, "role-shipper")
    with connect_closing(board="work") as conn:
        task_id = kb.create_task(conn, title="pins a skill", assignee="worker", board="work",
                                 skills=["role-storage"], model_override="seat-model")
        dispatch.dispatch_once(conn, board="work")
        task = kb.get_task(conn, task_id)
        runs = kb.list_runs(conn, task_id)
    assert task.consecutive_failures == 1
    assert runs[0].metadata.get("infrastructure") is not True


def test_the_refusal_names_the_profile_that_lacks_the_skill(dispatch_profile):
    from hermes_cli import kanban_db as kb, kanban_db_dispatch as dispatch
    from hermes_cli.kanban_db_connect import connect_closing

    profile, spawned = dispatch_profile
    with connect_closing(board="work") as conn:
        task_id = kb.create_task(conn, title="pins a skill", assignee="worker", board="work",
                                 skills=["role-storage"], model_override="seat-model")
        dispatch.dispatch_once(conn, board="work")
        task = kb.get_task(conn, task_id)
    assert "profile worker" in task.last_failure_error


def test_a_loadable_pin_is_not_refused(dispatch_profile):
    """The seat HAS the skill: the preflight must let the card spawn."""
    from hermes_cli.kanban_worker_preflight import refuse_unloadable_skills

    profile, _ = dispatch_profile
    _seat_skill(profile, "role-shipper")
    refuse_unloadable_skills(_card(skills=["role-shipper"]), ".", "work")  # does not raise


def test_a_partly_loadable_pin_is_not_refused(dispatch_profile):
    """The owner's own preload runs a partly-loadable pin with what it has: the preflight must not
    refuse a card the owner would accept."""
    from hermes_cli.kanban_worker_preflight import refuse_unloadable_skills

    profile, _ = dispatch_profile
    _seat_skill(profile, "role-shipper")
    refuse_unloadable_skills(_card(skills=["role-shipper", "role-storage"]), ".", "work")  # does not raise


def test_a_card_without_a_pin_is_not_refused(dispatch_profile):
    from hermes_cli.kanban_worker_preflight import refuse_unloadable_skills

    dispatch_profile
    refuse_unloadable_skills(_card(skills=[]), ".", "work")  # does not raise
    refuse_unloadable_skills(_card(skills=None), ".", "work")  # does not raise


def test_a_plugin_pin_is_left_to_the_owner(dispatch_profile):
    """A ``ns:skill`` pin resolves through the plugin registry, which the dispatcher may not share
    with the owner: the preflight does not judge it."""
    from hermes_cli.kanban_worker_preflight import refuse_unloadable_skills

    dispatch_profile
    refuse_unloadable_skills(_card(skills=["someplugin:some-skill"]), ".", "work")  # does not raise

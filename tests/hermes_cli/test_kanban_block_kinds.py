"""Tests for typed block reasons + the unblock-loop breaker.

Covers the built-in fix for the kanban "blocked loop" — a worker blocks a
task, a cron unblocks it, the worker re-blocks for the same reason, repeat
forever. The fix gives ``block_task`` a typed ``kind`` and a persistent
``block_recurrences`` counter:

* ``dependency`` blocks route to ``todo`` (parent-gated, auto-resumed) and
  never enter the human ``blocked`` bucket a cron would keep unblocking —
  unless no parent is open, in which case the wait can never be satisfied
  and the block is recorded as ``needs_input`` (sticky, loop-counted).
* ``needs_input`` / ``capability`` / un-typed blocks land in ``blocked``;
  each same-cause re-block after an unblock increments ``block_recurrences``,
  and at ``BLOCK_RECURRENCE_LIMIT`` the task routes to ``triage`` for a human.
* ``unblock_task`` deliberately does NOT reset ``block_recurrences`` (the
  amnesia that let the loop run unbounded).
* A successful ``complete_task`` resets the loop memory.
"""

from __future__ import annotations

import argparse
import os
import time
from pathlib import Path

import pytest

from hermes_cli import kanban as kanban_cli
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _running_task(conn, title="t", parents=()):
    """Create a task (linked under ``parents`` first) and drive it to ``running`` so block_task can act."""
    tid = kb.create_task(conn, title=title, assignee="worker")
    for parent in parents:
        kb.link_tasks(conn, parent_id=parent, child_id=tid)
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (tid,))
    claimed = kb.claim_task(conn, tid, claimer="worker")
    assert claimed is not None
    return tid


def _make_running_again(conn, tid):
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (tid,))
    assert kb.claim_task(conn, tid, claimer="worker") is not None


# ---------------------------------------------------------------------------
# Loop breaker
# ---------------------------------------------------------------------------










def test_block_loop_detected_event_emitted(kanban_home: Path) -> None:
    with kbc.connect_closing() as conn:
        tid = _running_task(conn)
        kb.block_task(conn, tid, reason="x", kind="capability")
        kb.unblock_task(conn, tid)
        _make_running_again(conn, tid)
        kb.block_task(conn, tid, reason="x", kind="capability")
        events = [e for e in kb.list_events(conn, tid)
                  if e.kind == "block_loop_detected"]
        assert events, "expected a block_loop_detected event"
        payload = events[-1].payload or {}
        assert payload.get("recurrences") == 2
        assert payload.get("kind") == "capability"


# ---------------------------------------------------------------------------
# Dependency routing
# ---------------------------------------------------------------------------


def test_dependency_then_parent_done_promotes(kanban_home: Path) -> None:
    """A dependency-parked child becomes ready once its parent completes."""
    with kbc.connect_closing() as conn:
        parent = kb.create_task(conn, title="parent", assignee="worker")
        child = _running_task(conn, title="child")
        kb.link_tasks(
            conn,
            parent_id=parent,
            child_id=child,
            expected_child_run_id=kb.get_task(conn, child).current_run_id,
        )
        kb.block_task(conn, child, reason="wait", kind="dependency")
        assert kb.get_task(conn, child).status == "todo"
        # Finish the parent, then let recompute_ready run.
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (parent,))
        kb.claim_task(conn, parent, claimer="worker")
        kb.complete_task(conn, parent, result="done")
        kb.recompute_ready(conn)
        assert kb.get_task(conn, child).status == "ready"


def test_dependency_block_with_terminal_parents_parks_then_escalates(
    kanban_home: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """A ``dependency`` block whose parents are all terminal can never be
    satisfied by ``recompute_ready``: it must park in ``blocked`` as
    ``needs_input`` (no ``dependency_wait``, no re-promotion), say so on the
    CLI, and count toward the loop breaker so a re-block after an unblock
    reaches ``triage``."""
    with kbc.connect_closing() as conn:
        parent = kb.create_task(conn, title="already-done-parent", assignee="worker")
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='done' WHERE id=?", (parent,))
        # The edge exists before the run: link_tasks refuses to gate a running child retroactively.
        child = _running_task(conn, title="child-of-done", parents=(parent,))

        # `hermes kanban block <child> --kind dependency waiting on upstream`
        args = argparse.Namespace(task_id=child, ids=None, reason=["waiting", "on", "upstream"], kind="dependency")
        assert kanban_cli._cmd_block(args) == 0
        assert "needs_input" in capsys.readouterr().out
        parked = kb.get_task(conn, child)
        assert (parked.status, parked.block_kind, parked.block_recurrences) == ("blocked", "needs_input", 1)
        events = kb.list_events(conn, child)
        assert not [e for e in events if e.kind == "dependency_wait"]
        blocked = [e for e in events if e.kind == "blocked"][-1].payload
        assert (blocked["requested_kind"], blocked["rekind_reason"]) == ("dependency", "no_open_parent")
        assert kb.recompute_ready(conn) == 0
        assert kb.get_task(conn, child).status == "blocked"

        # A cron/human unblocks; the worker re-declares the same impossible wait.
        assert kb.unblock_task(conn, child)
        assert kb.claim_task(conn, child, claimer="worker") is not None
        assert kb.block_task(conn, child, reason="still waiting", kind="dependency")
        assert kb.get_task(conn, child).status == "triage"
        loop = [e for e in kb.list_events(conn, child) if e.kind == "block_loop_detected"][-1].payload
        assert loop["recurrences"] == kb.BLOCK_RECURRENCE_LIMIT


def test_dependency_block_with_open_parent_stays_parked_across_dispatch_tick(
    kanban_home: Path, all_assignees_spawnable,
) -> None:
    """Control: a genuine wait on an incomplete parent parks in ``todo``
    without counting a recurrence, survives a dispatch tick unspawned, and
    resumes once the parent finishes."""
    spawns: list[str] = []

    def fake_spawn(task, workspace, board=None):
        spawns.append(task.id)
        return 4242

    with kbc.connect() as conn:
        parent = kb.create_task(conn, title="open-parent", assignee="alice")
        # Linked while todo (a running child cannot be gated retroactively); the parent then stays
        # open while the child runs — the reopened-parent shape, forced the same way the loop below does.
        child = kb.create_task(conn, title="waiter", assignee="worker")
        kb.link_tasks(conn, parent_id=parent, child_id=child)
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='running' WHERE id=?", (child,))
        for _ in range(kb.BLOCK_RECURRENCE_LIMIT + 1):
            assert kb.block_task(conn, child, reason="wait", kind="dependency")
            parked = kb.get_task(conn, child)
            assert (parked.status, parked.block_kind, parked.block_recurrences) == ("todo", "dependency", 0)
            with kb.write_txn(conn):
                conn.execute("UPDATE tasks SET status='running' WHERE id=?", (child,))
        assert kb.block_task(conn, child, reason="wait", kind="dependency")
        kbd.dispatch_once(conn, spawn_fn=fake_spawn)
        assert kb.get_task(conn, child).status == "todo"
        assert child not in spawns
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (parent,))
        kb.claim_task(conn, parent, claimer="alice")
        kb.complete_task(conn, parent, result="done")
        res2 = kbd.dispatch_once(conn, spawn_fn=fake_spawn)
        assert child in [row[0] for row in res2.spawned]


# ---------------------------------------------------------------------------
# Completion resets loop memory
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Validation + back-compat
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# needs_access (a just-in-time write grant)
# ---------------------------------------------------------------------------


def test_needs_access_is_a_valid_block_kind() -> None:
    """The kernel accepts the kind instead of raising ``ValueError``."""
    assert "needs_access" in kb.VALID_BLOCK_KINDS
    assert kb.NON_RECURRING_BLOCK_KINDS == frozenset({"needs_access"})


def test_the_cli_parser_accepts_the_needs_access_kind() -> None:
    """``hermes kanban block <id> ... --kind needs_access`` parses.

    argparse refuses an unknown ``--kind`` choice with a usage error, so
    parsing the real command line is the proof that the CLI accepts it.
    """
    from hermes_cli.kanban_parser import build_parser

    wrap = argparse.ArgumentParser(prog="/kanban-wrap", add_help=False)
    build_parser(wrap.add_subparsers(dest="_top"))
    args = wrap.parse_args(
        ["kanban", "block", "t_example", "NEEDS-ACCESS: write on X, 2 h",
         "--kind", "needs_access"]
    )
    assert args.kind == "needs_access"
    assert args.reason == ["NEEDS-ACCESS: write on X, 2 h"]


def test_blocking_with_needs_access_parks_for_a_human(kanban_home: Path) -> None:
    """The card lands in the same human bucket ``capability`` produces."""
    with kbc.connect_closing() as conn:
        tid = _running_task(conn)
        assert kb.block_task(conn, tid, reason="NEEDS-ACCESS: write on X, 2 h", kind="needs_access")
        parked = kb.get_task(conn, tid)
        assert (parked.status, parked.block_kind) == ("blocked", "needs_access")
        events = [e for e in kb.list_events(conn, tid) if e.kind == "blocked"]
        assert events, "expected a blocked event"
        payload = events[-1].payload or {}
        assert payload.get("kind") == "needs_access"
        # The reason prefix stays the searchable marker in the reason.
        assert "NEEDS-ACCESS" in payload.get("reason", "")


def test_blocking_with_needs_access_says_so_on_the_cli(
    kanban_home: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """``hermes kanban block ... --kind needs_access`` reports the access request."""
    with kbc.connect_closing() as conn:
        tid = _running_task(conn)
        args = argparse.Namespace(
            task_id=tid, ids=None,
            reason=["NEEDS-ACCESS:", "write", "on", "X,", "2", "h"],
            kind="needs_access",
        )
        assert kanban_cli._cmd_block(args) == 0
        out = capsys.readouterr().out
        assert "needs access" in out
        assert kb.get_task(conn, tid).status == "blocked"


def test_needs_access_repeated_does_not_reach_triage(kanban_home: Path) -> None:
    """Blocking twice with ``needs_access`` never routes the card to ``triage``.

    This is the whole point of the kind: a worker may legitimately need a
    SECOND, DIFFERENT write grant later on the same card, and that must not
    become a human trip.
    """
    with kbc.connect_closing() as conn:
        tid = _running_task(conn)
        for _ in range(kb.BLOCK_RECURRENCE_LIMIT + 1):
            assert kb.block_task(conn, tid, reason="NEEDS-ACCESS: write on X, 2 h", kind="needs_access")
            parked = kb.get_task(conn, tid)
            assert parked.status == "blocked"
            # The recurrence counter does not advance for this kind.
            assert (parked.block_recurrences or 0) == 0
            assert kb.unblock_task(conn, tid)
            _make_running_again(conn, tid)
        # One more block past the limit: still parked for a human, never triage.
        assert kb.block_task(conn, tid, reason="NEEDS-ACCESS: write on Y, 1 h", kind="needs_access")
        assert kb.get_task(conn, tid).status == "blocked"
        assert not [e for e in kb.list_events(conn, tid) if e.kind == "block_loop_detected"]


def test_needs_access_is_released_by_a_deliberate_unblock(kanban_home: Path) -> None:
    """A human unblock releases the card; the kind does not pin it."""
    with kbc.connect_closing() as conn:
        tid = _running_task(conn)
        kb.block_task(conn, tid, reason="NEEDS-ACCESS: write on X, 2 h", kind="needs_access")
        assert kb.get_task(conn, tid).status == "blocked"
        assert kb.unblock_task(conn, tid)
        released = kb.get_task(conn, tid)
        assert released.status == "ready"
        # The kind is kept across unblock (like every other kind), but it
        # still parks — it never counts, so it never escalates.
        assert released.block_kind == "needs_access"
        assert kb.block_task(conn, tid, reason="NEEDS-ACCESS: write on Y, 1 h", kind="needs_access")
        assert kb.get_task(conn, tid).status == "blocked"


def test_transient_still_counts_toward_the_breaker(kanban_home: Path) -> None:
    """``transient`` keeps counting, so a forever-flaky task still escalates."""
    with kbc.connect_closing() as conn:
        tid = _running_task(conn)
        kb.block_task(conn, tid, reason="flaky", kind="transient")
        kb.unblock_task(conn, tid)
        _make_running_again(conn, tid)
        kb.block_task(conn, tid, reason="flaky", kind="transient")
        assert kb.get_task(conn, tid).status == "triage"
        loop = [e for e in kb.list_events(conn, tid) if e.kind == "block_loop_detected"][-1].payload
        assert loop["recurrences"] == kb.BLOCK_RECURRENCE_LIMIT
        assert loop["kind"] == "transient"


def test_capability_still_counts_toward_the_breaker(kanban_home: Path) -> None:
    """``capability`` keeps counting — only ``needs_access`` is exempt."""
    with kbc.connect_closing() as conn:
        tid = _running_task(conn)
        kb.block_task(conn, tid, reason="wall", kind="capability")
        kb.unblock_task(conn, tid)
        _make_running_again(conn, tid)
        kb.block_task(conn, tid, reason="wall", kind="capability")
        assert kb.get_task(conn, tid).status == "triage"


def test_needs_access_classifying_a_breaker_parked_card_does_not_count(
    kanban_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The classify-in-place path also leaves the counter at 0.

    The failure breaker parks a card ``blocked`` with no kind; a later typed
    block attaches the kind in place. For ``needs_access`` that must not seed
    a recurrence, or the very first grant request would already carry the
    counter the breaker is supposed to own.
    """
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: False)
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="ceiling", assignee="worker", max_runtime_seconds=1)
        kb.claim_task(conn, tid)
        kbd._set_worker_pid(conn, tid, os.getpid())
        started = int(time.time()) - 30
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET started_at = ? WHERE id = ?", (started, tid))
            conn.execute(
                "UPDATE task_runs SET started_at = ? "
                "WHERE id = (SELECT current_run_id FROM tasks WHERE id = ?)",
                (started, tid),
            )
        assert tid in kbd.enforce_max_runtime(conn, signal_fn=lambda pid, sig: None)
        assert kb.get_task(conn, tid).status == "ready"
        # A second timeout trips the breaker: parked ``blocked`` with no kind.
        kb.claim_task(conn, tid)
        kbd._set_worker_pid(conn, tid, os.getpid())
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET started_at = ? WHERE id = ?", (started, tid))
            conn.execute(
                "UPDATE task_runs SET started_at = ? "
                "WHERE id = (SELECT current_run_id FROM tasks WHERE id = ?)",
                (started, tid),
            )
        assert tid in kbd.enforce_max_runtime(conn, signal_fn=lambda pid, sig: None)
        parked = kb.get_task(conn, tid)
        assert (parked.status, parked.block_kind) == ("blocked", None)

        assert kb.block_task(conn, tid, reason="NEEDS-ACCESS: write on X, 2 h", kind="needs_access")
        after = kb.get_task(conn, tid)
        assert (after.status, after.block_kind) == ("blocked", "needs_access")
        assert (after.block_recurrences or 0) == 0



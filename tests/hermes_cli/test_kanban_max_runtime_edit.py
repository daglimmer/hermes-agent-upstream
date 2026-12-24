"""Every card gets a runtime ceiling: `kanban edit --max-runtime` and the default.

The gap this closes: 59 open cards carried a NULL ``max_runtime_seconds``, which
the dispatcher read as "no cap at all", so a run could stay past 90 minutes with
nothing able to stop it. The fix gives the CLI a way to set a ceiling after the
fact and makes a card with no ceiling behave exactly like one that asked for the
default.

Covered here:
- ``kanban edit --max-runtime`` sets, keeps and clears the ceiling;
- ``kanban create`` without the flag stores the default;
- the dispatcher caps a NULL-ceiling card at the default, like a 5400 card.
"""
import argparse
import os
import time
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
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


def _edit(args: argparse.Namespace) -> int:
    """Drive the CLI's edit command the way the parser does."""
    return kc._cmd_edit(args)


def _edit_args(task_id: str, **kw) -> argparse.Namespace:
    fields = dict(task_id=task_id, title=None, body=None, priority=None,
                  result=None, summary=None, metadata=None, max_runtime=None)
    fields.update(kw)
    return argparse.Namespace(**fields)


# ---------------------------------------------------------------------------
# The CLI flag
# ---------------------------------------------------------------------------


def test_edit_max_runtime_sets_a_ceiling_on_a_null_card(kanban_home):
    """A card created without a ceiling can be given one after the fact."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="no ceiling")
        assert kb.get_task(conn, tid).max_runtime_seconds == kb.DEFAULT_MAX_RUNTIME_SECONDS

    assert _edit(_edit_args(tid, max_runtime="90m")) == 0
    with kbc.connect() as conn:
        assert kb.get_task(conn, tid).max_runtime_seconds == 5400


def test_edit_max_runtime_accepts_the_same_spelling_as_create(kanban_home):
    """`--max-runtime` takes seconds and durations, exactly like `create`."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="no ceiling")

    for spelling, expected in (("7200", 7200), ("2h", 7200), ("30m", 1800), ("45s", 45)):
        assert _edit(_edit_args(tid, max_runtime=spelling)) == 0
        with kbc.connect() as conn:
            assert kb.get_task(conn, tid).max_runtime_seconds == expected


def test_edit_without_the_flag_leaves_the_ceiling_alone(kanban_home):
    """The flag is optional: an edit that names no ceiling keeps the old one."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="bounded", max_runtime_seconds=2700)

    assert _edit(_edit_args(tid, title="new title")) == 0
    with kbc.connect() as conn:
        row = kb.get_task(conn, tid)
        assert row.max_runtime_seconds == 2700
        assert row.title == "new title"


def test_edit_max_runtime_zero_clears_the_ceiling_back_to_null(kanban_home):
    """`--max-runtime 0` is the way back: the column returns to NULL, which the
    dispatcher then treats as the default."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="bounded", max_runtime_seconds=2700)

    assert _edit(_edit_args(tid, max_runtime="0")) == 0
    with kbc.connect() as conn:
        assert kb.get_task(conn, tid).max_runtime_seconds is None


def test_edit_max_runtime_rejects_a_malformed_duration(kanban_home):
    """A typo is an error, not a silent zero (which would clear the ceiling)."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="bounded", max_runtime_seconds=2700)

    assert _edit(_edit_args(tid, max_runtime="90minutes")) == 2
    with kbc.connect() as conn:
        assert kb.get_task(conn, tid).max_runtime_seconds == 2700


def test_edit_help_lists_the_max_runtime_flag(kanban_home):
    """`hermes kanban edit --help` must show the flag."""
    out = kc.run_slash("edit --help")
    assert "--max-runtime" in out


# ---------------------------------------------------------------------------
# The default for a card created without a ceiling
# ---------------------------------------------------------------------------


def test_create_without_max_runtime_stores_the_default(kanban_home):
    """A card created without `--max-runtime` carries the default ceiling, so
    the column is never a silent "unlimited"."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="no flag")
        assert kb.get_task(conn, tid).max_runtime_seconds == kb.DEFAULT_MAX_RUNTIME_SECONDS

    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="with flag", max_runtime_seconds=900)
        assert kb.get_task(conn, tid).max_runtime_seconds == 900


def test_null_and_default_ceilings_behave_identically(kanban_home):
    """One number, one meaning: a NULL ceiling enforces the same limit as 5400."""
    assert kb.effective_max_runtime_seconds(None) == kb.DEFAULT_MAX_RUNTIME_SECONDS
    assert kb.effective_max_runtime_seconds(5400) == kb.effective_max_runtime_seconds(None)


# ---------------------------------------------------------------------------
# The dispatcher cap
# ---------------------------------------------------------------------------


def _running_card(conn, tid: str, *, elapsed: int) -> None:
    """Put a card into a running state whose attempt started `elapsed` ago."""
    kb.claim_task(conn, tid)
    kbd._set_worker_pid(conn, tid, os.getpid())
    started = int(time.time()) - elapsed
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET started_at = ? WHERE id = ?", (started, tid))
        conn.execute(
            "UPDATE task_runs SET started_at = ? "
            "WHERE id = (SELECT current_run_id FROM tasks WHERE id = ?)",
            (started, tid),
        )


def test_dispatcher_caps_a_null_ceiling_card_at_the_default(kanban_home, monkeypatch):
    """A card with no stored ceiling is SIGTERMed once the default is exceeded —
    the same cap a card that asked for 5400 gets."""
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: False)
    with kbc.connect() as conn:
        null_tid = kb.create_task(conn, title="null ceiling", assignee="worker")
        explicit_tid = kb.create_task(conn, title="explicit", assignee="worker",
                                      max_runtime_seconds=5400)
        assert kb.get_task(conn, null_tid).max_runtime_seconds == kb.DEFAULT_MAX_RUNTIME_SECONDS
        _running_card(conn, null_tid, elapsed=kb.DEFAULT_MAX_RUNTIME_SECONDS + 60)
        _running_card(conn, explicit_tid, elapsed=kb.DEFAULT_MAX_RUNTIME_SECONDS + 60)

    with kbc.connect() as conn:
        timed_out = kbd.enforce_max_runtime(conn, signal_fn=lambda pid, sig: None)

    assert null_tid in timed_out
    assert explicit_tid in timed_out


def test_dispatcher_leaves_a_null_ceiling_card_alone_before_the_default(kanban_home):
    """The cap is the default, not a shorter one: a card inside its budget runs."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="null ceiling", assignee="worker")
        _running_card(conn, tid, elapsed=60)

    with kbc.connect() as conn:
        assert kbd.enforce_max_runtime(conn, signal_fn=lambda pid, sig: None) == []


def test_a_null_ceiling_card_is_capped_like_a_5400_card(kanban_home, monkeypatch):
    """The two are indistinguishable to the dispatcher: same limit, same outcome."""
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: False)
    elapsed = kb.DEFAULT_MAX_RUNTIME_SECONDS + 60
    with kbc.connect() as conn:
        null_tid = kb.create_task(conn, title="null ceiling", assignee="worker")
        explicit_tid = kb.create_task(conn, title="explicit", assignee="worker",
                                      max_runtime_seconds=5400)
        _running_card(conn, null_tid, elapsed=elapsed)
        _running_card(conn, explicit_tid, elapsed=elapsed)

    with kbc.connect() as conn:
        timed_out = set(kbd.enforce_max_runtime(conn, signal_fn=lambda pid, sig: None))
        null_status = kb.get_task(conn, null_tid).status
        explicit_status = kb.get_task(conn, explicit_tid).status

    assert (null_tid in timed_out) == (explicit_tid in timed_out) is True
    assert null_status == explicit_status


def test_the_worker_context_tells_a_null_ceiling_card_its_budget(kanban_home):
    """The worker is told the ceiling it actually has, so it does not plan to
    run past it."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="null ceiling", assignee="worker")
        context = kb.build_worker_context(conn, tid)

    assert f"Max runtime: {kb.DEFAULT_MAX_RUNTIME_SECONDS}s" in context

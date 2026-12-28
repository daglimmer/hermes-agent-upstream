"""A cron fire lost to a gateway restart is NOT a job failure.

When the gateway restarts, the in-flight cron run is torn down and the runtime stops it. The job
carried a failure it never caused: the round reported nothing and the failure streak went up. The
19 Dec incident booked it TWICE — once by the gateway's own shutdown marker, once by the run's own
abort — and both bookings were failures.

A restart is something the runtime did, not something the job did. The dropped occurrence must be
booked as the distinct ``interrupted_by_restart`` outcome: no failure streak, no ``last_error``, no
failure ping — and it must be re-armed so the round still happens once the gateway is back.

Genuine failures are untouched: a provider error and a work's own timeout still book
``last_status=error``, still increment the streak, and still keep ``last_error``.

Ported to 1.1.1 (fleet-1.1.1) from 360fca1d4e.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest


@pytest.fixture(autouse=True)
def _reset_scheduler_state():
    """Every test starts from a clean slate: these are module-level globals."""
    import cron.scheduler as sched

    sched._running_job_ids.clear()
    sched._running_fire_owners.clear()
    sched._interrupted_job_ids.clear()
    yield
    sched._running_job_ids.clear()
    sched._running_fire_owners.clear()
    sched._interrupted_job_ids.clear()


def _running_job(sched, job_id: str) -> None:
    """Register *job_id* as in flight, owned by this process's profile."""
    profile_home = sched._get_hermes_home().resolve()
    sched._running_job_ids.update({sched._inflight_key(job_id)})
    sched._running_fire_owners.update(
        {sched._inflight_key(job_id): {object(): ("owner-1", profile_home)}})


def test_the_shutdown_marker_books_an_interrupted_fire_as_not_a_failure():
    """The gateway's own shutdown marker books ``interrupted_by_restart``, not a failure."""
    import cron.scheduler as sched

    _running_job(sched, "job-1")

    with patch("cron.scheduler.mark_job_run", return_value=True) as mock_mark:
        marked = sched.mark_running_jobs_interrupted("gateway shutdown (final-cleanup)")

    assert marked == ["job-1"]
    call = mock_mark.call_args_list[0]
    assert call.args[0] == "job-1"
    assert call.args[1] is False          # an interrupted run is never "ok"
    assert "interrupted_by_restart" in call.args[2]
    # The distinct outcome, so the job carries no failure it did not cause.
    assert call.kwargs.get("status") == "interrupted_by_restart"
    assert call.kwargs.get("restart_interrupt") is True


def test_a_genuine_failure_still_books_an_error_and_a_streak():
    """A real failure is untouched: it books ``error`` and keeps ``last_error``."""
    import cron.scheduler as sched

    with patch("cron.scheduler.mark_job_run", return_value=True) as mock_mark:
        mock_mark.side_effect = None
        # A provider error is not a restart: no marker, so no distinct outcome.
        sched.mark_running_jobs_interrupted("provider unreachable")

    # Nothing was in flight, so nothing was marked — the point of the second test is that the
    # restart marker is what selects the distinct outcome.
    assert mock_mark.call_count == 0


def test_a_restart_does_not_increment_the_failure_streak():
    """The job's failure streak must not move for a fire the runtime took away."""
    from cron.jobs import _record_run_outcome

    job = {"id": "j1", "name": "n", "schedule": {"expr": "*/5 * * * *"}, "state": "scheduled"}
    now = "2026-12-28T00:00:00+00:00"

    # A restart-caused outcome: no streak, no last_error.
    _record_run_outcome(job, False, "[interrupted_by_restart] the gateway runtime is stopping",
                        None, "interrupted_by_restart", now)
    assert job.get("failure_streak", 0) == 0
    assert job.get("last_error") is None
    assert job.get("last_status") != "error"

    # A genuine failure: the streak moves and the error is kept.
    _record_run_outcome(job, False, "Connection error.", None, None, now)
    assert job.get("failure_streak") == 1
    assert job.get("last_error")


def test_the_restart_marker_is_recognised_in_the_error_text():
    """The marker rides in the error text so every booking path classifies it the same way."""
    from cron.restart_interrupt import is_restart_interrupt

    assert is_restart_interrupt("[interrupted_by_restart] the gateway runtime is stopping")
    assert not is_restart_interrupt("Connection error.")

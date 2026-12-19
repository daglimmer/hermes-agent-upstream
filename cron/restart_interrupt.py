"""A cron fire dropped by a gateway restart is not a job failure.

When the gateway restarts, the in-flight cron run is torn down: the runtime stops the
run, the run's error says so (``[interrupted_by_restart] the gateway runtime is
stopping``), and the scheduler books that outcome as ``interrupted_by_restart`` — no
``last_error``, no failure streak, no failure ping to the room. A restart is not
something the job did wrong, and the job must not carry it as one.

The dropped occurrence is re-armed so the round still happens once the gateway is back
(a short re-fire, like the unreachable-model ladder in ``cron/unreachable_retry.py``):
the fire is rescheduled instead of being marked failed.

The marker rides inside the error text on purpose: a run that dies with the gateway is
booked by the NEXT process (receipt recovery), which only ever sees the error string.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

logger = logging.getLogger("cron.scheduler")

# The marker travels in the error text so every booking path recognises it.
MARKER = "[interrupted_by_restart]"
REASON = f"{MARKER} the gateway runtime is stopping (restart or shutdown)"

# Where the re-armed fire is parked while it waits for the gateway to come back.
STATE_KEY = "restart_refire"
# The re-fire is parked this long after the interrupted run: long enough for the
# gateway to finish restarting, short enough that the round is not a hole.
REFIRE_DELAY_SECONDS = 300
# A job that keeps losing its fire to restarts must not re-fire forever.
MAX_ATTEMPTS = 2


def is_restart_interrupt(error: Any) -> bool:
    """True when *error* carries the restart marker."""
    return MARKER in str(error or "")


def interrupted_reason_for_job(job_id: str) -> Optional[str]:
    """The restart reason when the store says this job's fire was taken by the runtime.

    The gateway's own shutdown marker books the job as ``interrupted_by_restart`` BEFORE
    the in-flight run notices it is being torn down. The run then aborts through the
    fire-claim heartbeat, whose event carries no reason of its own — so the run would
    report the legacy "cron fire ownership was lost" wording, which is a lie: the claim
    was not lost, the runtime was stopping. Reading the booking back makes the run's own
    error text carry the marker, so every booking path (this one, the receipt-recovery
    tail in the NEXT process) classifies the outcome the same way.
    """
    try:
        from cron.jobs import get_job

        job = get_job(job_id)
    except Exception:  # a store read must never mask the run's real outcome
        return None
    if not job or job.get("last_status") != "interrupted_by_restart":
        return None
    return REASON


def _ladder_applies(job: dict[str, Any]) -> bool:
    """Recurring and not paused — the same gate the unreachable-model ladder uses."""
    from cron.constants import is_recurring

    return is_recurring(job) and job.get("state") != "paused"


def plan_refire(job: dict[str, Any], now: str) -> bool:
    """Park a re-fire of the dropped occurrence shortly after the gateway is back.

    Called under the jobs lock AFTER ``_advance_after_run`` computed the schedule's
    natural ``next_run_at``. The natural occurrence is replaced by the parked re-fire,
    so the round still happens instead of waiting a full period; the schedule's own
    cadence continues from the re-fire. Returns True when a re-fire was parked.

    One dropped occurrence gets ONE re-fire slot. The gateway's shutdown marker and the
    run's own error each book the same interrupted fire, so this can be reached twice for
    one restart: the second call must not spend a second rung (the ladder would be
    exhausted by a single restart and the NEXT restart would re-fire nothing).
    """
    from cron.jobs import _parse_aware

    if not _ladder_applies(job):
        return False
    state = job.get(STATE_KEY) or {}
    attempt = int(state.get("attempt") or 0)
    if attempt >= MAX_ATTEMPTS:
        logger.warning(
            "Job '%s': fire dropped by %d gateway restarts — waiting for the scheduled "
            "occurrence at %s",
            job.get("name", job.get("id", "?")), attempt, job.get("next_run_at"))
        job.pop(STATE_KEY, None)
        return False
    now_dt = _parse_aware(now)
    if now_dt is None:
        return False
    from datetime import timedelta

    # One dropped occurrence gets ONE re-fire slot. The gateway's shutdown marker and the
    # run's own error each book the same interrupted fire, so this is reached twice for a
    # single restart: the second call must not spend a second rung (the ladder would be
    # exhausted by ONE restart and the NEXT restart would re-fire nothing). A re-fire that is
    # still pending already covers this occurrence — keep it where it is.
    if state.get("at"):
        pending_at = _parse_aware(state.get("at"))
        if pending_at is not None and pending_at > now_dt:
            # The re-arm is still pending, so it already covers this occurrence: keep it
            # (and put it back — ``_advance_after_run`` just overwrote ``next_run_at`` with
            # the schedule's natural next) without spending another rung.
            job["next_run_at"] = state["at"]
            if job.get("state") != "paused":
                job["state"] = "scheduled"
            logger.warning(
                "Job '%s': fire dropped by a gateway restart — re-fire already pending at %s",
                job.get("name", job.get("id", "?")), state.get("at"))
            return True
    refire_at = (now_dt + timedelta(seconds=REFIRE_DELAY_SECONDS)).isoformat()
    job[STATE_KEY] = {
        "attempt": attempt + 1,
        "at": refire_at,
        "expr": (job.get("schedule") or {}).get("expr"),
    }
    job["next_run_at"] = refire_at
    if job.get("state") != "paused":
        job["state"] = "scheduled"
    logger.warning(
        "Job '%s': fire dropped by a gateway restart — re-firing at %s",
        job.get("name", job.get("id", "?")), refire_at)
    return True


def is_refire_fire(job: dict[str, Any], next_run: str) -> bool:
    """True for the exact instant parked by ``plan_refire`` (off the cron lattice).

    The expression fingerprint keeps a direct ``jobs.json`` schedule edit from
    inheriting the exception, as in ``cron.unreachable_retry.is_retry_fire``.
    """
    state = job.get(STATE_KEY) or {}
    return state.get("at") == next_run and state.get("expr") == (job.get("schedule") or {}).get("expr")


def is_refire_run(job: dict[str, Any]) -> bool:
    """True when this dispatch snapshot fired the parked re-fire: its occurrence already
    counted, so it must not spend another repeat slot."""
    from cron.occurrences import scheduled_instant

    instant = job.get("_scheduled_instant")
    return instant is not None and scheduled_instant((job.get(STATE_KEY) or {}).get("at")) == instant


def clear_state(job: dict[str, Any]) -> None:
    """A run that reached the model (any outcome) resets the re-fire ladder."""
    job.pop(STATE_KEY, None)

"""Job-level visibility for a recovered, acknowledged worker death."""

import signal

# A worker killed by a signal: the number the OS reports for SIGTERM is ``-15``.
_SIGTERM = int(signal.SIGTERM)


def record_unknown_worker_outcome(
    job: dict, *, error=None, adapters=None, loop=None
) -> bool:
    """Project only this fire's uncertain outcome, without retrying its side effects.

    A terminal ledger row alone does not retire the job claim or notify its owner.
    Fence the notice and bookkeeping together so recovery cannot overwrite a newer
    fire or duplicate a failure the worker already recorded.
    """
    from cron import scheduler
    from cron.unreachable_retry import is_retry_run
    from cron.restart_interrupt import is_restart_interrupt

    execution = scheduler.get_execution(str(job["execution_id"]))
    if not execution or execution.get("status") != "unknown":
        return False
    claim = job.get("fire_claim")
    owner = str(claim.get("by") or "") if isinstance(claim, dict) else ""
    if not owner:
        return False
    with scheduler.fire_claim_fence(job["id"], expected_owner=owner) as owns_claim:
        if not owns_claim:
            return True
        error = error or execution["error"]
        # A worker the runtime terminated on request (SIGTERM: the gateway is going down) lost
        # its fire to the teardown, not to the job. Booking that as a failure is the same false
        # failure as the run's own abort — and it is the FIRST of the two in a restart: the worker
        # dies at teardown, the run's error lands a moment later. No failure ping, no incident,
        # no streak; the dropped occurrence is re-armed so the round still happens.
        restart = is_restart_interrupt(error)
        if restart:
            scheduler.logger.warning("Job '%s': %s", job["id"], error)
        else:
            scheduler.logger.error("Job '%s': %s", job["id"], error)
        delivery_error = None
        scope_tokens = scheduler._install_fire_secret_scope()
        try:
            if not restart:
                delivery_error, _ = scheduler._deliver_crash_failure(
                    job, error, adapters=adapters, loop=loop
                )
        finally:
            scheduler._reset_fire_secret_scope(scope_tokens)
        scheduler.mark_job_run(
            job["id"],
            False,
            error,
            delivery_error=delivery_error,
            expected_fire_owner=owner,
            # A ladder re-run's occurrence already counted toward repeat.
            **({"ladder_rung": True} if is_retry_run(job) else {}),
            **({"status": "interrupted_by_restart", "restart_interrupt": True} if restart else {}),
        )
    return True


def external_worker_exited_reason(returncode: int | None) -> str:
    """Cause for an attempt whose restart-safe worker this process watched exit.

    The generic dead-owner sweep can only say the owner vanished, so it names a
    scheduler restart — but this waiter never lost its scheduler: it handed the
    attempt to the external worker and then saw that worker exit with this status.
    The run is still ``unknown`` rather than ``failed`` (whether side effects ran is
    still unknown); only the cause becomes truthful (#128509).

    A worker terminated ON REQUEST (SIGTERM) was stopped by the runtime tearing the
    gateway down — that is a restart taking the fire, not the job failing. The marker
    rides in the text so every booking path (here, and the receipt-recovery tail in the
    NEXT process) classifies it the same way.
    """
    if returncode == -_SIGTERM:
        from cron.restart_interrupt import REASON

        return (
            f"{REASON} The restart-safe cron worker was terminated by the gateway teardown "
            "(SIGTERM) after adopting this execution, without writing a durable terminal "
            "state; whether side effects ran is unknown."
        )
    return (
        f"Restart-safe cron worker exited with status {returncode} after adopting this "
        "execution, without writing a durable terminal state; whether side effects ran "
        "is unknown."
    )

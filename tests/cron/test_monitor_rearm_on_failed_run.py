"""A failed agent run must NOT consume a monitor change: the alert re-arms.

Regression for the 2026-12-06 missed outage (k3s-srv-06 stopped ~80 min, CRITICAL due keys in
the problems feed, but NO card and NO page): the monitor committed the change at DETECTION time,
so when every agent run in the window failed (provider unreachable) the alert was silently eaten
and never re-offered.

The stored hash must mean "content the agent has SUCCESSFULLY processed". The change is staged at
detection and published only after the agent run succeeds, so a failed run leaves the hash
untouched and the next tick re-detects the same content and re-wakes the agent.

Ported to 1.1.1 (fleet-1.1.1) from 51021bfa62, on top of 1.1.1's own staged-state machinery
(``check_monitor(commit=False)`` / ``commit_staged_monitor_state``).
"""

from __future__ import annotations

import sys

import pytest


@pytest.fixture
def hermes_env(tmp_path, monkeypatch, cron_owner):
    """Isolate HERMES_HOME for each test so jobs/scripts/snapshots don't leak."""
    home = tmp_path / ".hermes"
    home.mkdir()
    (home / "scripts").mkdir()
    (home / "cron").mkdir()

    monkeypatch.setenv("HERMES_HOME", str(home))

    import importlib
    import cron.jobs
    importlib.reload(cron.jobs)
    import cron.monitor
    importlib.reload(cron.monitor)
    import cron.scheduler
    importlib.reload(cron.scheduler)

    return home


def _write_script(home, name: str, body: str) -> str:
    path = home / "scripts" / name
    path.write_text(body, encoding="utf-8")
    return name


def _make_monitor_job(hermes_env, script_body: str):
    from cron.jobs import create_job

    _write_script(hermes_env, "mon.sh", script_body)
    return create_job(
        prompt="Summarize what changed", model="test-model",
        schedule="every 5m",
        monitor_script="mon.sh",
        deliver="local",
    )


def _install_flaky_agent(monkeypatch, state: dict):
    """Agent stub whose run_conversation raises while ``state['fail']`` is set.

    ``state['runs']`` counts real agent invocations, so a test can prove whether a tick re-woke
    the agent or suppressed it.
    """
    import cron.scheduler as sched
    from cron import scheduler_delivery as sched_delivery

    class FlakyAgent:
        def __init__(self, **kwargs):
            self.session_id = kwargs["session_id"]
            self.task_id = self.session_id

        def run_conversation(self, prompt, *_a, **_kw):
            state["runs"] = state.get("runs", 0) + 1
            if state.get("fail"):
                raise RuntimeError("Connection error.")
            return {"final_response": "card opened", "messages": []}

        def get_activity_summary(self):
            return {"seconds_since_activity": 0.0}

    fake_mod = type(sys)("run_agent")
    fake_mod.AIAgent = FlakyAgent
    monkeypatch.setitem(sys.modules, "run_agent", fake_mod)

    from hermes_cli import runtime_provider as _rtp
    monkeypatch.setattr(
        _rtp,
        "resolve_runtime_provider",
        lambda **_kw: {
            "provider": "test",
            "api_key": "k",
            "base_url": "http://test.local",
            "api_mode": "chat_completions",
        },
    )
    monkeypatch.setattr(sched_delivery, "_resolve_origin", lambda job: None)
    monkeypatch.setattr(sched, "_resolve_delivery_target", lambda job: None)
    monkeypatch.setattr(sched, "_resolve_cron_enabled_toolsets", lambda job, cfg: None)
    monkeypatch.setenv("HERMES_CRON_TIMEOUT", "0")

    import dotenv
    monkeypatch.setattr(dotenv, "load_dotenv", lambda *_a, **_kw: True)


def test_a_failed_agent_run_rearms_the_monitor_alert(hermes_env, monkeypatch):
    """A still-due critical key must be re-offered after a failed agent run.

    Tick 1 detects the change and the agent run FAILS: nothing may be committed. Tick 2 sees
    byte-identical output and must re-wake the agent (not suppress it as no_change). Only a
    successful run commits the hash, after which the same output suppresses.
    """
    from cron.jobs import get_job
    from cron.scheduler import SILENT_MARKER, run_job

    job = _make_monitor_job(hermes_env, "echo 'k3s:node:k3s-srv-06:not-ready | critical'\n")
    state: dict = {"fail": True, "runs": 0}
    _install_flaky_agent(monkeypatch, state)

    # Tick 1: change detected, agent run FAILS -> the change must NOT be committed.
    success, _doc, _final, error = run_job(get_job(job["id"]))
    assert success is False
    assert error is not None
    assert state["runs"] == 1
    assert not get_job(job["id"]).get("monitor_state")  # nothing committed on failure

    # Tick 2: identical output -> the alert RE-ARMS (agent re-woken), NOT suppressed as no_change.
    success, _doc, _final, error = run_job(get_job(job["id"]))
    assert success is False
    assert state["runs"] == 2  # re-woken despite byte-identical output

    # Provider recovers: the next run succeeds and only now commits the hash.
    state["fail"] = False
    success, _doc, _final, error = run_job(get_job(job["id"]))
    assert success is True
    assert state["runs"] == 3
    assert get_job(job["id"])["monitor_state"]["last_output_hash"]

    # The change was successfully processed, so the same output now suppresses (no fourth run).
    success, _doc, final, error = run_job(get_job(job["id"]))
    assert success is True
    assert final == SILENT_MARKER
    assert state["runs"] == 3

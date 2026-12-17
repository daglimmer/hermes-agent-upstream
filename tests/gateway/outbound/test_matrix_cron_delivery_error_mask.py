"""Regression: the cron delivery lane must surface the ORIGINAL Matrix send error.

A cron report that failed to reach Matrix was recorded as::

    Matrix send failed: Timeout context manager should be used inside a task

instead of the fault that actually happened (a proxy 404, a homeserver 403, a
refused connection).  Cause: the live gateway adapter's aiohttp session belongs
to the gateway's event loop, but the cron standalone lane awaits that adapter
from ``asyncio.run()`` on a worker thread.  aiohttp's timeout context refuses
to run on a loop that is not the session's own and raises that generic
RuntimeError, which then became the delivery row's error text.

The live adapter send must be dispatched back onto the gateway loop — exactly
like ``_send_via_adapter`` already does for every other platform.
"""

import asyncio
import threading
from types import SimpleNamespace

from gateway.config import Platform

_MASK = "Timeout context manager should be used inside a task"
_ROOM = "!bXKhTI7lsgF3q_YciEFtYDS-mMFD8isDPxIDZuSx8w8"


class _AiohttpLoopGuardAdapter:
    """Fake live Matrix adapter that mimics aiohttp's timeout-context guard.

    aiohttp 3.14 ``helpers.TimerContext.__enter__`` does
    ``asyncio.current_task(loop=self._loop)`` and raises
    ``RuntimeError("Timeout context manager should be used inside a task")``
    when that is None — i.e. when the request is made from a loop that is not
    the session's own loop.
    """

    def __init__(self, session_loop, error="404: proxy gateway returned 404"):
        self._session_loop = session_loop
        self._error = error
        self.send_loop = None

    async def send(self, chat_id, content, metadata=None):
        self.send_loop = asyncio.get_running_loop()
        if asyncio.current_task(loop=self._session_loop) is None:
            raise RuntimeError(_MASK)
        return SimpleNamespace(success=False, error=self._error, message_id=None)


def _run_gateway_loop():
    """A gateway loop running in its own thread (like the gateway's main loop)."""
    loop = asyncio.new_event_loop()
    started = threading.Event()

    def run():
        asyncio.set_event_loop(loop)
        started.set()
        loop.run_forever()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    started.wait(timeout=2)
    return loop, thread


def _install_live_adapter(monkeypatch, runner, adapter):
    from gateway.outbound import senders

    monkeypatch.setattr(senders, "_live_adapter", lambda *a, **kw: (runner, adapter))


def test_live_send_runs_on_gateway_loop(monkeypatch):
    """The live adapter's send is dispatched onto the gateway's loop.

    Before the fix the send ran on the caller's (cron worker) loop, so
    aiohttp's timeout context raised the mask instead of the real fault.
    """
    from gateway.outbound.senders import _send_matrix_via_adapter

    gateway_loop, thread = _run_gateway_loop()
    try:
        adapter = _AiohttpLoopGuardAdapter(gateway_loop)
        _install_live_adapter(monkeypatch, SimpleNamespace(_gateway_loop=gateway_loop), adapter)

        result = asyncio.run(
            _send_matrix_via_adapter(SimpleNamespace(extra={}), _ROOM, "cron report"))

        assert adapter.send_loop is gateway_loop, (
            "live Matrix adapter send must run on the gateway loop "
            "(the loop that owns its aiohttp session)"
        )
        assert _MASK not in str(result)
        assert "404" in str(result), f"original error must survive, got: {result}"
    finally:
        gateway_loop.call_soon_threadsafe(gateway_loop.stop)
        thread.join(timeout=2)
        gateway_loop.close()


def test_original_error_is_recorded_not_the_mask(monkeypatch):
    """The delivery-facing error text is the ORIGINAL fault.

    This is the assertion the delivery row is built from: the row must carry
    the adapter's real error and must not carry aiohttp's generic
    timeout-context string.
    """
    from gateway.outbound.senders import _send_matrix_via_adapter

    gateway_loop, thread = _run_gateway_loop()
    try:
        adapter = _AiohttpLoopGuardAdapter(
            gateway_loop, error="403: homeserver rejected the request")
        _install_live_adapter(monkeypatch, SimpleNamespace(_gateway_loop=gateway_loop), adapter)

        result = asyncio.run(
            _send_matrix_via_adapter(SimpleNamespace(extra={}), _ROOM, "cron report"))

        error = result.get("error", "")
        assert "403: homeserver rejected the request" in error, (
            f"original adapter error must be reported, got: {error}")
        assert _MASK not in error
    finally:
        gateway_loop.call_soon_threadsafe(gateway_loop.stop)
        thread.join(timeout=2)
        gateway_loop.close()


def test_same_loop_send_is_unchanged(monkeypatch):
    """Already on the gateway loop: direct await, no re-dispatch."""
    from gateway.outbound.senders import _send_matrix_via_adapter

    holder = {}

    async def scenario():
        current_loop = asyncio.get_running_loop()
        adapter = _AiohttpLoopGuardAdapter(
            current_loop, error="404: proxy gateway returned 404")
        _install_live_adapter(
            monkeypatch, SimpleNamespace(_gateway_loop=current_loop), adapter)
        result = await _send_matrix_via_adapter(
            SimpleNamespace(extra={}), _ROOM, "cron report")
        holder["adapter"] = adapter
        holder["loop"] = current_loop
        return result

    result = asyncio.run(scenario())

    assert holder["adapter"].send_loop is holder["loop"]
    assert "404" in str(result)
    assert _MASK not in str(result)

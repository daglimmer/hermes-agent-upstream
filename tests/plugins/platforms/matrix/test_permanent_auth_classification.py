"""Regression tests for the two Matrix faults of 2026-12-15.

1. A proxy-generated 403 (no Matrix ``errcode``) must NOT be classified as a
   permanent auth error: on 2026-12-15 that classification stopped eight
   seats' sync loops for good, because the adapter returned without ever
   telling the gateway the platform was down.
2. A transport failure must not be retried through ``share_keys()``: the
   retry raised a different error ("Timeout context manager should be used
   inside a task") that replaced the real cause in the delivery record.
"""

from __future__ import annotations

import pytest

from gateway.config import PlatformConfig

from plugins.platforms.matrix.adapter import (  # noqa: E402
    _is_permanent_matrix_auth_error,
    _is_retryable_encryption_failure,
)


class _ProxyRefused(Exception):
    """Stands in for mautrix's MatrixUnknownRequestError carrying a proxy 403.

    The Agent Vault proxy answers a refused session with HTTP 403 and a JSON
    body that carries no Matrix ``errcode``; mautrix surfaces that as an
    unknown-request error with ``http_status=403`` and ``errcode=None``.
    """

    http_status = 403
    errcode = None
    message = "Forbidden"


class _HomeserverForbidden(Exception):
    """A real Synapse M_FORBIDDEN: structured, and NOT a dead credential."""

    http_status = 403
    errcode = "M_FORBIDDEN"
    message = "User @x not in room"


class _UnknownToken(Exception):
    """A genuine dead credential: the homeserver says so with an errcode."""

    http_status = 401
    errcode = "M_UNKNOWN_TOKEN"
    message = "Invalid access token"


class _BareUnauthorized(Exception):
    """A bare 401 with no errcode is still an auth rejection."""

    http_status = 401
    errcode = None
    message = "Unauthorized"


class _ProxyTimeout(Exception):
    """A transport failure: no status, no errcode."""

    errcode = None
    message = "Timeout context manager should be used inside a task"


def test_proxy_403_is_not_permanent_auth() -> None:
    """The 2026-12-15 fault: a proxy 403 stopped the sync loop permanently."""
    assert _is_permanent_matrix_auth_error(_ProxyRefused()) is False


def test_structured_forbidden_is_not_permanent_auth() -> None:
    """M_FORBIDDEN is a room/object permission, not a dead credential."""
    assert _is_permanent_matrix_auth_error(_HomeserverForbidden()) is False


def test_unknown_token_is_permanent_auth() -> None:
    """A homeserver-authenticated M_UNKNOWN_TOKEN still stops the loop."""
    assert _is_permanent_matrix_auth_error(_UnknownToken()) is True


def test_bare_401_is_permanent_auth() -> None:
    """A bare 401 with no errcode is still an auth rejection."""
    assert _is_permanent_matrix_auth_error(_BareUnauthorized()) is True


def test_plain_exception_is_not_permanent_auth() -> None:
    """Anything without a structured auth signal is retried."""
    assert _is_permanent_matrix_auth_error(ValueError("boom")) is False


def test_transport_failure_is_not_retried_through_key_share() -> None:
    """A transport fault must not earn the E2EE key-share retry."""
    assert _is_retryable_encryption_failure(_ProxyTimeout()) is False


def test_proxy_403_is_not_retried_through_key_share() -> None:
    """The proxy 403 that broke Ray's 11:34Z report must not be retried."""
    assert _is_retryable_encryption_failure(_ProxyRefused()) is False


def test_encryption_failure_is_retried() -> None:
    """An olm/megolm session failure still earns the key-share retry."""
    assert _is_retryable_encryption_failure(
        RuntimeError("no olm session for device")) is True


def test_unknown_errcode_encryption_failure_is_retried() -> None:
    """A structured unknown-errcode encryption failure still retries."""
    err = type("E", (Exception,), {"errcode": "M_UNKNOWN", "message": "unknown"})()
    assert _is_retryable_encryption_failure(err) is True

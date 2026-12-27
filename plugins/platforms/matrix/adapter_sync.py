"""Matrix sync-loop helpers split out of adapter.py: which sync errors are permanent."""


# Auth errcodes that genuinely require re-authentication (never retried). M_FORBIDDEN is not
# here: Synapse uses it for a per-room permission, a dead token is M_UNKNOWN_TOKEN.
_MATRIX_PERMANENT_ERRCODES = frozenset({
    "m_unknown_token",
    "m_missing_token",
})


def _is_permanent_matrix_auth_error(exc: BaseException) -> bool:
    """Return True only for genuine auth failures that must stop the sync loop.

    A transient homeserver outage surfaces as a 5xx whose body may be an HTML
    error page (Umbrel's app-proxy returns one). Naive substring checks like
    ``"403" in str(exc)`` false-positive on digits embedded in that HTML (an SVG
    path coordinate such as ``1403.2`` contains ``403``) or in the ``since`` token
    echoed by a timeout message, which stopped the sync loop permanently on a
    passing blip. mautrix raises ``MatrixRequestError`` with ``errcode`` and
    ``http_status`` for every non-2xx, so classify on those alone; anything
    without a structured auth signal (timeouts, dropped connections, 5xx) is
    retried. Deliberately not ``.status``/``.status_code``/``.code``: those
    belong to unrelated exception shapes (aiohttp responses, OS errno) and can
    misclassify on a coincidental integer.
    """
    errcode = getattr(exc, "errcode", None)
    if isinstance(errcode, str) and errcode.strip():
        return errcode.strip().lower() in _MATRIX_PERMANENT_ERRCODES
    # No errcode: not a homeserver answer. A proxy 403 is retried, a bare 401 is an auth refusal.
    return getattr(exc, "http_status", None) == 401


# Matrix errcodes that mean "the E2EE/session state is wrong" — a key-share
# retry can fix those. Everything else (a proxy 403, a timeout, 5xx, a dropped
# connection) is a transport fault that sharing keys cannot fix.
_MATRIX_ENCRYPTION_ERRCODES = frozenset({
    "m_unknown",
    "m_unrecognized",
})


def _is_retryable_encryption_failure(exc: BaseException) -> bool:
    """True only when a key-share retry can plausibly fix this send failure.

    The E2EE retry branch used to catch EVERY exception, so a transport failure
    (the Agent Vault proxy answering 403, a timeout) was retried through
    ``share_keys()`` and the retry raised a DIFFERENT error — "Timeout context
    manager should be used inside a task" — which then became the delivery
    record and hid the real cause (2026-12-15, Ray's 11:34Z board report). A
    retry that raises a different error is a second fault, not the same one, so
    only an encryption/session failure earns the retry.
    """
    errcode = getattr(exc, "errcode", None)
    if isinstance(errcode, str) and errcode.strip():
        return errcode.strip().lower() in _MATRIX_ENCRYPTION_ERRCODES
    text = str(exc).lower()
    return any(marker in text for marker in (
        "olm", "megolm", "encryption", "device key", "device_key", "key share",
        "unknown device", "session not found", "no olm session",
    ))

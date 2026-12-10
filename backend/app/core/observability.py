"""
Error reporting.

The API now has an endpoint whose whole purpose is to be called by somebody
else's code. A 500 there is different from a 500 on a page — nobody is looking
at it, and the first sign of trouble would be a licensee mentioning it. This
closes that gap and nothing more: errors, not tracing, not profiling.

Scrubbing is the part that needed care. Sentry's default capture includes the
request, and this project has already published a live credential once because
MarketAux passes its key as a query parameter. Every event is put through the
same redaction the public API response uses, and `send_default_pii` stays off,
so what leaves the process is an error rather than an error and a key.

No DSN means no initialisation at all. Local runs and the test suite must never
report anywhere, and the way to guarantee that is for the SDK not to start.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from app.core.config import get_settings
from app.core.redaction import redact

logger = logging.getLogger(__name__)

# What `init_sentry` actually did, so /health can report it. A DSN being set
# and the SDK having started are different facts, and the gap between them —
# a malformed DSN, a missing package — is exactly the case where you would
# otherwise believe you had error reporting and not have it.
_started = False

# Errors are the point. Tracing on every request would spend the free tier on
# performance data nobody is reading yet; turn it up when there is a reason.
DEFAULT_TRACES_SAMPLE_RATE = 0.0

# Noise that says nothing about our code. A client disconnecting mid-response
# is the internet, not a bug, and rate-limit rejections are the limiter working.
IGNORED_ERRORS = (
    "ClientDisconnect",
    "ConnectionResetError",
)

# Third-party loggers whose ERROR lines are not our errors.
#
# Sentry turns any logging.error() in the process into an issue, so a library
# that complains loudly about a condition we already handle will fill the feed
# with things nobody can act on — and a feed nobody reads is worse than none.
#
# yfinance is the observed case. It logs "$GOOGL: possibly delisted; no price
# data found" at ERROR for any empty download, including the transient ones it
# then recovers from. The request that produced that line returned 200 with all
# four signals on it.
#
# Nothing is lost by dropping these, because a real Yahoo outage is caught by
# instruments that actually measure it: /health reports what each source did
# rather than what is configured, and the scan refuses to publish at all when
# fewer than half the tickers return data.
NOISY_LOGGERS = ("yfinance",)

# Loggers that must not run at INFO, and the reason is not noise.
#
# httpx logs every outbound request at INFO as its full URL, and MarketAux
# takes its key as a query parameter — so each call wrote the live API token
# into the container log in plaintext, where it sat in Railway's log viewer
# for anyone with project access to read.
#
# redaction.py already strips `api_token=` from text, but it is applied to
# exception details, and this path raises nothing: it is httpx's own
# successful-request line. Sentry's ignore_logger does not help either, since
# that governs what Sentry captures, not what is printed to stdout. The level
# is the only thing that stops it.
#
# WARNING keeps the failures worth seeing — connection errors and retries are
# logged above INFO — while dropping the one-line-per-request stream that
# carried the credential.
SECRET_LEAKING_LOGGERS = ("httpx", "httpcore")


def silence_secret_leaking_loggers() -> None:
    """Raise loggers that would otherwise print credentials to WARNING."""
    for name in SECRET_LEAKING_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


def _scrub(value: Any) -> Any:
    """Walk an event and redact every string in it."""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {key: _scrub(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_scrub(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_scrub(item) for item in value)
    return value


def before_send(event: dict[str, Any], hint: dict[str, Any]) -> Optional[dict[str, Any]]:
    """
    Last gate before an event leaves the process.

    Scrubs the whole event rather than the fields that seem likely to carry a
    secret. A credential turns up wherever the string that held it went — a
    breadcrumb, a local variable in a frame, the exception message — and
    guessing which of those matters is how the first leak happened.
    """
    for values in (event.get("exception", {}).get("values") or []):
        if values.get("type") in IGNORED_ERRORS:
            return None

    try:
        return _scrub(event)
    except Exception:  # noqa: BLE001
        # A scrubber that throws must drop the event, never pass it through
        # unscrubbed. Losing one report is cheaper than publishing a key.
        logger.warning("Could not scrub an error report; dropping it.")
        return None


def init_sentry() -> bool:
    """
    Start error reporting, if it is configured. Returns whether it did.

    Never raises. Observability failing to start is not a reason for the API
    not to.
    """
    global _started

    settings = get_settings()
    dsn = (settings.SENTRY_DSN or "").strip()
    if not dsn:
        logger.info("SENTRY_DSN is not set; error reporting is off.")
        return False

    try:
        import sentry_sdk
        from sentry_sdk.integrations.fastapi import FastApiIntegration
        from sentry_sdk.integrations.logging import ignore_logger
        from sentry_sdk.integrations.starlette import StarletteIntegration
    except ImportError:
        logger.warning("SENTRY_DSN is set but sentry-sdk is not installed.")
        return False

    try:
        sentry_sdk.init(
            dsn=dsn,
            environment=settings.SENTRY_ENVIRONMENT,
            release=settings.VERSION,
            traces_sample_rate=settings.SENTRY_TRACES_SAMPLE_RATE,
            # Off deliberately. We do not want IP addresses or headers, and the
            # rate limiter already keys on a client address we do not store.
            send_default_pii=False,
            max_request_body_size="never",
            before_send=before_send,
            integrations=[
                StarletteIntegration(failed_request_status_codes={500, 502, 503, 504}),
                FastApiIntegration(failed_request_status_codes={500, 502, 503, 504}),
            ],
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not start error reporting: %s", exc)
        return False

    for name in NOISY_LOGGERS:
        ignore_logger(name)

    _started = True
    logger.info(
        "Error reporting on (%s), ignoring %s", settings.SENTRY_ENVIRONMENT,
        ", ".join(NOISY_LOGGERS),
    )
    return True


def describe() -> dict[str, Any]:
    """What /health says about error reporting."""
    settings = get_settings()
    return {
        "configured": bool((settings.SENTRY_DSN or "").strip()),
        "started": _started,
        "environment": settings.SENTRY_ENVIRONMENT if _started else None,
    }

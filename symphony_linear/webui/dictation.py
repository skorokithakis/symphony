"""Minting a short-lived Soniox key for the browser's dictation.

The long-lived Soniox key never leaves the daemon: each recording asks for a
single-use temporary key, and the browser opens the transcription WebSocket
with that key.  Both the browser's ``POST /api/soniox-key`` and the agent API's
``POST /api/v1/dictation-keys`` mint through :func:`mint_temporary_key`, so the
request shape, the timeout and the key handling exist once and the two front
ends cannot drift apart.

A key belongs to one project region and works only on that region's hosts, so
the host is derived from the configured region in :mod:`symphony_linear.soniox`,
exactly like the speech request.  The region is passed in rather than read from
a config model here, which keeps this module free of the configuration layer.

The key is never logged and never included in an exception message.  The
upstream message is relayed because the caller shows it, but the long-lived key
is redacted from it first.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import httpx

from symphony_linear.soniox import temporary_key_url, transcription_websocket_url

logger = logging.getLogger(__name__)

#: The transcription model the browser's dictation sends as the first WebSocket
#: message.  ``static/dictation.js`` keeps its own literal because that file is
#: served as-is; the two must change together.  The value is repeated in the
#: agent API's answer so a client that builds its own dictation knows which
#: model to ask for.
TRANSCRIPTION_MODEL = "stt-rt-v6"

#: How long the minted key can be used.  It only has to survive one WebSocket
#: handshake, and the browser asks for it after the microphone is live.
TEMP_KEY_EXPIRES_IN_SECONDS = 60

#: The temporary-key request is a small REST call; a connection that hangs must
#: not hold a handler thread for the socket read timeout.
_TIMEOUT_SECONDS = 10.0


@dataclass(frozen=True)
class TemporaryKey:
    """One minted key and the WebSocket URL of its own region."""

    api_key: str
    websocket_url: str


class DictationError(Exception):
    """A temporary key could not be minted.

    The message is safe to show to the caller: Soniox's own message with the
    long-lived key redacted, or one short fallback.
    """


def _error_message(response: httpx.Response) -> str:
    """Return Soniox's own message for a refused key request.

    REST errors carry ``message``; the fallback is the status, because a
    proxy's HTML error page has nothing a page could show.
    """
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        message = payload.get("message")
        if isinstance(message, str) and message:
            return message
    return f"Soniox returned HTTP {response.status_code}."


def mint_temporary_key(*, api_key: str, region: str) -> TemporaryKey:
    """Mint one temporary key for *region*.

    Raises :class:`DictationError` on a transport failure, a refused request or
    a response without a key.  The answer also carries the region's WebSocket
    URL, because the caller must not hold a host of its own: the key, the socket
    and the CSP origin all have to name the same region.
    """
    body = {
        "usage_type": "transcribe_websocket",
        "expires_in_seconds": TEMP_KEY_EXPIRES_IN_SECONDS,
        "single_use": True,
    }
    headers = {"Authorization": f"Bearer {api_key}"}
    try:
        response = httpx.post(
            temporary_key_url(region),
            headers=headers,
            json=body,
            timeout=_TIMEOUT_SECONDS,
        )
    except httpx.HTTPError as exc:
        # The exception type only: a transport error's message can echo the
        # request, and the key must never reach a log.
        logger.warning("Soniox temporary key request failed: %s", type(exc).__name__)
        raise DictationError("Could not reach Soniox. Try again.") from None

    if not response.is_success:
        logger.warning(
            "Soniox temporary key request returned HTTP %s", response.status_code
        )
        # A gateway error rather than Soniox's own 4xx status: mirroring a 401
        # would make the browser prompt for Basic credentials again.  The
        # upstream message is relayed, but a proxy that echoes the request must
        # not turn it into a way to read the long-lived key back.
        message = _error_message(response).replace(api_key, "[redacted]")
        raise DictationError(message)

    try:
        payload = response.json()
    except ValueError:
        payload = None
    temporary = payload.get("api_key") if isinstance(payload, dict) else None
    if not isinstance(temporary, str) or not temporary:
        logger.warning("Soniox temporary key response was not in the expected shape")
        raise DictationError("Soniox returned no temporary key.")
    # A temporary key must never be the long-lived one.  Treating an echo as a
    # bad answer keeps the long-lived key out of a response the caller is told
    # to use, and out of a WebSocket subprotocol, even if a proxy or a changed
    # upstream ever returns the request's own key.  The comparison strips both
    # sides because a header value is trimmed in transit, so a configured key
    # with stray whitespace would echo back without it.
    if temporary.strip() == api_key.strip():
        logger.warning("Soniox temporary key response repeated the configured key")
        raise DictationError("Soniox returned no temporary key.")
    return TemporaryKey(
        api_key=temporary,
        websocket_url=transcription_websocket_url(region),
    )

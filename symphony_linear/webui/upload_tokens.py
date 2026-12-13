"""One-time upload URLs for the agent API.

A caller that should not put the bearer token in a shell command, and must
not carry the file's bytes through an LLM's context, asks the API for a URL
instead: ``POST /api/v1/tickets/{id}/upload-urls`` mints one, and the caller
runs the returned ``curl`` command.  The URL's path segment is the credential,
so it needs no bearer token and the API token never appears in a command line.

The store is in memory only.  A token is a short-lived capability, and a
restart dropping every token costs one re-mint, while persisting them would
put live credentials in the workspace database.  Tokens are stored by their
sha256, so a heap dump or a stray ``repr`` of the store says nothing about the
tokens a caller holds; the digest is also why lookup is one dictionary hit.

The 10-minute lifetime and the 100-record cap bound what an unbounded mint
loop can leave behind, not what a legitimate caller needs: a ``curl`` command
runs within seconds of being minted.
"""

from __future__ import annotations

import hashlib
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

#: How long a minted URL works.  Long enough to paste a command into a shell
#: and run it, short enough that a URL left in a transcript ages out.
UPLOAD_TOKEN_TTL_SECONDS = 10 * 60

#: How many unused URLs may exist at once.  The oldest is dropped first, so a
#: caller that mints in a loop cannot grow the store without bound.
MAX_OUTSTANDING_UPLOAD_TOKENS = 100


@dataclass(frozen=True)
class MintedUploadToken:
    """One token to hand back to the caller, and when it stops working."""

    token: str
    expires_at: datetime


@dataclass(frozen=True)
class UploadTarget:
    """Where a consumed token says the body goes."""

    ticket_id: str
    name: str


@dataclass(frozen=True)
class _Record:
    target: UploadTarget
    deadline: float


class UploadTokenStore:
    """Thread-safe, single-use, in-memory map from a token to an upload target.

    The web server mints from its request threads and consumes from another,
    so every access to the map happens under one lock.
    """

    def __init__(
        self,
        *,
        ttl_seconds: float = UPLOAD_TOKEN_TTL_SECONDS,
        max_outstanding: int = MAX_OUTSTANDING_UPLOAD_TOKENS,
    ) -> None:
        self._ttl_seconds = ttl_seconds
        self._max_outstanding = max_outstanding
        self._lock = threading.Lock()
        self._records: dict[str, _Record] = {}

    def mint(self, ticket_id: str, name: str) -> MintedUploadToken:
        """Create one token for *ticket_id*/*name* and return it with its expiry."""
        token = secrets.token_urlsafe(32)
        deadline = time.monotonic() + self._ttl_seconds
        with self._lock:
            # Pruning here is what keeps the cap meaningful: an expired record
            # would otherwise keep its place in the insertion order and evict
            # a live one first.
            self._prune(time.monotonic())
            self._records[_digest(token)] = _Record(
                target=UploadTarget(ticket_id=ticket_id, name=name),
                deadline=deadline,
            )
            while len(self._records) > self._max_outstanding:
                self._records.pop(next(iter(self._records)))
        return MintedUploadToken(
            token=token,
            # The response's timestamp is wall-clock, while the deadline above
            # is monotonic: a clock step must not extend or shorten a token.
            expires_at=datetime.now(timezone.utc)
            + timedelta(seconds=self._ttl_seconds),
        )

    def consume(self, token: str) -> UploadTarget | None:
        """Spend *token* and return its target, or None if it is not usable.

        The record is removed before the caller streams anything, so a failed
        upload burns the URL: a token that could be retried would be worth
        stealing from a log or a transcript.
        """
        with self._lock:
            self._prune(time.monotonic())
            record = self._records.pop(_digest(token), None)
        return None if record is None else record.target

    def _prune(self, now: float) -> None:
        for digest in [
            key for key, record in self._records.items() if record.deadline <= now
        ]:
            del self._records[digest]


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()

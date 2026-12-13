"""Tests for the one-time upload token store.

The store is the security boundary for a URL that works without the bearer
token, so the rules worth a test are the ones an HTTP test cannot reach: the
expiry deadline and the cap on outstanding records.  The route's own behaviour
is covered in ``tests/test_webui_agent_api.py``.
"""

from __future__ import annotations

from symphony_linear.webui.upload_tokens import UploadTarget, UploadTokenStore


def test_a_token_works_once_and_then_is_refused() -> None:
    store = UploadTokenStore()
    minted = store.mint("SYM-1", "spec.pdf")

    assert store.consume(minted.token) == UploadTarget("SYM-1", "spec.pdf")
    assert store.consume(minted.token) is None


def test_an_expired_token_is_refused() -> None:
    # A zero lifetime makes the record's deadline the instant it was minted, so
    # the next consume is already past it; a sleep would test the same branch.
    store = UploadTokenStore(ttl_seconds=0)
    minted = store.mint("SYM-1", "spec.pdf")

    assert store.consume(minted.token) is None


def test_the_oldest_record_is_dropped_past_the_cap() -> None:
    store = UploadTokenStore(max_outstanding=2)
    first = store.mint("SYM-1", "a.txt")
    second = store.mint("SYM-2", "b.txt")
    third = store.mint("SYM-3", "c.txt")

    assert store.consume(first.token) is None
    assert store.consume(second.token) == UploadTarget("SYM-2", "b.txt")
    assert store.consume(third.token) == UploadTarget("SYM-3", "c.txt")

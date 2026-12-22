#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "playwright",
#   "symphony-agent",
# ]
#
# [tool.uv.sources]
# symphony-agent = { path = "..", editable = true }
# ///
"""Capture the project's web UI screenshots with fake data.

The script builds a throwaway workspace in a temporary directory, seeds it
with tickets, comments, repositories and daemon state, and serves it with the
real :class:`WebUIServer`.  It never builds an Orchestrator: a fake In Progress
ticket must not be able to start a clone or an agent turn.  The store is seeded
through the normal tracker methods, so bot comments get their real footer.
The live steps are seeded into a :class:`TurnActivity` directly, which is the
same in-memory record the orchestrator writes while a turn runs.

Fifteen PNGs land in ``docs/images/``: the ticket list (desktop and phone), a
ticket (desktop and phone), the ticket editor, a ticket whose text and agent
reply both carry a screenshot, a ticket with notes on two passages of the
agent's reply, a page showing a running turn's steps, two phone frames of voice
mode, four phone frames of one ticket updating live, and a phone's queued reply.  Everything else is
deleted with the temporary workspace.

The notes ticket is seeded after every other capture, unlike the rest of the
fake history, because its reply is the only one carrying note cards: a list or
voice capture taken later would show a ticket the older images never had.

The four phone frames are a flipbook: the demo ticket's page is rendered at
the same viewport in every frame, with the step list growing from frame to
frame and the last frame showing the finished reply.  That is why the demo
ticket is seeded only after the other captures (so it never reaches the list
or the ticket shots), why its Details panel is collapsed (the whole page,
static parts included, has to fit one phone screen), and why the steps are
recorded into one TurnActivity between captures.

The images shot is the one ticket that shows attachments: its text carries a
screenshot of a brand-new account's empty dashboard and its agent reply carries
one of the same dashboard with an onboarding checklist.  Both are drawn by the
script as a throwaway HTML page, so the repository needs no image fixture files;
the browser therefore starts before the store is seeded, because the ticket's
upload and its reply outbox are written from those PNGs.

The capture needs Google Chrome installed because it launches Playwright with
``channel="chrome"``, which is deliberate: Playwright then never downloads a
browser.

Run it from the repository root:

    ./misc/screenshots.py
"""

from __future__ import annotations

import json
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

from playwright.sync_api import Browser, Page, sync_playwright

from symphony_linear.config import AppConfig
from symphony_linear.db import WorkspaceDatabase, database_path
from symphony_linear.linear import Comment
from symphony_linear.local_tracker import (
    STATE_DONE,
    STATE_DRAFT,
    STATE_IN_PROGRESS,
    STATE_NEEDS_INPUT,
    STATE_QA,
    TARGET_DESCRIPTION,
    LocalTicketStore,
    LocalTracker,
    ReplyNote,
    ReplyNotes,
)
from symphony_linear.state import StateManager, TicketState, TicketStatus, load_state
from symphony_linear.tracker import ReplyFiles, ReplyMetadata
from symphony_linear.turn_activity import AgentStep, TurnActivity
from symphony_linear.webpush import WebPushStore
from symphony_linear.webui.server import WebUIServer

_REPO_ROOT = Path(__file__).resolve().parent.parent
_IMAGES = _REPO_ROOT / "docs" / "images"

#: Fake credentials for the throwaway server.  They never leave this process.
_USERNAME = "demo"
_PASSWORD = "demo-symphony"

#: The ticket page under the camera.
_TICKET_ID = "SYM-12"

#: The QA ticket whose text and agent reply both carry an image.
_IMAGES_TICKET_ID = "SYM-11"

#: The sandbox path the agent writes reply attachments to.  Only the prefix
#: matters here, because ``post_comment`` rewrites links that start with it to
#: the stored ``/files/`` URL, exactly as it does for a real turn.
_OUTBOX_LINK_PREFIX = "/tmp/symphony-outbox"

#: The fake dashboard is a stand-alone page, drawn at this size and rendered at
#: the same two-times scale as every other shot.  It is wide and short on
#: purpose: both copies are full-width previews in one 800 px frame, beside the
#: ticket text and the reply's first paragraph.
_DASHBOARD_WIDTH = 720
_DASHBOARD_HEIGHT = 200

_SHOP_API = "git@github.com:acme/shop-api.git"
_STOREFRONT = "git@github.com:acme/storefront.git"
_DOCS = "git@github.com:acme/docs.git"

#: The model aliases the ticket page's Details panel and composer select show.
_MODELS: dict[str, str] = {
    "Strong": "anthropic/claude-opus-4-6",
    "Fast": "anthropic/claude-haiku-4-5",
}


@dataclass(frozen=True)
class _Timeline:
    """How old one ticket's timestamps should look, in the fake store.

    The store's public API stamps every write with the current time, which
    would collapse the whole fake history into one second.  These offsets are
    applied to the written JSON files afterwards, so the thread and the home
    list read like an installation that has been used for a few days.
    """

    created: timedelta
    state_changed: timedelta
    updated: timedelta
    comments: tuple[timedelta, ...] = ()


def _minutes(value: float) -> timedelta:
    return timedelta(minutes=value)


def _hours(value: float) -> timedelta:
    return timedelta(hours=value)


def _days(value: float) -> timedelta:
    return timedelta(days=value)


#: The fake history, keyed by the ticket id the counter allocates.  Ids run
#: from 8 to 18 with no gaps: the four Done tickets fill the holes and give
#: the archive some depth.
_TIMELINES: dict[str, _Timeline] = {
    "SYM-8": _Timeline(_days(20), _days(3), _days(3)),
    "SYM-9": _Timeline(_days(3), _hours(5), _hours(5), (_hours(5),)),
    "SYM-10": _Timeline(_days(16), _days(2), _days(2)),
    "SYM-11": _Timeline(_days(2), _minutes(40), _minutes(40), (_hours(3),)),
    "SYM-12": _Timeline(
        _hours(3),
        _minutes(12),
        _minutes(12),
        (_minutes(170), _minutes(70), _minutes(12)),
    ),
    "SYM-13": _Timeline(_days(12), _days(9), _days(9)),
    "SYM-14": _Timeline(_hours(26), _minutes(38), _minutes(38), (_minutes(38),)),
    "SYM-15": _Timeline(_hours(6), _minutes(4), _minutes(4), (_hours(3),)),
    "SYM-16": _Timeline(_days(3), _minutes(21), _minutes(21), (_hours(2),)),
    "SYM-17": _Timeline(_minutes(32), _minutes(32), _minutes(32)),
    "SYM-18": _Timeline(_days(22), _days(14), _days(14)),
}


# ---------------------------------------------------------------------------
# The fake dashboard behind the images ticket
# ---------------------------------------------------------------------------

#: Deliberately not Symphony's palette or layout: the screenshots have to show
#: that any picture works in a ticket, and a second copy of the web UI's own
#: look would read as a rendering mistake rather than as a customer's app.
_DASHBOARD_HEAD = """\
<!doctype html>
<html lang="en"><head><meta charset="utf-8"><style>
*{box-sizing:border-box}
html,body{margin:0;height:100%}
body{overflow:hidden;background:#f6f7f9;color:#1e2533;
     font:400 13px/1.4 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif}
.top{display:flex;align-items:center;gap:18px;height:40px;padding:0 16px;
     background:#fff;border-bottom:1px solid #e6e8ec}
.brand{display:flex;align-items:center;gap:7px;font-size:14px;font-weight:700;letter-spacing:-.01em}
.logo{display:grid;place-items:center;width:20px;height:20px;border-radius:5px;
      background:#4f46e5;color:#fff;font-size:11px;font-weight:800}
nav{display:flex;gap:14px;font-size:13px;color:#687083;font-weight:500}
nav .on{color:#1e2533;font-weight:600}
.right{margin-left:auto;display:flex;align-items:center;gap:10px;color:#687083}
.range{padding:3px 7px;background:#fff;border:1px solid #e6e8ec;border-radius:6px;font-size:12px}
.avatar{display:grid;place-items:center;width:24px;height:24px;border-radius:50%;
        background:#fde68a;color:#92400e;font-size:10px;font-weight:700}
main{padding:10px 16px}
.head{display:flex;align-items:baseline;justify-content:space-between;height:22px;margin-bottom:8px}
h1{margin:0;font-size:16px;font-weight:700;letter-spacing:-.015em}
.sub{margin:0;font-size:12px;color:#687083}
.grid{display:grid;grid-template-columns:150px 130px minmax(0,1fr);gap:10px;height:110px}
.card{min-width:0;overflow:hidden;padding:8px 10px;background:#fff;
      border:1px solid #e6e8ec;border-radius:8px}
.card.stat{position:relative;padding-bottom:20px}
.label{font-size:10px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;color:#8a92a6}
.value{margin-top:1px;font-size:20px;font-weight:700;letter-spacing:-.02em}
.foot{margin-top:2px;font-size:11px;color:#8a92a6}
.spark{position:absolute;left:10px;right:10px;bottom:7px;
       display:flex;align-items:flex-end;gap:3px;height:16px}
.spark i{flex:1;border-radius:2px 2px 0 0;background:#e0e4ff}
.spark i:nth-child(1){height:35%}.spark i:nth-child(2){height:55%}
.spark i:nth-child(3){height:40%}.spark i:nth-child(4){height:70%}
.spark i:nth-child(5){height:50%}.spark i:nth-child(6){height:80%}
.empty{display:flex;flex-direction:column;align-items:center;justify-content:center;
       gap:3px;border-style:dashed;background:#fbfbfd;color:#687083;text-align:center}
.empty-t{font-size:13px;font-weight:600;color:#3d4557}
.empty-s{font-size:11px}
.empty-btn{margin-top:4px;padding:3px 8px;border:1px solid #cfd4de;border-radius:6px;
           background:#fff;color:#4f46e5;font-size:11px;font-weight:600}
.check{display:flex;flex-direction:column}
.check-h{display:flex;align-items:baseline;justify-content:space-between}
.check-t{font-size:14px;font-weight:700}
.check-n{font-size:11px;color:#8a92a6}
.steps{display:grid;grid-template-columns:1fr 1fr;gap:5px 12px;margin-top:6px}
.step{display:flex;align-items:center;gap:6px;min-width:0;font-size:12px;color:#3d4557}
.dot{flex:none;display:grid;place-items:center;width:14px;height:14px;
     border:1.5px solid #cfd4de;border-radius:50%;color:#fff;font-size:10px;line-height:1}
.step.done .dot{background:#059669;border-color:#059669}
.step.done .lbl{color:#8a92a6;text-decoration:line-through}
.lbl{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.check-bar{margin-top:auto;height:5px;border-radius:3px;background:#eef0f4;overflow:hidden}
.check-bar i{display:block;height:100%;border-radius:3px;background:#059669}
</style></head><body>"""

_DASHBOARD_TAIL = """\
</body></html>"""

_DASHBOARD_TOP = """\
<header class="top">
  <span class="brand"><span class="logo">S</span>Storefront</span>
  <nav><span class="on">Overview</span><span>Orders</span><span>Products</span><span>Customers</span></nav>
  <span class="right"><span class="range">Last 30 days</span><span class="avatar">AM</span></span>
</header>
<main>
  <div class="head"><h1>Overview</h1><p class="sub">Monday, 14 April</p></div>
  <div class="grid">
"""

_DASHBOARD_STATS = """\
    <section class="card stat">
      <span class="label">Revenue</span>
      <div class="value">£0.00</div>
      <div class="foot">No sales yet</div>
      <div class="spark"><i></i><i></i><i></i><i></i><i></i><i></i></div>
    </section>
    <section class="card stat">
      <span class="label">Orders</span>
      <div class="value">0</div>
      <div class="foot">Last 30 days</div>
    </section>
"""

_DASHBOARD_EMPTY_CARD = """\
    <section class="card empty">
      <span class="empty-t">No orders yet</span>
      <span class="empty-s">New orders will appear here.</span>
      <span class="empty-btn">Add your first product</span>
    </section>
"""

#: The four steps the onboarding ticket added, in the order its reply names
#: them.  One is complete so the progress count is not a wall of empty circles.
_DASHBOARD_STEPS: tuple[tuple[str, bool], ...] = (
    ("Create your first product", True),
    ("Connect a payment method", False),
    ("Choose a theme", False),
    ("Invite a teammate", False),
)


def _dashboard_checklist_card() -> str:
    done = sum(1 for _label, complete in _DASHBOARD_STEPS if complete)
    total = len(_DASHBOARD_STEPS)
    steps = "\n".join(
        f'      <div class="step{" done" if complete else ""}">'
        f'<span class="dot">{"✓" if complete else ""}</span>'
        f'<span class="lbl">{label}</span></div>'
        for label, complete in _DASHBOARD_STEPS
    )
    return f"""\
    <section class="card check">
      <div class="check-h"><span class="check-t">Get started</span><span class="check-n">{done} of {total}</span></div>
      <div class="steps">
{steps}
      </div>
      <div class="check-bar"><i style="width:{done * 100 // total}%"></i></div>
    </section>
"""


def _dashboard_html(*, checklist: bool) -> str:
    card = _dashboard_checklist_card() if checklist else _DASHBOARD_EMPTY_CARD
    return (
        _DASHBOARD_HEAD
        + _DASHBOARD_TOP
        + _DASHBOARD_STATS
        + card
        + "  </div>\n</main>\n"
        + _DASHBOARD_TAIL
    )


def _render_dashboard(browser: Browser, path: Path, *, checklist: bool) -> None:
    """Draw the fake dashboard into *path* with the capture's Chrome."""
    context = browser.new_context(
        viewport={"width": _DASHBOARD_WIDTH, "height": _DASHBOARD_HEIGHT},
        device_scale_factor=2,
        color_scheme="light",
    )
    try:
        page = context.new_page()
        page.set_content(_dashboard_html(checklist=checklist), wait_until="load")
        page.screenshot(path=str(path), type="png", animations="disabled")
    finally:
        context.close()


# ---------------------------------------------------------------------------
# Fake data
# ---------------------------------------------------------------------------

_RATE_LIMIT_DESCRIPTION = """\
Credential-stuffing attempts against `POST /login` have climbed sharply over \
the last week. The endpoint currently accepts unlimited attempts, so one \
address can try passwords as fast as it can open connections.

Please add a limit of five attempts per minute for each client address, with \
a clear 429 response when the limit is exceeded. Keep it in the application \
rather than nginx: the API runs behind the load balancer, so the proxy sees \
the balancer's address and cannot tell clients apart."""

_RATE_LIMIT_REPLY = """\
I added per-address rate limiting to `POST /login` in \
`shop_api/auth/limits.py`, using the Redis client the session code already \
opens.

**What I changed**

- `shop_api/auth/limits.py`: a `SlidingWindowLimiter` keyed by client address.
- `shop_api/auth/routes.py`: the login view checks the limiter before it \
verifies the password.
- `tests/test_limits.py`: tests for the limit, the window reset and the \
headers.

```python
limiter = SlidingWindowLimiter(redis, limit=5, window_seconds=60)
if not limiter.allow(request.remote_addr):
    return too_many_requests(retry_after=limiter.retry_after(request.remote_addr))
```

1. Should a blocked login return 429 with a `Retry-After` header, or should \
it lock the account for a cooling-off period?
2. Should the same limit apply to password reset requests, or does that need \
a different budget?"""

_RATE_LIMIT_ANSWER = """\
Return 429 with a Retry-After header. Make the limit configurable."""

_RATE_LIMIT_FOLLOW_UP = """\
## Rate limit

Done. The limit now comes from `SHOP_LOGIN_RATE_LIMIT` (default 5) and the \
window from `SHOP_LOGIN_RATE_WINDOW_SECONDS` (default 60); both are documented \
in `.env.example`.

- `shop_api/auth/limits.py`: reads the settings from the config object rather \
than module constants.
- `tests/test_limits.py`: added tests for a custom limit and window.

The response now carries the header:

```python
# Refuse before reading the password.
retry = limiter.retry_after(address)
if retry > 0:
    # Retry-After says when to retry.
    return retry_later(retry)
```

All 14 tests pass.

## Lockout

> [!QUESTION] Should repeated blocks lock the account anyway?
> - No, keep returning 429. (recommended)
> - Yes, lock it after three blocks.

## Password reset

> [!QUESTION] Should the same limit cover the password reset endpoint?
> - No, a separate budget. (recommended)
> - Yes, the same budget."""

#: The images ticket's agent reply.  The image link uses the outbox prefix the
#: daemon rewrites, because the picture is posted the way a real turn posts its
#: attachments, thumbnail row and all.
_ONBOARDING_REPLY = f"""\
The checklist is on the dashboard and remembers a dismissed state per account.

![The dashboard with the onboarding checklist]({_OUTBOX_LINK_PREFIX}/dashboard-checklist.png)

- `dashboard/onboarding.py`: the four steps and their completion checks.
- `templates/dashboard.html`: the checklist panel.

All 9 tests pass. The "Invite a teammate" step still needs a real email \
address to complete, so I left it as a follow-up."""

_SUMMARY_RATE_LIMIT = (
    "Added a limit of 5 attempts per minute per address, with tests. Asks if a "
    "blocked login returns 429 or locks the account."
)
_SUMMARY_ROUNDING = (
    "Found and fixed the rounding order in the discount code. Wants you to "
    "confirm the expected total for the example order."
)
_SUMMARY_WEBP = (
    "Converted 212 images and updated the templates. Asks if the old JPEG "
    "files can be deleted."
)

#: The live-demo ticket behind the phone flipbook and the steps shot.  It is
#: seeded only after the other captures, so its short thread never reaches the
#: list or the ticket screenshots.  The description and the reply are kept
#: short on purpose: the whole page (header, title, ticket text, steps or
#: reply, composer) has to fit one 390x844 screen, or the flipbook's static
#: parts would move between frames.  There is deliberately no workspace
#: notice: it costs a thread gap and a line, and the suggested demo content
#: does not have one.
_DEMO_TITLE = "Add a health check endpoint"
#: The identifier the demo ticket must get.  The project page's hero banner
#: names it in text (the phone frames themselves hide it behind the collapsed
#: Details panel), so a seed change that shifts the counter must fail loudly
#: here instead of shipping a banner that names a ticket the frames do not show.
_DEMO_TICKET_ID = "SYM-19"
_DEMO_DESCRIPTION = "Add `/healthz` to the API."
_DEMO_REPLY = """\
Added `GET /healthz` and a test. It answers 503 when the database is \
unreachable.

> [!QUESTION] Should the endpoint also check Redis?
> - Database only. (recommended)
> - Yes, check Redis too."""

_QUEUED_REPLY = "Database only is fine. Please document the endpoint too."

#: The running turn's steps.  Slices of this list are recorded between phone
#: captures: after the page's tool-run collapse, the first two show two lines,
#: the first four show four (the edit survives on its own), and all six show
#: five (the edit is followed by the test run, so it drops).  That is what
#: makes the list visibly grow from frame to frame.
_DEMO_STEPS: tuple[AgentStep, ...] = (
    AgentStep(kind="text", text="Looking at how the routes are registered."),
    AgentStep(kind="tool", text="shop_api/routes.py", tool="read"),
    AgentStep(kind="text", text="Adding the endpoint and a test."),
    AgentStep(kind="tool", text="shop_api/health.py", tool="edit"),
    AgentStep(kind="tool", text="pytest tests/test_health.py", tool="bash"),
    AgentStep(kind="text", text="The health check passes against a stubbed database."),
)

#: The ticket behind the reply-notes shot.  It is seeded last, so its notes
#: appear in no other image, and its reply is deliberately short prose with no
#: headings: the whole reply, both note cards and the composer line have to fit
#: one 1280x800 frame, and a section heading would fold the passages away.
_NOTES_TITLE = "Gift card balance is not restored when an order is cancelled"
_NOTES_DESCRIPTION = (
    "Cancelling an order refunds the card payment but leaves the gift card "
    "spent. Support is correcting the balances by hand at the moment."
)
_NOTES_REPLY = """\
The cancellation path refunded the card payment but never put the gift card \
balance back. `checkout/refunds.py` now restores the gift card before it \
refunds the payment method, and the two cancellation tests check the balance \
afterwards.

I also stopped writing a zero-amount refund line when the gift card covers the \
whole order. That row was showing up on the customer's receipt as an empty \
charge.

The full checkout suite passes."""

#: The two notes on the reply above.  The quotes are the passages as the page
#: reads them back out of the rendered Markdown (inline code loses its
#: backticks), and each one is unique in the reply, so occurrence 0 is exact.
_NOTES = (
    (
        "note-refund-order",
        "checkout/refunds.py now restores the gift card before it refunds the "
        "payment method",
        "Worth a line here on why the order matters. The next person will tidy "
        "these into one call and undo it.",
    ),
    (
        "note-receipt-test",
        "That row was showing up on the customer's receipt as an empty charge.",
        "Do we have a test for the receipt row? That one will creep back otherwise.",
    ),
)

#: What the composer holds in the notes shot: a note-only Send is allowed, but
#: a half-written sentence above the notes line reads like the review it is.
_NOTES_DRAFT = "Two points above, otherwise this looks right to me."


def _started(
    store: LocalTicketStore,
    *,
    state: str,
    title: str,
    repo: str,
    description: str = "",
    model: str | None = None,
) -> str:
    """Create a started ticket in *state* and return its id."""
    ticket = store.create_started_draft(
        title=title,
        description=description,
        repo=repo,
        model=model,
    )
    if state != STATE_IN_PROGRESS:
        store.set_state(ticket.id, state)
    return ticket.id


def _final_kind(context_tokens: int | None, requested_model: str | None) -> str:
    """Compose the footer kind the daemon uses for a final reply.

    The seed keeps this in step with the orchestrator so the screenshots show
    the same footer text a real turn produces, while the structured fields
    below are what the page reads.
    """
    kind = (
        f"context: {context_tokens:,} tokens" if context_tokens is not None else "final"
    )
    if requested_model:
        kind += f" · model: {requested_model}"
    return kind


def _agent_reply(
    tracker: LocalTracker,
    ticket_id: str,
    body: str,
    *,
    context_tokens: int | None,
    requested_model: str | None = None,
    used_model: str | None = None,
    summary: str | None = None,
    reply_files: ReplyFiles | None = None,
) -> Comment:
    """Post an agent reply through the normal path, fields and footer included."""
    comment = tracker.post_comment(
        ticket_id,
        body,
        _final_kind(context_tokens, requested_model),
        reply_files=reply_files,
        reply_metadata=ReplyMetadata(
            context_tokens=context_tokens,
            requested_model=requested_model,
            used_model=used_model,
        ),
    )
    if summary is not None:
        tracker.store.set_comment_summary(ticket_id, comment.id, summary)
    return comment


def _notice(tracker: LocalTracker, ticket_id: str, body: str, *, kind: str) -> Comment:
    """Post a daemon notice, which has a kind but no reply fields."""
    return tracker.post_comment(ticket_id, body, kind)


def _seed(workspace: Path, *, dashboard_empty: Path, dashboard_checklist: Path) -> None:
    """Write the fake tickets, comments and repositories.

    The two dashboard PNGs must already exist: the images ticket's upload and
    its reply outbox are written from them here.
    """
    tickets_dir = workspace / "tickets"
    tickets_dir.mkdir(parents=True, exist_ok=True)
    # The store allocates ids from the durable counter, and the fake history
    # needs specific numbers so the seeded comments and the home list line up.
    # Seed the counter row before the store loads, rather than going through
    # the legacy JSON import the daemon runs only for an old workspace.
    database = WorkspaceDatabase(database_path(workspace))
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO local_counter (singleton, next_id) VALUES (1, 8)"
        )

    tracker = LocalTracker(workspace)
    store = tracker.store
    for url, name in (
        (_SHOP_API, "shop-api"),
        (_STOREFRONT, "storefront"),
        (_DOCS, "docs"),
    ):
        store.add_repo(url, name)

    _started(
        store,
        state=STATE_DONE,
        title="Add a health check endpoint",
        repo=_SHOP_API,
        description="A `/healthz` route for the load balancer.",
    )

    webp_id = _started(
        store,
        state=STATE_NEEDS_INPUT,
        title="Convert product images to WebP",
        repo=_STOREFRONT,
        description=(
            "The product gallery still ships the original 1.5 MB JPEGs. "
            "Convert them to WebP and use the new files in the templates."
        ),
    )
    comment = _agent_reply(
        tracker,
        webp_id,
        """\
Converted the 212 product images under `assets/products/` to WebP at quality \
82, keeping their dimensions. The gallery and product templates now point at \
the `.webp` files.

- `scripts/convert_images.py`: added a `--quality` flag and a dry-run mode.
- `templates/catalog/_gallery.html`: switched the image sources.
- `tests/test_catalog.py`: updated the fixture paths.

The average image is 38% smaller. Can I delete the old JPEG files, or do you \
want to keep them until the next release?""",
        context_tokens=18_220,
        used_model="anthropic/claude-sonnet-5",
        summary=_SUMMARY_WEBP,
    )
    store.set_seen_comment(webp_id, comment.id)

    _started(
        store,
        state=STATE_DONE,
        title="Set up the staging deploy pipeline",
        repo=_STOREFRONT,
        description="Deploy every merge to master to staging.",
    )

    onboarding = store.create_draft(
        title="Onboarding checklist on the dashboard",
        repo=_STOREFRONT,
        description=(
            "New accounts land on an empty dashboard and do not know where to "
            "start. Add a short checklist that disappears once each step is done."
        ),
    )
    # A description file can be written only while the ticket is a Draft, so
    # the upload comes before the move to QA.  It goes through the same
    # reserve, stream and register path as the browser's uploader, which is
    # what gives the preview its stored name and /files/ URL.
    upload = store.new_upload(
        onboarding.id, "dashboard-empty.png", target=TARGET_DESCRIPTION
    )
    upload.path.write_bytes(dashboard_empty.read_bytes())
    store.register_file(upload, upload.path.stat().st_size)
    store.set_state(onboarding.id, STATE_QA)

    # The reply's picture goes through the daemon's outbox path, so the link in
    # the body is rewritten to the stored file's URL and the comment carries
    # the real attachment record.
    outbox = workspace / "outbox"
    outbox.mkdir()
    (outbox / "dashboard-checklist.png").write_bytes(dashboard_checklist.read_bytes())
    _agent_reply(
        tracker,
        onboarding.id,
        _ONBOARDING_REPLY,
        context_tokens=16_905,
        used_model="anthropic/claude-sonnet-5",
        reply_files=ReplyFiles(host_dir=str(outbox), link_prefix=_OUTBOX_LINK_PREFIX),
    )

    rate_limit_id = _started(
        store,
        state=STATE_NEEDS_INPUT,
        title="Add rate limiting to the login endpoint",
        repo=_SHOP_API,
        description=_RATE_LIMIT_DESCRIPTION,
        model="Strong",
    )
    _agent_reply(
        tracker,
        rate_limit_id,
        _RATE_LIMIT_REPLY,
        context_tokens=24_816,
        requested_model="anthropic/claude-opus-4-6",
        used_model="anthropic/claude-opus-4-6",
    )
    answer = store.add_human_comment(rate_limit_id, _RATE_LIMIT_ANSWER)
    _agent_reply(
        tracker,
        rate_limit_id,
        _RATE_LIMIT_FOLLOW_UP,
        context_tokens=31_402,
        requested_model="anthropic/claude-opus-4-6",
        used_model="anthropic/claude-opus-4-6",
        summary=_SUMMARY_RATE_LIMIT,
    )
    store.set_seen_comment(rate_limit_id, answer.id)
    store.set_reply_draft(rate_limit_id, "Yes, same limit for password reset.")

    _started(
        store,
        state=STATE_DONE,
        title="Move the docs build to GitHub Actions",
        repo=_DOCS,
        description="Stop building the docs on the shared runner.",
    )

    rounding_id = _started(
        store,
        state=STATE_NEEDS_INPUT,
        title="Checkout total is wrong when a coupon meets free shipping",
        repo=_STOREFRONT,
        description=(
            "Order 4471 shows £48.78 instead of the expected total when a 10% "
            "coupon is combined with free shipping. It looks like a rounding "
            "order problem in the discount calculation."
        ),
    )
    _agent_reply(
        tracker,
        rounding_id,
        """\
The rounding happened before the free-shipping credit was applied, so the \
coupon was calculated on a total that still included the shipping charge.

- `checkout/pricing.py`: apply the discount first, recalculate shipping, then \
round once.
- `tests/test_pricing.py`: added the order from the ticket as a regression test.

Can you confirm the expected total for the example order? I make it £48.78 \
after the fix.""",
        context_tokens=19_640,
        used_model="anthropic/claude-sonnet-5",
        summary=_SUMMARY_ROUNDING,
    )

    dark_mode_id = _started(
        store,
        state=STATE_IN_PROGRESS,
        title="Dark mode for the order history page",
        repo=_STOREFRONT,
        description=(
            "The order history page is the last page that ignores the dark "
            "theme. Follow the existing tokens and check both themes."
        ),
    )
    _notice(
        tracker,
        dark_mode_id,
        "**Workspace ready.** Cloned `acme/storefront` and switched to "
        "`symphony/SYM-15`.",
        kind="workspace",
    )

    upgrade_id = _started(
        store,
        state=STATE_IN_PROGRESS,
        title="Upgrade to Python 3.13 and fix the deprecation warnings",
        repo=_SHOP_API,
        description=(
            "Bump the runtime to 3.13, replace the deprecated `datetime.utcnow` "
            "calls and make the test suite pass without warnings."
        ),
    )
    _notice(
        tracker,
        upgrade_id,
        "**Workspace ready.** Cloned `acme/shop-api` and switched to "
        "`symphony/SYM-16`.",
        kind="workspace",
    )

    store.create_draft(
        title="Export invoices as CSV",
        description=(
            "Finance wants a CSV export of the invoices for a date range, "
            "with one row per line item."
        ),
        no_project=True,
        model="Fast",
    )

    _started(
        store,
        state=STATE_DONE,
        title="Add a sitemap to the help centre",
        repo=_DOCS,
        description="Generate a sitemap so search engines can find the articles.",
    )


def _seed_demo(tracker: LocalTracker) -> str:
    """Create the live demo ticket and return its id.

    Called after the other captures, so the demo thread is not in the list or
    the ticket screenshots.  The reply is posted later, between captures, so
    the flipbook's last frame shows it as the ticket's newest, unread entry.
    """
    ticket = tracker.store.create_started_draft(
        title=_DEMO_TITLE,
        description=_DEMO_DESCRIPTION,
        repo=_SHOP_API,
    )
    if ticket.id != _DEMO_TICKET_ID:
        raise RuntimeError(
            f"The demo ticket is {ticket.id}, but the project page names "
            f"{_DEMO_TICKET_ID} in its hero banner"
        )
    return ticket.id


def _seed_notes(tracker: LocalTracker) -> str:
    """Create the ticket the reply-notes shot shows and return its id.

    The notes go straight into the store as the page's own snapshot, the way a
    reload receives them: driving a real text selection with Playwright would
    exercise the browser's selection and not the rendering this shot is about.
    The base is the reply itself, so the snapshot is current and the store
    keeps it.
    """
    ticket_id = _started(
        tracker.store,
        state=STATE_NEEDS_INPUT,
        title=_NOTES_TITLE,
        repo=_STOREFRONT,
        description=_NOTES_DESCRIPTION,
    )
    reply = _agent_reply(
        tracker,
        ticket_id,
        _NOTES_REPLY,
        context_tokens=22_310,
        used_model="anthropic/claude-sonnet-5",
    )
    tracker.store.set_reply_draft(
        ticket_id,
        _NOTES_DRAFT,
        notes=ReplyNotes(
            base_comment_id=reply.id,
            notes=[
                ReplyNote(id=note_id, comment_id=reply.id, quote=quote, text=text)
                for note_id, quote, text in _NOTES
            ],
        ),
    )
    return ticket_id


def _record_steps(
    activity: TurnActivity, ticket_id: str, steps: tuple[AgentStep, ...]
) -> None:
    """Append *steps* to the ticket's running turn, as the adapter would."""
    for step in steps:
        activity.record_step(ticket_id, step)


# ---------------------------------------------------------------------------
# Timestamps
# ---------------------------------------------------------------------------


def _iso(moment: datetime) -> str:
    return moment.isoformat()


def _apply_timelines(workspace: Path) -> None:
    """Rewrite the seeded timestamps to the offsets in ``_TIMELINES``.

    The store has no clock injection and its public writers deliberately stamp
    "now"; a realistic thread needs older comments and a home list ordered by
    activity, so the temp workspace's database rows are adjusted in place.
    Nothing here is a package write: the store is reloaded from the database
    afterwards.
    """
    now = datetime.now(timezone.utc)
    database = WorkspaceDatabase(database_path(workspace))
    with database.transaction() as connection:
        for ticket_id, timeline in _TIMELINES.items():
            row = connection.execute(
                "SELECT payload FROM local_tickets WHERE ticket_id = ?",
                (ticket_id,),
            ).fetchone()
            if row is None:
                raise RuntimeError(f"The seeded store is missing {ticket_id}")
            payload = json.loads(row["payload"])
            payload["created_at"] = _iso(now - timeline.created)
            payload["state_changed_at"] = _iso(now - timeline.state_changed)
            payload["updated_at"] = _iso(now - timeline.updated)
            comments = payload.get("comments", [])
            if len(comments) != len(timeline.comments):
                raise RuntimeError(
                    f"{ticket_id} has {len(comments)} comments, "
                    f"the timeline expects {len(timeline.comments)}"
                )
            for comment, age in zip(comments, timeline.comments):
                comment["created_at"] = _iso(now - age)
            connection.execute(
                "UPDATE local_tickets SET payload = ? WHERE ticket_id = ?",
                (json.dumps(payload, ensure_ascii=False), ticket_id),
            )


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------


def _config(*, automatic_titles: bool = True) -> AppConfig:
    """The fake installation's configuration.

    The two API keys are dummy values that only switch UI features on: the
    microphone button (Soniox) and automatic titles plus reply summaries
    (Anthropic).  Neither is contacted while a page renders.  The summaries the
    home page shows are seeded as if a previous reply had already been
    summarised.

    ``automatic_titles`` is off for the editor capture alone: with the key
    set, the editor knows titles are written from the ticket text and hides
    the title field, which would leave a filled-in draft without a visible
    title.
    """
    webui: dict[str, object] = {
        "port": 8765,
        "host": "127.0.0.1",
        "password": _PASSWORD,
        "soniox_api_key": "demo-soniox-key",
    }
    if automatic_titles:
        webui["anthropic_api_key"] = "demo-anthropic-key"
    return AppConfig.model_validate({"webui": webui, "models": _MODELS})


def _add_state_entry(
    state: StateManager,
    store: LocalTicketStore,
    ticket_id: str,
    *,
    repo_url: str,
    session_id: str,
    status: TicketStatus,
) -> None:
    """Upsert the daemon state entry a real turn would have left behind.

    The ticket page reads the branch, workspace and session out of this record,
    so a ticket without one shows dashes in its Details panel.
    """
    ticket = store.get(ticket_id)
    if ticket is None:
        raise RuntimeError(f"The fake store is missing {ticket_id}")
    state.upsert(
        TicketState(
            ticket_id=ticket_id,
            ticket_identifier=ticket_id,
            repo_url=repo_url,
            workspace_path=f"/srv/symphony/{ticket_id}/repo",
            branch=f"symphony/{ticket_id.lower()}",
            session_id=session_id,
            last_seen_comment_id=ticket.comments[-1].id if ticket.comments else None,
            status=status,
        )
    )


def _build_server(
    workspace: Path,
    *,
    store: LocalTicketStore | None = None,
    config: AppConfig | None = None,
    turn_activity: TurnActivity | None = None,
    demo_ticket_id: str | None = None,
    notes_ticket_id: str | None = None,
) -> WebUIServer:
    store = store if store is not None else LocalTicketStore(workspace / "tickets")

    state = load_state(workspace)
    _add_state_entry(
        state,
        store,
        _TICKET_ID,
        repo_url=_SHOP_API,
        session_id="ses_01j9x2k4m6q8r0t2v4w6",
        status=TicketStatus.needs_input,
    )
    _add_state_entry(
        state,
        store,
        _IMAGES_TICKET_ID,
        repo_url=_STOREFRONT,
        session_id="ses_01j9x2m4q6s8u0w2y4a6c",
        status=TicketStatus.needs_input,
    )
    if demo_ticket_id is not None:
        _add_state_entry(
            state,
            store,
            demo_ticket_id,
            repo_url=_SHOP_API,
            session_id="ses_01j9y8n2p4r6s8t0u2v4",
            status=TicketStatus.working,
        )
    if notes_ticket_id is not None:
        _add_state_entry(
            state,
            store,
            notes_ticket_id,
            repo_url=_STOREFRONT,
            session_id="ses_01j9y9p3q5r7s9t1u3v5w7",
            status=TicketStatus.needs_input,
        )
    state.save()

    return WebUIServer(
        store=store,
        state=state,
        config=config if config is not None else _config(),
        on_wake=lambda: None,
        port=0,
        turn_activity=turn_activity,
        webpush=WebPushStore(workspace),
    )


# ---------------------------------------------------------------------------
# Capture
# ---------------------------------------------------------------------------


def _settle(page: Page) -> None:
    """Wait for fonts and the deferred scripts that format times and reveal controls."""
    page.wait_for_function("document.fonts.status === 'loaded'")
    page.wait_for_timeout(300)


#: The ticket page's scroll container, resolved the way the page's own script
#: does: <main> from 800 px up, the document below that.
_SCROLLER = """const main = document.getElementById('ticket');
  const style = window.getComputedStyle(main);
  const scroller =
    style.overflowY === 'auto' || style.overflowY === 'scroll'
      ? main
      : document.scrollingElement || document.documentElement;
"""


def _scroll_ticket(
    page: Page, *, mode: Literal["human", "end", "text", "reply"]
) -> None:
    """Frame the page on a human reply, the end of the thread, its text or a reply.

    The desktop layout has room to show the human reply, the agent's follow-up
    and the composer together, and anchoring the human reply keeps the clipped
    earlier messages out of the picture.  The phone is shorter, so it scrolls
    to the end: the latest agent reply then sits just above the composer.
    ``text`` anchors the first human entry instead, which is where the images
    ticket's description preview sits; scrolling to the end there would leave
    its picture above the frame.  ``reply`` anchors the newest agent reply,
    which is where the notes shot has to start: its note cards add height, so
    scrolling to the end would clip the first passage and its card.

    A small offset after ``scrollIntoView`` supplies the top margin the thread
    padding would otherwise lose, without pulling the previous entry back into
    view.
    """
    page.evaluate(
        _SCROLLER
        + """mode => {
          if (mode === 'end') {
            scroller.scrollTop = scroller.scrollHeight;
            return;
          }
          const entries = document.querySelectorAll(
            mode === 'reply' ? '.entry--agent' : '.entry--user'
          );
          entries[mode === 'text' ? 0 : entries.length - 1]
            .scrollIntoView({ block: 'start' });
          scroller.scrollTop = Math.max(0, scroller.scrollTop - 12);
        }""",
        mode,
    )
    # The page reveals a fixed compact header on a scroll up, below 800 px and
    # from there up to 1503 px.  Every mode here ends on one: the 12 px offset
    # above is over the reveal threshold, and on the phone a late layout change
    # (the composer settling after fonts load) can clamp the page upward and
    # look like one too, leaving that bar over the agent's header.  A
    # two-pixel up-then-down scroll, in its own task so each step is a scroll
    # event of its own, is below the threshold but makes the page's own handler
    # hide the bar again.  It moves the page's own scroll container, which is
    # <main> from 800 px up.
    page.wait_for_timeout(100)
    page.evaluate(_SCROLLER + "scroller.scrollTop -= 2;")
    page.wait_for_timeout(50)
    page.evaluate(_SCROLLER + "scroller.scrollTop += 2;")
    if mode == "text":
        # Ticket images are lazy, so one can still be blank right after the
        # scroll that brought it into view.  The wait is bounded by the local
        # files, and without it the images shot could catch an empty box.  It
        # is limited to this mode because the other ticket shots can hold
        # lazy images below the frame that never load.  The lightbox's
        # placeholder img has no src at all, so it is skipped.
        page.wait_for_function(
            "() => Array.from(document.images).every("
            "image => !image.getAttribute('src') || "
            "(image.complete && image.naturalWidth > 0))"
        )
    page.wait_for_timeout(250)


#: The answer the Review frame shows.  It is a plausible reply to the first
#: seeded Needs Input ticket, and it is fixed here because the page's real
#: dictation needs a microphone and Soniox.
_VOICE_ANSWER = "Return 429 with a Retry-After header, and make the limit configurable."


def _capture_voice(
    browser: Browser,
    url: str,
    *,
    reading_path: Path,
    review_path: Path,
    transcript: str,
) -> None:
    """Capture the voice page in its Reading and Review states.

    The page is driven through its real controls.  Only the two things that
    would leave this machine are stubbed: the start and reply clips' POSTs
    never answer, so the page stays in Reading with the ticket on screen, and
    ``Sym.dictate`` answers with *transcript* at once, so Review is reached
    without a microphone.  The queue itself is still fetched from the daemon,
    which keeps the identifiers and titles in step with the seeded store.

    Reading is where the site's first phone frame comes from, and the same
    page's Answer now button then leads to Review.  One context produces both
    images, so they are the same session and the queue line agrees.
    """
    context = browser.new_context(
        viewport={"width": 390, "height": 844},
        device_scale_factor=2,
        color_scheme="dark",
        http_credentials={"username": _USERNAME, "password": _PASSWORD},
    )
    try:
        page = context.new_page()
        page.goto(url, wait_until="load")
        _settle(page)
        # The real app.js has already published window.Sym, and voice.js holds
        # that same object, so replacing methods here intercepts every later
        # call without touching the page's own copy of the script.
        page.evaluate(
            """transcript => {
              const Sym = window.Sym;
              Sym.postJSON = function (url) {
                if (url.indexOf("speech") !== -1) {
                  return new Promise(function () {});
                }
                return Promise.resolve({});
              };
              Sym.playTone = function () { return Promise.resolve(); };
              Sym.dictate = function (options) {
                if (options && typeof options.onText === "function") {
                  options.onText(transcript);
                }
                return {
                  promise: Promise.resolve(transcript),
                  stop: function () {},
                  cancel: function () {},
                };
              };
            }""",
            transcript,
        )
        page.click("#voice-toggle")
        page.wait_for_selector('#voice[data-state="reading"]')
        page.wait_for_timeout(300)
        page.screenshot(path=str(reading_path), type="png", animations="disabled")
        # Answer now stops a clip that is not playing and starts the stubbed
        # dictation, which resolves with the transcript, so Review follows
        # without any waiting on the audio.
        page.click("#voice-action")
        page.wait_for_selector('#voice[data-state="review"]')
        page.wait_for_timeout(300)
        page.screenshot(path=str(review_path), type="png", animations="disabled")
    finally:
        context.close()


def _capture(
    browser: Browser,
    url: str,
    path: Path,
    *,
    width: int,
    height: int,
    color_scheme: Literal["light", "dark"],
    scroll: Literal["human", "end", "text", "reply"] | None = None,
    collapse_details: bool = False,
    steps_expected: int | None = None,
) -> None:
    """Capture one page.

    ``scroll`` frames the ticket thread; see :func:`_scroll_ticket`.

    ``collapse_details`` closes the ticket header's Details disclosure before
    the shot.  The phone flipbook needs the whole page, static parts included,
    to fit one screen, and the open panel is the largest thing that can go.

    ``steps_expected`` waits until the page's first poll has drawn at least
    that many running-turn steps.  The steps exist only in the poll response,
    so a capture that raced it would show an empty block.
    """
    context = browser.new_context(
        viewport={"width": width, "height": height},
        device_scale_factor=2,
        color_scheme=color_scheme,
        http_credentials={"username": _USERNAME, "password": _PASSWORD},
    )
    try:
        page = context.new_page()
        page.goto(url, wait_until="load")
        _settle(page)
        if collapse_details:
            page.evaluate("document.querySelector('.tmeta').open = false")
            page.wait_for_timeout(50)
        if steps_expected is not None:
            page.wait_for_function(
                "count => document.querySelectorAll('#steps-list li').length >= count",
                arg=steps_expected,
            )
        if scroll is not None:
            _scroll_ticket(page, mode=scroll)
        page.screenshot(path=str(path), type="png", animations="disabled")
    finally:
        context.close()


@contextmanager
def _serving(server: WebUIServer) -> Iterator[str]:
    """Run *server* for the duration of the block and yield its base URL."""
    server.start()
    try:
        port = server.bound_port
        if port is None:
            raise RuntimeError("The web UI server did not bind a port")
        yield f"http://127.0.0.1:{port}"
    finally:
        server.stop()


def main() -> None:
    _IMAGES.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="symphony-screenshots-") as tmp:
        workspace = Path(tmp)

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                channel="chrome",
                # Chrome cannot start its own sandbox inside bwrap.  The
                # flag is only for this throwaway capture process, never
                # for the daemon's own sandboxing.
                args=["--no-sandbox"],
            )
            try:
                # The images ticket's two pictures are drawn before the store
                # is seeded: its description upload and its reply outbox are
                # written from these files, and the seed has to finish before
                # any server starts, because every server shares one store.
                drawings = workspace / "drawings"
                drawings.mkdir()
                dashboard_empty = drawings / "dashboard-empty.png"
                dashboard_checklist = drawings / "dashboard-checklist.png"
                _render_dashboard(browser, dashboard_empty, checklist=False)
                _render_dashboard(browser, dashboard_checklist, checklist=True)

                _seed(
                    workspace,
                    dashboard_empty=dashboard_empty,
                    dashboard_checklist=dashboard_checklist,
                )
                _apply_timelines(workspace)

                # One store instance is shared by every server and by the demo
                # seeding, so a change between captures is visible to the
                # running page without a reload.  The demo ticket is still
                # seeded late: a store is loaded once, so anything written
                # before a server starts is in it, and the other captures must
                # not see the demo ticket in the list.
                tracker = LocalTracker(workspace)
                store = tracker.store
                draft_id = next(
                    ticket.id
                    for ticket in store.list_tickets()
                    if ticket.state == STATE_DRAFT
                )

                with _serving(_build_server(workspace, store=store)) as base:
                    ticket_url = f"{base}/tickets/{_TICKET_ID}"
                    _capture(
                        browser,
                        base + "/",
                        _IMAGES / "home-desktop.png",
                        width=1280,
                        height=800,
                        color_scheme="light",
                    )
                    _capture(
                        browser,
                        base + "/",
                        _IMAGES / "home-mobile.png",
                        width=390,
                        # Taller than the 844 px phone viewport the ticket
                        # suggests: at 844 the sticky dock hides the QA row,
                        # leaving a group heading with no visible ticket.
                        height=900,
                        color_scheme="dark",
                    )
                    # Voice mode comes before the ticket page is opened: that
                    # page marks the agent replies it shows as seen, which would
                    # shrink the voice queue to one ticket before it is shot.
                    # The queue here is the seeded Needs Input group, so the
                    # frame shows "Ticket 1 of 2".
                    _capture_voice(
                        browser,
                        base + "/voice",
                        reading_path=_IMAGES / "voice-reading-mobile.png",
                        review_path=_IMAGES / "voice-review-mobile.png",
                        transcript=_VOICE_ANSWER,
                    )
                    _capture(
                        browser,
                        ticket_url,
                        _IMAGES / "ticket-desktop.png",
                        width=1280,
                        height=800,
                        color_scheme="light",
                        scroll="human",
                    )
                    _capture(
                        browser,
                        ticket_url,
                        _IMAGES / "ticket-mobile.png",
                        width=390,
                        height=844,
                        color_scheme="dark",
                        scroll="end",
                    )
                    _capture(
                        browser,
                        f"{base}/tickets/{_IMAGES_TICKET_ID}",
                        _IMAGES / "images-desktop.png",
                        width=1280,
                        height=800,
                        color_scheme="light",
                        scroll="text",
                    )

                # The editor capture alone runs without automatic titles, so
                # the filled-in draft shows its title as an editable field, and
                # its draft chooses No project so the Project button shows that
                # choice.
                with _serving(
                    _build_server(
                        workspace,
                        store=store,
                        config=_config(automatic_titles=False),
                    )
                ) as editor_base:
                    _capture(
                        browser,
                        f"{editor_base}/tickets/{draft_id}/edit",
                        _IMAGES / "editor-desktop.png",
                        width=1280,
                        height=800,
                        color_scheme="light",
                    )

                demo_tracker = LocalTracker(workspace)
                demo_id = _seed_demo(demo_tracker)
                activity = TurnActivity()
                with _serving(
                    _build_server(
                        workspace,
                        store=demo_tracker.store,
                        turn_activity=activity,
                        demo_ticket_id=demo_id,
                    )
                ) as demo_base:
                    demo_url = f"{demo_base}/tickets/{demo_id}"
                    # The step list has to grow between frames.  Record a slice,
                    # capture, then record the next slice; the page's own poll
                    # renders the whole turn each time, as a live page would.
                    _record_steps(activity, demo_id, _DEMO_STEPS[:2])
                    activity.record_output(demo_id)
                    _capture(
                        browser,
                        demo_url,
                        _IMAGES / "demo-phone-1.png",
                        width=390,
                        height=844,
                        color_scheme="dark",
                        scroll="end",
                        collapse_details=True,
                        steps_expected=2,
                    )
                    _record_steps(activity, demo_id, _DEMO_STEPS[2:4])
                    activity.record_output(demo_id)
                    _capture(
                        browser,
                        demo_url,
                        _IMAGES / "demo-phone-2.png",
                        width=390,
                        height=844,
                        color_scheme="dark",
                        scroll="end",
                        collapse_details=True,
                        steps_expected=4,
                    )
                    _record_steps(activity, demo_id, _DEMO_STEPS[4:])
                    activity.record_output(demo_id)
                    _capture(
                        browser,
                        demo_url,
                        _IMAGES / "demo-phone-3.png",
                        width=390,
                        height=844,
                        color_scheme="dark",
                        scroll="end",
                        collapse_details=True,
                        steps_expected=5,
                    )
                    activity.record_output(demo_id)
                    _capture(
                        browser,
                        demo_url,
                        _IMAGES / "steps-desktop.png",
                        width=1280,
                        height=800,
                        color_scheme="light",
                        scroll="end",
                        steps_expected=5,
                    )

                    # The turn ends: the ticket reaches Needs Input and the
                    # agent's reply is the newest, unread entry.  The activity
                    # is cleared the way the orchestrator clears it when a task
                    # ends, so the finished page shows no stale steps.
                    demo_tracker.store.set_state(demo_id, STATE_NEEDS_INPUT)
                    _agent_reply(
                        demo_tracker,
                        demo_id,
                        _DEMO_REPLY,
                        context_tokens=12_684,
                        used_model="anthropic/claude-sonnet-5",
                    )
                    activity.clear(demo_id)
                    _capture(
                        browser,
                        demo_url,
                        _IMAGES / "demo-phone-4.png",
                        width=390,
                        height=844,
                        color_scheme="dark",
                        scroll="end",
                        collapse_details=True,
                    )

                    # A second turn with a reply waiting for it.  It comes
                    # after the flipbook so the frames stay untouched.
                    demo_tracker.store.set_state(demo_id, STATE_IN_PROGRESS)
                    queued_ticket = demo_tracker.store.get(demo_id)
                    if queued_ticket is None:
                        raise RuntimeError(f"The fake store is missing {demo_id}")
                    demo_tracker.store.queue_reply(
                        demo_id,
                        _QUEUED_REPLY,
                        token="screenshot",
                        turn=queued_ticket.state_changed_at,
                        draft_text=_QUEUED_REPLY,
                    )
                    _capture(
                        browser,
                        demo_url,
                        _IMAGES / "queued-mobile.png",
                        width=390,
                        height=844,
                        color_scheme="dark",
                        scroll="end",
                        collapse_details=True,
                    )

                # The notes shot runs last, on a ticket seeded only now: it is
                # the one image whose reply carries note cards, and every list
                # and voice capture has already been taken, so the new row can
                # never reach them.
                notes_tracker = LocalTracker(workspace)
                notes_id = _seed_notes(notes_tracker)
                with _serving(
                    _build_server(
                        workspace,
                        store=notes_tracker.store,
                        notes_ticket_id=notes_id,
                    )
                ) as notes_base:
                    _capture(
                        browser,
                        f"{notes_base}/tickets/{notes_id}",
                        _IMAGES / "notes-desktop.png",
                        width=1280,
                        height=800,
                        color_scheme="light",
                        scroll="reply",
                    )
            finally:
                browser.close()


if __name__ == "__main__":
    main()

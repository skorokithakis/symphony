/* The ticket page: thread polling, the reply autosave, the composer's large
 * mode and the fetch-backed Send, Retry and state actions.
 *
 * Two rules this file must never break:
 *  - a poll may append entries and replace the action bar, but it must never
 *    write into the reply textarea, except while a queued reply has frozen the
 *    composer or once that reply has been sent;
 *  - an entry that scrolls in while the reader is scrolled up is announced
 *    with the .jump control, not scrolled into view.  A successful Send or
 *    Retry is the exception: the user acted, so the page goes to the bottom. */
(function () {
  "use strict";

  var Sym = window.Sym;
  var main = document.getElementById("ticket");
  if (!Sym || !main) {
    return;
  }

  var POLL_INTERVAL = 3000;
  var DRAFT_INTERVAL = 800;
  /* A page counts as watched for this long after the last interaction, as
   * long as the tab is visible and the window has focus.  The poll then sends
   * active=1, and the server suppresses the Needs Input push for a ticket
   * whose page is already on screen. */
  var ACTIVE_INTERVAL = 10 * 60 * 1000;

  var thread = document.getElementById("thread");
  var titleEl = document.getElementById("ticket-title");
  var actionsEl = document.getElementById("composer-actions");
  var stateMenuWrap = document.getElementById("state-menu-wrap");
  var formsEl = document.getElementById("state-forms");
  var composer = document.getElementById("composer");
  var reply = document.getElementById("reply");
  var jump = document.getElementById("jump");
  var sizeButton = document.getElementById("composer-size");
  var nav = document.getElementById("thread-nav");
  var navPrev = document.getElementById("nav-prev");
  var navNext = document.getElementById("nav-next");
  var compactBar = document.getElementById("thead-compact");
  var realHead = main.querySelector(".thead");
  var questionCards = window.SymQuestions;
  /* The conversation outline is optional for this file.  outline.js normally
   * publishes Sym.outline before this runs, but during a checkout update the
   * daemon can serve a page from the old template (no outline.js tag, no
   * nav.outline) with this new ticket.js from disk.  An unguarded call would
   * throw here, before the first poll is scheduled, and the page would never
   * poll or send again.  Without the real functions every call below is a
   * no-op, which is exactly the page without an outline. */
  var outline = window.Sym && window.Sym.outline
    ? window.Sym.outline
    : {
        update: function () {},
        queueUpdate: function () {},
      };
  /* The notes are optional for the same reason: an old page template served
   * during a checkout update has no notes.js.  Every call below is then a
   * no-op, which is exactly the page without notes. */
  var noteCards = window.SymNotes
    ? window.SymNotes
    : {
        refresh: function () {},
        snapshot: function () {
          return null;
        },
        comment: function () {
          return "";
        },
        count: function () {
          return 0;
        },
        canSend: function () {
          return false;
        },
        clear: function () {},
        consume: function () {},
        commitOpenEditor: function () {
          return false;
        },
        setLocked: function () {},
        isEditing: function () {
          return false;
        },
      };

  var pollUrl = main.getAttribute("data-api-poll");
  var seenUrl = main.getAttribute("data-api-seen");
  var replyUrl = main.getAttribute("data-api-reply");
  var retryUrl = main.getAttribute("data-api-retry");
  var draftUrl = main.getAttribute("data-api-draft");
  var uploadBase = main.getAttribute("data-api-upload");
  var queueUrl = main.getAttribute("data-api-queue");
  var queuedEl = document.getElementById("queued");

  var baseTitle = document.title.replace(/^\(\d+\)\s*/, "");
  var lastCommentId = thread.getAttribute("data-last-comment-id") || "";
  var seenCommentId = thread.getAttribute("data-seen-comment-id") || "";
  var hasComposer = Boolean(composer);
  var pendingList = document.getElementById("pending-files");

  var uploader = null;
  var uploadBusy = false;
  /* The last Send state the server rendered (disabled while the agent works),
   * kept separately so a busy upload can disable Send without re-enabling it
   * afterwards.  There is no Send at all on an In Progress ticket. */
  var stateSendDisabled = false;
  var retryFlag = main.getAttribute("data-retry-flag") === "1";

  /* Fresh tokens per page load, held here rather than read from the hidden
   * inputs: a page restored from the HTTP cache after Back holds tokens the
   * server already accepted, so its next Send would be dropped as a duplicate.
   * The hidden inputs stay for the no-JavaScript form posts. */
  var sendToken = newSendToken();
  var retryToken = newSendToken();
  /* The alert element the current retryToken was last used for, so a new
   * error alert gets its own token while a retry after a lost response on the
   * same alert reuses it. */
  var retryTokenAlert = undefined;

  /* Fragments compared across the initial DOM and the poll's raw template
     markup must be serialized the same way: the browser turns a bare
     attribute such as `hidden` into `hidden=""`, so comparing raw markup with
     innerHTML would re-render an unchanged fragment on the first poll. */
  var fragmentTemplate = document.createElement("template");
  function normalizedFragment(html) {
    fragmentTemplate.innerHTML = html;
    return fragmentTemplate.innerHTML;
  }

  // Fragments last written to the DOM, so an unchanged poll is a no-op.
  var stateHtml = null;
  var voiceHtml = null;
  var actionsHtml = null;
  var stateMenuHtml = stateMenuWrap
    ? normalizedFragment(stateMenuWrap.innerHTML)
    : null;
  var formsHtml = null;
  var workingHtml = null;

  /* The steps block's cursor and display state.  The turn identifier changes
   * when a new turn starts, and the block then starts its list over.  A turn
   * that ends clears all of it, so the next turn never shows stale steps. */
  var stepsTurn = "";
  var stepsLast = 0;
  var stepsExpanded = false;

  var timer = null;
  var polling = false;
  var pollQueued = false;
  /* Opening the page counts as the first interaction; it then decays with
   * everything else. */
  var lastActivity = Date.now();
  var sending = false;
  var sendInFlight = null;
  /* The first text sent with the current token.  A send whose response was
   * lost is retried with the same token; when the server reports the retry as
   * a duplicate, this is the text that actually committed. */
  var sendAttempt = null;
  /* The comment this page's non-duplicate Send created, whose consuming id a
   * later poll must not use to clear a note written since.  A duplicate names
   * no comment, and an id a poll has already rendered needs no skip. */
  var skipConsumingId = "";
  var seenConsumingIds = Object.create(null);
  /* Set once the user picks a model, so a poll never overwrites a deliberate
   * choice with the model another tab stored. */
  var modelTouched = false;
  var draftTimer = null;
  var draftDirty = false;
  var draftInFlight = null;
  var draftRunning = false;
  var draftQueued = false;
  /* State actions do not use ``sending`` (which also suppresses the draft
   * autosave), but a reload must still not cut one off; see the reload check
   * at the end of the file. */
  var stateActionsInFlight = 0;

  var turn = main.getAttribute("data-turn") || "";
  /* Set by a change made on this page that no comment has carried yet.  Such a
   * tab keeps its text and notes when another tab queues or sends a reply. */
  var editedHere = false;
  /* The queued reply this page shows, with the composer text it froze.  It is
   * "unconfirmed" after a failed queue request, until a poll says what the
   * server did with the token; nothing may be written before then. */
  var queued =
    reply && main.getAttribute("data-queued-token")
      ? { token: main.getAttribute("data-queued-token"), draft: reply.value }
      : null;
  /* The token of this page's latest queue request, which tells its own queued
   * reply, seen through a poll after a lost response, from another tab's. */
  var requestedQueueToken = "";
  /* Bumped when a queue or cancel request ends, so that the queue fields of a
   * poll issued before it are not applied over its result. */
  var queueVersion = 0;
  var cancellingQueue = false;

  /* ---------- scroll ---------- */

  /* At 800px and up the app fills the window and <main> is the scroll
   * container; below that the window scrolls.  Read the layout on every call:
   * it changes with the width. */
  function scrollElement() {
    var style = window.getComputedStyle(main);
    if (style.overflowY === "auto" || style.overflowY === "scroll") {
      return main;
    }
    return document.scrollingElement || document.documentElement;
  }

  function nearBottom() {
    var el = scrollElement();
    return el.scrollTop + el.clientHeight >= el.scrollHeight - 120;
  }

  function scrollToBottom() {
    var el = scrollElement();
    el.scrollTop = el.scrollHeight;
    if (jump) {
      jump.hidden = true;
    }
  }

  function showJump(show) {
    if (jump) {
      jump.hidden = !show;
    }
  }

  /* The page opens at the first unread entry, or at the end. */
  function initialScroll() {
    var badge = thread.querySelector(".new");
    var target = badge
      ? badge.closest(".entry, .notice, .alert")
      : null;
    if (target) {
      target.scrollIntoView({ block: "start" });
    } else {
      scrollToBottom();
    }
  }

  /* ---------- previous/next message ---------- */

  /* A stop is where a message starts.  Human messages and agent replies only:
     a notice, an alert, the steps block and the working line describe the
     turn, they are not things the reader reads one at a time. */
  var STOP_SELECTOR = ".entry--user, .entry--agent";
  /* A stop whose start sits this close to the reading edge counts as aligned
     with it, so the stop that was just scrolled to is not chosen again.  The
     two pixels absorb sub-pixel layout at a scaled device pixel ratio. */
  var NAV_EPSILON = 2;
  /* A jump of this many pixels or less cannot move the reading position: the
     scroll is already at a limit, or the stop's start is past the end of the
     scrollable area.  A one-pixel nudge is not worth an enabled arrow. */
  var NAV_MIN_MOVE = 1;

  function navStops() {
    return Array.prototype.slice.call(thread.querySelectorAll(STOP_SELECTOR));
  }

  function windowScroller(element) {
    return (
      element === document.scrollingElement || element === document.documentElement
    );
  }

  /* The reply composer, or the Done or Parked bar, whichever covers the
     bottom of the reading area on this ticket. */
  function navAnchor() {
    return composer || main.querySelector(".readonly");
  }

  function scrollerTop() {
    var scroller = scrollElement();
    return windowScroller(scroller) ? 0 : scroller.getBoundingClientRect().top;
  }

  /* Whether a sticky or fixed bar is painted over the thread's column.  The
     compact header bar is, below 1504px; the ticket header at 1504px is not,
     because the layout puts it beside the thread rather than above it. */
  function coversThread(bar, bounds) {
    if (!bar) {
      return false;
    }
    var style = window.getComputedStyle(bar);
    if (style.display === "none") {
      return false;
    }
    if (style.position !== "sticky" && style.position !== "fixed") {
      return false;
    }
    var rect = bar.getBoundingClientRect();
    return !(rect.right <= bounds.left || rect.left >= bounds.right);
  }

  /* The first line of the thread a reader can see right now, in viewport
     coordinates. */
  function viewTop() {
    var top = scrollerTop();
    var bounds = thread.getBoundingClientRect();
    [realHead, compactBar].forEach(function (bar) {
      if (coversThread(bar, bounds)) {
        top = Math.max(top, bar.getBoundingClientRect().bottom);
      }
    });
    return top;
  }

  /* Where that edge will be once the jump has happened.  A downward scroll
     hides the compact header bar, so the target measures against the clear
     edge; an upward one reveals it, so its height is reserved even while it is
     off screen (it is hidden by a transform, which leaves its box a height).
     Measuring the edge as it is now would put a downward target under the
     header-less edge and select it again on the next press. */
  function landingTop(direction) {
    var top = scrollerTop();
    var bounds = thread.getBoundingClientRect();
    if (coversThread(realHead, bounds)) {
      top = Math.max(top, realHead.getBoundingClientRect().bottom);
    }
    if (direction < 0 && coversThread(compactBar, bounds)) {
      top += compactBar.getBoundingClientRect().height;
    }
    return top;
  }

  /* The stop the reader is inside, or the last one whose start is above the
     reading edge.  -1 means the reader is above the first stop. */
  function currentStop(stops) {
    var top = viewTop();
    var index = -1;
    stops.forEach(function (stop, position) {
      if (stop.getBoundingClientRect().top <= top + NAV_EPSILON) {
        index = position;
      }
    });
    return index;
  }

  function previousStop(stops, current) {
    if (current < 0) {
      return null;
    }
    // Inside a message that has scrolled past its start: go back to its own
    // start.  Already at its start: go to the message before it.
    var top = viewTop();
    if (stops[current].getBoundingClientRect().top < top - NAV_EPSILON) {
      return stops[current];
    }
    return current > 0 ? stops[current - 1] : null;
  }

  function nextStop(stops, current) {
    return current + 1 < stops.length ? stops[current + 1] : null;
  }

  function targetFor(stops, direction) {
    var current = currentStop(stops);
    return direction < 0 ? previousStop(stops, current) : nextStop(stops, current);
  }

  /* The scroll position that puts a stop's start on the landing edge, clamped
     to what the scroller allows.  Both the jump and the arrows' disabled state
     come from this one calculation, so a start that cannot be reached (a short
     final message at the bottom of the page) is a disabled arrow, not a click
     that does nothing. */
  function destination(stop, top) {
    var scroller = scrollElement();
    var byWindow = windowScroller(scroller);
    var start = byWindow ? window.scrollY : scroller.scrollTop;
    var maximum = Math.max(
      0,
      byWindow
        ? (document.documentElement.scrollHeight || document.body.scrollHeight) -
          window.innerHeight
        : scroller.scrollHeight - scroller.clientHeight
    );
    var wanted = start + stop.getBoundingClientRect().top - top;
    return {
      scroller: scroller,
      byWindow: byWindow,
      start: start,
      top: Math.max(0, Math.min(wanted, maximum)),
    };
  }

  function canJump(stops, direction) {
    var target = targetFor(stops, direction);
    if (!target) {
      return false;
    }
    var move = destination(target, landingTop(direction));
    return Math.abs(move.top - move.start) > NAV_MIN_MOVE;
  }

  /* Instant, never smooth: a second press during an animation would measure a
     position between two stops and repeat or skip one. */
  function jumpTo(direction) {
    var target = targetFor(navStops(), direction);
    if (!target) {
      return false;
    }
    var move = destination(target, landingTop(direction));
    if (Math.abs(move.top - move.start) <= NAV_MIN_MOVE) {
      return false;
    }
    if (move.byWindow) {
      window.scrollTo(0, move.top);
    } else {
      move.scroller.scrollTo(0, move.top);
    }
    return true;
  }

  /* The control's place is a function of the sticky composer's box, which the
     stylesheet cannot know.  It sits at the composer's right edge, one gap
     above its top, exactly where "Jump to latest" floats; that pill is moved
     left by this control's width in the stylesheet so the two never overlap. */
  function positionNav() {
    var anchor = navAnchor();
    if (!anchor) {
      return;
    }
    var rect = anchor.getBoundingClientRect();
    var tokens = window.getComputedStyle(main);
    var gap = parseFloat(tokens.getPropertyValue("--s3")) || 12;
    var inset = parseFloat(tokens.getPropertyValue("--s4")) || 16;
    nav.style.right =
      Math.max(0, document.documentElement.clientWidth - rect.right + inset) + "px";
    nav.style.bottom =
      Math.max(0, window.innerHeight - rect.top + gap) + "px";
  }

  /* Shown only while the thread is taller than the area a reader can read: the
     composer card or the Done or Parked bar covers the bottom of the scroll
     area, and that covered part is not somewhere a jump could take anybody.
     Both ends are checked, so the arrows say where the thread ends instead of
     disappearing. */
  function updateNav() {
    if (!nav || !navPrev || !navNext) {
      return;
    }
    var stops = navStops();
    var anchor = navAnchor();
    var usable = anchor
      ? Math.max(0, anchor.getBoundingClientRect().top - viewTop())
      : 0;
    var tallEnough =
      stops.length > 0 &&
      usable > 0 &&
      thread.getBoundingClientRect().height > usable + 1;
    nav.hidden = !tallEnough;
    if (nav.hidden) {
      return;
    }
    positionNav();
    navPrev.disabled = !canJump(stops, -1);
    navNext.disabled = !canJump(stops, 1);
  }

  /* Scroll events arrive at the frame rate, and every one of them would walk
     the thread and measure each stop.  One pass per frame is all the arrows
     need; polls, resizes and the first load call updateNav directly. */
  var navQueued = false;
  function queueNav() {
    if (navQueued) {
      return;
    }
    navQueued = true;
    window.requestAnimationFrame(function () {
      navQueued = false;
      updateNav();
    });
  }

  /* app.js routes Alt+Up / Alt+Down here; the hook exists only where the
     thread does, which is the whole point of the "ticket page only" rule.  It
     answers true wherever the control is on screen, even at an end or when the
     next start cannot be reached, because app.js then swallows the key: an
     unprevented Alt+arrow scrolls the page natively. */
  Sym.messageJump = function (direction) {
    if (!nav || nav.hidden) {
      return false;
    }
    jumpTo(direction < 0 ? -1 : 1);
    return true;
  };

  /* The conversation outline (outline.js) reads the thread by these three
   * functions instead of keeping a second copy of the rules: it lists what
   * all() returns, marks what currentIndex() names, and its clicks go through
   * jumpTo(), the same clamped and instant scroll the arrows use, so an item
   * and an arrow land a stop on the same edge.  jumpTo() takes any element:
   * a stop, a reply section or the working line. */
  Sym.stops = {
    all: navStops,
    currentIndex: function () {
      return currentStop(navStops());
    },
    jumpTo: function (element) {
      var move = destination(element, scrollerTop());
      if (move.byWindow) {
        window.scrollTo(0, move.top);
      } else {
        move.scroller.scrollTo(0, move.top);
      }
    },
  };

  /* ---------- compact header bar ---------- */

  /* The bar has something to do wherever the real header scrolls away with
   * the thread: below 800px, where the window scrolls, and from 800px to
   * 1504px, where <main> does.  From 1504px the layout pins the header in its
   * own column and the stylesheet hides the bar.  Scrolling up by a gesture's
   * worth reveals the bar; scrolling down hides it.  The reveal threshold
   * accumulates, because a slow scroll reports a couple of pixels at a time.
   * Programmatic scrolls (the opening position, Jump to latest, appended
   * entries) only move down, so they hide the bar instead of revealing it.
   *
   * A viewport resize is not a gesture either.  Closing the Android keyboard
   * grows the viewport (the page opts into interactive-widget=resizes-content),
   * the browser clamps scrollY upward at the bottom of the page, and the clamp
   * looks exactly like a scroll up.  Its scroll event can arrive before the
   * resize event, so each scroll event compares the viewport against the size
   * recorded at the previous scroll event instead of trusting one reset on
   * resize.
   *
   * The scroll container changes with the same width, and a position read from
   * one container means nothing in the other: a window scrolled 4000px and then
   * widened to 1280px has <main> at some unrelated offset, and the difference
   * would read as a scroll.  So the last position is only compared with the
   * same container's. */
  var COMPACT_REVEAL_PX = 10;
  var compactLastTop = 0;
  var compactScroller = null;
  var compactUp = 0;
  var compactViewportWidth = window.innerWidth;
  var compactViewportHeight = window.innerHeight;

  function showCompactBar(show) {
    if (!compactBar) {
      return;
    }
    if (compactBar.getAttribute("data-shown") === (show ? "true" : "false")) {
      return;
    }
    compactBar.setAttribute("data-shown", show ? "true" : "false");
    // Inert is what makes the hidden bar unreachable: visibility alone would
    // still let a script focus the link.
    compactBar.toggleAttribute("inert", !show);
  }

  function onScroll() {
    var scroller = scrollElement();
    var top = scroller.scrollTop || 0;
    if (
      window.innerWidth !== compactViewportWidth ||
      window.innerHeight !== compactViewportHeight ||
      scroller !== compactScroller
    ) {
      // The page moved because the viewport did: adopt the new position and
      // leave the bar as it was.
      compactViewportWidth = window.innerWidth;
      compactViewportHeight = window.innerHeight;
      compactScroller = scroller;
      compactLastTop = top;
      compactUp = 0;
    } else {
      var delta = top - compactLastTop;
      compactLastTop = top;
      if (delta > 0) {
        compactUp = 0;
        showCompactBar(false);
      } else if (delta < 0) {
        compactUp -= delta;
        if (compactUp >= COMPACT_REVEAL_PX) {
          showCompactBar(true);
        }
      }
    }
    hideBarOverRealHead();
    queueNav();
  }

  /* No bar while the real header is still on screen: it would cover it and say
   * the same thing twice. */
  function hideBarOverRealHead() {
    if (realHead && realHead.getBoundingClientRect().bottom > 0) {
      showCompactBar(false);
    }
  }

  /* ---------- seen marker ---------- */

  function markSeen(commentId) {
    if (!commentId || commentId === seenCommentId || document.hidden) {
      return;
    }
    Sym.postJSON(seenUrl, { comment_id: commentId })
      .then(function () {
        seenCommentId = commentId;
      })
      .catch(function () {
        /* Retried by the next poll; nothing else depends on it. */
      });
  }

  /* ---------- the reply draft ---------- */

  function scheduleDraft() {
    syncQueueControls();
    editedHere = true;
    draftDirty = true;
    window.clearTimeout(draftTimer);
    draftTimer = window.setTimeout(saveDraft, DRAFT_INTERVAL);
  }

  /* One save at a time: a second request would race the first and could
   * store an older text after a newer one.  A request that arrives while one
   * is in flight is queued, and only the latest content is sent.  Resolves
   * true when there was nothing to save or the save succeeded, and false when
   * it failed, which app.js's flush hook uses to stay on the page. */
  function saveDraft() {
    window.clearTimeout(draftTimer);
    // The server refuses draft changes while a reply is queued.
    if (!reply || !draftDirty || queued) {
      return Promise.resolve(true);
    }
    if (sending) {
      // No autosave while a Send is being submitted; its finally flushes it.
      return Promise.resolve(true);
    }
    if (draftRunning) {
      draftQueued = true;
      return Promise.resolve(true);
    }
    var text = reply.value;
    var payload = { text: text };
    /* The answers travel in the same request so the server never sees one
     * without the other.  An absent key means the text-only autosave, which
     * leaves stored answers alone; a card page always sends its snapshot, so
     * clearing the last answer also reaches the server. */
    var answers = questionCards.answers();
    if (answers) {
      payload.answers = answers;
    }
    /* Notes travel the same way: null until this page changes one, so a
     * text-only save never overwrites another tab's snapshot.  The base is
     * the newest comment this page knows, which the store compares against a
     * human comment to refuse a tab that missed a Send. */
    var notes = noteCards.snapshot(lastCommentId);
    if (notes) {
      payload.notes = notes;
    }
    draftDirty = false;
    draftRunning = true;
    draftInFlight = Sym.postJSON(draftUrl, payload)
      .then(function (data) {
        /* The store refuses a notes snapshot whose base is followed by a human
         * comment.  The text is still saved, but saying "Saved" over a dropped
         * snapshot would hide it; the next poll brings the new base, and its
         * retryDraft saves the notes again. */
        if (data && data.notes_saved === false) {
          draftDirty = true;
          Sym.showNotSaved("saved");
          return false;
        }
        Sym.showSaved("saved", data.saved_at);
        if (reply.value !== text) {
          draftDirty = true;
          scheduleDraft();
        }
        return true;
      })
      .catch(function () {
        draftDirty = true;
        Sym.showNotSaved("saved");
        return false;
      });
    var attempt = draftInFlight;
    // Clear the guard whether the save succeeded or failed, so the next poll
    // or "online" event can retry a failed save, and run one queued save.
    attempt.then(function () {
      if (draftInFlight === attempt) {
        draftInFlight = null;
      }
      draftRunning = false;
      if (draftQueued) {
        draftQueued = false;
        saveDraft();
      }
    });
    return attempt;
  }

  function retryDraft() {
    if (draftDirty && !draftInFlight) {
      saveDraft();
    }
  }

  /* app.js's Ctrl+/ navigates away, so every keystroke since the last save
   * must reach the server first: an in-flight Send is allowed to finish, any
   * in-flight save is awaited, and the latest text is saved until nothing is
   * dirty.  Resolves false when a save fails, which keeps app.js on the page
   * instead of losing the text, and shows the usual page error.  A page
   * without the composer has nothing to flush. */
  Sym.flushDraft = function () {
    if (!reply) {
      return Promise.resolve(true);
    }
    function step() {
      if (sending) {
        return (sendInFlight || Promise.resolve()).then(step);
      }
      if (draftInFlight) {
        return draftInFlight.then(function (saved) {
          return saved ? step() : false;
        });
      }
      if (!draftDirty) {
        return true;
      }
      // A queued reply refuses the save, so this text cannot be flushed.
      if (queued) {
        return false;
      }
      return saveDraft().then(function (saved) {
        return saved ? step() : false;
      });
    }
    // step() returns a plain true when nothing is dirty, so wrap it.
    return Promise.resolve(step()).then(function (saved) {
      if (!saved) {
        Sym.showError("Could not save your reply. Try again.");
      }
      return saved;
    });
  };

  /* ---------- sending ---------- */

  /* The reply endpoint accepts any unused client token, so the page mints its
   * own; the daemon stores the accepted ones to make a retried request a
   * duplicate instead of a second comment.  24 random bytes keep it far under
   * the server's 200-character cap. */
  function newSendToken() {
    var bytes = new Uint8Array(24);
    window.crypto.getRandomValues(bytes);
    var token = "";
    for (var index = 0; index < bytes.length; index += 1) {
      token += bytes[index].toString(16).padStart(2, "0");
    }
    return token;
  }

  function sendButton() {
    return document.getElementById("act-send");
  }

  function modelSelect() {
    return document.getElementById("composer-model");
  }

  /* The chosen Model alias, or null when the page has no select (no aliases
   * configured).  null is never sent: the server reads an absent field as
   * "leave the stored model alone" rather than as Default. */
  function chosenModel() {
    var select = modelSelect();
    return select ? select.value : null;
  }

  function reasonElement() {
    return document.getElementById("send-reason");
  }

  function captureServerSendState() {
    var button = sendButton();
    /* No Send means a turn is running: the server renders Stop alone on an In
     * Progress ticket.  Deriving the state from absence keeps the Model select
     * disabled for the turn and re-enables it when the poll swaps in a Needs
     * Input or QA action bar. */
    stateSendDisabled = button ? button.disabled : true;
  }

  /* speech.js loads only when the daemon can read replies aloud, so the guard
   * has to cope with its absence.  Its active state covers the preparation as
   * well as audible playback: reloading mid-preparation would drop the
   * listener's click. */
  function speechActive() {
    return Boolean(
      Sym.speech &&
        typeof Sym.speech.isActive === "function" &&
        Sym.speech.isActive()
    );
  }

  /* A text field with focus can hold an IME or Android keyboard composition
   * the element's value does not include yet, so the draft autosave may have
   * stored a partial word.  Checking the focused element's type is simpler
   * than tracking composition events, and it also keeps a reload from pulling
   * the caret out of whatever the human is editing. */
  function textFieldFocused() {
    var element = document.activeElement;
    if (!element || !main.contains(element)) {
      return false;
    }
    if (element.matches("textarea, input")) {
      return true;
    }
    return Boolean(element.closest("[contenteditable]"));
  }

  /* The comment a Send of the composer posts: answers first, then the notes in
   * reading order, then what the human typed.  questions.js's comment(text)
   * appends the text itself, so it is asked for its blocks alone and the order
   * is assembled here. */
  function assembleBody(text) {
    return [questionCards.comment(""), noteCards.comment(), text]
      .filter(function (part) {
        return part.trim();
      })
      .join("\n\n");
  }

  /* ---------- the queued reply ---------- */

  function queueMenu() {
    return document.getElementById("queue-menu");
  }

  function setQueueMenu(open) {
    var menu = queueMenu();
    var arrow = document.getElementById("queue-arrow");
    if (!menu || !arrow) {
      return;
    }
    menu.hidden = !open;
    arrow.setAttribute("aria-expanded", open ? "true" : "false");
  }

  function syncQueueControls() {
    var arrow = document.getElementById("queue-arrow");
    if (!arrow || !reply) {
      return;
    }
    arrow.hidden =
      Boolean(queued) ||
      !(
        reply.value.trim() ||
        questionCards.comment("").trim() ||
        noteCards.canSend()
      );
    arrow.disabled = uploadBusy || sending;
    if (arrow.hidden || arrow.disabled) {
      setQueueMenu(false);
    }
  }

  function lockComposer(locked) {
    reply.readOnly = locked;
    var microphone = composer.querySelector("[data-dictation]");
    if (microphone) {
      microphone.disabled = locked;
    }
    if (uploader) {
      uploader.setLocked(locked);
    }
    questionCards.setLocked(locked);
    noteCards.setLocked(locked);
  }

  /* Show the queued reply, or give the composer back when *next* is null. */
  function showQueued(next, html) {
    queued = next;
    composer.classList.toggle("is-queued", Boolean(next));
    if (html !== undefined) {
      queuedEl.innerHTML = html;
    }
    lockComposer(Boolean(next));
    applyBusyState();
  }

  /* The queued reply became a comment, and the server consumed the composer
   * with it.  Text typed here that did not go out with it is kept. */
  function consumeQueued() {
    if (reply.value === queued.draft) {
      reply.value = "";
      draftDirty = false;
      editedHere = false;
      Sym.hideSaved("saved");
    } else {
      draftDirty = true;
    }
    Sym.clearError();
    if (pendingList) {
      pendingList.innerHTML = "";
      pendingList.hidden = true;
    }
    queuedEl.innerHTML = "";
  }

  /* *data* carries the server's queue fields, from a poll or from this page's
   * own queue request. */
  function applyQueue(data) {
    var token = data.queued_token;
    turn = data.turn;
    if (queued && queued.token === token && !queued.unconfirmed) {
      return;
    }
    if (data.queued_delivered && queued) {
      consumeQueued();
    }
    if (!token) {
      if (queued) {
        showQueued(null, "");
      }
      return;
    }
    /* Another tab's queued reply changed the files, answers and notes too, so
     * only a fresh page shows exactly what was frozen.  A page holding text or
     * notes of its own stays, or the reload would drop them. */
    var own = token === requestedQueueToken;
    var keepsLocal =
      !own &&
      editedHere &&
      ((reply.value !== "" && reply.value !== data.queued_draft) ||
        noteCards.count() > 0 ||
        noteCards.isEditing());
    if (!own && !keepsLocal && canReload()) {
      window.location.reload();
      return;
    }
    if (keepsLocal) {
      draftDirty = reply.value !== data.queued_draft || noteCards.count() > 0;
    } else if (!draftDirty || reply.value === data.queued_draft) {
      reply.value = data.queued_draft;
      draftDirty = false;
    }
    Sym.clearError();
    showQueued({ token: token, draft: data.queued_draft }, data.queued_html);
  }

  function queueReply() {
    setQueueMenu(false);
    if (sending || queued) {
      return;
    }
    var finishing =
      typeof Sym.finishDictation === "function" ? Sym.finishDictation() : null;
    if (!finishing) {
      submitQueue();
      return;
    }
    sending = true;
    applyBusyState();
    sendInFlight = finishing.then(
      function () {
        sending = false;
        sendInFlight = null;
        applyBusyState();
        submitQueue();
      },
      function () {
        sending = false;
        sendInFlight = null;
        applyBusyState();
      }
    );
  }

  function submitQueue() {
    if (uploadBusy) {
      Sym.showError("Files are still uploading.");
      return;
    }
    noteCards.commitOpenEditor();
    var text = reply.value;
    var body = assembleBody(text);
    if (!body.trim()) {
      Sym.showError("Write a reply first.");
      reply.focus();
      return;
    }
    requestedQueueToken = newSendToken();
    var payload = {
      body: body,
      token: requestedQueueToken,
      turn: turn,
      draft: text,
    };
    var answers = questionCards.answers();
    if (answers) {
      payload.answers = answers;
    }
    var notes = noteCards.snapshot(lastCommentId);
    if (notes) {
      payload.notes = notes;
    }
    var model = chosenModel();
    if (model !== null) {
      payload.model = model;
    }
    sending = true;
    lockComposer(true);
    applyBusyState();
    window.clearTimeout(draftTimer);
    draftDirty = false;
    draftQueued = false;
    var wait = draftInFlight || Promise.resolve();
    sendInFlight = wait
      .then(function () {
        return Sym.postJSON(queueUrl, payload);
      })
      .then(function (data) {
        Sym.clearError();
        if (data.queued_delivered) {
          queued = { token: payload.token, draft: text };
        }
        applyQueue(data);
      })
      .catch(function (error) {
        Sym.showError(error.message);
        // The server may have taken the request, even delivered the reply.
        queued = { token: payload.token, draft: text, unconfirmed: true };
        draftDirty = true;
      })
      .finally(function () {
        queueVersion += 1;
        sending = false;
        sendInFlight = null;
        if (!queued) {
          lockComposer(false);
        }
        applyBusyState();
        if (draftDirty) {
          saveDraft();
        }
        poll();
      });
  }

  function cancelQueued() {
    if (!queued || cancellingQueue) {
      return;
    }
    cancellingQueue = true;
    Sym.postJSON(queueUrl + "/cancel", { token: queued.token })
      .then(function (data) {
        Sym.clearError();
        // A refusal means it was already sent or released; the poll says which.
        if (data.cancelled && queued) {
          showQueued(null, "");
          reply.focus();
        }
      })
      .catch(function (error) {
        Sym.showError(error.message);
      })
      .finally(function () {
        queueVersion += 1;
        cancellingQueue = false;
        poll();
      });
  }

  function applyBusyState() {
    /* Dictation owns the state actions and Retry: Send is what ends a
     * recording and posts the final text, so it keeps its own rule.  The poll
     * replaces the action and menu fragments, which is why this runs after
     * every replacement and again whenever dictation.js reports a start or an
     * end, reading the buttons currently in the DOM rather than a snapshot. */
    var dictating = Sym.dictation.active;
    var busy = uploadBusy || sending || Boolean(queued && queued.unconfirmed);
    // The state actions are only ever gated by a recording: the server renders
    // them enabled, while Send, the one control with a server-side disabled
    // state, is skipped here and handled below.
    document
      .querySelectorAll(
        "#composer-actions button[type=submit], #state-menu button[type=submit]"
      )
      .forEach(function (control) {
        if (control.id !== "act-send") {
          control.disabled = dictating;
        }
      });
    var button = sendButton();
    if (button) {
      button.disabled = busy || stateSendDisabled;
    }
    // The select follows Send's rule.  Send's server-rendered disabled state
    // lives in the actions fragment the poll replaces; the select sits outside
    // it, so this is what carries a state change over to it.
    var select = modelSelect();
    if (select) {
      select.disabled = busy || stateSendDisabled;
    }
    // Retry is the error alert's own action now; every copy follows the same
    // rule whether or not the page currently shows it.
    document.querySelectorAll("[data-retry]").forEach(function (control) {
      control.disabled = busy || dictating;
    });
    syncQueueControls();
    var reason = reasonElement();
    if (!reason) {
      return;
    }
    /* The upload warning is the slot's only content now: the server renders it
     * empty and hidden in every state, and this is the one writer. */
    if (uploadBusy) {
      reason.hidden = false;
      reason.textContent = "Files are still uploading.";
    } else {
      reason.hidden = true;
      reason.textContent = "";
    }
  }

  function onUploadBusy(busy) {
    uploadBusy = busy;
    applyBusyState();
  }

  function sendReply(event) {
    if (event) {
      event.preventDefault();
    }
    if (!reply || sending) {
      return;
    }
    /* A missing Send means the ticket is In Progress: the daemon would
     * discard a reply posted now, so no entry point may start one. */
    var button = sendButton();
    if (!button || button.disabled) {
      return;
    }
    /* Send is usable while dictation is recording: it stops the recording and
     * posts once Soniox has delivered the final text, so the send never races
     * the transcription.  `sending` covers the wait as well, which is what
     * makes a second Send, or Ctrl+Enter, during the wait a no-op.  A failed
     * recording rejects: its error is already shown, the confirmed text stays
     * in the box, and no reply is posted.  submitReply rechecks Send after the
     * wait, because a poll can swap the action bar for Stop in between. */
    var finishing =
      typeof Sym.finishDictation === "function" ? Sym.finishDictation() : null;
    if (!finishing) {
      submitReply();
      return;
    }
    sending = true;
    applyBusyState();
    sendInFlight = finishing.then(
      function () {
        sending = false;
        sendInFlight = null;
        applyBusyState();
        submitReply();
      },
      function () {
        sending = false;
        sendInFlight = null;
        applyBusyState();
      },
    );
  }

  /* The normal Send path: every rule applies to the text as it is once any
   * dictation has finished. */
  function submitReply() {
    var button = sendButton();
    if (!button || button.disabled) {
      return;
    }
    if (uploadBusy) {
      // A second file can still be queued or a remove can still be in flight.
      Sym.showError("Files are still uploading.");
      return;
    }
    /* An open note editor is part of what this Send posts.  Commit it before
     * the body and the attempt snapshot are built: a new or edited note is
     * saved, an empty new note is cancelled, and an existing note emptied
     * keeps the text it had, which is what Cancel does. */
    noteCards.commitOpenEditor();
    var text = reply.value;
    var body = assembleBody(text);
    if (!body.trim()) {
      Sym.showError("Write a reply first.");
      reply.focus();
      return;
    }
    sending = true;
    if (uploader) {
      // No attachment may change while the reply that names them is in flight.
      uploader.setLocked(true);
    }
    // The cards whose answers are in this body must not change mid-send: an
    // edit made now would be discarded when the commit retires them.  Notes
    // follow the same rule.
    questionCards.setLocked(true);
    noteCards.setLocked(true);
    applyBusyState();
    window.clearTimeout(draftTimer);
    draftDirty = false;
    draftQueued = false;
    var model = chosenModel();
    var token = sendToken;
    // Keep the first text and the reply it answered for this token across
    // retries, so a duplicate response retires the reply that actually
    // committed rather than whatever reply is on screen now.
    var currentReply = questionCards.activeReplyId();
    var firstText =
      sendAttempt && sendAttempt.token === token ? sendAttempt.text : text;
    var attemptReply =
      sendAttempt && sendAttempt.token === token
        ? sendAttempt.replyId
        : currentReply;

    // Let an in-flight autosave finish first: the server clears the draft as
    // part of sending, and a late save must not put the sent text back.
    var wait = draftInFlight || Promise.resolve();
    sendInFlight = wait
      .then(function () {
        /* A poll can swap Send for Stop while the autosave or a dictation
         * finishes.  Posting then would be a reply the daemon discards, so
         * check that Send still exists right before the request.  It is
         * disabled by this very send, so only its presence is meaningful. */
        if (!sendButton()) {
          draftDirty = true;
          return null;
        }
        // Recorded only now, right before a request is really made: an
        // attempt stopped here must not make a later Send of edited text
        // treat that edited text as the one that committed.
        sendAttempt = { token: token, text: firstText, replyId: attemptReply };
        var payload = {
          body: body,
          token: token,
        };
        if (model !== null) {
          payload.model = model;
        }
        return Sym.postJSON(replyUrl, payload);
      })
      .then(function (data) {
        if (data === null) {
          return;
        }
        // On a duplicate, the committed reply is the first attempt's text,
        // not necessarily this request's body: clear only when the textarea
        // still holds exactly that.  Otherwise the edited text stays for the
        // user to send again with the fresh token.
        var committed = data && data.duplicate ? firstText : text;
        if (reply.value === committed) {
          editedHere = false;
          reply.value = "";
          Sym.hideSaved("saved");
        } else {
          draftDirty = true;
        }
        // Retire only the answers that committed: a duplicate may name an
        // earlier reply, and a newer reply's unsent answers must survive.
        var committedReply = data && data.duplicate ? attemptReply : currentReply;
        questionCards.sent(committedReply);
        if (committedReply !== currentReply) {
          // This Send cancelled the autosave but consumed an older reply's
          // answers, so the visible reply's answers were never posted.  Save
          // them from the finally for the next visit.
          draftDirty = true;
        }
        /* A committed Send consumed the notes, original or duplicate alike,
         * and the store cleared the stored copy in the same transaction.
         * Clearing here leaves nothing for the poll that brings this Send's
         * comment to clear, and marks the notes unchanged so no empty
         * snapshot is written. */
        noteCards.clear();
        if (
          data &&
          !data.duplicate &&
          data.comment_id &&
          !seenConsumingIds[data.comment_id]
        ) {
          skipConsumingId = data.comment_id;
        }
        if (pendingList) {
          pendingList.innerHTML = "";
          pendingList.hidden = true;
        }
        if (data && data.token) {
          // Never reuse an accepted token: the next reply would be dropped as
          // a duplicate of this one.
          sendToken = data.token;
        }
        sendAttempt = null;
        Sym.clearError();
        // The sender wants to see what they sent, even from far up the
        // thread.  The poll then appends it at the bottom and, finding the
        // page there, keeps it in view.
        scrollToBottom();
        poll();
      })
      .catch(function (error) {
        Sym.showError(error.message);
        draftDirty = true;
      })
      .finally(function () {
        sending = false;
        sendInFlight = null;
        if (uploader) {
          uploader.setLocked(false);
        }
        questionCards.setLocked(false);
        noteCards.setLocked(false);
        applyBusyState();
        if (draftDirty) {
          saveDraft();
        }
      });
  }

  /* Retry posts the fixed "Retry." comment instead of the composer text.  It
   * uses its own token field and rotates only that one: if a Retry response
   * is lost, the next Send must not reuse Retry's token (the server would
   * report it as a duplicate and the browser would clear a reply that never
   * posted), and the reverse must not happen either.  Double taps are still
   * blocked by the shared sending flag and the disabled button.  The textarea
   * and pending files are deliberately untouched. */
  function retryReply(event, button) {
    if (event) {
      event.preventDefault();
    }
    if (!composer || sending) {
      return;
    }
    /* The button may be a fresh one the poll appended: its disabled state can
     * be stale, so the live gates are checked here too. */
    if (uploadBusy || Sym.dictation.active) {
      return;
    }
    var alert = button ? button.closest(".alert--error") : null;
    if (alert && alert.hasAttribute("data-retried")) {
      return;
    }
    if (button && button.disabled) {
      return;
    }
    /* Retry tokens belong to the alert that used them: a newer alert is a new
     * failure and must not replay an older alert's token, which the server
     * would treat as a duplicate of a retry whose response was lost. */
    if (retryTokenAlert !== alert) {
      retryToken = newSendToken();
      retryTokenAlert = alert;
    }
    var payload = { retry_token: retryToken };
    var model = chosenModel();
    if (model !== null) {
      payload.model = model;
    }
    sending = true;
    applyBusyState();
    sendInFlight = Sym.postJSON(retryUrl, payload)
      .then(function (data) {
        if (data && data.retry_token) {
          retryToken = data.retry_token;
        }
        Sym.clearError();
        // This alert has had its retry; a poll that still reports the failed
        // turn must not offer it again.  A newer error alert is unmarked and
        // will offer it when the flag is true.
        if (alert) {
          alert.setAttribute("data-retried", "");
        }
        syncRetry();
        // Same as Send: the user should see the Retry comment they posted.
        scrollToBottom();
        poll();
      })
      .catch(function (error) {
        Sym.showError(error.message);
      })
      .finally(function () {
        sending = false;
        sendInFlight = null;
        applyBusyState();
        if (draftDirty) {
          saveDraft();
        }
      });
  }

  /* ---------- poll ---------- */

  function noteActivity() {
    lastActivity = Date.now();
  }

  function pageActive() {
    return (
      !document.hidden &&
      document.hasFocus() &&
      Date.now() - lastActivity < ACTIVE_INTERVAL
    );
  }

  function appendEntries(html) {
    var wasAtBottom = nearBottom();
    // Entries land above the steps block, which sits above the working line:
    // what the agent said, then what it is doing now.
    var anchor =
      document.getElementById("steps") || document.getElementById("working");
    if (anchor) {
      anchor.insertAdjacentHTML("beforebegin", html);
    } else {
      thread.insertAdjacentHTML("beforeend", html);
    }
    Sym.formatTimes(thread);
    if (wasAtBottom) {
      scrollToBottom();
    } else {
      showJump(true);
    }
  }

  /* ---------- the running turn's steps ---------- */

  /* Last five unless the reader asked for all; the stylesheet does the
   * hiding, so a step arriving while the list is open needs no re-render. */
  var STEPS_PREVIEW = 5;

  function renderStepsControl() {
    var more = document.getElementById("steps-more");
    if (!more) {
      return;
    }
    // The control counts the lines still on the page, not the server's step
    // count: a step a later tool call replaced is not there to reveal.
    var count = stepsItemCount();
    // With five or fewer there is nothing to reveal, and once the reader asked
    // for everything the control has no other job: it is not a toggle, because
    // the open list stays open until the turn ends.
    more.hidden = stepsExpanded || count <= STEPS_PREVIEW;
    var label = "Show all " + count + " steps";
    if (more.textContent !== label) {
      more.textContent = label;
    }
  }

  function stepsItemCount() {
    var list = document.getElementById("steps-list");
    return list ? list.children.length : 0;
  }

  /* A run of consecutive tool calls shows as its newest call: every tool item
   * directly followed by another tool item is removed.  Scanned backwards so
   * an earlier call sees the surviving end of its run, not a removed sibling.
   * Text ends a run, and a replace starts from freshly rendered items. */
  function collapseToolRuns(list) {
    for (var index = list.children.length - 2; index >= 0; index -= 1) {
      var item = list.children[index];
      var next = list.children[index + 1];
      if (
        item.classList.contains("step--tool") &&
        next.classList.contains("step--tool")
      ) {
        item.remove();
      }
    }
  }

  function resetSteps() {
    var block = document.getElementById("steps");
    var list = document.getElementById("steps-list");
    if (list) {
      list.innerHTML = "";
    }
    if (block) {
      block.classList.remove("steps--all");
      block.hidden = true;
    }
    stepsTurn = "";
    stepsLast = 0;
    stepsExpanded = false;
    renderStepsControl();
  }

  function applySteps(data) {
    if (!data.working_html) {
      // The turn ended or the ticket left In Progress: its steps go with it.
      resetSteps();
      return;
    }
    var block = document.getElementById("steps");
    var list = document.getElementById("steps-list");
    if (!block || !list) {
      return;
    }
    // Same rule as the working line: keep a reader at the bottom there, never
    // move one who scrolled up.  Steps have no "Jump to latest" of their own.
    var wasAtBottom = nearBottom();
    if (data.steps_replace) {
      // A new turn, or a cursor too old to fill by appending.  A replace for
      // the same turn is a tab that slept past the window, so the reader's
      // "show all" choice still holds; a new turn starts collapsed.
      var sameTurn = Boolean(stepsTurn) && data.steps_turn === stepsTurn;
      list.innerHTML = data.steps_html;
      if (!sameTurn) {
        stepsExpanded = false;
        block.classList.remove("steps--all");
      }
    } else if (data.steps_html) {
      list.insertAdjacentHTML("beforeend", data.steps_html);
    } else {
      return;
    }
    collapseToolRuns(list);
    // The cursor follows the server's step numbers even when an item was just
    // removed: the page's own count is only for the control and the block.
    stepsTurn = data.steps_turn || "";
    stepsLast = data.steps_last || 0;
    block.hidden = stepsItemCount() === 0;
    renderStepsControl();
    if (wasAtBottom) {
      scrollToBottom();
    }
  }

  /* The compact bar holds a copy of the state tag with its own id, so the poll
   * cannot patch it with data.state_html: that fragment carries the real id,
   * and two elements may not share one.  Copying the rendered class and label
   * keeps the two in step without parsing the fragment.  The Needs Input dot
   * is not copied: the poll updates every [data-needs-input-dot] itself. */
  function syncCompactState() {
    var source = document.getElementById("state-tag");
    var copy = document.getElementById("compact-state-tag");
    if (!source || !copy) {
      return;
    }
    copy.className = source.className;
    copy.textContent = source.textContent;
  }

  /* The state menu is a disclosure: one icon button toggles a small list of
   * the actions the server offers for the current state.  The list is
   * replaced by the poll, so its open state never outlives the state it
   * described.  The items stay out of the visibility check in app.js: a closed
   * menu still means the server offers that action, and the shortcut must not
   * depend on whether the list is painted. */
  function closeStateMenu(focusButton) {
    var menu = document.getElementById("state-menu");
    var button = document.getElementById("state-menu-button");
    if (!menu || menu.hidden) {
      return;
    }
    menu.hidden = true;
    if (button) {
      button.setAttribute("aria-expanded", "false");
      if (focusButton) {
        button.focus();
      }
    }
  }

  function toggleStateMenu() {
    var menu = document.getElementById("state-menu");
    var button = document.getElementById("state-menu-button");
    if (!menu || !button) {
      return;
    }
    var open = menu.hidden;
    menu.hidden = !open;
    button.setAttribute("aria-expanded", open ? "true" : "false");
    if (open) {
      var first = menu.querySelector("button");
      if (first) {
        first.focus();
      }
    }
  }

  /* Retry is offered by the newest error alert only.  Entries are appended,
   * never re-rendered, so an alert that used to be the newest keeps its
   * button; this runs after every poll and shows exactly one.  An alert that
   * has already been retried keeps its marker and never offers it again, even
   * if the daemon has not transitioned yet and the flag is still true; a
   * newer error appended later is unmarked and gets the button again. */
  function syncRetry() {
    var alerts = thread.querySelectorAll(".alert--error");
    var newest = alerts.length ? alerts[alerts.length - 1] : null;
    document.querySelectorAll("[data-retry]").forEach(function (button) {
      var offered =
        retryFlag &&
        newest &&
        button.closest(".alert--error") === newest &&
        !newest.hasAttribute("data-retried");
      button.hidden = !offered;
    });
  }

  /* A comment this page did not post consumed the composer. */
  function consumeElsewhere(body, hadEdits) {
    // A daemon older than this script sends no bodies to compare with.
    if (!hadEdits || body === undefined) {
      noteCards.clear();
      return;
    }
    noteCards.consume(body);
    if (!reply || sending || queued) {
      return;
    }
    var text = reply.value.trim();
    if (!text) {
      return;
    }
    if (body === text || body.endsWith("\n\n" + text)) {
      reply.value = "";
      draftDirty = false;
      editedHere = false;
    } else {
      // The server dropped its copy with that comment.
      scheduleDraft();
    }
  }

  function apply(data, pollQueueVersion) {
    baseTitle = data.page_title || baseTitle;
    Sym.setTitle(baseTitle, data.needs_input_count || 0);

    if (Boolean(data.has_composer) !== hasComposer) {
      // The ticket gained or lost its composer: the footer changes shape, and
      // patching it would mean re-rendering the textarea.
      window.location.reload();
      return;
    }

    retryFlag = Boolean(data.retry);
    main.setAttribute("data-retry-flag", retryFlag ? "1" : "0");

    if (data.title && titleEl && titleEl.textContent !== data.title) {
      titleEl.textContent = data.title;
    }
    var compactTitle = document.getElementById("compact-title");
    if (data.title && compactTitle && compactTitle.textContent !== data.title) {
      compactTitle.textContent = data.title;
    }

    // The Model row is the stored model; a Send that changed it should show
    // here without a reload.
    var modelEl = document.getElementById("ticket-model");
    if (modelEl && data.model && modelEl.textContent !== data.model) {
      modelEl.textContent = data.model;
    }

    // The Context row is the newest agent reply's count, and can only move
    // when a reply lands, which the poll sees without a reload.
    var contextEl = document.getElementById("ticket-context");
    if (contextEl && typeof data.context === "string" &&
        contextEl.textContent !== data.context) {
      contextEl.textContent = data.context;
    }

    // The Last ran on row follows the same reply's reported model.
    var lastRanOnEl = document.getElementById("ticket-last-ran-on");
    if (lastRanOnEl && typeof data.last_ran_on === "string" &&
        lastRanOnEl.textContent !== data.last_ran_on) {
      lastRanOnEl.textContent = data.last_ran_on;
    }

    // The composer's select follows the stored model too, unless the user has
    // picked one of their own: a deliberate choice is not overwritten.
    var selectEl = modelSelect();
    if (selectEl && !modelTouched) {
      var storedModel = data.composer_model || "";
      if (selectEl.value !== storedModel) {
        selectEl.value = storedModel;
      }
    }

    if (data.state_html !== stateHtml) {
      var tag = document.getElementById("state-tag");
      if (tag) {
        tag.outerHTML = data.state_html;
      }
      stateHtml = data.state_html;
      syncCompactState();
    }

    // The Voice mode link appears once the ticket has an agent reply to read
    // and leaves with the state, so a turn that finishes while the page is
    // open offers it without a reload.  It is deliberately not inside the
    // state tag (the compact bar copies that tag's text), so it is inserted
    // beside the tag, or removed when the server says there is none.
    if (data.voice_html !== voiceHtml) {
      var voiceLink = document.getElementById("voice-link");
      if (data.voice_html) {
        if (voiceLink) {
          voiceLink.outerHTML = data.voice_html;
        } else {
          var stateTag = document.getElementById("state-tag");
          if (stateTag) {
            stateTag.insertAdjacentHTML("afterend", data.voice_html);
          }
        }
      } else if (voiceLink) {
        voiceLink.remove();
      }
      voiceHtml = data.voice_html;
    }

    // Done and Parked share the read-only bar, so a ticket another tab moved
    // from one to the other keeps the same footer: only the sentence changes.
    var readOnlyText = document.getElementById("readonly-text");
    if (
      readOnlyText &&
      typeof data.read_only_text === "string" &&
      readOnlyText.textContent !== data.read_only_text
    ) {
      readOnlyText.textContent = data.read_only_text;
    }

    if (actionsEl && data.actions_html !== actionsHtml) {
      actionsEl.innerHTML = data.actions_html;
      actionsHtml = data.actions_html;
      // Read the server's Send state and reason before busy overrides them;
      // otherwise a busy-disabled button would be remembered as the server's
      // state and stay disabled after the upload settled.
      captureServerSendState();
      applyBusyState();
    }

    if (formsEl && data.state_forms_html !== formsHtml) {
      formsEl.innerHTML = data.state_forms_html;
      formsHtml = data.state_forms_html;
    }

    if (stateMenuWrap) {
      var nextMenu = normalizedFragment(data.state_menu_html);
      if (nextMenu !== stateMenuHtml) {
        // Replacing the wrapper closes any open menu and drops the old
        // state's items in one go; the new items are disabled again below if
        // a recording is running.
        stateMenuWrap.innerHTML = data.state_menu_html;
        stateMenuHtml = nextMenu;
        applyBusyState();
      }
    }

    if (data.working_html !== workingHtml) {
      workingHtml = data.working_html;
      // The indicator follows the same rule as appended entries: it keeps a
      // reader at the bottom there, and never moves one who scrolled up.
      var workingWasAtBottom = nearBottom();
      var existing = document.getElementById("working");
      if (data.working_html) {
        if (existing) {
          existing.outerHTML = data.working_html;
        } else {
          thread.insertAdjacentHTML("beforeend", data.working_html);
        }
        if (workingWasAtBottom) {
          scrollToBottom();
        }
      } else if (existing) {
        existing.remove();
      }
    }

    // After the working line, so a turn that just ended has already dropped
    // its steps from the page.
    applySteps(data);

    // The cursor only moves forward, and only past entries this page has
    // actually rendered.  An empty delta on an unknown anchor must not move
    // it: that would skip or replay comments.
    if (data.entries_html) {
      appendEntries(data.entries_html);
      if (data.last_comment_id) {
        lastCommentId = data.last_comment_id;
      }
    } else if (!lastCommentId && data.last_comment_id) {
      lastCommentId = data.last_comment_id;
    }
    /* A comment in this delta that consumed the composer cleared the stored
     * notes in the same transaction.  This page's own Send already cleared its
     * copy, so exactly that comment's id is skipped; another tab's Send still
     * clears.  Ids are remembered so a comment a poll rendered before the Send
     * response arrived is recognised as its own. */
    var hadEdits = editedHere || noteCards.isEditing();
    if (reply && !sending && pollQueueVersion === queueVersion) {
      applyQueue(data);
    }
    var consuming = data.new_consuming_comment_ids || [];
    consuming.forEach(function (commentId) {
      if (commentId) {
        seenConsumingIds[commentId] = true;
      }
    });
    if (skipConsumingId) {
      var own = consuming.indexOf(skipConsumingId);
      if (own !== -1) {
        consuming = consuming.slice(0, own).concat(consuming.slice(own + 1));
        skipConsumingId = "";
      }
    }
    consuming.forEach(function (commentId) {
      var bodies = data.new_consuming_bodies || {};
      consumeElsewhere(bodies[commentId], hadEdits);
    });
    // A poll can append a reply the notes' stored comment ids name, so the
    // cards are placed again; an anchored note whose DOM has not changed is
    // left where it is.
    noteCards.refresh();
    /* The summary of the newest agent reply is generated after the reply is
     * posted, so the entry was rendered with the first line of its text as
     * its label.  The poll carries the summary once it exists, and it replaces
     * that fallback here.  An empty summary is never written: it would blank a
     * label that the next poll may still be waiting to fill in. */
    if (data.reply_summary) {
      var newestReply = document.getElementById(data.reply_anchor);
      if (
        newestReply &&
        newestReply.getAttribute("data-outline") !== data.reply_summary
      ) {
        newestReply.setAttribute("data-outline", data.reply_summary);
      }
    }
    /* The poll can append an agent reply or a human entry, and it replaces the
     * action and menu bars.  Re-evaluate the active cards, the one Retry and
     * the busy/dictation gates after any of it, without a reload: an appended
     * error alert carries a fresh Retry button that has not been gated. */
    questionCards.refresh();
    syncRetry();
    applyBusyState();
    // Appended entries, and a working line or steps block that came or went,
    // change both how much there is to jump through and where the composer
    // sits.
    updateNav();
    /* Appended entries, a working line that came or went and a label that was
     * replaced are all changes to what the outline lists. */
    outline.update();
    markSeen(lastCommentId);
  }

  function schedule(delay) {
    window.clearTimeout(timer);
    timer = window.setTimeout(poll, delay === undefined ? POLL_INTERVAL : delay);
  }

  /* One poll at a time.  A timer tick, a visibility/online event and a
   * finished action all land here; two requests with the same cursor would
   * append the same comments twice.  A refresh requested while one is in
   * flight runs exactly once more when it returns. */
  function poll() {
    if (document.hidden) {
      schedule();
      return;
    }
    if (polling) {
      pollQueued = true;
      return;
    }
    polling = true;
    var url = pollUrl + "?after=" + encodeURIComponent(lastCommentId);
    if (stepsTurn) {
      url +=
        "&turn=" + encodeURIComponent(stepsTurn) + "&step=" + stepsLast;
    }
    if (queued) {
      url += "&queued=" + encodeURIComponent(queued.token);
    }
    if (pageActive()) {
      url += "&active=1";
    }
    var pollQueueVersion = queueVersion;
    Sym.getJSON(url)
      .then(function (data) {
        Sym.showConn(false);
        apply(data, pollQueueVersion);
        // The server is reachable again: flush a save that failed offline.
        retryDraft();
      })
      .catch(function () {
        Sym.showConn(true);
      })
      .finally(function () {
        polling = false;
        if (pollQueued) {
          pollQueued = false;
          poll();
        } else {
          schedule();
        }
      });
  }

  /* ---------- actions ---------- */

  document.addEventListener("submit", function (event) {
    var form = event.target;
    if (!(form instanceof HTMLFormElement)) {
      return;
    }
    if (form === composer) {
      // Retry is a submit button in an error alert, associated with the
      // composer form; the submitter is what tells the two requests apart.
      if (event.submitter && event.submitter.hasAttribute("data-retry")) {
        retryReply(event, event.submitter);
      } else {
        sendReply(event);
      }
      return;
    }
    var url = form.getAttribute("data-api-state");
    if (!url) {
      return;
    }
    event.preventDefault();
    /* A recording refuses every state change: the actions are disabled, so
     * this only catches a submit that got past them (assistive technology, or
     * a fragment rendered before the gate was applied). */
    if (Sym.dictation.active) {
      return;
    }
    // The menu item that fired this is about to be replaced with the new
    // state's items; leaving it open would flash the old choices.
    closeStateMenu(false);
    var actionField = form.querySelector('input[name="action"]');
    var action = actionField ? actionField.value : "";
    stateActionsInFlight += 1;
    Sym.postJSON(url, { action: action })
      .then(function () {
        Sym.clearError();
        poll();
      })
      .catch(function (error) {
        Sym.showError(error.message);
      })
      .finally(function () {
        stateActionsInFlight -= 1;
      });
  });

  /* The menu opens on its button and closes on an outside click or Escape.
     Type-to-reply is untouched: with the menu open a plain key still reaches
     app.js, which focuses the reply box as it does on any page. */
  document.addEventListener("click", function (event) {
    if (event.target.closest("#queue-arrow")) {
      var menu = queueMenu();
      setQueueMenu(menu.hidden);
      if (!menu.hidden) {
        document.getElementById("queue-send").focus();
      }
      return;
    }
    if (event.target.closest("#queue-send")) {
      queueReply();
      return;
    }
    if (queueMenu() && !queueMenu().hidden) {
      setQueueMenu(false);
    }
    if (event.target.closest("#queued-cancel")) {
      cancelQueued();
      return;
    }
    if (event.target.closest("#state-menu-button")) {
      event.preventDefault();
      toggleStateMenu();
      return;
    }
    if (!event.target.closest("#state-menu-wrap")) {
      closeStateMenu(false);
    }
  });

  document.addEventListener("keydown", function (event) {
    if (event.key !== "Escape") {
      return;
    }
    if (queueMenu() && !queueMenu().hidden) {
      event.preventDefault();
      setQueueMenu(false);
      document.getElementById("queue-arrow").focus();
      return;
    }
    var menu = document.getElementById("state-menu");
    if (menu && !menu.hidden) {
      event.preventDefault();
      closeStateMenu(true);
    }
  });

  if (reply) {
    reply.addEventListener("input", scheduleDraft);
    reply.addEventListener("keydown", function (event) {
      /* Enter confirms an IME candidate, so it must not send the reply
         mid-composition. */
      if (event.isComposing) {
        return;
      }
      if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
        event.preventDefault();
        /* In Progress has no Send, and a reply there would be discarded by the
         * daemon: Ctrl+Enter is a no-op until Send exists and is enabled. */
        var button = sendButton();
        if (button && !button.disabled) {
          sendReply();
        }
      }
    });
  }

  if (Sym.upload && composer && uploadBase) {
    uploader = Sym.upload.init({
      form: composer,
      list: pendingList,
      picker: document.getElementById("composer-file"),
      button: document.getElementById("composer-attach"),
      getTarget: function () {
        return uploadBase + "?target=reply";
      },
      onBusyChange: onUploadBusy,
    });
  }

  var initialModelSelect = modelSelect();
  if (initialModelSelect) {
    initialModelSelect.addEventListener("change", function () {
      modelTouched = true;
    });
  }
  captureServerSendState();
  applyBusyState();
  /* A card change is a draft change: the same debounce, queue and "Saved"
   * indicator cover the answers, which ride with the text in one request.
   * The outline shows whether each section of the active reply is answered,
   * so it is told of the change as well. */
  questionCards.onChange = function () {
    scheduleDraft();
    outline.update();
  };
  questionCards.refresh();
  /* A note change is a draft change too.  questions.js's form validation is
   * re-run because it is what makes a notes-only Send bypass the required
   * textarea. */
  noteCards.onChange = function () {
    scheduleDraft();
    questionCards.refresh();
    outline.update();
  };
  /* An editor with text makes a notes-only Send possible before any note is
   * saved, so the form validation must follow it as it opens, changes and
   * closes. */
  noteCards.onEditing = function () {
    questionCards.refresh();
    syncQueueControls();
  };
  /* Cards are placed and their sections opened before the opening scroll, so
   * the page settles at the right place. */
  noteCards.refresh();
  if (queued) {
    showQueued(queued);
  }
  syncQueueControls();
  // The server already marked the initial newest error alert; this also
  // normalizes a page whose flag is false.
  syncRetry();
  /* A recording blocks the state actions and Retry; dictation.js calls this
   * when one starts and when it ends, and re-deriving the gate from the live
   * buttons is what keeps a poll's fresh render blocked mid-recording. */
  Sym.dictation.onChange = applyBusyState;

  /* A stale tab (a daemon restart happened under it) may reload only when
   * nothing the human typed or started would be lost: the reply has no
   * unsaved text, no save, Send, Retry or state action is in flight, no file
   * is uploading, nothing is being recorded or read aloud, no text field has
   * focus, and no failed upload waits to be retried (that file exists only in
   * its chip).  app.js asks again on every later response and on every poll,
   * so this becomes true on the first poll after the last of them settles. */
  function canReload() {
    return (
      !draftDirty &&
      !draftInFlight &&
      !draftRunning &&
      !draftQueued &&
      !sending &&
      stateActionsInFlight === 0 &&
      !uploadBusy &&
      !Sym.dictation.active &&
      !speechActive() &&
      !noteCards.isEditing() &&
      !textFieldFocused() &&
      !(uploader && uploader.hasRetryableFailure())
    );
  }
  Sym.setCanReload(canReload);

  if (jump) {
    jump.addEventListener("click", scrollToBottom);
  }

  if (navPrev && navNext) {
    navPrev.addEventListener("click", function () {
      jumpTo(-1);
    });
    navNext.addEventListener("click", function () {
      jumpTo(1);
    });
  }

  /* "Show all N steps": reveal the whole list for the rest of the turn.  The
   * block is always in the page, so one listener at load is enough. */
  var stepsMore = document.getElementById("steps-more");
  if (stepsMore) {
    stepsMore.addEventListener("click", function () {
      var block = document.getElementById("steps");
      stepsExpanded = true;
      if (block) {
        block.classList.add("steps--all");
      }
      renderStepsControl();
    });
  }

  if (sizeButton) {
    sizeButton.addEventListener("click", function () {
      var large = main.getAttribute("data-composer") !== "large";
      // Large mode can make <main> stop scrolling (at 1504 px up it sets
      // overflow: hidden), so pick the container before switching.
      var scroller = scrollElement();
      if (large) {
        main.setAttribute("data-composer", "large");
      } else {
        main.removeAttribute("data-composer");
      }
      sizeButton.setAttribute("aria-pressed", large ? "true" : "false");
      sizeButton.setAttribute(
        "aria-label",
        large ? "Make the composer small" : "Make the composer large"
      );
      showJump(false);
      if (large) {
        scroller.scrollTop = 0;
      }
    });
  }

  /* What makes the page "watched" is interaction.  Only user-driven events
   * count: scroll is deliberately absent because programmatic scrolling
   * (initial positioning, appending entries) would keep renewing the timer on
   * an unattended page, and wheel/touchstart already cover real scrolling. */
  document.addEventListener("keydown", noteActivity);
  document.addEventListener("pointerdown", noteActivity);
  document.addEventListener("touchstart", noteActivity, { passive: true });
  document.addEventListener("wheel", noteActivity, { passive: true });

  window.addEventListener("online", function () {
    retryDraft();
    poll();
  });
  /* Each layout has one scroll container and the other never fires: the
   * window below 800px, <main> from there up.  Both reach the same handler,
   * which reads whichever is the container, and the arrows follow the reading
   * position through its queueNav. */
  window.addEventListener("scroll", onScroll, { passive: true });
  main.addEventListener("scroll", onScroll, { passive: true });
  /* The baseline is also reset here so a resize that moves nothing still does
   * not leave a stale position behind.  The viewport size is deliberately not
   * recorded: the scroll event a clamped page fires may come next, and its
   * size comparison is what turns that jump into a non-gesture.  A resize is
   * not followed by one when the new container was already at rest, though, so
   * the header rule is applied here as well: a window widened from the phone
   * to the desktop layout starts with <main> at the top, header and all, and
   * a bar revealed before the resize would otherwise sit over it. */
  window.addEventListener("resize", function () {
    compactScroller = scrollElement();
    compactLastTop = compactScroller.scrollTop || 0;
    compactUp = 0;
    hideBarOverRealHead();
    updateNav();
    /* The same scroll position names a different stop once the thread has
     * reflowed, and a column that has just appeared has not been placed. */
    outline.update();
  });
  /* Scroll events reach the outline at the frame rate too; it queues one
     * placement per animation frame, as the arrows do. */
  main.addEventListener("scroll", outline.queueUpdate, { passive: true });
  document.addEventListener("visibilitychange", function () {
    if (!document.hidden) {
      markSeen(lastCommentId);
      poll();
    }
  });

  /* A window that sw.js opened from a notification has only this ticket in
   * its history, so Android Back would leave the app.  A CloseWatcher catches
   * that first Back and replaces the page with the list, so the next Back
   * leaves the app as if it had opened on the list.  A history trick
   * (replaceState to "/" and pushState the ticket) was rejected: Chrome skips
   * entries that a page adds without a user tap, so Back would still exit.
   * The marker is removed at once so a reload does not arm this again.  On
   * desktop the watcher also takes the first unhandled Esc; that is accepted
   * because only notification windows get it.  Browsers without CloseWatcher
   * keep the default Back. */
  var pageParams = new URLSearchParams(window.location.search);
  if (pageParams.get("from") === "notification") {
    pageParams.delete("from");
    var remainingQuery = pageParams.toString();
    history.replaceState(
      history.state,
      "",
      window.location.pathname + (remainingQuery ? "?" + remainingQuery : "") + window.location.hash
    );
    if (typeof window.CloseWatcher === "function") {
      var backToList = new window.CloseWatcher();
      // Back can fire inside the autosave delay, so save the reply first, as
      // goToNextTicket in app.js does; a failed save stays on the ticket with
      // the error already shown.
      backToList.addEventListener("close", function () {
        Sym.flushDraft()
          .then(function (saved) {
            if (saved) {
              window.location.replace("/");
            }
          })
          .catch(function () {});
      });
    }
  }

  if ("scrollRestoration" in history) {
    history.scrollRestoration = "manual";
  }
  initialScroll();
  // The opening scroll is downward or instant, never a gesture: start from
  // where the page settled so it cannot pass for one.
  compactScroller = scrollElement();
  compactLastTop = compactScroller.scrollTop || 0;
  updateNav();
  /* The outline marks the stop the reader is in, so it is first placed after
   * the opening scroll rather than at the top of the thread. */
  outline.update();
  /* The composer's height and the thread's length both move the arrows: a
     growing textarea lifts them, a poll that appends a reply can make the
     thread scrollable.  A ResizeObserver catches the changes no event reports,
     such as the large-composer switch. */
  if (typeof window.ResizeObserver === "function") {
    var navObserver = new window.ResizeObserver(function () {
      updateNav();
    });
    navObserver.observe(thread);
    var observedAnchor = navAnchor();
    if (observedAnchor) {
      navObserver.observe(observedAnchor);
    }
  }
  markSeen(lastCommentId);
  schedule(0);
})();

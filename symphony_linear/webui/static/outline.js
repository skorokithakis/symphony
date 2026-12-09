/* The conversation outline in the ticket page's header column.
 *
 * One item per stop of the thread (the ticket text, the human messages and
 * the agent replies), the section titles of the reply being read under its
 * item, and a last item for the running turn's working line.  It is built
 * here from the thread's entries in the browser, never on the server: the
 * poll appends entries without re-rendering the page, and whether a question
 * card is answered exists only in questions.js.  ticket.js calls update()
 * after the opening scroll, after every poll and when an answer changes; this
 * file queues its own placement while <main> scrolls.
 *
 * Rules it keeps:
 *  - nothing is measured or scrolled while the column is not displayed (below
 *    1504 px), where the stylesheet hides the outline;
 *  - the reading position is ticket.js's own notion (Sym.stops), so the item
 *    marked here is the one Alt+Up / Alt+Down would act on, and a click jumps
 *    through the same instant, clamped scroll as those arrows;
 *  - the current item is kept in view by scrolling the outline's own box.
 *    scrollIntoView is never used: it scrolls every ancestor, <main>
 *    included, and would move the thread under the reader;
 *  - it never takes focus.  The items are buttons, so the keyboard reaches
 *    them, and a click only scrolls.
 */
(function () {
  "use strict";

  var Sym = window.Sym;
  var questions = window.SymQuestions;
  var main = document.getElementById("ticket");
  var thread = document.getElementById("thread");
  var outline = document.getElementById("outline");
  if (!Sym || !questions || !main || !thread || !outline) {
    return;
  }

  var list = document.getElementById("outline-list");
  var countElement = document.getElementById("outline-count");
  /* The list item whose stop the reader is in, and the sub-item of the
   * section being read inside it.  Only the current item lists its sections,
   * so these two decide where the sub-items live. */
  var currentItem = null;
  /* The stop currentItem lists, kept beside it: the two change together in
   * position() and nowhere else, so the answer states are refreshed against
   * the very stop the sub-items were built from, never against whatever stop
   * is current by the time sync() runs (a scroll and a poll can land in either
   * order between two placements). */
  var currentStop = null;
  var currentSub = null;
  /* A stop whose start sits this close to the reading edge counts as reached,
   * the same tolerance ticket.js's arrows use, so a section just jumped to is
   * the marked one at once. */
  var EDGE_TOLERANCE = 2;

  /* The column layout is the one that displays the outline, so the
   * stylesheet's decision is read instead of the window's width: the 1504 px
   * breakpoint then lives in symphony.css alone.  The large composer hides
   * the outline again, because its thread cannot scroll. */
  function displayed() {
    return window.getComputedStyle(outline).display !== "none";
  }

  /* Whether the header is the column: symphony.css makes it sticky there and
   * only there.  Details and the column's height follow the column, not the
   * outline, which the large composer hides. */
  var head = main.querySelector(".thead");
  function inColumn() {
    return window.getComputedStyle(head).position === "sticky";
  }

  function activeReplyEntry() {
    var commentId = questions.activeReplyId();
    return commentId ? document.getElementById("reply-" + commentId) : null;
  }

  function sectionsOf(stop) {
    return Array.prototype.slice.call(
      stop.querySelectorAll(".md > .secs > details.sec")
    );
  }

  /* The last section whose summary sits at or above the reading edge, or -1
   * while the reader is still in the reply's text above the first section. */
  function currentSectionIndex(sections) {
    var edge = main.getBoundingClientRect().top + EDGE_TOLERANCE;
    var index = -1;
    sections.forEach(function (section, position) {
      if (section.getBoundingClientRect().top <= edge) {
        index = position;
      }
    });
    return index;
  }

  /* ---------- items ---------- */

  function span(className) {
    var element = document.createElement("span");
    element.className = className;
    return element;
  }

  function button(className) {
    var element = document.createElement("button");
    element.type = "button";
    element.className = className;
    return element;
  }

  /* One stop's item: who, the New badge and the time on a first line, the
   * entry's outline label clamped to one line under it. */
  function buildStopItem(index) {
    var item = document.createElement("li");
    var control = button("outline-item");
    var who = span("outline-who");
    var badge = span("new");
    badge.textContent = "New";
    var time = span("outline-time");
    var line = span("outline-line");
    control.appendChild(who);
    control.appendChild(badge);
    control.appendChild(time);
    control.appendChild(line);
    item.appendChild(control);
    item.__parts = { who: who, badge: badge, time: time, line: line };
    control.__stopIndex = index;
    return item;
  }

  function syncStopItem(item, stop) {
    var parts = item.__parts;
    var who = stop.querySelector(".who").textContent;
    /* The entry's own formatted time, read from its header rather than
     * formatted again: it is already in the reader's time zone. */
    var time = stop.querySelector(".entry-h time").textContent;
    var label = stop.getAttribute("data-outline") || "";
    var isNew = Boolean(stop.querySelector(".entry-h .new"));
    if (parts.who.textContent !== who) {
      parts.who.textContent = who;
    }
    if (parts.time.textContent !== time) {
      parts.time.textContent = time;
    }
    parts.badge.hidden = !isNew;
    parts.line.textContent = label;
    parts.line.hidden = label === "";
  }

  /* The working line is not a stop: it has no who or time, just its text. */
  function buildWorkingItem() {
    var item = document.createElement("li");
    item.appendChild(button("outline-item outline-item--working"));
    return item;
  }

  /* The sections of one reply as sub-items.  An entry is never re-rendered,
   * so its sections are fixed once it is in the page: the list is built once
   * per item and only the answer states change afterwards.  The state is
   * shown for the active reply alone, the newest agent reply while its
   * question cards are live, and comes from questions.js's one answer rule. */
  /* The sub-list of an item, or null while it has none: the item's button is
   * an element child too, so the last child alone does not tell. */
  function subListOf(item) {
    var subs = item.lastElementChild;
    return subs && subs.classList.contains("outline-subs") ? subs : null;
  }

  function syncSections(item, stop) {
    var sections = sectionsOf(stop);
    if (!sections.length) {
      clearSections(item);
      return;
    }
    var subs = subListOf(item);
    if (!subs) {
      subs = document.createElement("ul");
      subs.className = "outline-subs";
      sections.forEach(function (section) {
        var row = document.createElement("li");
        var control = button("outline-sub");
        var title = span("outline-sub-t");
        var state = span("outline-state");
        title.textContent = section.querySelector(".sec-t").textContent;
        control.appendChild(title);
        control.appendChild(state);
        control.__section = section;
        row.appendChild(control);
        subs.appendChild(row);
      });
      item.appendChild(subs);
    }
    var activeReply = activeReplyEntry();
    Array.prototype.forEach.call(subs.children, function (row, index) {
      var section = sections[index];
      var state = row.firstChild.lastChild;
      var cards =
        activeReply === stop ? section.querySelectorAll(".qcard") : [];
      if (!cards.length) {
        state.hidden = true;
        return;
      }
      var answered = Array.prototype.every.call(cards, questions.isAnswered);
      state.hidden = false;
      state.textContent = answered ? "answered" : "not answered";
      state.classList.toggle("is-answered", answered);
    });
  }

  function clearSections(item) {
    var subs = subListOf(item);
    if (subs) {
      subs.remove();
    }
  }

  /* ---------- the list ---------- */

  /* Bring the list in step with the thread: an item per stop, the sub-items
   * of the current reply, the working line's item and the turn count. */
  function sync() {
    var stops = Sym.stops.all();
    var working = document.getElementById("working");
    var workingItem = list.lastElementChild;
    if (
      workingItem &&
      !workingItem.firstChild.classList.contains("outline-item--working")
    ) {
      workingItem = null;
    }
    stops.forEach(function (stop, index) {
      var item = list.children[index];
      /* A new stop goes before the working line's item, which is always last. */
      if (!item || item === workingItem) {
        item = buildStopItem(index);
        list.insertBefore(item, workingItem);
      }
      syncStopItem(item, stop);
    });
    if (working) {
      if (!workingItem) {
        workingItem = buildWorkingItem();
        list.appendChild(workingItem);
      }
      var text = working.textContent;
      if (workingItem.firstChild.textContent !== text) {
        workingItem.firstChild.textContent = text;
      }
    } else if (workingItem) {
      workingItem.remove();
    }
    countElement.textContent =
      stops.length + (stops.length === 1 ? " turn" : " turns");
    if (currentItem) {
      syncSections(currentItem, currentStop);
    }
  }

  /* Scroll the outline's own box, and nothing else, until the element is
   * inside it. */
  function reveal(element) {
    var box = outline.getBoundingClientRect();
    var rect = element.getBoundingClientRect();
    if (rect.top < box.top) {
      outline.scrollTop -= box.top - rect.top;
    } else if (rect.bottom > box.bottom) {
      outline.scrollTop += rect.bottom - box.bottom;
    }
  }

  /* The stop the outline marks as the one being read.  This is the arrows'
   * current stop (Sym.stops.currentIndex) with one exception, deliberately
   * made here and not in ticket.js so the arrows keep their behaviour: at the
   * end of the thread it is the last stop.  The page opens there and a human
   * comes back there after every turn, and the newest reply, the one whose
   * sections and answer states matter, is often too short to reach the reading
   * edge, so the edge rule alone would leave the stop before it marked.  The
   * arrows need the edge rule because a jump must not select a stop it cannot
   * reach.  "At its end" allows the same two pixels as the reading edge, so a
   * sub-pixel remainder does not count as more to read.  A thread shorter
   * than its scroll area is at its end too, which is right: its last message
   * is then on screen. */
  function readingIndex(stops) {
    var index = Sym.stops.currentIndex();
    var atEnd =
      main.scrollTop + main.clientHeight >= main.scrollHeight - EDGE_TOLERANCE;
    return atEnd ? stops.length - 1 : index;
  }

  /* Show an item together with its sections when the outline's box can hold
   * them, and its own row otherwise.  The whole list item comes first and the
   * row second: with many sections the list item is taller than the box, and
   * revealing its end alone would push the marked row out of the top. */
  function revealItem(item) {
    reveal(item);
    reveal(item.firstChild);
  }

  /* Mark the stop the reader is in and the section being read in it, listing
   * that reply's sections under its item.  A reader above the first stop has
   * no current item.  The section mark keeps the reading-edge rule: the last
   * section reached, so a reply whose sections are all still below the edge
   * has none marked. */
  function position() {
    if (!displayed()) {
      return;
    }
    var stops = Sym.stops.all();
    var index = readingIndex(stops);
    var item = index < 0 ? null : list.children[index];
    if (item !== currentItem) {
      if (currentItem) {
        currentItem.firstChild.removeAttribute("aria-current");
        clearSections(currentItem);
      }
      currentSub = null;
      currentItem = item;
      currentStop = index < 0 ? null : stops[index];
      if (item) {
        item.firstChild.setAttribute("aria-current", "true");
        syncSections(item, stops[index]);
        revealItem(item);
      }
    }
    if (!item) {
      return;
    }
    var subs = subListOf(item);
    if (!subs) {
      return;
    }
    var sectionIndex = currentSectionIndex(sectionsOf(stops[index]));
    var sub =
      sectionIndex < 0 ? null : subs.children[sectionIndex].firstChild;
    if (sub !== currentSub) {
      if (currentSub) {
        currentSub.removeAttribute("aria-current");
      }
      currentSub = sub;
      if (sub) {
        sub.setAttribute("aria-current", "true");
        reveal(subs.children[sectionIndex]);
      }
    }
  }

  /* Bring the current item, and the section being read in it, back inside
   * the outline's box.  The placement reveals them when the reading position
   * moves to another stop, but the box can also shrink under a marked item
   * that has not changed.  The section comes last, so when the box cannot
   * hold both rows it is the one that stays in view: it is the more exact
   * statement of where the reader is. */
  function revealCurrent() {
    if (!currentItem) {
      return;
    }
    revealItem(currentItem);
    if (currentSub) {
      reveal(currentSub.parentElement);
    }
  }

  /* End the column where the composer (or the Done or Parked bar) begins.
   * The sticky composer covers the bottom of the window and its height is
   * content, so the stylesheet can only cap the column at the window; this
   * tightens the cap to what is actually visible, and the outline's box
   * shrinks with it.
   * A reply that grows the text box, or a window that changes height, lowers
   * the cap: the outline's box then shrinks under the current item, which is
   * revealed again.  The reveal runs only when the cap moved, so it does not
   * undo a reader's own scrolling of the outline between two polls. */
  function fit() {
    if (!inColumn()) {
      /* Outside the column the header is the stacked one and must have no
       * cap at all: one left over from the column would push its content onto
       * the thread. */
      head.style.removeProperty("max-height");
      return;
    }
    var anchor =
      document.getElementById("composer") || main.querySelector(".readonly");
    var cap =
      anchor.getBoundingClientRect().top - main.getBoundingClientRect().top + "px";
    if (cap === head.style.maxHeight) {
      return;
    }
    head.style.maxHeight = cap;
    revealCurrent();
  }

  function update() {
    fit();
    sync();
    position();
  }

  /* A reply that grows the text box lifts the composer and lowers the
   * column's end; no event reports that change. */
  var composer = document.getElementById("composer");
  if (composer && typeof window.ResizeObserver === "function") {
    new window.ResizeObserver(fit).observe(composer);
  }

  /* Scroll events arrive at the frame rate, and every one of them would
   * measure each section of the current reply.  One placement per animation
   * frame is all the outline needs. */
  var queued = false;
  function queueUpdate() {
    if (queued) {
      return;
    }
    queued = true;
    window.requestAnimationFrame(function () {
      queued = false;
      position();
    });
  }

  list.addEventListener("click", function (event) {
    var control = event.target.closest("button");
    if (!control) {
      return;
    }
    if (control.classList.contains("outline-sub")) {
      /* Opening a section only changes the layout below it, so the jump that
       * follows measures the place the reader will land on. */
      control.__section.open = true;
      Sym.stops.jumpTo(control.__section);
    } else if (control.classList.contains("outline-item--working")) {
      Sym.stops.jumpTo(document.getElementById("working"));
    } else {
      Sym.stops.jumpTo(Sym.stops.all()[control.__stopIndex]);
    }
  });

  /* Details is rendered open for the layouts below 1504 px, and there it stays
   * as it is.  The column layout shows its summary again, so the panel starts
   * closed to give the outline its room.  A resize across the breakpoint is
   * deliberately not tracked: the panel keeps whatever state it had. */
  var metaDetails = main.querySelector(".tmeta");
  if (inColumn()) {
    metaDetails.open = false;
  }
  /* Opening Details takes its height from the outline in the same way, and
   * closing it gives the room back; the marked item must stay in view either
   * way.  The browser has laid the panel out by the time toggle fires. */
  metaDetails.addEventListener("toggle", function () {
    revealCurrent();
  });

  Sym.outline = { update: update, queueUpdate: queueUpdate };
})();

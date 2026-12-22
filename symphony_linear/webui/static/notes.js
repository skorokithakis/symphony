/* Notes on a passage of an agent reply: select text, tap Comment, write a
 * note.  The note lives under the block that holds the end of the selection
 * and the passage stays highlighted, at every width.
 *
 * The highlight uses the CSS Custom Highlight API, so the rendered Markdown is
 * never touched: a note stores only the selected text, and this file finds it
 * again in the reply's DOM on load and after a poll.  A browser without the
 * API simply shows no highlight; the cards still work.
 *
 * This file owns the notes themselves, the selection button, the inline
 * editor and re-anchoring.  ticket.js owns the autosave, the Send assembly
 * and the lock/clear rules, exactly as it does with questions.js: notes are
 * locked while a Send is in flight and cleared when it commits.
 */
(function () {
  "use strict";

  // Password managers ignore autocomplete="off", so each needs its own opt-out
  // attribute or it offers saved logins on this note field (Bitwarden did).
  function ignorePasswordManagers(field) {
    field.setAttribute("data-bwignore", "");
    field.setAttribute("data-1p-ignore", "");
    field.setAttribute("data-lpignore", "true");
    field.setAttribute("data-form-type", "other");
  }

  var Sym = window.Sym;
  var main = document.getElementById("ticket");
  if (!Sym || !main) {
    return;
  }

  var thread = document.getElementById("thread");
  var composer = document.getElementById("composer");
  var stored = null;
  try {
    stored = JSON.parse(main.getAttribute("data-reply-notes") || "null");
  } catch (error) {
    // A snapshot the server wrote is always valid JSON, so a broken one is a
    // page from a future or a corrupt stored ticket: no notes, not a dead page.
    stored = null;
  }

  /* A note is placed under the block that holds the end of the selection.
   * Every block the rendered Markdown can produce is listed, so a note in a
   * list item or a table cell lands beside that item and not at the end of
   * the whole reply. */
  var BLOCK_SELECTOR =
    "p, li, blockquote, pre, h1, h2, h3, h4, h5, h6, td, th, dd, dt";
  /* Text that is not the reply the human reads as body: the section preview
   * repeats the first paragraph, question cards carry their own controls and
   * own text, and this file's cards are not quotable. */
  var SKIP_SELECTOR = "summary, .qcard, .qlist, button, .note-card, .note-editor";
  var HIGHLIGHT_NAME = "symphony-note";
  var SELECTION_DELAY = 120;

  var notes = [];
  /* Whether this page changed the notes at all.  A text-only autosave leaves
   * the stored notes alone, so a page that has not touched them must not send
   * a snapshot that could overwrite another tab's. */
  var changed = false;
  var locked = false;
  var editing = null;
  var pill = null;
  var pending = null;
  var selectionTimer = 0;
  var canHighlight = Boolean(
    window.CSS && window.CSS.highlights && window.Highlight
  );

  function noteId() {
    if (window.crypto && typeof window.crypto.randomUUID === "function") {
      return window.crypto.randomUUID();
    }
    return "n" + Date.now().toString(36) + Math.random().toString(36).slice(2, 10);
  }

  function elementOf(node) {
    if (!node) {
      return null;
    }
    return node.nodeType === 1 ? node : node.parentElement;
  }

  function commentIdOf(entry) {
    return entry.id.indexOf("reply-") === 0 ? entry.id.slice(6) : "";
  }

  function replyFor(commentId) {
    var entry = document.getElementById("reply-" + commentId);
    if (!entry || !entry.classList.contains("entry--agent")) {
      return null;
    }
    var body = entry.querySelector(".entry-b .md");
    if (!body) {
      return null;
    }
    return { entry: entry, body: body };
  }

  /* ---------- restoring the stored snapshot ---------- */

  (stored && Array.isArray(stored.notes) ? stored.notes : []).forEach(function (
    raw
  ) {
    if (!raw || typeof raw !== "object") {
      return;
    }
    if (typeof raw.comment_id !== "string" || typeof raw.quote !== "string") {
      return;
    }
    notes.push({
      id: typeof raw.id === "string" && raw.id ? raw.id : noteId(),
      comment_id: raw.comment_id,
      quote: raw.quote,
      text: typeof raw.text === "string" ? raw.text : "",
      occurrence:
        Number.isInteger(raw.occurrence) && raw.occurrence >= 0
          ? raw.occurrence
          : 0,
      range: null,
      anchor: null,
      resolved: false,
      sectionOpened: false,
      el: null,
      textEl: null,
    });
  });

  /* ---------- finding a quote in the rendered reply ---------- */

  /* Both the quote and the body are compared with every run of whitespace
   * collapsed to one space, because a selection's newlines are block
   * separators and a wrapped source line is not part of the text. */
  function matchText(value) {
    return value.replace(/\s+/g, " ").trim();
  }

  function appendSpace(map, node, offset) {
    if (!map.text || map.text.charAt(map.text.length - 1) === " ") {
      return;
    }
    map.text += " ";
    map.origins.push({ node: node, offset: offset });
  }

  /* The reply body's text and, for every accepted character, the text node
   * and offset it came from, so a match in the normalized text can become the
   * Range the highlight and the card need.  A block boundary is one space and
   * inline nodes concatenate directly, which is what reading the rendered
   * reply sounds like. */
  function textMap(body) {
    var map = { text: "", origins: [] };
    var walker = document.createTreeWalker(body, NodeFilter.SHOW_TEXT, {
      acceptNode: function (node) {
        var parent = node.parentElement;
        if (!parent || parent.closest(SKIP_SELECTOR)) {
          return NodeFilter.FILTER_REJECT;
        }
        return NodeFilter.FILTER_ACCEPT;
      },
    });
    var lastBlock = null;
    var node = walker.nextNode();
    while (node) {
      var block = node.parentElement.closest(BLOCK_SELECTOR) || body;
      if (lastBlock !== null && block !== lastBlock) {
        appendSpace(map, node, 0);
      }
      lastBlock = block;
      var data = node.data;
      for (var offset = 0; offset < data.length; offset += 1) {
        var character = data.charAt(offset);
        if (/\s/.test(character)) {
          appendSpace(map, node, offset);
        } else {
          map.text += character;
          map.origins.push({ node: node, offset: offset });
        }
      }
      node = walker.nextNode();
    }
    if (map.text.charAt(map.text.length - 1) === " ") {
      map.text = map.text.slice(0, -1);
      map.origins.pop();
    }
    return map;
  }

  function rangeFromMap(map, index, length) {
    var start = map.origins[index];
    var end = map.origins[index + length - 1];
    if (!start || !end) {
      return null;
    }
    var range = document.createRange();
    try {
      range.setStart(start.node, start.offset);
      range.setEnd(end.node, end.offset + 1);
    } catch (error) {
      return null;
    }
    return range;
  }

  /* The position of the wanted text's *occurrence*th match, counting from
   * zero, or -1 when there are fewer matches.  Matching from index + 1 also
   * counts overlapping occurrences, which keeps the numbering stable when a
   * repeated word is selected twice. */
  function matchIndex(map, wanted, occurrence) {
    var index = -1;
    var from = 0;
    for (var count = 0; count <= occurrence; count += 1) {
      index = map.text.indexOf(wanted, from);
      if (index < 0) {
        return -1;
      }
      from = index + 1;
    }
    return index;
  }

  function findRange(map, quote, occurrence) {
    var wanted = matchText(quote);
    if (!wanted) {
      return null;
    }
    var index = matchIndex(map, wanted, occurrence);
    if (index < 0) {
      index = matchIndex(map, wanted, 0);
    }
    if (index < 0) {
      return null;
    }
    return rangeFromMap(map, index, wanted.length);
  }

  /* Which match a selection starts at, in the same normalized text the
   * anchor search uses.  Candidate ranges that start before the selection
   * count it as a later occurrence; the first candidate that starts after
   * the selection ends the count. */
  function occurrenceOf(map, quote, range) {
    var wanted = matchText(quote);
    if (!wanted) {
      return 0;
    }
    var occurrence = 0;
    var position = 0;
    var from = 0;
    var index = map.text.indexOf(wanted, from);
    while (index >= 0) {
      var candidate = rangeFromMap(map, index, wanted.length);
      if (
        candidate &&
        range.compareBoundaryPoints(Range.START_TO_START, candidate) < 0
      ) {
        break;
      }
      occurrence = position;
      position += 1;
      from = index + 1;
      index = map.text.indexOf(wanted, from);
    }
    return occurrence;
  }

  /* The element the card follows.  A code block's <pre> lives inside the
   * .code wrapper that owns its ground and copy button, and a table cell
   * lives inside the .scroll-x wrapper that owns the sideways scroll, so a
   * card must follow the wrapper or it would land inside either. */
  function anchorFor(element, body) {
    var block = element ? element.closest(BLOCK_SELECTOR) : null;
    if (!block || !body.contains(block)) {
      return null;
    }
    var code = block.closest(".code");
    if (code) {
      return code;
    }
    if (block.tagName === "TD" || block.tagName === "TH") {
      var table = block.closest("table");
      if (table) {
        return table.closest(".scroll-x") || table;
      }
    }
    return block;
  }

  /* ---------- the cards ---------- */

  function clippedQuote(quote) {
    return quote.replace(/\s+/g, " ").trim();
  }

  function buildCard(note) {
    var card = document.createElement("div");
    card.className = "note-card";
    card.setAttribute("data-note-id", note.id);
    card.tabIndex = 0;

    var head = document.createElement("div");
    head.className = "note-head";
    var who = document.createElement("button");
    who.type = "button";
    who.className = "note-who";
    who.textContent = "Your note";
    who.title = "Edit this note";
    var remove = document.createElement("button");
    remove.type = "button";
    remove.className = "icon-btn note-del";
    remove.setAttribute("aria-label", "Delete this note");
    remove.title = "Delete this note";
    remove.innerHTML =
      '<svg class="ic ic--sm" viewBox="0 0 20 20" aria-hidden="true"><path d="M5 5l10 10M15 5L5 15"></path></svg>';

    var quote = document.createElement("div");
    quote.className = "note-quote";
    quote.textContent = clippedQuote(note.quote);
    var text = document.createElement("div");
    text.className = "note-text";
    text.textContent = note.text;

    head.appendChild(who);
    head.appendChild(remove);
    card.appendChild(head);
    card.appendChild(quote);
    card.appendChild(text);

    who.addEventListener("click", function (event) {
      event.stopPropagation();
      beginEdit(note);
    });
    remove.addEventListener("click", function (event) {
      event.stopPropagation();
      removeNote(note.id);
    });
    card.addEventListener("click", function () {
      beginEdit(note);
    });
    card.addEventListener("keydown", function (event) {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        beginEdit(note);
      }
    });
    note.el = card;
    note.textEl = text;
  }

  /* The cards go after their block, in the stored order, so two notes on the
   * same paragraph read top to bottom as they were written. */
  function placeCards() {
    var placed = new Map();
    notes.forEach(function (note) {
      if (!note.el) {
        return;
      }
      if (editing && editing.noteId === note.id) {
        return;
      }
      if (!note.anchor || !note.anchor.parentNode) {
        var reply = replyFor(note.comment_id);
        var container = reply ? reply.body : thread;
        if (container) {
          container.appendChild(note.el);
        }
        return;
      }
      var parent = note.anchor.parentNode;
      var previous = placed.get(note.anchor);
      if (previous) {
        if (previous.nextSibling !== note.el) {
          parent.insertBefore(note.el, previous.nextSibling);
        }
      } else if (note.anchor.nextSibling !== note.el) {
        parent.insertBefore(note.el, note.anchor.nextSibling);
      }
      placed.set(note.anchor, note.el);
    });
  }

  function paintHighlights() {
    if (!canHighlight) {
      return;
    }
    var ranges = notes
      .filter(function (note) {
        return Boolean(note.range);
      })
      .map(function (note) {
        return note.range;
      });
    if (!ranges.length) {
      CSS.highlights.delete(HIGHLIGHT_NAME);
      return;
    }
    CSS.highlights.set(HIGHLIGHT_NAME, new Highlight(...ranges));
  }

  function updateCount() {
    var element = document.getElementById("note-count");
    if (!element) {
      return;
    }
    var count = notes.length;
    element.hidden = count === 0;
    element.textContent =
      count === 1
        ? "1 note will be sent with your reply"
        : count + " notes will be sent with your reply";
  }

  function notifyChange() {
    changed = true;
    updateCount();
    if (typeof window.SymNotes.onChange === "function") {
      window.SymNotes.onChange();
    }
  }

  /* An open editor with text is a notes-only Send even though it is not a
   * saved note yet, so the form validation has to be told when it opens,
   * changes and closes. */
  function notifyEditingChange() {
    if (typeof window.SymNotes.onEditing === "function") {
      window.SymNotes.onEditing();
    }
  }

  /* ---------- re-anchoring ---------- */

  function resolveNote(note, maps) {
    var reply = replyFor(note.comment_id);
    if (!reply) {
      return false;
    }
    if (!maps[note.comment_id]) {
      maps[note.comment_id] = textMap(reply.body);
    }
    note.range = findRange(
      maps[note.comment_id],
      note.quote,
      note.occurrence
    );
    note.anchor = note.range
      ? anchorFor(elementOf(note.range.endContainer), reply.body)
      : null;
    // A quote that cannot be found keeps its card at the end of its reply,
    // which is still the right reply and still editable there.
    if (!note.range || !note.anchor) {
      note.anchor = null;
    }
    return true;
  }

  function openSection(note) {
    if (note.sectionOpened || !note.range) {
      return;
    }
    // The card sits after the block that holds the end of the selection, so
    // that section is the one that must be open for the reader to see it.
    var element = note.anchor || elementOf(note.range.endContainer);
    var section = element ? element.closest("details.sec") : null;
    if (section) {
      section.open = true;
    }
    note.sectionOpened = true;
  }

  function refresh() {
    var maps = {};
    notes.forEach(function (note) {
      if (!note.resolved && resolveNote(note, maps)) {
        note.resolved = true;
      }
      openSection(note);
      if (!note.el) {
        buildCard(note);
      }
    });
    placeCards();
    paintHighlights();
    updateCount();
  }

  /* ---------- the inline editor ---------- */

  function buildEditor(quote, text) {
    var box = document.createElement("div");
    box.className = "note-editor";

    var preview = document.createElement("div");
    preview.className = "note-quote";
    preview.textContent = clippedQuote(quote);

    var field = document.createElement("textarea");
    field.className = "note-field";
    ignorePasswordManagers(field);
    field.rows = 2;
    field.value = text;
    field.placeholder = "Write a note about this passage";
    field.setAttribute("aria-label", "Your note about the selected passage");

    var actions = document.createElement("div");
    actions.className = "note-actions";
    var cancel = document.createElement("button");
    cancel.type = "button";
    cancel.className = "btn";
    cancel.textContent = "Cancel";
    var add = document.createElement("button");
    add.type = "button";
    add.className = "btn btn--primary";
    add.textContent = "Add note";
    add.disabled = !text.trim();
    actions.appendChild(cancel);
    actions.appendChild(add);

    box.appendChild(preview);
    box.appendChild(field);
    box.appendChild(actions);

    cancel.addEventListener("click", function () {
      closeEditor(true);
    });
    add.addEventListener("click", function () {
      commitEditor();
    });
    field.addEventListener("input", function () {
      add.disabled = !field.value.trim();
      notifyEditingChange();
    });
    field.addEventListener("keydown", function (event) {
      if (event.key === "Escape") {
        event.preventDefault();
        closeEditor(true);
      } else if (
        event.key === "Enter" &&
        (event.ctrlKey || event.metaKey) &&
        !event.isComposing
      ) {
        /* The same shortcut sends the composer; here it saves the note and
         * never sends, because the reply is not finished yet.  An empty
         * field is a no-op, like the disabled Add note button. */
        event.preventDefault();
        if (!add.disabled) {
          commitEditor();
        }
      }
    });
    return { el: box, field: field, add: add };
  }

  function focusEditor(editor) {
    editor.field.focus();
    reveal(editor.el);
    // The phone keyboard shrinks the page a moment after focus, so measure
    // again once it has settled.
    window.setTimeout(function () {
      reveal(editor.el);
    }, 300);
  }

  /* The whole editor, actions included, must clear the sticky composer: the
   * field alone can be visible while Add note is under the composer card. */
  function reveal(element) {
    if (!composer) {
      return;
    }
    var box = element.getBoundingClientRect();
    var limit = composer.getBoundingClientRect().top - 16;
    if (box.bottom <= limit && box.top >= 0) {
      return;
    }
    var style = window.getComputedStyle(main);
    var scroller =
      style.overflowY === "auto" || style.overflowY === "scroll"
        ? main
        : document.scrollingElement || document.documentElement;
    scroller.scrollTop +=
      box.bottom > limit ? box.bottom - limit : box.top - 8;
  }

  function closeEditor(restore) {
    if (!editing) {
      return;
    }
    var current = editing;
    editing = null;
    if (restore && current.card && current.card.parentNode === null) {
      current.el.replaceWith(current.card);
    } else {
      current.el.remove();
    }
    notifyEditingChange();
  }

  function beginEdit(note) {
    if (locked || editing || !note.el) {
      return;
    }
    hidePill();
    var parts = buildEditor(note.quote, note.text);
    editing = {
      el: parts.el,
      field: parts.field,
      add: parts.add,
      noteId: note.id,
      commentId: note.comment_id,
      quote: note.quote,
      occurrence: note.occurrence,
      anchor: note.anchor,
      range: note.range,
      card: note.el,
    };
    note.el.replaceWith(parts.el);
    notifyEditingChange();
    focusEditor(parts);
  }

  function startNewNote() {
    if (!pending || locked || editing || !composer) {
      hidePill();
      return;
    }
    var context = pending;
    hidePill();
    var reply = replyFor(context.commentId);
    if (!reply) {
      return;
    }
    var anchor = context.anchor || reply.body;
    var parts = buildEditor(context.quote, "");
    editing = {
      el: parts.el,
      field: parts.field,
      add: parts.add,
      noteId: null,
      commentId: context.commentId,
      quote: context.quote,
      occurrence: occurrenceOf(
        textMap(reply.body),
        context.quote,
        context.range
      ),
      anchor: anchor,
      range: context.range,
      card: null,
    };
    anchor.parentNode.insertBefore(parts.el, anchor.nextSibling);
    clearSelection();
    notifyEditingChange();
    focusEditor(parts);
  }

  function commitEditor() {
    if (!editing) {
      return;
    }
    var text = editing.field.value.trim();
    if (!text) {
      return;
    }
    var current = editing;
    editing = null;
    if (current.noteId) {
      var note = notes.filter(function (candidate) {
        return candidate.id === current.noteId;
      })[0];
      if (note) {
        note.text = text;
        if (note.textEl) {
          note.textEl.textContent = text;
        }
      }
      current.el.replaceWith(current.card);
    } else {
      var created = {
        id: noteId(),
        comment_id: current.commentId,
        quote: current.quote,
        text: text,
        occurrence: current.occurrence,
        range: current.range,
        anchor: current.anchor,
        resolved: true,
        sectionOpened: true,
        el: null,
        textEl: null,
      };
      buildCard(created);
      current.el.replaceWith(created.el);
      notes.push(created);
    }
    paintHighlights();
    notifyChange();
  }

  function removeNote(id) {
    var index = notes.findIndex(function (note) {
      return note.id === id;
    });
    if (index === -1) {
      return;
    }
    if (editing && editing.noteId === id) {
      closeEditor(false);
    }
    var note = notes[index];
    if (note.el && note.el.parentNode) {
      note.el.parentNode.removeChild(note.el);
    }
    notes.splice(index, 1);
    paintHighlights();
    notifyChange();
  }

  /* ---------- the Comment button ---------- */

  function clearSelection() {
    var selection = window.getSelection();
    if (selection && selection.removeAllRanges) {
      selection.removeAllRanges();
    }
  }

  /* The selected text as the reply reads it: the same text-node filter the
   * anchor search uses, so a section preview, a question card, a button label
   * or another note's words never enter the quote even when the drag crosses
   * them.  A block boundary becomes one newline, and the text is refused when
   * nothing visible was selected. */
  function visibleQuote(range, body) {
    var walker = document.createTreeWalker(body, NodeFilter.SHOW_TEXT, {
      acceptNode: function (node) {
        var parent = node.parentElement;
        if (!parent || parent.closest(SKIP_SELECTOR)) {
          return NodeFilter.FILTER_REJECT;
        }
        return NodeFilter.FILTER_ACCEPT;
      },
    });
    var pieces = [];
    var lastBlock = null;
    var node = walker.nextNode();
    while (node) {
      if (!range.intersectsNode(node)) {
        node = walker.nextNode();
        continue;
      }
      var start = node === range.startContainer ? range.startOffset : 0;
      var end = node === range.endContainer ? range.endOffset : node.data.length;
      if (end > start) {
        var block = node.parentElement.closest(BLOCK_SELECTOR);
        /* The renderer puts its own indentation newlines between block
         * elements.  They are not reply text, and keeping them would turn a
         * paragraph boundary into a blank quoted line. */
        if (!block && !node.data.trim()) {
          node = walker.nextNode();
          continue;
        }
        block = block || body;
        if (lastBlock !== null && block !== lastBlock) {
          pieces.push("\n");
        }
        lastBlock = block;
        pieces.push(node.data.slice(start, end));
      }
      node = walker.nextNode();
    }
    return pieces
      .join("")
      .trim()
      .replace(/\n{3,}/g, "\n\n");
  }

  function readSelection() {
    var selection = window.getSelection();
    if (!selection || selection.isCollapsed || !selection.rangeCount) {
      return null;
    }
    var range = selection.getRangeAt(0);
    var start = elementOf(range.startContainer);
    var end = elementOf(range.endContainer);
    if (!start || !end) {
      return null;
    }
    var entry = start.closest("article.entry--agent");
    if (!entry || end.closest("article.entry--agent") !== entry) {
      return null;
    }
    var body = entry.querySelector(".entry-b .md");
    if (!body || !body.contains(start) || !body.contains(end)) {
      return null;
    }
    if (start.closest(SKIP_SELECTOR) || end.closest(SKIP_SELECTOR)) {
      return null;
    }
    /* A selection that crosses a card would quote text that is not body
     * text: live question-card controls, or another note's own words. */
    var cards = body.querySelectorAll(".qcard, .note-card, .note-editor");
    for (var index = 0; index < cards.length; index += 1) {
      if (range.intersectsNode(cards[index])) {
        return null;
      }
    }
    /* A closed section's body is not rendered.  A drag can still cross it
     * (from before the section to a later block), and quoting a passage the
     * reader could not see would be wrong; refuse the selection. */
    var hidden = body.querySelectorAll(
      "[hidden], details:not([open]) > :not(summary)"
    );
    for (var closed = 0; closed < hidden.length; closed += 1) {
      if (range.intersectsNode(hidden[closed])) {
        return null;
      }
    }
    var quote = visibleQuote(range, body);
    if (!quote) {
      return null;
    }
    return {
      commentId: commentIdOf(entry),
      quote: quote,
      range: range.cloneRange(),
      anchor: anchorFor(end, body),
    };
  }

  function buildPill() {
    pill = document.createElement("button");
    pill.type = "button";
    pill.className = "note-btn";
    pill.hidden = true;
    pill.innerHTML =
      '<svg class="ic ic--sm" viewBox="0 0 20 20" aria-hidden="true"><path d="M4 4h12v9H9l-4 3v-3H4z"></path></svg>Comment';
    // The browser's own selection menu sits above the selection; a pointerdown
    // that is not cancelled would collapse the selection before this button's
    // click handler runs.
    pill.addEventListener("pointerdown", function (event) {
      event.preventDefault();
    });
    pill.addEventListener("click", startNewNote);
    document.body.appendChild(pill);
  }

  function showPill(context) {
    if (!composer || locked || editing) {
      hidePill();
      return;
    }
    if (!pill) {
      buildPill();
    }
    pending = context;
    var rects = context.range.getClientRects();
    var last = rects.length
      ? rects[rects.length - 1]
      : context.range.getBoundingClientRect();
    if (!last || (!last.width && !last.height)) {
      hidePill();
      return;
    }
    pill.hidden = false;
    var width = pill.offsetWidth;
    var height = pill.offsetHeight;
    var left = Math.min(
      Math.max(8, last.right - width),
      Math.max(8, window.innerWidth - width - 8)
    );
    var top = last.bottom + 8;
    if (top + height > window.innerHeight - 8) {
      top = Math.max(8, window.innerHeight - height - 8);
    }
    pill.style.left = left + "px";
    pill.style.top = top + "px";
  }

  function hidePill() {
    pending = null;
    if (pill) {
      pill.hidden = true;
    }
  }

  function selectionSettled() {
    if (locked || editing || !composer) {
      hidePill();
      return;
    }
    var context = readSelection();
    if (!context) {
      hidePill();
      return;
    }
    showPill(context);
  }

  document.addEventListener("selectionchange", function () {
    /* A button left over from the previous selection must not be clickable
     * while the new one settles; it would carry the old quote. */
    hidePill();
    window.clearTimeout(selectionTimer);
    selectionTimer = window.setTimeout(selectionSettled, SELECTION_DELAY);
  });
  function onPill(event) {
    return Boolean(pill) && pill.contains(event.target);
  }

  document.addEventListener("pointerup", function (event) {
    if (onPill(event)) {
      return;
    }
    window.setTimeout(selectionSettled, 0);
  });
  document.addEventListener(
    "touchend",
    function (event) {
      if (onPill(event)) {
        return;
      }
      window.setTimeout(selectionSettled, 0);
    },
    { passive: true }
  );
  document.addEventListener(
    "pointerdown",
    function (event) {
      if (onPill(event)) {
        return;
      }
      hidePill();
    },
    true
  );
  window.addEventListener("scroll", hidePill, { passive: true });
  main.addEventListener("scroll", hidePill, { passive: true });
  window.addEventListener("resize", hidePill);

  /* ---------- the Send side ---------- */

  function formatQuote(quote) {
    return quote
      .replace(/\*/g, "\u2217")
      .split("\n")
      .map(function (line) {
        return line.trim() ? "> " + line : ">";
      })
      .join("\n");
  }

  function documentOrder() {
    var ordered = [];
    var seen = [];
    var entries = thread
      ? thread.querySelectorAll("article.entry--agent")
      : [];
    Array.prototype.forEach.call(entries, function (entry) {
      var id = commentIdOf(entry);
      var mine = notes.filter(function (note) {
        return note.comment_id === id;
      });
      var anchored = mine.filter(function (note) {
        return Boolean(note.anchor) && entry.contains(note.anchor);
      });
      anchored.sort(function (left, right) {
        if (left.anchor === right.anchor) {
          return mine.indexOf(left) - mine.indexOf(right);
        }
        return left.anchor.compareDocumentPosition(right.anchor) &
          Node.DOCUMENT_POSITION_FOLLOWING
          ? -1
          : 1;
      });
      anchored.forEach(function (note) {
        ordered.push(note);
        seen.push(note);
      });
      mine.forEach(function (note) {
        if (seen.indexOf(note) === -1) {
          ordered.push(note);
          seen.push(note);
        }
      });
    });
    notes.forEach(function (note) {
      if (seen.indexOf(note) === -1) {
        ordered.push(note);
      }
    });
    return ordered;
  }

  function comment() {
    var blocks = [];
    documentOrder().forEach(function (note) {
      var quote = formatQuote(note.quote);
      if (!quote) {
        return;
      }
      blocks.push(note.text ? quote + "\n\n" + note.text : quote);
    });
    return blocks.join("\n\n");
  }

  function setLocked(value) {
    locked = value;
    if (locked) {
      hidePill();
    }
    notes.forEach(function (note) {
      if (!note.el) {
        return;
      }
      note.el.inert = value;
      note.el.classList.toggle("is-locked", value);
    });
    if (editing) {
      editing.el.inert = value;
      editing.el.classList.toggle("is-locked", value);
    }
  }

  /* A Send committed, or another tab's Send consumed the stored notes: the
   * server cleared them in the same transaction, so this page drops its copy
   * without marking it changed.  An empty snapshot is never written back; a
   * text autosave must not carry one. */
  function clear() {
    /* Reset even when there is nothing left to drop: deleting the last note
     * set this, and a later autosave must not write an empty snapshot under
     * a base the server has already moved past. */
    changed = false;
    if (!notes.length && !editing) {
      return;
    }
    closeEditor(false);
    notes.forEach(function (note) {
      if (note.el && note.el.parentNode) {
        note.el.parentNode.removeChild(note.el);
      }
    });
    notes = [];
    paintHighlights();
    updateCount();
    notifyEditingChange();
  }

  /* Another tab's comment consumed the composer while this page holds notes of
   * its own: drop only the notes that comment carried, and save the rest again,
   * because the server cleared the whole stored list with it. */
  function consume(body) {
    var sent = body + "\n\n";
    var kept = notes.filter(function (note) {
      var quote = formatQuote(note.quote);
      var block = note.text ? quote + "\n\n" + note.text : quote;
      return sent.indexOf(block + "\n\n") === -1;
    });
    notes.forEach(function (note) {
      if (kept.indexOf(note) !== -1) {
        return;
      }
      /* The open edit may be newer than what was sent, so it stays, as a new
       * note: only the saved version is retired. */
      if (editing && editing.noteId === note.id) {
        editing.noteId = null;
        editing.card = null;
      }
      if (note.el && note.el.parentNode) {
        note.el.parentNode.removeChild(note.el);
      }
    });
    notes = kept;
    paintHighlights();
    if (kept.length) {
      notifyChange();
      return;
    }
    changed = false;
    updateCount();
    notifyEditingChange();
  }

  /* Send commits an open editor before it builds the body.  A non-empty new
   * or existing note is saved; an empty new note is cancelled, and an existing
   * note emptied keeps the text it had, which is what Cancel does. */
  function commitOpenEditor() {
    if (!editing) {
      return false;
    }
    if (!editing.field.value.trim()) {
      closeEditor(Boolean(editing.noteId));
      return false;
    }
    commitEditor();
    return true;
  }

  window.SymNotes = {
    refresh: refresh,
    /* The whole snapshot for the autosave, or null when this page has not
     * changed the notes: a text-only save must leave another tab's notes
     * alone.  ``baseCommentId`` is the newest comment the page knows, which
     * the store compares against a human comment to refuse a stale tab's
     * snapshot. */
    snapshot: function (baseCommentId) {
      if (!changed) {
        return null;
      }
      return {
        base_comment_id: baseCommentId || "",
        notes: notes.map(function (note) {
          return {
            id: note.id,
            comment_id: note.comment_id,
            quote: note.quote,
            text: note.text,
            occurrence: note.occurrence,
          };
        }),
      };
    },
    comment: comment,
    count: function () {
      return notes.length;
    },
    /* A notes-only Send is possible with a saved note or with an editor that
     * already holds text, which Send commits before building the body. */
    canSend: function () {
      return (
        notes.length > 0 ||
        Boolean(editing && editing.field.value.trim())
      );
    },
    clear: clear,
    consume: consume,
    commitOpenEditor: commitOpenEditor,
    setLocked: setLocked,
    /* An open editor holds text that is in neither the draft nor a note yet,
     * so a reload that is safe for the reply is not safe for it. */
    isEditing: function () {
      return Boolean(editing);
    },
    onChange: null,
    /* Fired when an editor opens, closes or changes its text, so the form
     * validation knows a notes-only Send is possible before any note is
     * saved. */
    onEditing: null,
  };

  refresh();
})();

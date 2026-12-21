/* Progressive enhancement for the server-rendered pages.
 *
 * Everything here is optional: the forms work as plain posts, thread sections
 * toggle natively, and the server writes a UTC fallback for every timestamp.
 * The Content-Security-Policy only allows this file (and the page's own
 * script), never inline script.  No framework, no build step. */
(function () {
  "use strict";

  var Sym = (window.Sym = window.Sym || {});

  /* Whether a dictation recording is live, and the page's chance to react.  It
   * lives here rather than in dictation.js because that file only loads when
   * the daemon has a Soniox key, while the ticket and editor pages gate their
   * own submit controls on it.  Each page replaces ``onChange`` with its gating
   * function: the ticket page's poll replaces its action buttons, so only the
   * page can keep a fresh render blocked and then return the buttons to their
   * current state when the recording ends. */
  Sym.dictation = {
    active: false,
    onChange: function () {},
  };

  var dateTimeFormatter = new Intl.DateTimeFormat(undefined, {
    dateStyle: "medium",
    timeStyle: "short",
  });
  var timeFormatter = new Intl.DateTimeFormat(undefined, { timeStyle: "short" });
  var weekdayFormatter = new Intl.DateTimeFormat(undefined, { weekday: "short" });
  var dayMonthFormatter = new Intl.DateTimeFormat(undefined, {
    day: "numeric",
    month: "short",
  });

  function parseDate(element) {
    var date = new Date(element.getAttribute("datetime"));
    return Number.isNaN(date.valueOf()) ? null : date;
  }

  function midnight(date) {
    return new Date(date.getFullYear(), date.getMonth(), date.getDate()).getTime();
  }

  /* "Now", "6 min", "2 h", "Yesterday", "Mon", "19 Nov" — the mock's row time.
     Day boundaries are the reader's local ones, which is why this cannot be
     computed on the server. */
  function relativeText(date, now) {
    var seconds = Math.floor((now.valueOf() - date.valueOf()) / 1000);
    if (seconds < 60) {
      return "Now";
    }
    var dayDiff = Math.round((midnight(now) - midnight(date)) / 86400000);
    if (dayDiff === 0) {
      if (seconds < 3600) {
        return Math.floor(seconds / 60) + " min";
      }
      return Math.floor(seconds / 3600) + " h";
    }
    if (dayDiff === 1) {
      return "Yesterday";
    }
    if (dayDiff < 7) {
      return weekdayFormatter.format(date);
    }
    return dayMonthFormatter.format(date);
  }

  Sym.formatTimes = function (root) {
    var scope = root || document;
    var now = new Date();
    scope.querySelectorAll("time[datetime]").forEach(function (element) {
      var date = parseDate(element);
      if (!date) {
        return;
      }
      var format = element.getAttribute("data-format");
      if (format === "relative") {
        element.textContent = relativeText(date, now);
      } else if (format === "time") {
        element.textContent = timeFormatter.format(date);
      } else {
        element.textContent = dateTimeFormatter.format(date);
      }
      element.title = dateTimeFormatter.format(date);
    });
  };

  /* The tab title is "(2) Tickets · Symphony" when two tickets wait on the
     user.  Polls hand in the page's own title, so a changed ticket title is
     picked up too.  Every Needs Input badge follows the same count: the
     dock's and, on the ticket page, the one on the back link, so the existing
     polls keep them right without a second endpoint. */
  Sym.setTitle = function (baseTitle, needsInputCount) {
    document.title =
      needsInputCount > 0 ? "(" + needsInputCount + ") " + baseTitle : baseTitle;
    document.querySelectorAll("[data-needs-input-dot]").forEach(function (dot) {
      dot.hidden = !(needsInputCount > 0);
      var number = dot.querySelector("[data-needs-input-count]");
      if (number) {
        number.textContent = String(needsInputCount);
      }
    });
  };

  Sym.showConn = function (lost) {
    var conn = document.getElementById("conn");
    if (conn) {
      conn.hidden = !lost;
    }
  };

  Sym.showError = function (message) {
    var box = document.getElementById("page-error");
    var text = document.getElementById("page-error-text");
    if (!box || !text) {
      return;
    }
    text.textContent = message;
    box.hidden = false;
  };

  Sym.clearError = function () {
    var box = document.getElementById("page-error");
    if (box) {
      box.hidden = true;
    }
  };

  /* The Screen Wake Lock keeps a phone's screen on while something the human
   * is watching cannot reset the auto-lock timer by itself: a quiet dictation
   * recording, or a reply read aloud with the phone in a pocket.  Each holder
   * owns its own sentinel, so dictation and speech can overlap.
   *
   * Every failure is swallowed on purpose.  A browser without the API, and a
   * rejected request (battery saver, an enterprise policy, a page that is not
   * visible), must leave the caller working exactly as it does with no lock:
   * the lock only saves the screen from sleeping, so reporting its loss would
   * turn a working page into an error. */
  var screenOnHolders = [];
  var watchingScreenOn = false;

  function requestScreenOn(holder) {
    if (
      !navigator.wakeLock ||
      typeof navigator.wakeLock.request !== "function"
    ) {
      return;
    }
    /* The request answers asynchronously, so it can arrive after release()
     * ran, or after a later request for the same holder was granted first.
     * Either sentinel would then be one nobody releases, holding the screen
     * awake, so it goes straight back. */
    navigator.wakeLock.request("screen").then(
      function (sentinel) {
        if (holder.released || holder.sentinel) {
          sentinel.release().catch(function () {});
          return;
        }
        holder.sentinel = sentinel;
        /* The browser drops the lock whenever the page is hidden and says so
         * through this event, which is the only notice it gives.  Clearing the
         * reference is what lets the visibility handler ask for a fresh lock
         * when the human comes back. */
        sentinel.addEventListener("release", function () {
          if (holder.sentinel === sentinel) {
            holder.sentinel = null;
          }
        });
      },
      function () {
        /* Deliberately silent; see the note above. */
      },
    );
  }

  /* One listener for every holder.  A holder with no sentinel either never got
   * one or had it dropped; asking again is what restores the lock. */
  function watchScreenOn() {
    if (watchingScreenOn) {
      return;
    }
    watchingScreenOn = true;
    document.addEventListener("visibilitychange", function () {
      if (document.visibilityState !== "visible") {
        return;
      }
      screenOnHolders.forEach(function (holder) {
        if (!holder.sentinel) {
          requestScreenOn(holder);
        }
      });
    });
  }

  Sym.keepScreenOn = function () {
    var holder = { released: false, sentinel: null };
    watchScreenOn();
    screenOnHolders.push(holder);
    requestScreenOn(holder);
    return {
      release: function () {
        if (holder.released) {
          return;
        }
        holder.released = true;
        var index = screenOnHolders.indexOf(holder);
        if (index !== -1) {
          screenOnHolders.splice(index, 1);
        }
        var sentinel = holder.sentinel;
        holder.sentinel = null;
        if (sentinel) {
          /* A release can reject when the document is no longer active, and
           * the browser drops the lock on unload in any case, so there is
           * nothing to do with the answer. */
          sentinel.release().catch(function () {});
        }
      },
    };
  };

  /* Dictation cue tones.  They use one page-wide Audio element, for the same
   * reason speech.js uses one: iOS Safari only lets an element that was
   * played inside a user gesture play later, and Web Audio would be silent
   * with the iPhone ringer switch off.  unlockAudio's silent clip is that
   * gesture carrier; playTone then reuses the same element, so a cue that
   * fires on its own (the autostop) is not blocked.
   *
   * This element is deliberately separate from speech.js's: that file owns
   * its playback and its own fallback, and a tone is a fraction of a second.
   * Sharing one element would mean a cue could replace a reply being read;
   * two elements can still take the same iOS audio session (see the module
   * note in dictation.js). */
  var toneAudio = null;
  /* Resolves the promise of the cue now sounding, if any. */
  var settleTone = null;
  var toneTimer = null;
  /* The object identifying the current cue.  A late play() rejection from a
   * cue that was replaced must not end the one that replaced it. */
  var toneTicket = null;
  /* The cue is about 160 ms; the deadline only exists so a cue the browser
   * paused for its own reasons cannot leave a caller waiting for an "ended"
   * that never comes. */
  var TONE_DEADLINE_MS = 3000;
  var TONE_SOURCES = {
    start: "/static/tone-start.wav",
    stop: "/static/tone-stop.wav",
  };
  /* 0.1 seconds of 8-bit silence at 8 kHz, copied from speech.js rather than
   * imported: that file loads only when reading replies aloud is configured,
   * and the two elements must stay separate anyway. */
  var TONE_SILENCE =
    "data:audio/wav;base64,UklGRkQDAABXQVZFZm10IBAAAAABAAEAQB8AAEAfAAABAAgAZGF0YSADAACAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgA==";

  function endTone() {
    if (toneTimer !== null) {
      window.clearTimeout(toneTimer);
      toneTimer = null;
    }
    toneTicket = null;
    var settle = settleTone;
    settleTone = null;
    if (settle) {
      settle();
    }
  }

  function toneElement() {
    if (toneAudio) {
      return toneAudio;
    }
    toneAudio = new window.Audio();
    toneAudio.preload = "auto";
    toneAudio.addEventListener("ended", endTone);
    /* A failure and a cue the browser cut short both mean the cue is over;
     * the caller has nothing to do about either. */
    toneAudio.addEventListener("error", endTone);
    return toneAudio;
  }

  /* Carry a user gesture into the tone element.  Call it directly from the
   * click handler, before anything asynchronous happens: Safari ignores a
   * play() that arrives after an await.  A cue already sounding is left
   * alone, because it has the unlock already. */
  Sym.unlockAudio = function () {
    var audio = toneElement();
    if (!audio.paused) {
      return;
    }
    audio.src = TONE_SILENCE;
    var started;
    try {
      started = audio.play();
    } catch (error) {
      return;
    }
    if (started && typeof started.catch === "function") {
      /* The silence is not meant to be heard; a refusal changes nothing that
       * the later cue's own play() does not report again. */
      started.catch(function () {});
    }
  };

  /* Play one cue.  The promise resolves when it ends, when the browser
   * refuses it, or at the deadline; it never rejects, because a cue is
   * decoration and must not break the action that asked for it. */
  Sym.playTone = function (name) {
    var source = TONE_SOURCES[name];
    if (!source) {
      return Promise.resolve();
    }
    var audio = toneElement();
    /* A new cue replaces one still sounding instead of overlapping it. */
    endTone();
    audio.pause();
    audio.src = source;
    return new Promise(function (resolve) {
      var ticket = {};
      toneTicket = ticket;
      settleTone = resolve;
      toneTimer = window.setTimeout(endTone, TONE_DEADLINE_MS);
      var started;
      try {
        started = audio.play();
      } catch (error) {
        endTone();
        return;
      }
      if (started && typeof started.catch === "function") {
        started.catch(function () {
          if (toneTicket === ticket) {
            endTone();
          }
        });
      }
    });
  };

  /* Silence a cue that is still sounding and settle its promise.  Turning
   * voice mode off and stopping a listen during its start cue both need this:
   * the cue would otherwise keep playing after the step that asked for it. */
  Sym.stopTone = function () {
    endTone();
    if (!toneAudio) {
      return;
    }
    toneAudio.pause();
    toneAudio.removeAttribute("src");
    toneAudio.load();
  };

  /* Every JSON request has a deadline.  A request that never settles would
   * otherwise hold the single-flight polling, autosave or Send forever; on
   * timeout it fails like any network error and the retry / "Connection
   * lost" paths take over.  File uploads do not use this helper: a 50 MB
   * upload on a phone may legitimately take longer. */
  var JSON_DEADLINE_MS = 20000;

  /* ---------- daemon restarts ---------- */

  /* The daemon makes a random id once per process, sends it as
   * X-Symphony-Build on every response and renders the same id into
   * <meta name="symphony-build">.  A tab that outlives the process that served
   * it is running old JavaScript against new pages, fragments and JSON, so it
   * reloads on the first response that carries a different id.  A page opts in
   * by registering a check that says whether it may reload right now; without
   * one it never reloads on its own (the editor's unsaved text and the settings
   * form must not disappear under the cursor).  A missing header or meta means
   * a proxy or an old daemon, and doing nothing is what keeps that from
   * becoming a reload loop. */
  var buildMeta = document.querySelector('meta[name="symphony-build"]');
  var buildId = buildMeta ? buildMeta.getAttribute("content") : "";
  var buildStale = false;
  var reloading = false;
  var reloadCheck = null;

  function maybeReload() {
    if (!buildStale || reloading || typeof reloadCheck !== "function") {
      return;
    }
    if (reloadCheck()) {
      reloading = true;
      window.location.reload();
    }
  }

  function noteBuild(response) {
    var header = response.headers.get("X-Symphony-Build");
    if (!buildId || !header || header === buildId || reloading) {
      return;
    }
    buildStale = true;
    maybeReload();
  }

  /* Register the page's "it is safe to reload now" check.  It is asked on the
   * response that noticed the restart and again on every later JSON response,
   * so a page that was busy reloads on its first poll after it settles. */
  Sym.setCanReload = function (check) {
    reloadCheck = check;
    maybeReload();
  };

  function fetchJSON(url, options) {
    var controller = new AbortController();
    options.signal = controller.signal;
    var timer = window.setTimeout(function () {
      controller.abort();
    }, JSON_DEADLINE_MS);
    return fetch(url, options)
      .then(function (response) {
        // Compare before the caller parses or describes the body: the restart
        // is worth acting on even when the response is an error.
        noteBuild(response);
        return response;
      })
      .catch(function (error) {
        if (error && error.name === "AbortError") {
          throw new Error("The request timed out.");
        }
        throw error;
      })
      .finally(function () {
        window.clearTimeout(timer);
      });
  }

  function describeError(response) {
    return response
      .json()
      .catch(function () {
        return {};
      })
      .then(function (payload) {
        if (payload && typeof payload.error === "string" && payload.error) {
          throw new Error(payload.error);
        }
        throw new Error("Request failed (" + response.status + ").");
      });
  }

  Sym.getJSON = function (url) {
    return fetchJSON(url, {
      headers: { Accept: "application/json" },
      cache: "no-store",
    }).then(function (response) {
      if (!response.ok) {
        return describeError(response);
      }
      return response.json();
    });
  };

  Sym.postJSON = function (url, payload) {
    return fetchJSON(url, {
      method: "POST",
      headers: {
        Accept: "application/json",
        "Content-Type": "application/json",
      },
      cache: "no-store",
      body: JSON.stringify(payload),
    }).then(function (response) {
      if (!response.ok) {
        return describeError(response);
      }
      return response.json();
    });
  };

  /* ---------- one-off behaviours, present only on their own pages ---------- */

  /* Copy buttons: the Details workspace path and session id, each thread
   * entry's stored Markdown, and each rendered code block.  Delegated, so the
   * entries the ticket page's poll appends get a working button too; a
   * per-button listener would miss them.
   *
   * A code button names no value: its text is the sibling <pre>'s content, so
   * the block is not copied into a second attribute.  The button's original
   * icon is captured once and restored after the check mark, so clicking again
   * during the feedback does not replace the check with itself.
   *
   * The Clipboard API is missing outside a secure context, so the stylesheet
   * hides every copy button until this class is present.  Hidden by default,
   * rather than shown and then removed, keeps a button from flashing on plain
   * http where it could only fail. */
  if (navigator.clipboard) {
    document.documentElement.classList.add("has-clipboard");
  }

  /* The document viewer's toolbar (viewer.html).  Its three buttons are told
   * apart by data-view-copy: "source" and "text" copy one string, while
   * "markdown" also returns the rendered body as HTML, so a paste into an
   * editor that reads rich text keeps the headings and tables.  Everything is
   * read from the page at click time, never fetched: iPhone Safari drops the
   * user's tap after an awaited request, and the clipboard write needs that
   * tap.  The source is the hidden textarea's value; the HTML is a clone of
   * the rendered body with the code blocks' copy buttons removed, so the
   * markup does not carry controls that belong to this page. */
  function viewerCopy(kind) {
    var source = document.getElementById("view-source");
    var plain = source ? source.value : null;
    if (kind === "source") {
      return { text: plain, html: null };
    }
    var pre = document.getElementById("view-text");
    if (kind === "text") {
      return { text: pre ? pre.textContent : null, html: null };
    }
    var body = document.querySelector(".vbody");
    if (body) {
      body = body.cloneNode(true);
      body.querySelectorAll(".code-copy").forEach(function (control) {
        control.remove();
      });
    }
    return { text: plain, html: body ? body.innerHTML : null };
  }

  var copyRestore = new WeakMap();
  document.addEventListener("click", function (event) {
    var button = event.target.closest(
      "[data-copy], [data-copy-code], [data-copy-input], [data-view-copy]",
    );
    if (!button || !navigator.clipboard) {
      return;
    }
    var text = button.getAttribute("data-copy");
    // The rich form of a viewer copy: null for every other button, and for a
    // viewer copy whose browser has no ClipboardItem, which then falls back
    // to the plain text.
    var html = null;
    if (button.hasAttribute("data-view-copy")) {
      var viewer = viewerCopy(button.getAttribute("data-view-copy"));
      text = viewer.text;
      html = viewer.html;
    }
    if (html !== null && !window.ClipboardItem) {
      html = null;
    }
    // An input's button reads the value at click time, because the field may
    // have been edited since the page rendered.  It also works on a masked
    // password field, where the browser itself refuses to copy.
    if (button.hasAttribute("data-copy-input")) {
      var input = document.getElementById(button.getAttribute("data-copy-input"));
      text = input ? input.value : null;
    }
    if (button.hasAttribute("data-copy-code")) {
      var block = button.closest(".code");
      var pre = block && block.querySelector("pre");
      text = pre ? pre.textContent : null;
    }
    if (text === null) {
      return;
    }
    var written =
      html === null
        ? navigator.clipboard.writeText(text)
        : navigator.clipboard.write([
            new window.ClipboardItem({ "text/plain": text, "text/html": html }),
          ]);
    written
      .then(function () {
        var state = copyRestore.get(button);
        if (!state) {
          state = { icon: button.innerHTML, timer: 0 };
          copyRestore.set(button, state);
        }
        window.clearTimeout(state.timer);
        button.innerHTML =
          '<svg class="ic ic--sm" viewBox="0 0 20 20" aria-hidden="true">' +
          '<path d="M4 10.5l4 4 8-9"></path></svg>';
        state.timer = window.setTimeout(function () {
          button.innerHTML = state.icon;
        }, 1500);
      })
      .catch(function () {});
  });

  // A question-list link opens the section that holds its card.  Sections with
  // cards render open, but "Close all" or a tap can close them, and not every
  // browser opens a closed <details> for a fragment link.  This runs for every
  // reply, not only the live one that questions.js handles.
  document.addEventListener("click", function (event) {
    var link = event.target.closest(".qlist a");
    if (!link) {
      return;
    }
    var card = document.getElementById(link.getAttribute("href").slice(1));
    var section = card ? card.closest("details.sec") : null;
    if (section) {
      section.open = true;
    }
  });

  // "Open all" / "Close all" for one agent reply's collapsible sections.
  // Delegated, so replies appended by the poll get working buttons too.
  document.addEventListener("click", function (event) {
    var button = event.target.closest("[data-open-secs], [data-close-secs]");
    if (!button) {
      return;
    }
    var open = button.hasAttribute("data-open-secs");
    var target =
      button.getAttribute("data-open-secs") ||
      button.getAttribute("data-close-secs");
    var root = document.getElementById(target);
    if (!root) {
      return;
    }
    root.querySelectorAll("details.sec").forEach(function (section) {
      section.open = open;
    });
  });

  // The editor's Discard button opens the confirmation dialog instead of
  // submitting the request that renders the no-JavaScript confirmation page.
  document.querySelectorAll("[data-open-dialog]").forEach(function (button) {
    button.addEventListener("click", function (event) {
      var dialog = document.getElementById(button.getAttribute("data-open-dialog"));
      if (!dialog) {
        return;
      }
      event.preventDefault();
      if (dialog.hasAttribute("open")) {
        dialog.removeAttribute("open");
      }
      if (typeof dialog.showModal === "function") {
        dialog.showModal();
      }
    });
  });

  // A dialog the server rendered open is the no-JS confirmation.  Upgrade it
  // to a modal so it gets the backdrop and focus handling.
  document.querySelectorAll("dialog[data-auto-open]").forEach(function (dialog) {
    if (typeof dialog.showModal !== "function") {
      return;
    }
    if (dialog.hasAttribute("open")) {
      dialog.removeAttribute("open");
    }
    dialog.showModal();
  });

  // The shortcuts help is in base.html, so every page has it.  It is a native
  // <dialog>: Esc closes it and its form is method="dialog", so only the
  // backdrop needs script.  A click on the backdrop is the one whose target is
  // the dialog itself, but so is a click on the dialog's own padding, hence
  // the position check.
  var helpDialog = document.getElementById("help-dialog");
  if (helpDialog) {
    helpDialog.addEventListener("click", function (event) {
      if (event.target !== helpDialog) {
        return;
      }
      var rect = helpDialog.getBoundingClientRect();
      if (
        event.clientX >= rect.left &&
        event.clientX <= rect.right &&
        event.clientY >= rect.top &&
        event.clientY <= rect.bottom
      ) {
        return;
      }
      helpDialog.close();
    });
  }

  // The editor's repository select reveals the two "new repository" fields
  // only while "Add a project…" is chosen.  Without JavaScript both fields
  // stay visible, which is why they are never hidden on the server.
  var repoSelect = document.getElementById("repo");
  var newRepoFields = document.getElementById("repo-new-fields");
  if (repoSelect && repoSelect.tagName === "SELECT" && newRepoFields) {
    var repoNewUrl = document.getElementById("repo_new_url");
    var repoNewName = document.getElementById("repo_new_name");
    var noProjectBox = document.getElementById("no_project");
    var newRepoValue = "";
    var syncNewRepoFields = function () {
      var noProjectChosen = Boolean(noProjectBox && noProjectBox.checked);
      var adding = repoSelect.value === newRepoValue && !noProjectChosen;
      newRepoFields.hidden = !adding;
      if (!adding) {
        // A stale URL must not win over the repository the user picked.
        if (repoNewUrl) {
          repoNewUrl.value = "";
        }
        if (repoNewName) {
          repoNewName.value = "";
        }
      }
    };
    repoSelect.addEventListener("change", syncNewRepoFields);
    if (noProjectBox) {
      noProjectBox.addEventListener("change", syncNewRepoFields);
    }
    syncNewRepoFields();
  }

  // Image thumbnails and Markdown images in the thread open in a native
  // dialog.  Delegated, so entries appended by the poll work without
  // rebinding.  A Markdown image has no data-lightbox, so its own src and alt
  // feed the dialog; preventDefault stops a linked image from navigating as
  // well.  Only a same-origin source can go in the dialog: the CSP would
  // block an external image anyway, and swallowing the click would break the
  // link wrapped around it, so an off-site image is left entirely alone.
  var lightbox = document.getElementById("lightbox");
  if (lightbox) {
    var lightboxImage = lightbox.querySelector("img");
    // The element the dialog was last opened from, so the arrows can step to
    // its neighbour.  It is the resolved candidate, not the raw click target:
    // a thumbnail click lands on the <img> inside the button, which is not
    // itself in the list.
    var lightboxOrigin = null;
    /* What one element shows in the dialog, or null if it opens nothing.  The
       click handler and the arrow keys share this one rule, or they would drift
       apart about which images are in the set.  `element` is the candidate
       itself: an image inside a [data-lightbox] button resolves to the button,
       which is what a list of candidates holds. */
    function lightboxTarget(element) {
      var trigger = element.closest("[data-lightbox]");
      if (trigger) {
        return {
          element: trigger,
          source: trigger.getAttribute("data-lightbox") || "",
          alt: trigger.getAttribute("aria-label") || "",
        };
      }
      if (!element.matches(".md img")) {
        return null;
      }
      // Agent Markdown can hold an image URL the parser refuses (a port over
      // 65535, say).  The arrows scan every image on the page, so a throw here
      // would stop navigation between all the valid ones.
      var resolved;
      try {
        resolved = new URL(
          element.getAttribute("src") || "",
          window.location.href
        );
      } catch (error) {
        return null;
      }
      if (resolved.origin !== window.location.origin) {
        return null;
      }
      return {
        element: element,
        source: resolved.href,
        alt: element.getAttribute("alt") || "",
      };
    }
    /* Every image the dialog can show, in document order, read at the moment
       it is wanted: the poll appends entries while the dialog is open, so a
       list cached at open time would miss them.  An image nested in a trigger
       resolves to that trigger, and the identity check drops it, so the same
       picture is never two stops.  Images in collapsed sections are found
       too, because nothing here looks at layout. */
    function lightboxEntries() {
      var found = [];
      var nodes = document.querySelectorAll("[data-lightbox], .md img");
      for (var i = 0; i < nodes.length; i++) {
        var target = lightboxTarget(nodes[i]);
        if (target && target.element === nodes[i]) {
          found.push(target);
        }
      }
      return found;
    }
    function setLightboxImage(target) {
      if (lightboxImage) {
        lightboxImage.src = target.source;
        lightboxImage.alt = target.alt;
      }
    }
    document.addEventListener("click", function (event) {
      if (event.target === lightbox) {
        lightbox.close();
        return;
      }
      var target = lightboxTarget(event.target);
      if (!target) {
        return;
      }
      // A Markdown image is often wrapped in a link, so its click must not
      // navigate as well; a thumbnail button has nothing to navigate.
      if (!event.target.closest("[data-lightbox]")) {
        event.preventDefault();
      }
      lightboxOrigin = target.element;
      setLightboxImage(target);
      if (typeof lightbox.showModal === "function") {
        lightbox.showModal();
      }
    });
    /* Arrows step through the images without wrapping at either end.  The
       handler is on the document and gated on the dialog being open, rather
       than on the dialog itself, because a browser that leaves focus on the
       body after showModal() would never deliver the key to the dialog.
       app.js's page shortcuts stay out of dialogs as they always have.
       Alt+Left and Alt+Right are browser history, which is why a modified
       arrow is left alone. */
    document.addEventListener("keydown", function (event) {
      if (!lightbox.open) {
        return;
      }
      if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") {
        return;
      }
      if (event.ctrlKey || event.altKey || event.metaKey || event.shiftKey) {
        return;
      }
      var entries = lightboxEntries();
      var index = -1;
      for (var i = 0; i < entries.length; i++) {
        if (entries[i].element === lightboxOrigin) {
          index = i;
          break;
        }
      }
      // The poll can replace the entry the dialog was opened from (live steps
      // are rebuilt every few seconds), and then nothing says where in the
      // list to count from.
      if (index === -1) {
        return;
      }
      var next = entries[index + (event.key === "ArrowLeft" ? -1 : 1)];
      if (!next) {
        return;
      }
      event.preventDefault();
      lightboxOrigin = next.element;
      setLightboxImage(next);
    });
  }

  // The dock's phone More menu is a native popover: opening, the outside tap
  // and Escape are the browser's.  A link inside it still has to close it, so
  // a page the browser restores from the back/forward cache cannot come back
  // with the menu lying over the page.  hidePopover() on a closed popover does
  // nothing, and the guard keeps browsers without popovers from calling it.
  document.addEventListener("click", function (event) {
    var link = event.target.closest(".dock-more a");
    if (!link) {
      return;
    }
    var menu = link.closest("[popover]");
    if (menu && typeof menu.hidePopover === "function") {
      menu.hidePopover();
    }
  });

  /* ---------- keyboard shortcuts ---------- */

  /* One handler for every page.  A shortcut clicks the real control instead of
     reimplementing it, because the state buttons submit hidden forms and the
     row links navigate: a click is the only path that cannot diverge from the
     mouse.  Targets are looked up at key time, never bound here, because the
     ticket poll replaces the composer's actions and the home poll replaces the
     whole list. */
  function isTyping(target) {
    if (!target || !target.closest) {
      return false;
    }
    if (target.closest("input, textarea, select")) {
      return true;
    }
    var editable = target.closest("[contenteditable]");
    return Boolean(editable && editable.isContentEditable);
  }

  /* ``visible`` is false for the dock's links on the ticket and editor pages,
     whose layout hides the dock: "g" sequences must still work there.  The
     state buttons are checked because a hidden button is how the server
     declines an action.  The state menu's items are exempt: the list is
     collapsed, not declined, and the server only renders the actions the
     current state allows. */
  function activate(name, mustBeVisible) {
    var element = document.querySelector('[data-shortcut="' + name + '"]');
    if (!element || element.disabled) {
      return false;
    }
    if (element.getAttribute("aria-disabled") === "true") {
      return false;
    }
    if (mustBeVisible && element.getClientRects().length === 0) {
      var menu = element.closest("[data-shortcut-menu]");
      // A menu item has no boxes while its menu is collapsed; that is not a
      // declined action.  A hidden button inside an open (or collapsed) menu
      // still is, so the item's own hidden state is checked too.
      if (!menu || !menu.hidden || element.hidden) {
        return false;
      }
    }
    // The search shortcut targets a form, because the same control is a rail
    // field on the wide layout and a link to the search page on a phone.
    // Clicking a form does nothing, so the form branches: focus its field
    // when the page renders one, and otherwise go to its action.  Neither is
    // a submit; Enter still belongs to the user.  The field's text is
    // selected so the next keystroke replaces the previous query instead of
    // appending to it.
    if (element.tagName === "FORM") {
      var field = element.querySelector("input");
      if (field && field.getClientRects().length > 0) {
        field.focus();
        field.select();
        return true;
      }
      var action = element.getAttribute("action");
      if (!action) {
        return false;
      }
      window.location.assign(action);
      return true;
    }
    element.click();
    return true;
  }

  /* The home and archive lists are flat, all groups together; the row links
     are the focus targets, so Enter opens one natively. */
  function moveRow(step) {
    var rows = document.querySelectorAll("a.row");
    if (!rows.length) {
      return;
    }
    var current = Array.prototype.indexOf.call(rows, document.activeElement);
    var next = current === -1 ? (step > 0 ? 0 : rows.length - 1) : current + step;
    if (next < 0 || next >= rows.length) {
      return;
    }
    rows[next].focus();
  }

  /* "?" needs Shift, which is why the handler above ignores the other
     modifiers but never shiftKey.  The dialog is in base.html. */
  function openHelp() {
    if (!helpDialog || typeof helpDialog.showModal !== "function") {
      return false;
    }
    helpDialog.showModal();
    return true;
  }

  /* The reply box is the only text target a prefix sequence can replay
     into.  A list, the editor and a Done or Parked ticket have none, so a
     prefix key there has no pending text to protect. */
  function replyBox() {
    var reply = document.getElementById("reply");
    if (!reply || reply.disabled || reply.readOnly) {
      return null;
    }
    return reply;
  }

  /* On the ticket page a key that is not a shortcut starts a reply, so the
     user can just type.  Focusing during keydown, without preventDefault, makes
     the browser insert the key into the newly focused textarea.  The caret goes
     to the end so a saved draft is continued, not prefixed.  ``pending`` replays
     the prefix presses that armed a sequence, so "sure" does not become
     "ure".  Inserting it here fires no "input"; the keystroke that follows
     does, and the autosave then writes the whole value. */
  function typeIntoReply(pending) {
    var reply = replyBox();
    if (!reply) {
      return;
    }
    var end = reply.value.length;
    reply.focus();
    reply.setSelectionRange(end, end);
    if (pending) {
      reply.setRangeText(pending, end, end, "end");
    }
  }

  /* One "prefix key, then a second key" mechanism for both state actions
     ("s") and navigation ("g").  The pending buffer holds every prefix key
     that armed a sequence, separate from the timer so the text survives an
     expired window; the timer only decides whether the next key is still a
     shortcut.  A state shortcut must be visible because a hidden state button
     is how the server declines that action; the phone layout hides the dock on
     the ticket and editor pages, so on a phone its links are activated
     regardless of visibility.
     Only the lowercase prefix key arms a sequence: the check is against
     event.key, never its lowercased form, so a Shift-held "S" that starts
     "So" or "SQL" types normally.  The second key is still matched
     case-insensitively, as it always was. */
  var PREFIX_SHORTCUTS = {
    s: { n: "sn", q: "sq", d: "sd", p: "sp" },
    g: { t: "gt", a: "ga", f: "gf", p: "gp", s: "gs", n: "gn", v: "gv", k: "gk" },
  };
  var PREFIX_SEQUENCE_MS = 1500;
  var pendingReplyText = "";
  var pendingPrefix = "";
  var prefixSequenceStart = 0;
  var prefixExpiryTimer = 0;
  /* The key a question-card shortcut claimed, held until its keyup.  Opening
   * the Other field moves focus into its input, so without this a held digit
   * would auto-repeat into that field (or the reply box) instead of staying
   * one answer. */
  var claimedRepeatKey = "";

  /* The armed prefix is one attribute on <body>; a control's badge letter
     comes from its own data-shortcut-key, and the CSS decides which controls
     answer which prefix.  Nothing is bound or created per element, so the
     ticket poll can replace the composer's buttons while a sequence is armed
     and the next render still badges correctly.  Expiry hides the badge on its
     own timer: waiting for the next keydown would leave it up on an idle
     page. */
  function setArmedPrefix(prefix) {
    if (prefix) {
      document.body.setAttribute("data-shortcut-prefix", prefix);
    } else {
      document.body.removeAttribute("data-shortcut-prefix");
    }
  }

  function armPrefix(prefix) {
    pendingPrefix = prefix;
    prefixSequenceStart = Date.now();
    setArmedPrefix(prefix);
    window.clearTimeout(prefixExpiryTimer);
    prefixExpiryTimer = window.setTimeout(function () {
      setArmedPrefix("");
    }, PREFIX_SEQUENCE_MS);
  }

  /* A key ended the sequence.  pendingReplyText deliberately survives, because
     "s", a pause, "ure" must still type "sure". */
  function disarmPrefix() {
    pendingPrefix = "";
    window.clearTimeout(prefixExpiryTimer);
    prefixExpiryTimer = 0;
    setArmedPrefix("");
  }

  function prefixShortcut(prefix, key) {
    var shortcuts = PREFIX_SHORTCUTS[prefix];
    return Object.prototype.hasOwnProperty.call(shortcuts, key)
      ? shortcuts[key]
      : null;
  }

  /* Ctrl+/ must work on every page, and on the ticket page it must not lose
     reply text.  ticket.js's flushDraft waits for an in-flight Send and for
     in-flight saves, then saves the latest text; it resolves false when that
     save failed, in which case the page stays put with the error already
     shown.  A page without the composer navigates immediately. */
  function goToNextTicket() {
    var main = document.getElementById("ticket");
    var ticketId = main ? main.getAttribute("data-ticket-id") : "";
    var url = "/next";
    if (ticketId) {
      url += "?after=" + encodeURIComponent(ticketId);
    }
    var flush = Sym.flushDraft;
    var wait = typeof flush === "function" ? flush() : Promise.resolve(true);
    wait
      .then(function (saved) {
        if (saved) {
          window.location.assign(url);
        }
      })
      .catch(function () {});
  }

  document.addEventListener("keydown", function (event) {
    /* A repeat of a key a question-card shortcut already claimed must not
       reach whatever that claim focused (Other opens and focuses its input,
       and a pick can hide a card under the pointer).  This check is before
       the ignored / focused-field branch for exactly that reason. */
    if (
      event.repeat &&
      claimedRepeatKey !== "" &&
      event.key === claimedRepeatKey
    ) {
      event.preventDefault();
      return;
    }
    /* A modifier's own keydown types nothing.  Shift must not disarm: it is
       what "s", Shift+U relies on to type "sU", and Shift plus the second key
       of a sequence still fires it.  CapsLock does end the sequence (the user
       is leaving the keyboard's letter case alone), and since it types
       nothing the pending reply text survives. */
    if (event.key === "Shift") {
      return;
    }
    if (event.key === "CapsLock") {
      disarmPrefix();
      return;
    }
    /* Checked before the ignored branch below, which returns for every
       ctrlKey and isTyping event: this is the one shortcut that must work
       while a field has focus, and Chrome and Firefox leave Ctrl+/ unbound.
       Other keys were rejected: browsers do not let a page take Ctrl+N, Ctrl+U
       is view source, Ctrl+I is Firefox's Page Info, Ctrl+M mutes the tab in
       Firefox, and GNOME's emoji picker can take Ctrl+. first.
       Alt is excluded because AltGr reports ctrlKey on some layouts; meta is
       excluded because this is Ctrl-only; defaultPrevented is excluded
       because another handler already claimed the key.  A modal dialog still
       swallows it, like every other page shortcut. */
    if (
      event.key === "/" &&
      event.ctrlKey &&
      !event.altKey &&
      !event.metaKey &&
      !event.defaultPrevented &&
      document.querySelector("dialog[open]") === null
    ) {
      event.preventDefault();
      pendingReplyText = "";
      disarmPrefix();
      goToNextTicket();
      return;
    }
    /* Alt+Up / Alt+Down jump to the previous or next message on the ticket
       page.  Checked before the ignored branch below, which returns for every
       altKey.  Unlike Ctrl+/, this one stays out of fields: inside a field the
       user is editing text, and the shortcut must not move the page under the
       caret.  Alt+Left and Alt+Right are browser history, which is why only
       the vertical arrows are claimed.  ticket.js provides the hook and is
       loaded only on the ticket page, so "ticket page only" needs no check
       here; the hook answers true whenever its control is on screen, and the
       key is then swallowed even at an end, because an unprevented
       Alt+arrow scrolls the page natively and key repeat would do it
       again. */
    if (
      event.altKey &&
      (event.key === "ArrowUp" || event.key === "ArrowDown") &&
      !event.ctrlKey &&
      !event.metaKey &&
      !event.shiftKey &&
      !event.defaultPrevented &&
      !isTyping(event.target) &&
      document.querySelector("dialog[open]") === null &&
      typeof Sym.messageJump === "function" &&
      Sym.messageJump(event.key === "ArrowUp" ? -1 : 1)
    ) {
      event.preventDefault();
      pendingReplyText = "";
      disarmPrefix();
      return;
    }
    /* An ignored key still cancels an armed prefix: otherwise "s", Ctrl+C, "d"
       would mark the ticket Done.  The event's own job is left alone (no
       preventDefault), and a modal dialog swallows every page shortcut so the
       discard confirmation and the lightbox behave like plain dialogs. */
    var ignored =
      event.defaultPrevented ||
      event.ctrlKey ||
      event.altKey ||
      event.metaKey ||
      isTyping(event.target) ||
      document.querySelector("dialog[open]") !== null;
    if (ignored) {
      pendingReplyText = "";
      disarmPrefix();
      return;
    }
    var key = event.key.toLowerCase();
    var now = Date.now();
    var awaitingPrefix =
      pendingPrefix !== "" && now - prefixSequenceStart <= PREFIX_SEQUENCE_MS;
    /* Only a control the page actually offers is clicked: "s","q" on a ticket
       with no Send to QA falls through to the typing branch, so the reply gets
       the "sq" the user meant to type. */
    if (awaitingPrefix) {
      var shortcut = prefixShortcut(pendingPrefix, key);
      if (shortcut && activate(shortcut, pendingPrefix === "s")) {
        // A held "f" would repeat into the field the search shortcut just
        // focused, so claim it until its keyup, exactly like a question-card
        // shortcut claims the key that focuses one of its fields.
        if (shortcut === "gf") {
          claimedRepeatKey = event.key;
        }
        pendingReplyText = "";
        disarmPrefix();
        event.preventDefault();
        return;
      }
      if (shortcut === "gf") {
        // Voice mode has no dock, so no form carries the shortcut there.
        // Search is still a destination, so the sequence keeps working.
        pendingReplyText = "";
        disarmPrefix();
        event.preventDefault();
        window.location.assign("/search");
        return;
      }
    }
    /* A prefix key starts a sequence, or extends the one already armed, so
       "s","s","h" types "ssh"; the case is kept because that is what the user
       pressed.  The key is matched exactly and Shift must be up, so only the
       unshifted prefix arms: "So" and "SQL" start with an ordinary letter.
       The shiftKey check also covers Caps Lock, under which Shift+S reports
       the lowercase "s" while still typing an ordinary letter.  A *different*
       prefix key cannot be a second key of the armed sequence: with a reply
       box it falls through to typing below, which keeps "sg" together in the
       reply, but with nothing to type into it must not block the new sequence,
       or "s", a pause, then "g" "t" would do nothing on the home page. */
    if (
      !event.shiftKey &&
      Object.prototype.hasOwnProperty.call(PREFIX_SHORTCUTS, event.key)
    ) {
      if (pendingPrefix === "" || pendingPrefix === event.key) {
        pendingReplyText += event.key;
        armPrefix(event.key);
        return;
      }
      if (!replyBox()) {
        pendingReplyText = event.key;
        armPrefix(event.key);
        return;
      }
    }
    /* Question cards claim digits and the tab arrows.  app.js stays the single
       arbiter so the "s"/"g" prefix sequences and type-to-reply keep priority:
       while a sequence is awaiting its second key, or prefix text is waiting
       to be replayed into the reply box, the cards get no say.  The handler
       itself applies only the card lock; app.js's guards above still decide
       every other exclusion. */
    if (
      !awaitingPrefix &&
      pendingReplyText === "" &&
      window.SymQuestions &&
      typeof window.SymQuestions.handleKey === "function" &&
      window.SymQuestions.handleKey(event)
    ) {
      claimedRepeatKey = event.key;
      event.preventDefault();
      return;
    }
    // Any other key cancels the armed sequence but still does its own job, so
    // a stray "s" before "j" does not swallow the "j".
    disarmPrefix();
    if (key === "?") {
      pendingReplyText = "";
      if (openHelp()) {
        event.preventDefault();
      }
    } else if ((key === "j" || key === "k") && document.querySelector("a.row")) {
      pendingReplyText = "";
      moveRow(key === "j" ? 1 : -1);
    } else if (Array.from(event.key).length === 1 && event.key !== " ") {
      /* Space is left alone so it still scrolls the page or presses a button,
         which is why it falls into the clearing branch below instead of here.
         Array.from counts code points: an astral character has a length of 2. */
      var replay = pendingReplyText;
      pendingReplyText = "";
      typeIntoReply(replay);
    } else {
      pendingReplyText = "";
    }
  });

  document.addEventListener("keyup", function (event) {
    if (event.key === claimedRepeatKey) {
      claimedRepeatKey = "";
    }
  });
  /* A keyup can be lost when the window loses focus mid-hold; forget the
   * claim rather than swallow a later, unrelated key. */
  window.addEventListener("blur", function () {
    claimedRepeatKey = "";
  });

  /* ---------- the "Saved 14:38" indicator ---------- */

  Sym.showSaved = function (id, savedAt) {
    var indicator = document.getElementById(id);
    if (!indicator) {
      return;
    }
    var text = indicator.querySelector("[data-saved-text]");
    if (!text) {
      return;
    }
    var date = savedAt ? new Date(savedAt) : null;
    indicator.hidden = false;
    if (!date || Number.isNaN(date.valueOf())) {
      indicator.dataset.state = "saved";
      text.textContent = "Saved";
      return;
    }
    indicator.dataset.state = "saved";
    text.textContent = "Saved " + timeFormatter.format(date);
    indicator.title = dateTimeFormatter.format(date);
  };

  Sym.showNotSaved = function (id) {
    var indicator = document.getElementById(id);
    if (!indicator) {
      return;
    }
    var text = indicator.querySelector("[data-saved-text]");
    indicator.hidden = false;
    indicator.dataset.state = "error";
    if (text) {
      text.textContent = "Not saved";
    }
  };

  Sym.hideSaved = function (id) {
    var indicator = document.getElementById(id);
    if (indicator) {
      indicator.hidden = true;
    }
  };

  /* The search page puts autofocus on its own field only before a search has
     run.  From 800 px up that form is hidden and the rail's field is the
     visible one, so the browser's autofocus has nowhere to land: focus the
     rail field instead.  With results on the page there is no autofocus
     attribute and nothing moves, which keeps the "j"/"k" and "g" keys typing
     into the page rather than the box. */
  function moveSearchAutofocus() {
    var source = document.querySelector(".home > .search-form input[autofocus]");
    if (!source || source.getClientRects().length > 0) {
      return;
    }
    var rail = document.querySelector(".dock-search input");
    if (rail && rail.getClientRects().length > 0) {
      rail.focus();
    }
  }

  document.addEventListener("DOMContentLoaded", moveSearchAutofocus);

  Sym.formatTimes(document);
  document.addEventListener("visibilitychange", function () {
    if (!document.hidden) {
      Sym.formatTimes(document);
    }
  });
})();

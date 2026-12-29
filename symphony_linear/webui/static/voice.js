/* Voice mode: read one unread Needs Input reply at a time, then listen for the
 * answer and post it.
 *
 * The page hands the driving user one ticket at a time.  Reading plays a title
 * clip and then the reply's audio, which is the same streamed Soniox audio the
 * ticket page's speak button uses.  Listening is one Sym.dictate session from
 * dictation.js, so this page never copies the microphone or WebSocket code.
 * Review shows the transcript and starts a short countdown that posts it on
 * its own; tapping the large button cancels the countdown and leaves the
 * manual Send the page had before, and the timer is the only thing that posts.
 *
 * Two page-wide audio elements are in play.  app.js owns the cue tones and
 * speech.js owns the ticket page's reply playback; voice mode needs neither
 * script on this page, so it keeps its own speech element here with the same
 * iOS rules (unlock inside a gesture, a media element rather than Web Audio,
 * and a whole-file fallback when the streamed GET will not play).  The tone
 * element is app.js's, unlocked by Sym.unlockAudio() in the first tap.
 *
 * Every asynchronous continuation checks ``generation`` against the value it
 * captured.  Skip, Answer now, Off and a new ticket all bump it, so a late
 * speech answer, dictation result or queue poll cannot touch the state that
 * replaced it.
 */
(function () {
  "use strict";

  var Sym = window.Sym;
  var root = document.getElementById("voice");
  if (!Sym || !root) {
    return;
  }

  var toggle = document.getElementById("voice-toggle");
  var toggleLabel = document.getElementById("voice-toggle-label");
  var ticketBox = document.getElementById("voice-ticket");
  var idText = document.getElementById("voice-id");
  var titleText = document.getElementById("voice-title");
  var queueText = document.getElementById("voice-queue");
  var transcriptBox = document.getElementById("voice-transcript");
  var action = document.getElementById("voice-action");
  var actionMain = document.getElementById("voice-action-main");
  var actionSub = document.getElementById("voice-action-sub");
  var small = document.getElementById("voice-small");
  var clearButton = document.getElementById("voice-clear");
  var readButton = document.getElementById("voice-read");
  var skipButton = document.getElementById("voice-skip");
  var stateButton = document.getElementById("voice-state-button");
  var stateMenu = document.getElementById("voice-state-menu");
  var qaButton = stateMenu.querySelector('[data-action="qa"]');
  var hint = document.getElementById("voice-hint");

  var QUEUE_URL = root.getAttribute("data-api-queue");
  var TEXT_URL = root.getAttribute("data-api-text");

  /* A ticket page's Voice mode link opens this page with ?ticket=<id>, and the
     queue then offers that ticket first even though its newest reply may have
     been heard already.  The pin is one-shot: the address is rewritten without
     it as soon as a ticket starts reading, so a reload or a second Start reads
     the ordinary unread queue rather than replaying the same reply.  An id the
     queue does not know or cannot read is simply ignored there. */
  var pinnedTicket =
    new window.URLSearchParams(window.location.search).get("ticket") || "";

  /* The mockup's "checks every 3 s" cadence.  A poll that errors keeps the same
     interval: the orchestrator's own loop is the retry mechanism, and a
     backoff here would only delay a ticket that came back. */
  var POLL_MS = 3000;
  /* A queue answer is a few hundred bytes.  The deadline covers the headers and
     the body parse: a response that sends headers and then stalls must not hold
     the single-flight slot forever. */
  var POLL_DEADLINE_MS = 20000;

  /* iPhone Safari may accept the streamed source and never play it: no error
     event and no rejected play().  Eight seconds is far past a working
     browser, where the daemon has the first bytes before the POST answers. */
  var STREAM_START_TIMEOUT_MS = 8000;

  /* The review countdown.  The timer decides when to send; the CSS animation
     on .voice-progress only draws the bar and shares this duration. */
  var SEND_COUNTDOWN_MS = 5000;

  /* 0.1 seconds of 8-bit silence at 8 kHz, copied from speech.js.  It is never
     meant to be heard; it carries the first tap's gesture into the speech
     element so the audio a POST produces later may play. */
  var SILENT_SOURCE =
    "data:audio/wav;base64,UklGRkQDAABXQVZFZm10IBAAAAABAAEAQB8AAEAfAAABAAgAZGF0YSADAACAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgA==";

  /* off, reading, listening, review or waiting.  It mirrors the mockup and is
     also the value of data-state on the page, which the stylesheet keys on. */
  var state = "off";
  var enabled = false;
  /* Bumped by every path that abandons the current step. */
  var generation = 0;
  var queue = [];
  /* Comment ids this page session must not offer again: skipped, or already
     heard or answered but whose seen marker may not have reached the store. */
  var skipped = Object.create(null);
  /* Comment ids with a state change on the way to the daemon.  Kept apart
     from ``skipped`` because a failed request must make the ticket eligible
     again; an entry here still excludes the ticket across Off and On, since
     the late success would otherwise land on a newer view of the same
     ticket. */
  var pendingState = Object.create(null);
  var current = null;
  var transcript = "";
  /* The Send idempotency token for the reply being reviewed.  A retry after a
     lost response reuses it, so the daemon recognises the original commit;
     a successful send clears it and the next review mints a new one. */
  var sendToken = "";
  /* The review countdown's timer, or null outside the countdown.  Every exit
     from Review clears it, and the callback also checks ``generation`` so a
     timer that somehow survives cannot post to a newer view. */
  var countdownTimer = null;
  /* The stop cue that just ended Listening.  Review's start tone waits for it
     to settle rather than cutting it off; only a cue from the current listen
     is kept, because beginListening resets it. */
  var listeningStopTone = null;
  var dictation = null;
  /* False while the microphone permission prompt is still open.  A Stop then
     cancels the session instead of asking it to finish, which would record a
     moment and send it to Soniox. */
  var dictationRecording = false;
  /* True while a state change is on its way to the daemon.  The controls are
     disabled too, but the flag also stops a programmatic second request and
     an item click that lands while the menu is closing. */
  var stateBusy = false;
  var screenOn = null;
  /* True when the page was not visible at the start of the current Reading or
     Listening step, or stopped being visible during it.  A phone with the
     screen off suspends the audio and the microphone, so a failure there is
     normal and must not count against the ticket. */
  var stepHidden = false;
  /* The generation of a Reading step whose clip failed while the page was
     hidden.  That ticket is deliberately not skipped: the same step is read
     again when the page comes back.  Comparing this with ``generation`` is
     what stops a late visibilitychange from restarting a step the human
     already left, because every action and every new step bumps the
     generation. */
  var rereadRun = 0;
  var pollTimer = null;
  /* One queue request at a time.  A request that was in flight when the mode
     was switched Off and On again, or when the page advanced explicitly, must
     not decide the new step: pollEpoch changes and its answer is dropped. */
  var pollInFlight = false;
  var pollPending = false;
  var pollEpoch = 0;
  /* True from turning the mode on until the first queue answer. */
  var searching = false;
  var pollController = null;

  /* ------------------------------------------------------------------ */
  /* Speech playback                                                     */
  /* ------------------------------------------------------------------ */

  function abortError() {
    var error = new Error("Playback stopped.");
    error.name = "AbortError";
    return error;
  }

  function speechPlayer() {
    var audio = new window.Audio();
    var blobUrl = null;
    var deadline = null;
    /* The whole start of one clip is bounded, not just the streamed source:
       the 8 s stream deadline can hand over to a whole-file download, and a
       blob that never starts would otherwise wait forever.  The attempt
       deadline aborts the download's AbortController and rejects, which is
       what turns a dead clip into a skip. */
    var ATTEMPT_TIMEOUT_MS = 30000;
    var attemptDeadline = null;
    /* A clip that has started but stops advancing is a stall, not an end: a
       paused decoder, a dropped connection or a stream that never resumes.
       Thirty seconds without a timeupdate that moves currentTime is far past a
       normal buffer underrun, and the caller turns it into a skip rather than
       waiting forever for an ended event that may never come. */
    var STALL_TIMEOUT_MS = 30000;
    var stallTimer = null;
    var lastProgress = -1;
    /* The clip being prepared or played.  A fresh object per play() is what
       lets a late event from a stopped clip be told apart from the current
       one even when the same address plays again. */
    var attempt = null;

    function clearAttemptDeadline() {
      if (attemptDeadline !== null) {
        window.clearTimeout(attemptDeadline);
        attemptDeadline = null;
      }
    }

    function armAttemptDeadline(clip) {
      clearAttemptDeadline();
      attemptDeadline = window.setTimeout(function () {
        attemptDeadline = null;
        if (attempt !== clip || clip.stage === "playing") {
          return;
        }
        settle(new Error("The audio did not start."));
      }, ATTEMPT_TIMEOUT_MS);
    }

    function clearStall() {
      if (stallTimer !== null) {
        window.clearTimeout(stallTimer);
        stallTimer = null;
      }
    }

    function armStall(clip) {
      clearStall();
      stallTimer = window.setTimeout(function () {
        stallTimer = null;
        if (attempt !== clip || clip.stage !== "playing") {
          return;
        }
        settle(new Error("The audio stopped playing."));
      }, STALL_TIMEOUT_MS);
    }

    function releaseBlob() {
      if (blobUrl) {
        window.URL.revokeObjectURL(blobUrl);
        blobUrl = null;
      }
    }

    function clearDeadline() {
      if (deadline !== null) {
        window.clearTimeout(deadline);
        deadline = null;
      }
    }

    /* Removing the source and calling load() closes a streamed GET; pausing
       alone leaves its connection reading.  Every source swap goes through
       detach() so no earlier request runs beside the new one. */
    function detach() {
      clearDeadline();
      clearStall();
      audio.pause();
      audio.removeAttribute("src");
      audio.load();
      releaseBlob();
    }

    function settle(error) {
      var finished = attempt;
      if (!finished) {
        return;
      }
      attempt = null;
      clearAttemptDeadline();
      clearStall();
      /* Abort a fallback download still in flight; its own catch sees that
         this attempt is over and stays quiet. */
      finished.controller.abort();
      if (error) {
        detach();
        finished.reject(error);
        return;
      }
      /* A clip that ended has already closed its own GET, so it is left alone
         rather than detached: Chrome rejects the next clip's play() with
         "interrupted by a call to pause()" when the element is paused and
         reloaded in the microtask between the end and the following play. */
      releaseBlob();
      finished.resolve();
    }

    function playSource(clip) {
      var started;
      try {
        started = audio.play();
      } catch (error) {
        if (clip.stage === "stream") {
          fallback(clip);
        } else if (clip.stage === "blob") {
          settle(new Error("The audio could not be played."));
        }
        return;
      }
      if (started && typeof started.then === "function") {
        started.then(null, function () {
          if (attempt !== clip) {
            return;
          }
          if (clip.stage === "stream") {
            /* A browser that will not play audio of unknown length fails
               before any sound; the whole-file path is what it needs. */
            fallback(clip);
          } else if (clip.stage === "blob") {
            settle(new Error("The audio could not be played."));
          }
          /* A rejection whose stage is already "fallback" belongs to the
             stream play() that fallback's own detach() paused.  Settling it
             would abort the download that is now the only way to hear the
             clip. */
        });
      }
    }

    /* Fetch the whole mp3 from the same address and play it from a blob: URL.
       This covers a browser that will not send the page's Basic credentials on
       a media request and one that will not play a streamed source.  It is the
       last attempt: a failure here is shown to the human and nothing retries
       on its own. */
    function fallback(clip) {
      if (attempt !== clip || clip.stage !== "stream") {
        return;
      }
      clip.stage = "fallback";
      detach();
      window
        .fetch(clip.url, {
          method: "GET",
          headers: { Accept: "audio/mpeg" },
          cache: "no-store",
          credentials: "same-origin",
          signal: clip.controller.signal,
        })
        .then(function (response) {
          if (!response.ok) {
            throw new Error("The audio could not be fetched.");
          }
          return response.blob();
        })
        .then(function (blob) {
          if (attempt !== clip) {
            return;
          }
          releaseBlob();
          blobUrl = window.URL.createObjectURL(blob);
          clip.stage = "blob";
          audio.src = blobUrl;
          playSource(clip);
        })
        .catch(function (error) {
          if (attempt !== clip) {
            return;
          }
          settle(
            error && error.name === "AbortError"
              ? error
              : new Error("The audio could not be played."),
          );
        });
    }

    audio.addEventListener("playing", function () {
      if (!attempt || (attempt.stage !== "stream" && attempt.stage !== "blob")) {
        return;
      }
      /* Sound actually began, so the fallback and overall start deadlines no
         longer apply. */
      attempt.stage = "playing";
      clearDeadline();
      clearAttemptDeadline();
      lastProgress = audio.currentTime;
      armStall(attempt);
    });

    /* A playing clip that is not advancing may never fire ended.  Only a
       currentTime that actually moved counts as progress: Chrome can keep
       firing timeupdate at the same position while it waits for data. */
    audio.addEventListener("timeupdate", function () {
      if (!attempt || attempt.stage !== "playing") {
        return;
      }
      if (audio.currentTime === lastProgress) {
        return;
      }
      lastProgress = audio.currentTime;
      armStall(attempt);
    });

    audio.addEventListener("ended", function () {
      if (!attempt || attempt.stage !== "playing") {
        return;
      }
      settle(null);
    });

    audio.addEventListener("error", function () {
      if (!attempt) {
        return;
      }
      if (attempt.stage === "stream") {
        fallback(attempt);
        return;
      }
      /* During the fallback download the element has no source of ours, so a
         queued error from the dropped stream is not this attempt's failure. */
      if (attempt.stage === "blob" || attempt.stage === "playing") {
        settle(new Error("The audio could not be played."));
      }
    });

    /* A pause this script did not ask for: system media controls, a phone
       call, a Bluetooth device.  The caller treats it as an interrupted clip,
       so the reply is not marked heard.  settle()/detach() clear ``attempt``
       before pausing, so only an outside pause reaches here.

       Chrome fires pause immediately before ended when a clip finishes
       naturally, but ``audio.ended`` is already true at that point, so that
       pause is the finished clip and is left to the ended handler.  Settling
       on it would turn every finished reply into a cancellation and nothing
       would ever be marked seen. */
    audio.addEventListener("pause", function () {
      if (!attempt || attempt.stage !== "playing" || audio.ended) {
        return;
      }
      /* An outside pause is a failed clip, not a cancellation: AbortError is
         reserved for this page's own stop/Off, so the Reading caller must see
         a normal failure and skip the ticket instead of waiting forever. */
      settle(new Error("The audio stopped playing."));
    });

    return {
      /* Carry the first tap's gesture into the element.  Call it synchronously
         from the click handler; Safari ignores a play() after an await. */
      unlock: function () {
        if (!audio.paused) {
          return;
        }
        audio.src = SILENT_SOURCE;
        var started;
        try {
          started = audio.play();
        } catch (error) {
          return;
        }
        if (started && typeof started.catch === "function") {
          started.catch(function () {});
        }
      },
      /* Play one clip and resolve when it ends, or reject with AbortError when
         stop() (or the next play) replaces it.  A failure rejects with a
         readable message the caller shows. */
      play: function (url) {
        settle(abortError());
        var clip = {
          url: url,
          stage: "stream",
          controller: new AbortController(),
          resolve: null,
          reject: null,
        };
        attempt = clip;
        lastProgress = -1;
        var promise = new Promise(function (resolve, reject) {
          clip.resolve = resolve;
          clip.reject = reject;
        });
        audio.src = url;
        armAttemptDeadline(clip);
        deadline = window.setTimeout(function () {
          deadline = null;
          if (attempt === clip && clip.stage === "stream") {
            fallback(clip);
          }
        }, STREAM_START_TIMEOUT_MS);
        playSource(clip);
        return promise;
      },
      stop: function () {
        settle(abortError());
      },
    };
  }

  var speech = speechPlayer();

  /* ------------------------------------------------------------------ */
  /* Rendering                                                           */
  /* ------------------------------------------------------------------ */

  function setAction(label, detail, disabled) {
    actionMain.textContent = label;
    actionSub.textContent = detail;
    action.disabled = disabled === true;
  }

  function hideSmall() {
    closeStateMenu(false);
    small.hidden = true;
  }

  /* Send is one transaction: while it is in flight none of the other review
     actions may start a newer step, or its answer could land on that step. */
  function setSmallDisabled(disabled) {
    [stateButton, clearButton, readButton, skipButton].forEach(function (button) {
      button.disabled = disabled;
    });
  }

  /* The state menu is the ticket page's disclosure at this page's size.  The
     list is a popover, not a step of the mode, so it never changes data-state;
     only the chosen item does. */
  function closeStateMenu(focusButton) {
    if (!stateMenu || stateMenu.hidden) {
      return;
    }
    stateMenu.hidden = true;
    stateButton.setAttribute("aria-expanded", "false");
    if (focusButton) {
      stateButton.focus();
    }
  }

  function toggleStateMenu() {
    if (stateBusy) {
      return;
    }
    var open = stateMenu.hidden;
    if (open) {
      cancelCountdown();
    }
    stateMenu.hidden = !open;
    stateButton.setAttribute("aria-expanded", open ? "true" : "false");
    if (open) {
      var first = stateMenu.querySelector("button");
      if (first) {
        first.focus();
      }
    }
  }

  function updateQueueLine() {
    if (!enabled || !current) {
      queueText.hidden = true;
      return;
    }
    var position = 0;
    for (var index = 0; index < queue.length; index += 1) {
      if (queue[index].id === current.id) {
        position = index + 1;
        break;
      }
    }
    if (position === 0) {
      queueText.hidden = true;
      return;
    }
    queueText.textContent =
      "Ticket " + position + " of " + Math.max(queue.length, position);
    queueText.hidden = false;
  }

  function showOff() {
    clearCountdownTimer();
    state = "off";
    root.setAttribute("data-state", "off");
    current = null;
    transcript = "";
    sendToken = "";
    ticketBox.hidden = true;
    transcriptBox.hidden = true;
    hideSmall();
    setSmallDisabled(false);
    setAction("Start", "Tap to turn voice mode on", false);
    hint.textContent =
      "Voice mode reads each reply that needs your input, then listens for " +
      "your answer. The screen stays on while it runs. Keep this page open.";
    updateQueueLine();
  }

  function showWaiting(message) {
    clearCountdownTimer();
    state = "waiting";
    root.setAttribute("data-state", "waiting");
    ticketBox.hidden = true;
    transcriptBox.hidden = true;
    hideSmall();
    setSmallDisabled(false);
    setAction("Waiting", "The next reply plays by itself", true);
    hint.textContent =
      message ||
      "No unread replies in Needs Input. Replies you have already opened are not read again.";
    updateQueueLine();
  }

  function showReading() {
    closeStateMenu(false);
    clearCountdownTimer();
    state = "reading";
    root.setAttribute("data-state", "reading");
    ticketBox.hidden = false;
    idText.textContent = current.identifier + " · " + current.state;
    titleText.textContent = current.title;
    titleText.href = current.url;
    transcriptBox.hidden = true;
    small.hidden = false;
    setSmallDisabled(false);
    clearButton.hidden = true;
    readButton.hidden = true;
    skipButton.hidden = false;
    setAction("Answer now", "Stop the audio and start listening", false);
    hint.textContent = "Reading the reply aloud.";
    updateQueueLine();
  }

  function showListening() {
    closeStateMenu(false);
    clearCountdownTimer();
    state = "listening";
    root.setAttribute("data-state", "listening");
    ticketBox.hidden = false;
    transcriptBox.hidden = false;
    transcriptBox.textContent = "";
    small.hidden = false;
    setSmallDisabled(false);
    clearButton.hidden = true;
    readButton.hidden = true;
    skipButton.hidden = false;
    setAction("Listening", "Tap when you finish · stops after a 3 s pause", false);
    hint.textContent = "Say only “skip” to go to the next ticket.";
    updateQueueLine();
  }

  function showReview() {
    closeStateMenu(false);
    clearCountdownTimer();
    state = "review";
    root.setAttribute("data-state", "review");
    ticketBox.hidden = false;
    transcriptBox.hidden = false;
    transcriptBox.textContent = transcript;
    small.hidden = false;
    setSmallDisabled(false);
    clearButton.hidden = false;
    readButton.hidden = false;
    skipButton.hidden = false;
    setAction("Send", "Post this as your reply", false);
    hint.textContent = "Nothing is sent until you tap Send.";
    updateQueueLine();
  }

  function updateToggle() {
    toggle.setAttribute("aria-pressed", enabled ? "true" : "false");
    toggle.setAttribute("aria-label", enabled ? "Turn voice mode off" : "Turn voice mode on");
    toggleLabel.textContent = enabled ? "On" : "Off";
  }

  /* ------------------------------------------------------------------ */
  /* Queue                                                               */
  /* ------------------------------------------------------------------ */

  function queueUrl() {
    return pinnedTicket
      ? QUEUE_URL + "?ticket=" + encodeURIComponent(pinnedTicket)
      : QUEUE_URL;
  }

  /* Drop the pin once a ticket has started reading.  replaceState rewrites the
     current history entry instead of pushing one, so Back still leaves the
     page; without it a reload or a bookmark would replay the pinned reply. */
  function releasePinnedTicket() {
    if (!pinnedTicket) {
      return;
    }
    pinnedTicket = "";
    var address = new window.URL(window.location.href);
    address.searchParams.delete("ticket");
    window.history.replaceState(null, "", address);
  }

  function firstEligible() {
    for (var index = 0; index < queue.length; index += 1) {
      if (!skipped[queue[index].comment_id] && !pendingState[queue[index].comment_id]) {
        return queue[index];
      }
    }
    return null;
  }

  function advancePollEpoch() {
    pollEpoch += 1;
    /* A response that is still in flight belongs to the step that has just
       been replaced.  Aborting it frees the single-flight slot at once,
       including a body read that has sent headers and then stalled. */
    if (pollController) {
      pollController.abort();
      pollController = null;
    }
  }

  function schedulePoll(delay) {
    if (!enabled) {
      return;
    }
    if (pollInFlight) {
      /* The running request's completion starts this one.  Single-flight keeps
         a slow daemon from stacking requests behind each advance. */
      pollPending = true;
      return;
    }
    window.clearTimeout(pollTimer);
    pollTimer = window.setTimeout(poll, delay);
  }

  function finishPoll() {
    if (!enabled) {
      return;
    }
    if (pollPending) {
      pollPending = false;
      schedulePoll(0);
      return;
    }
    schedulePoll(POLL_MS);
  }

  function poll() {
    if (!enabled || pollInFlight) {
      return;
    }
    window.clearTimeout(pollTimer);
    pollTimer = null;
    pollInFlight = true;
    var epoch = pollEpoch;
    var controller = new AbortController();
    pollController = controller;
    var deadline = window.setTimeout(function () {
      /* The deadline covers the headers and the body parse: aborting the
         fetch rejects an unfinished response.json() as well. */
      controller.abort();
    }, POLL_DEADLINE_MS);
    window
      .fetch(queueUrl(), {
        headers: { Accept: "application/json" },
        cache: "no-store",
        credentials: "same-origin",
        signal: controller.signal,
      })
      .then(function (response) {
        if (!response.ok) {
          throw new Error("Request failed (" + response.status + ").");
        }
        return response.json();
      })
      .then(
        function (items) {
          window.clearTimeout(deadline);
          if (pollController === controller) {
            pollController = null;
          }
          pollInFlight = false;
          /* An exception while rendering one answer rejects this promise
             without running the paired failure callback below.  Without the
             finally, the page would never ask again.  The error itself still
             propagates, so it shows in the console as an unhandled rejection. */
          try {
            if (enabled && epoch === pollEpoch) {
              Sym.showConn(false);
              queue = Array.isArray(items) ? items : [];
              if (state === "waiting") {
                var next = firstEligible();
                if (next) {
                  startReading(next);
                } else if (searching) {
                  /* "Looking for a ticket" is true only until the first answer
                     arrives.  Leaving it on screen made an empty queue look
                     like a page that never finished loading. */
                  showWaiting();
                }
              }
              searching = false;
              updateQueueLine();
            }
          } finally {
            finishPoll();
          }
        },
        function () {
          window.clearTimeout(deadline);
          if (pollController === controller) {
            pollController = null;
          }
          pollInFlight = false;
          try {
            if (enabled && epoch === pollEpoch) {
              Sym.showConn(true);
            }
          } finally {
            finishPoll();
          }
        },
      );
  }

  function markSeen(item) {
    /* The seen marker is advisory UI state: a failure must not interrupt the
       read, and the skipped set already stops this page from offering the
       ticket again if the marker never lands. */
    Sym.postJSON(item.seen_url, { comment_id: item.comment_id }).catch(function () {});
  }

  /* ------------------------------------------------------------------ */
  /* Reading                                                             */
  /* ------------------------------------------------------------------ */

  /* Start tracking whether the page watches this step for all of it.  The
     visibilitychange listener below only ever sets the flag, never clears it,
     because the step counts as hidden once the page was hidden for any part of
     it.  A new step asks the browser again. */
  function beginStepVisibility() {
    stepHidden = document.visibilityState !== "visible";
  }

  function startReading(item) {
    var run = ++generation;
    rereadRun = 0;
    beginStepVisibility();
    /* The pinned ticket is the one this page was asked to read, so the pin is
       finished with the moment it is chosen; the failure path below also
       leaves it released, because a clip that never plays is still this
       ticket's turn and must not be offered again by the link's parameter. */
    releasePinnedTicket();
    current = item;
    /* A ticket already in QA cannot be sent to QA again: the request would
       always be refused.  The item is hidden for this ticket and brought back
       by the next ticket's own state, since the menu is one shared list. */
    qaButton.hidden = item.state === "QA";
    transcript = "";
    sendToken = "";
    showReading();
    /* Both clips cost a request and the title must play first, so ask for
       both at once and await the pair before touching the audio element. */
    var titleRequest = Sym.postJSON(item.title_speech_url, {});
    var replyRequest = Sym.postJSON(item.reply_speech_url, {});
    Promise.all([titleRequest, replyRequest])
      .then(function (answers) {
        if (run !== generation) {
          return null;
        }
        var titleUrl = answers[0] && answers[0].url;
        if (!titleUrl) {
          throw new Error("The title could not be read.");
        }
        return speech.play(titleUrl).then(function () {
          if (run !== generation) {
            return;
          }
          return speech.play(item.reply_speech_url);
        });
      })
      .then(function (result) {
        if (run !== generation || result === null) {
          return;
        }
        /* The reply has been heard, so the ticket is no longer "unread".  The
           human is then handed straight to the answer step, exactly as Answer
           now does after a partial listen: there is no reason to make them tap
           for a reply they just heard. */
        markSeen(item);
        skipped[item.comment_id] = true;
        beginListening();
      })
      .catch(function (error) {
        if (run !== generation || (error && error.name === "AbortError")) {
          return;
        }
        var failed = current;
        if (!failed) {
          return;
        }
        /* A locked phone suspends the audio, so a clip that failed, stalled or
           was paused from outside while the page was hidden is not the
           ticket's fault.  It stays on screen in Reading and is read again
           from the start when the page comes back, rather than being skipped
           for the rest of the session. */
        if (stepHidden) {
          rereadRun = run;
          showReading();
          /* No clip is playing on a kept ticket, so the button must not offer
             to stop one. */
          setAction("Answer now", "Start listening", false);
          hint.textContent =
            "Could not play " +
            failed.identifier +
            " while the page was hidden. Reading it again when you return.";
          if (document.visibilityState === "visible") {
            /* The failure was noticed only after the page returned, so no
               visibilitychange is coming to retry it.  The step still counts
               as hidden, because it was hidden when the clip failed. */
            startReading(failed);
          }
          return;
        }
        /* A failed or stalled clip must not be offered again by the 3 s poll:
           it is a paid request every time, so this page session skips it.  The
           reply was not heard in full, so the seen marker deliberately stays
           where it was.  The stop cue ends the listening-style step and the
           short message is the Waiting hint. */
        skipped[failed.comment_id] = true;
        Sym.playTone("stop");
        nextItem("Could not play " + failed.identifier + ". Skipping it.");
      });
  }

  function answerNow() {
    if (state !== "reading" || !current) {
      return;
    }
    var item = current;
    speech.stop();
    /* Stopping the audio counts as having heard enough to answer, which is the
       one place a partial listen advances the marker. */
    markSeen(item);
    beginListening();
  }

  /* ------------------------------------------------------------------ */
  /* Listening                                                           */
  /* ------------------------------------------------------------------ */

  function isSkipWord(text) {
    var plain = text
      .toLowerCase()
      .replace(/[\p{P}\p{S}]/gu, "")
      .trim()
      .replace(/\s+/g, " ");
    return plain === "skip";
  }

  function beginListening() {
    var run = ++generation;
    rereadRun = 0;
    beginStepVisibility();
    transcript = "";
    sendToken = "";
    dictationRecording = false;
    listeningStopTone = null;
    showListening();
    /* The cue is decoration and never rejects, so a browser that refuses it
       still gets a dictation session.  Dictation starts only after the cue
       ends, because the two compete for the iPhone audio session. */
    Sym.playTone("start").then(function () {
      if (run !== generation || state !== "listening") {
        return;
      }
      var handle;
      try {
        handle = Sym.dictate({
          autostop: true,
          onStart: function () {
            if (run !== generation) {
              return;
            }
            dictationRecording = true;
          },
          onText: function (text) {
            if (run !== generation) {
              return;
            }
            transcript = text;
            transcriptBox.textContent = text;
          },
          onStop: function () {
            if (run !== generation) {
              return;
            }
            /* Every end of listening is cued, whether a tap, the silence
               deadline, or a stop with no speech at all; Skip plays it itself
               because cancel() deliberately reports no stop.  The promise is
               kept so Review's start tone plays after this cue, not over it. */
            listeningStopTone = Sym.playTone("stop");
          },
        });
      } catch (error) {
        listeningFailed(error);
        return;
      }
      dictation = handle;
      handle.promise.then(
        function (text) {
          if (run !== generation) {
            return;
          }
          dictation = null;
          dictationRecording = false;
          finishListening(text);
        },
        function (error) {
          if (run !== generation) {
            return;
          }
          dictation = null;
          dictationRecording = false;
          if (error && error.name === "AbortError") {
            return;
          }
          listeningFailed(error);
        },
      );
    });
  }

  function listeningFailed(error) {
    /* The reply was read but the microphone path failed.  Stay in Reading so
       Answer now retries listening and Skip leaves the ticket alone; there is
       no silent skip of a ticket the human never heard. */
    if (!current) {
      showWaiting("Could not start listening. " + ((error && error.message) || ""));
      return;
    }
    showReading();
    hint.textContent =
      (error && error.message) || "Could not start listening.";
  }

  function finishListening(text) {
    if (!current) {
      return;
    }
    var item = current;
    var trimmed = (text || "").trim();
    if (!trimmed || isSkipWord(trimmed)) {
      /* A listen that heard nothing while the page was hidden is normal on a
         phone whose screen turned off: the microphone may have been suspended
         or never opened.  The ticket is kept rather than skipped, and it goes
         back to Reading so Answer now can try again.  The microphone must not
         start by itself when the page returns, which is why no retry is
         queued here.  A spoken "skip" is the human's own choice and still
         skips, hidden or not. */
      if (!trimmed && stepHidden) {
        showReading();
        /* No clip is playing on a kept ticket, so the button must not offer
           to stop one. */
        setAction("Answer now", "Start listening", false);
        hint.textContent =
          "Nothing was heard while the page was hidden. Tap Answer now to answer, or Skip ticket.";
        return;
      }
      skipped[item.comment_id] = true;
      nextItem(
        trimmed
          ? "Skipped " + item.identifier + "."
          : "Nothing heard. Moving to the next ticket.",
      );
      return;
    }
    transcript = trimmed;
    sendToken = newSendToken();
    showReview();
    beginCountdown();
  }

  function stopListening() {
    if (dictation) {
      if (dictationRecording) {
        /* The microphone is live, so a normal stop keeps the final text. */
        dictation.stop();
        return;
      }
      /* The permission prompt is still open.  Cancelling tears the session
         down without recording or sending anything; asking it to stop would
         start the recorder for a moment when permission finally arrives. */
      var pending = dictation;
      dictation = null;
      dictationRecording = false;
      ++generation;
      pending.cancel();
      Sym.playTone("stop");
      finishListening("");
      return;
    }
    if (state !== "listening") {
      return;
    }
    /* The start cue is still playing, or the tone has just ended and
       Sym.dictate has not been called yet.  Bump the step so the queued
       continuation cannot start a recording, and finish this listen as empty:
       the stop cue sounds and the next ticket is offered. */
    ++generation;
    Sym.playTone("stop");
    finishListening("");
  }

  /* ------------------------------------------------------------------ */
  /* Review                                                              */
  /* ------------------------------------------------------------------ */

  /* The reply endpoint accepts any unused client token, so the page mints its
     own; the daemon stores the accepted ones to make a retried request a
     duplicate instead of a second comment.  24 random bytes keep it far under
     the server's 200-character cap. */
  function newSendToken() {
    var bytes = new Uint8Array(24);
    window.crypto.getRandomValues(bytes);
    var token = "";
    for (var index = 0; index < bytes.length; index += 1) {
      token += bytes[index].toString(16).padStart(2, "0");
    }
    return token;
  }

  function clearCountdownTimer() {
    if (countdownTimer !== null) {
      window.clearTimeout(countdownTimer);
      countdownTimer = null;
    }
    root.removeAttribute("data-countdown");
  }

  /* Cancelling returns Review to the manual Send the page had before the
     countdown existed.  Only a live countdown needs the labels reset; calling
     this while already manual keeps its hint and error text untouched. */
  function cancelCountdown() {
    if (countdownTimer === null) {
      return;
    }
    clearCountdownTimer();
    if (state === "review" && current) {
      setAction("Send", "Post this as your reply", false);
      hint.textContent = "Nothing is sent until you tap Send.";
    }
  }

  /* A fresh transcript from finishListening is the only thing that starts the
     countdown.  Returning to Review after a failed state change goes through
     showReview alone, so it never restarts it. */
  function beginCountdown() {
    clearCountdownTimer();
    var run = generation;
    root.setAttribute("data-countdown", "true");
    setAction("Sending in 5 s", "Tap to cancel", false);
    hint.textContent = "Sending automatically when the countdown ends.";
    countdownTimer = window.setTimeout(function () {
      countdownTimer = null;
      root.removeAttribute("data-countdown");
      if (run !== generation || state !== "review" || !current) {
        return;
      }
      setAction("Send", "Post this as your reply", false);
      sendReview();
    }, SEND_COUNTDOWN_MS);
    var stopTone = listeningStopTone;
    listeningStopTone = null;
    function playStartTone() {
      if (run !== generation || countdownTimer === null || state !== "review") {
        return;
      }
      Sym.playTone("start");
    }
    if (stopTone) {
      stopTone.then(playStartTone);
    } else {
      playStartTone();
    }
  }

  function sendReview() {
    if (state !== "review" || !current) {
      return;
    }
    var item = current;
    var body = transcript.trim();
    if (!body) {
      nextItem("Nothing to send.");
      return;
    }
    if (!sendToken) {
      sendToken = newSendToken();
    }
    /* The step this request belongs to.  Starting Send is itself a new step:
       it also retires a Read back whose POST was still in flight.  Every later
       advance bumps ``generation``, so this request's own answer is ignored if
       Off, a skip or a newer ticket replaced it meanwhile. */
    var run = ++generation;
    speech.stop();
    action.disabled = true;
    setSmallDisabled(true);
    hint.textContent = "Sending…";
    Sym.postJSON(item.reply_url, { body: body, token: sendToken }).then(
      function () {
        if (run !== generation) {
          return;
        }
        /* "duplicate" is still success: the first attempt committed this
           token's reply and only its response was lost. */
        skipped[item.comment_id] = true;
        sendToken = "";
        nextItem("Sent to " + item.identifier + ".");
      },
      function (error) {
        if (run !== generation) {
          return;
        }
        /* The token is deliberately kept: tapping Send again is the retry, and
           reusing the token is what stops a lost response becoming a second
           comment. */
        action.disabled = false;
        setSmallDisabled(false);
        hint.textContent =
          (error && error.message) || "The reply could not be sent.";
      },
    );
  }

  function clearReview() {
    if (state !== "review") {
      return;
    }
    cancelCountdown();
    speech.stop();
    transcript = "";
    sendToken = "";
    beginListening();
  }

  function readBack() {
    if (state !== "review" || !transcript) {
      return;
    }
    cancelCountdown();
    /* Each Read back supersedes the previous one: two clicks must not let the
       slower answer start after the newer one. */
    var run = ++generation;
    Sym.postJSON(TEXT_URL, { text: transcript }).then(
      function (data) {
        if (run !== generation || state !== "review") {
          return;
        }
        if (!data || typeof data.url !== "string" || !data.url) {
          throw new Error("The text could not be read back.");
        }
        return speech.play(data.url);
      },
      function (error) {
        if (run !== generation) {
          return;
        }
        hint.textContent =
          (error && error.message) || "The text could not be read back.";
      },
    ).catch(function (error) {
      if (run !== generation || (error && error.name === "AbortError")) {
        return;
      }
      hint.textContent =
        (error && error.message) || "The text could not be read back.";
    });
  }

  /* Move the ticket without leaving voice mode.  The daemon's state endpoint
     is the same one the ticket page posts to; this page only carries its URL
     in the queue item.  A state change must never carry the transcript with
     it: Send to QA on the ticket page deliberately does not post the composer
     either, and a spoken answer is still unsent until Send.

     Stopping first is not just tidiness.  The daemon may start the QA serve as
     soon as the state lands, and a reply still playing or a microphone still
     open would then run beside a process that replaced the checkout.  The
     transcript is discarded, not kept for later: it was never sent, and the
     ticket this reply belongs to is about to be behind us. */
  function changeState(target) {
    if (!enabled || !current || stateBusy) {
      return;
    }
    if (state !== "reading" && state !== "listening" && state !== "review") {
      return;
    }
    var item = current;
    var from = state;
    closeStateMenu(false);
    cancelCountdown();
    stateBusy = true;
    /* Exclude the ticket from every later queue answer while the request is
       in flight.  Off and On must not offer it again: the move is still
       coming, and its success has to do this ticket's bookkeeping even if the
       page has moved on to another view by then. */
    pendingState[item.comment_id] = true;
    /* Invalidates the clip, the dictation callbacks and any earlier request. */
    var run = ++generation;
    speech.stop();
    Sym.stopTone();
    if (dictation) {
      var handle = dictation;
      dictation = null;
      dictationRecording = false;
      handle.cancel();
    }
    if (from === "listening") {
      transcript = "";
      transcriptBox.textContent = "";
    }
    action.disabled = true;
    setSmallDisabled(true);
    hint.textContent = target === "done" ? "Moving to Done…" : "Sending to QA…";
    Sym.postJSON(item.state_url, { action: target }).then(
      function () {
        /* The ticket did move, so its reply is dealt with and must be marked
           seen even if Off/On replaced the view meanwhile.  The generation
           check below only decides whether this page may advance its own
           step, never whether the original ticket gets its bookkeeping. */
        delete pendingState[item.comment_id];
        markSeen(item);
        skipped[item.comment_id] = true;
        if (run !== generation) {
          return;
        }
        stateBusy = false;
        nextItem(
          target === "done"
            ? "Moved " + item.identifier + " to Done."
            : "Sent " + item.identifier + " to QA.",
        );
      },
      function (error) {
        /* The ticket did not move, so it is eligible again.  A newer view is
           left untouched, exactly as in the success path. */
        delete pendingState[item.comment_id];
        if (run !== generation) {
          return;
        }
        stateBusy = false;
        /* The audio and dictation were stopped before the request, so Review
           can still show the unsent transcript and Reading can offer Answer
           now; the hint carries the server's own message (a 409 explains
           itself). */
        if (from === "review" && transcript) {
          showReview();
        } else {
          transcript = "";
          showReading();
        }
        hint.textContent =
          (error && error.message) || "The ticket could not be moved.";
      },
    );
  }

  /* ------------------------------------------------------------------ */
  /* Moving on and the mode switch                                       */
  /* ------------------------------------------------------------------ */

  function nextItem(message) {
    ++generation;
    stateBusy = false;
    cancelCountdown();
    speech.stop();
    if (dictation) {
      var handle = dictation;
      dictation = null;
      dictationRecording = false;
      handle.cancel();
    }
    current = null;
    transcript = "";
    sendToken = "";
    showWaiting(message);
    /* Ask at once rather than waiting out the interval: the next reply is
       usually already in the list this page just read.  The epoch makes the
       in-flight answer, if any, too old to start a ticket itself. */
    advancePollEpoch();
    schedulePoll(0);
  }

  function skipCurrent() {
    if (!current) {
      return;
    }
    cancelCountdown();
    var item = current;
    /* cancel() reports no stop, which is why Skip cues the end itself.  Off
       is the one ending that stays silent, because it must stop instantly. */
    if (state === "listening") {
      Sym.playTone("stop");
    }
    skipped[item.comment_id] = true;
    nextItem("Skipped " + item.identifier + ".");
  }

  function startMode() {
    if (enabled) {
      return;
    }
    /* This runs inside the first tap.  The tone element and the speech element
       each need the gesture, because Safari unlocks per element and the audio
       a later poll produces has no gesture of its own. */
    Sym.unlockAudio();
    speech.unlock();
    enabled = true;
    if (!screenOn) {
      screenOn = Sym.keepScreenOn();
    }
    /* A response from a request that was in flight before Off, or from the
       previous On, must not choose this session's first ticket. */
    advancePollEpoch();
    pollPending = false;
    updateToggle();
    Sym.clearError();
    searching = true;
    showWaiting("Looking for a ticket…");
    schedulePoll(0);
  }

  function stopMode() {
    if (!enabled) {
      return;
    }
    enabled = false;
    stateBusy = false;
    ++generation;
    cancelCountdown();
    advancePollEpoch();
    pollPending = false;
    /* Off must be quiet at once, including a start or stop cue still
       sounding and the reply clip. */
    Sym.stopTone();
    speech.stop();
    if (dictation) {
      var handle = dictation;
      dictation = null;
      dictationRecording = false;
      handle.cancel();
    }
    window.clearTimeout(pollTimer);
    pollTimer = null;
    if (screenOn) {
      screenOn.release();
      screenOn = null;
    }
    queue = [];
    current = null;
    transcript = "";
    sendToken = "";
    updateToggle();
    Sym.showConn(false);
    showOff();
  }

  /* ------------------------------------------------------------------ */
  /* Wiring                                                              */
  /* ------------------------------------------------------------------ */

  toggle.addEventListener("click", function () {
    if (enabled) {
      stopMode();
    } else {
      startMode();
    }
  });

  action.addEventListener("click", function () {
    if (!enabled) {
      startMode();
      return;
    }
    if (state === "reading") {
      answerNow();
    } else if (state === "listening") {
      stopListening();
    } else if (state === "review") {
      if (countdownTimer !== null) {
        cancelCountdown();
      } else {
        sendReview();
      }
    }
  });

  clearButton.addEventListener("click", clearReview);
  readButton.addEventListener("click", readBack);
  skipButton.addEventListener("click", skipCurrent);

  stateMenu.addEventListener("click", function (event) {
    var item = event.target.closest("[data-action]");
    if (!item) {
      return;
    }
    changeState(item.getAttribute("data-action"));
  });

  /* The menu opens on its button and closes on an outside tap or Escape, the
     same two gestures the ticket page's menu answers. */
  document.addEventListener("click", function (event) {
    if (event.target.closest("a[href]")) {
      cancelCountdown();
    }
    if (event.target.closest("#voice-state-button")) {
      event.preventDefault();
      toggleStateMenu();
      return;
    }
    if (!event.target.closest("#voice-state-wrap")) {
      closeStateMenu(false);
    }
  });

  document.addEventListener("keydown", function (event) {
    if (event.key !== "Escape") {
      return;
    }
    if (stateMenu && !stateMenu.hidden) {
      event.preventDefault();
      closeStateMenu(true);
    }
  });

  /* The only listener for this event.  A page hidden during a step records it
     for every later continuation, so a clip failure after the return still
     counts as a hidden-page failure.  On the return itself, a Reading step
     kept because its clip failed while hidden is read again from the start,
     once, and the captured generation is what proves the human did not
     already move that step on. */
  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "visible") {
      if (
        rereadRun !== 0 &&
        rereadRun === generation &&
        state === "reading" &&
        current
      ) {
        startReading(current);
      }
      return;
    }
    stepHidden = true;
  });

  /* A reload, or leaving the page, drops the microphone and the audio with the
     document, but the wake lock is a page-lifetime request; releasing it here
     is cheap and keeps a back/forward-cached page from holding the screen. */
  window.addEventListener("pagehide", function () {
    if (enabled) {
      stopMode();
    }
  });

  updateToggle();
  showOff();
})();

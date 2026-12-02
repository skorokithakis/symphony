/* Live dictation into a textarea through the Soniox WebSocket API.
 *
 * The long-lived Soniox key never leaves the daemon.  Each recording asks
 * POST /api/soniox-key for a single-use temporary key, then streams the
 * microphone directly to Soniox; the daemon only relays the key request.
 *
 * Everything is optional: the button is rendered hidden and stays hidden when
 * the page is not a secure context, the browser has no microphone API or no
 * supported recording format, or the daemon has no Soniox key (in which case
 * the template does not render the button at all). */
(function () {
  "use strict";

  var Sym = window.Sym;
  if (!Sym) {
    return;
  }

  var KEY_URL = "/api/soniox-key";
  /* The WebSocket URL arrives with the temporary key, because it depends on
     the project's Soniox region.  A host hard-coded here would send the
     browser to another region's endpoint while the CSP allows only the
     configured one, and the key is only valid on its own region's hosts. */
  /* Small enough to feel live, large enough not to flood the socket with
     tiny binary frames. */
  var TIMESLICE_MS = 250;
  /* One deadline covers the key request plus the handshake, and another the
     final flush; a recording that never connects or never finishes must not
     leave the microphone captured. */
  var CONNECT_TIMEOUT_MS = 10000;
  var FINISH_TIMEOUT_MS = 10000;
  /* The reply box stops recording by itself after a pause in speech: ten
     seconds before the first recognised word, because the service takes a
     moment to answer once audio starts flowing, and three after the last one.
     It is opt-in through a data attribute on the button, because the editor's
     box is a deliberate dictation session that should keep recording until the
     human presses Stop.  The pause is measured from Soniox's tokens rather
     than the audio.  Silero VAD in the browser was rejected: it needs about
     12 MB of vendored onnxruntime WebAssembly and a model, 'wasm-unsafe-eval'
     in the CSP and a second audio pipeline, and it would not remove the
     dependency on the network, because Soniox does the transcription.
     Soniox's own endpoint detection was rejected because it is tuned for
     voice-agent turns and can end the recording after one sentence. */
  var AUTOSTOP_BEFORE_TOKEN_MS = 10000;
  var AUTOSTOP_AFTER_TOKEN_MS = 3000;
  /* Two submit controls a recording leaves enabled: the ticket page's Send and
     the editor's Start.  Pressing either stops the recording and acts once
     Soniox has delivered the final text.  Every other submit control (Stop,
     Done, Retry, Send to QA, Discard) is disabled by its own page, which gates
     on Sym.dictation (see setDictating).  A disabled snapshot taken here was
     the old approach and cannot work on the ticket page: its poll replaces
     those buttons, so the fresh ones came back enabled and clickable while
     the microphone was still recording. */
  var ALLOWED_SUBMIT_IDS = ["act-send", "act-start"];

  /* Every entry is a container/codec pair Soniox's audio_format "auto"
     documents (webm and ogg; MP4/AAC is deliberately absent because the
     documented "aac" format is raw ADTS, not the MP4 container MediaRecorder
     produces).  The first supported one wins. */
  var MIME_TYPES = [
    "audio/webm;codecs=opus",
    "audio/webm",
    "audio/ogg;codecs=opus",
    "audio/ogg",
  ];

  function supported() {
    return (
      window.isSecureContext === true &&
      !!navigator.mediaDevices &&
      typeof navigator.mediaDevices.getUserMedia === "function" &&
      typeof window.MediaRecorder === "function" &&
      typeof window.WebSocket === "function"
    );
  }

  function pickMimeType() {
    if (
      !window.MediaRecorder ||
      typeof window.MediaRecorder.isTypeSupported !== "function"
    ) {
      return null;
    }
    for (var index = 0; index < MIME_TYPES.length; index += 1) {
      if (window.MediaRecorder.isTypeSupported(MIME_TYPES[index])) {
        return MIME_TYPES[index];
      }
    }
    return null;
  }

  /* Pages gate their own submit controls on this flag and re-apply that gating
     when it changes.  The ticket page's poll replaces its action buttons while
     a recording runs, which is why the page has to re-derive the gate from the
     live DOM after every refresh instead of this file disabling a snapshot of
     the controls it found at the start. */
  function setDictating(dictating) {
    Sym.dictation.active = dictating;
    Sym.dictation.onChange();
  }

  function setRecording(button, recording) {
    button.setAttribute("aria-pressed", recording ? "true" : "false");
    button.setAttribute(
      "aria-label",
      recording ? "Stop dictation" : "Start dictation",
    );
    button.title = recording ? "Stop dictation" : "Start dictation";
    /* The composer uses an icon-only button; the editor's also carries a
       visible word, which is what changes. */
    var label = button.querySelector(".dictation-label");
    if (label) {
      label.textContent = recording ? "Stop" : "Dictate";
    }
  }

  function wire(button) {
    var target = document.getElementById(button.getAttribute("data-dictation"));
    var mimeType = pickMimeType();
    if (!target || !mimeType || !supported()) {
      return;
    }
    button.hidden = false;

    /* Exactly one session is live at a time.  Every asynchronous callback
       holds its own session object and does nothing once a different one is
       current, so a late close/stop event cannot tear down a newer
       recording. */
    var active = null;

    function stopTracks(session) {
      if (!session.stream) {
        return;
      }
      session.stream.getTracks().forEach(function (track) {
        track.stop();
      });
      session.stream = null;
    }

    /* A release can reject when the document is no longer active, and the
       browser drops the lock on unload in any case, so there is nothing to do
       with the answer. */
    function releaseSentinel(sentinel) {
      sentinel.release().catch(function () {});
    }

    /* Dictation has no touch input to reset the screen's auto-lock timer, and
       a recording microphone does not reset it either, so a phone left
       listening quietly locks its screen.  A locked phone hides the page, and
       many mobile browsers then pause the microphone, which would end the
       recording under the human.  The Screen Wake Lock is the browser's
       own way to keep that from happening.

       Every failure here is swallowed on purpose.  A browser without the API,
       and a rejected request (battery saver, an enterprise policy, a page that
       is not visible), must leave dictation working exactly as it does with no
       lock: the lock only saves the screen from sleeping, so reporting its
       loss would turn a working recording into a page error. */
    function requestWakeLock(session) {
      if (
        !navigator.wakeLock ||
        typeof navigator.wakeLock.request !== "function"
      ) {
        return;
      }
      /* The request answers asynchronously, so it can arrive after the
         recording ended, or after a later request for the same recording was
         granted first.  Either sentinel would be one nobody releases, holding
         the screen awake, so it goes straight back. */
      navigator.wakeLock.request("screen").then(
        function (sentinel) {
          if (active !== session || session.wakeLock) {
            releaseSentinel(sentinel);
            return;
          }
          session.wakeLock = sentinel;
          /* The browser drops the lock whenever the page is hidden and says so
             through this event, which is the only notice it gives.  Clearing
             the reference here is what lets the visibilitychange handler ask
             for a fresh lock when the human comes back to a recording that
             never stopped. */
          sentinel.addEventListener("release", function () {
            if (session.wakeLock === sentinel) {
              session.wakeLock = null;
            }
          });
        },
        function () {
          /* Deliberately silent; see the note above. */
        },
      );
    }

    function releaseWakeLock(session) {
      var sentinel = session.wakeLock;
      session.wakeLock = null;
      if (sentinel) {
        releaseSentinel(sentinel);
      }
    }

    function clearTimers(session) {
      if (session.connectTimer !== null) {
        window.clearTimeout(session.connectTimer);
        session.connectTimer = null;
      }
      if (session.finishTimer !== null) {
        window.clearTimeout(session.finishTimer);
        session.finishTimer = null;
      }
    }

    /* Kept out of clearTimers() because onOpen() calls that while the recording
       continues: the silence deadline must survive the handshake. */
    function clearAutostop(session) {
      if (session.autostopTimer !== null) {
        window.clearTimeout(session.autostopTimer);
        session.autostopTimer = null;
      }
    }

    /* Restarts the silence deadline from the last change in the recognised
       text, which is when the human last said something new. */
    function armAutostop(session) {
      if (!session.autostop) {
        return;
      }
      clearAutostop(session);
      session.autostopTimer = window.setTimeout(function () {
        session.autostopTimer = null;
        /* A Send or a finished stream may have ended the session meanwhile;
           stop() itself also refuses to stop twice. */
        if (active === session) {
          stop();
        }
      }, session.heardToken ? AUTOSTOP_AFTER_TOKEN_MS : AUTOSTOP_BEFORE_TOKEN_MS);
    }

    function restoreForm(session) {
      target.readOnly = session.wasReadOnly;
      if (session.form) {
        session.form.removeEventListener("submit", session.submitGuard, true);
      }
      if (session.committed === "") {
        /* An empty transcript must leave the original text and selection
           exactly as they were. */
        target.setSelectionRange(session.startIndex, session.endIndex);
      }
    }

    function teardown(session, message) {
      if (active !== session) {
        return;
      }
      active = null;
      clearTimers(session);
      clearAutostop(session);
      releaseWakeLock(session);
      document.removeEventListener(
        "visibilitychange",
        session.onVisibilityChange,
      );
      if (session.recorder && session.recorder.state !== "inactive") {
        try {
          session.recorder.stop();
        } catch (error) {
          /* Already stopped; nothing to release. */
        }
      }
      session.recorder = null;
      /* A session being torn down never sends its audio, so the queue goes
         with it instead of holding the recorded blobs until the page
         collects them. */
      session.pending = [];
      stopTracks(session);
      if (session.socket) {
        var closing = session.socket;
        session.socket = null;
        try {
          closing.close();
        } catch (error) {
          /* The socket was already closing. */
        }
      }
      restoreForm(session);
      setRecording(button, false);
      button.disabled = false;
      setDictating(false);
      if (session.done) {
        /* A Send pressed during the recording waits here: the final text is
           already in the textarea and the form is usable again.  A failed
           recording rejects instead, so the caller can tell the two apart
           without looking at the page error. */
        var done = session.done;
        session.done = null;
        if (message) {
          done.reject(new Error(message));
        } else {
          done.resolve();
        }
      }
      if (message) {
        Sym.showError(message);
      }
    }

    function fail(session, message) {
      if (active !== session) {
        return;
      }
      /* Never keep text the service had not confirmed. */
      session.preview = "";
      render(session);
      teardown(session, message);
    }

    function render(session) {
      var value =
        session.prefix + session.committed + session.preview + session.suffix;
      if (target.value === value) {
        return;
      }
      var cursor =
        session.prefix.length +
        session.committed.length +
        session.preview.length;
      target.value = value;
      target.setSelectionRange(cursor, cursor);
      /* The reply autosave, the editor autosave and Send all read the
         textarea's current value; the input event is what tells them it
         changed. */
      target.dispatchEvent(new Event("input", { bubbles: true }));
    }

    function onMessage(session, event) {
      if (active !== session) {
        return;
      }
      var payload;
      try {
        payload = JSON.parse(event.data);
      } catch (error) {
        return;
      }
      if (!payload || typeof payload !== "object") {
        return;
      }
      if (payload.error_code || payload.error_message) {
        fail(
          session,
          typeof payload.error_message === "string" && payload.error_message
            ? payload.error_message
            : "Dictation failed.",
        );
        return;
      }
      if (Array.isArray(payload.tokens)) {
        var heardBefore = session.committed + session.preview;
        var nonFinal = "";
        payload.tokens.forEach(function (token) {
          if (!token || typeof token.text !== "string") {
            return;
          }
          if (token.is_final) {
            session.committed += token.text;
          } else {
            nonFinal += token.text;
          }
        });
        session.preview = nonFinal;
        render(session);
        /* Soniox re-sends the provisional tokens in every response until it
           confirms them, and confirming moves the same text from preview to
           committed, so neither "a token arrived" nor "a final token arrived"
           means new speech: both kept the deadline moving through a pause.
           Only a change in the recognised text does. */
        if (session.committed + session.preview !== heardBefore) {
          session.heardToken = true;
          armAutostop(session);
        }
      }
      if (payload.finished === true) {
        session.finished = true;
        /* After the finished response there is nothing more to confirm; a
           dangling preview would be text the service never finalised. */
        session.preview = "";
        render(session);
        teardown(session);
      }
    }

    /* The stream may only be ended after the socket has the config and every
       queued chunk, so this runs both when the recorder stops and when a
       socket that was still connecting finally opens. */
    function finishIfReady(session) {
      if (
        !session.recorderStopped ||
        session.endSent ||
        !session.socket ||
        session.socket.readyState !== WebSocket.OPEN
      ) {
        return;
      }
      session.endSent = true;
      /* The final audio chunk is already on its way: the recorder's last
         dataavailable fires before its stop event, and the flush in onOpen
         keeps the order.  The empty text frame is how the stream is ended;
         the final responses, including finished, arrive afterwards. */
      session.socket.send("");
      session.finishTimer = window.setTimeout(function () {
        fail(session, "Soniox did not finish the transcription.");
      }, FINISH_TIMEOUT_MS);
    }

    function onOpen(session) {
      if (active !== session || !session.socket) {
        return;
      }
      clearTimers(session);
      /* The key travels in the connection's subprotocol list, not here. */
      session.socket.send(
        JSON.stringify({ model: "stt-rt-v6", audio_format: "auto" }),
      );
      /* Audio recorded while the key was fetched and the handshake ran waits
         here in order; it has to reach the service before anything the
         recorder produces from now on. */
      var pending = session.pending;
      session.pending = [];
      pending.forEach(function (chunk) {
        session.socket.send(chunk);
      });
      finishIfReady(session);
    }

    function onClose(session) {
      if (active !== session) {
        return;
      }
      /* Reaching here means the server closed the stream before the finished
         response, while connecting, recording or stopping.  The error frame
         that normally precedes it was handled in onMessage; anything else is
         an unexpected stop. */
      fail(session, "Dictation stopped before the transcription finished.");
    }

    function stop() {
      var session = active;
      if (!session || session.stopping) {
        return;
      }
      if (!session.recorder) {
        /* The microphone is still being acquired, which only a Send or Start
           does while it is happening (the button is disabled until then).
           Ending the recording the moment it exists keeps the microphone from
           running on after the reply was requested. */
        session.stopRequested = true;
        return;
      }
      session.stopping = true;
      button.disabled = true;
      try {
        session.recorder.stop();
      } catch (error) {
        fail(session, "Recording stopped unexpectedly.");
      }
    }

    function start() {
      var startIndex = target.selectionStart;
      var endIndex = target.selectionEnd;
      if (typeof startIndex !== "number" || typeof endIndex !== "number") {
        startIndex = target.value.length;
        endIndex = startIndex;
      }

      /* Read-only is what stops the text from changing under the recording;
         the page's own gating of its submit controls and the submit guard keep
         every submission but Send out, so the insertion needs no range
         tracking beyond the cursor captured here. */
      var session = {
        socket: null,
        recorder: null,
        stream: null,
        stopping: false,
        stopRequested: false,
        recorderStopped: false,
        endSent: false,
        pending: [],
        finished: false,
        done: null,
        prefix: target.value.slice(0, startIndex),
        suffix: target.value.slice(endIndex),
        committed: "",
        preview: "",
        startIndex: startIndex,
        endIndex: endIndex,
        form: target.form,
        wasReadOnly: target.readOnly,
        connectTimer: null,
        finishTimer: null,
        autostop: button.hasAttribute("data-dictation-autostop"),
        autostopTimer: null,
        heardToken: false,
        wakeLock: null,
        onVisibilityChange: null,
        submitGuard: function (event) {
          /* Send and Start are the submissions a recording lets through: both
             pages stop the recording and act on the final text.  Everything
             else, including an implicit Enter submission, is refused. */
          var submitter = event.submitter;
          if (submitter && ALLOWED_SUBMIT_IDS.indexOf(submitter.id) !== -1) {
            return;
          }
          event.preventDefault();
          event.stopImmediatePropagation();
        },
      };
      active = session;
      target.readOnly = true;
      if (session.form) {
        session.form.addEventListener("submit", session.submitGuard, true);
      }
      button.disabled = true;
      Sym.clearError();
      /* Everything but Send and Start is refused from here until teardown: the
         page's gating disables its submit controls and the submit guard below
         catches the ones a page does not own. */
      setDictating(true);

      /* The microphone is acquired first: the temporary key is good for 60
         seconds, and a slow permission prompt must not consume that. */
      navigator.mediaDevices
        .getUserMedia({ audio: true })
        .then(function (media) {
          if (active !== session) {
            media.getTracks().forEach(function (track) {
              track.stop();
            });
            return;
          }
          session.stream = media;
          /* Recording starts before the key request and the WSS handshake
             (~2s together) so the button turns into Stop as soon as the
             microphone is live; those chunks wait in session.pending until
             the service can take them. */
          try {
            session.recorder = new MediaRecorder(session.stream, {
              mimeType: mimeType,
            });
          } catch (error) {
            /* A browser that advertises MediaRecorder can still reject this
               stream; leaving the microphone open would strand it. */
            fail(session, "Could not start recording.");
            return;
          }
          session.recorder.addEventListener("dataavailable", function (event) {
            if (active !== session || !event.data || !event.data.size) {
              return;
            }
            if (session.socket && session.socket.readyState === WebSocket.OPEN) {
              session.socket.send(event.data);
              return;
            }
            /* Dropping a chunk here loses audio, and the first one carries
               the container header Soniox needs to decode the stream, so the
               queue is flushed in order before anything is sent live. */
            session.pending.push(event.data);
          });
          session.recorder.addEventListener("error", function () {
            fail(session, "Recording failed.");
          });
          session.recorder.addEventListener("stop", function () {
            if (active !== session) {
              return;
            }
            if (!session.stopping) {
              fail(session, "Recording stopped unexpectedly.");
              return;
            }
            session.recorderStopped = true;
            stopTracks(session);
            /* A stop while the socket is still connecting is not a failure:
               the end frame follows the queued audio once it opens. */
            finishIfReady(session);
          });
          try {
            session.recorder.start(TIMESLICE_MS);
          } catch (error) {
            fail(session, "Could not start recording.");
            return;
          }
          /* The silence deadline starts with the recording, not with the
             microphone request: a permission prompt can stay open for as long
             as the human takes, and it must not count as silence. */
          armAutostop(session);
          /* Asked for once the recorder runs, not when the button is pressed: a
             permission prompt the human ignores can stay open for good, and
             nothing would end the session to release the lock.  teardown(),
             which every ending path runs, releases it. */
          requestWakeLock(session);
          session.onVisibilityChange = function () {
            /* The browser drops a wake lock when the page is hidden.  Some
               browsers keep recording in the background (Chrome on Android
               does), so coming back to a still-recording session means asking
               for the lock again.  The lock's own release event has
               cleared the reference by then, so this only asks when there is no
               lock left to keep, and teardown() removes the listener. */
            if (
              document.visibilityState === "visible" &&
              active === session &&
              !session.wakeLock
            ) {
              requestWakeLock(session);
            }
          };
          document.addEventListener("visibilitychange", session.onVisibilityChange);
          /* The connect deadline starts with the recording, not with the
             socket: it has to cover the key request as well as the handshake,
             because a key request that never answers would otherwise keep the
             microphone live and a waiting Send unresolved forever.  Expiry
             goes through fail() and its teardown like every other failure. */
          session.connectTimer = window.setTimeout(function () {
            fail(session, "Could not connect to Soniox in time.");
          }, CONNECT_TIMEOUT_MS);
          setRecording(button, true);
          button.disabled = false;
          /* A Send during the permission prompt asked for the recording to
             end, so acquire the microphone and close the stream straight
             away instead of recording after the reply was requested. */
          if (session.stopRequested) {
            stop();
          }
          return Sym.postJSON(KEY_URL, {}).then(function (payload) {
            if (active !== session) {
              return;
            }
            if (
              !payload ||
              typeof payload.api_key !== "string" ||
              !payload.api_key
            ) {
              throw new Error("No temporary key was returned.");
            }
            if (
              typeof payload.websocket_url !== "string" ||
              !payload.websocket_url
            ) {
              throw new Error("Could not connect to Soniox.");
            }
            var socket;
            try {
              socket = new WebSocket(payload.websocket_url, [
                "soniox-api-key",
                payload.api_key,
              ]);
            } catch (error) {
              throw new Error("Could not connect to Soniox.");
            }
            session.socket = socket;
            socket.addEventListener("open", function () {
              onOpen(session);
            });
            socket.addEventListener("message", function (event) {
              onMessage(session, event);
            });
            socket.addEventListener("error", function () {
              fail(session, "Could not connect to Soniox.");
            });
            socket.addEventListener("close", function () {
              onClose(session);
            });
          });
        })
        .catch(function (error) {
          if (active !== session) {
            return;
          }
          var name = error && error.name;
          if (name === "NotAllowedError") {
            fail(session, "Microphone access was denied.");
          } else if (name === "NotFoundError") {
            fail(session, "No microphone was found.");
          } else {
            fail(
              session,
              error && error.message
                ? error.message
                : "Could not start dictation.",
            );
          }
        });
    }

    /* Ends an active recording from outside the dictation button.  The ticket
       page's Send and Ctrl+Enter and the editor's Start call this instead of
       being blocked: they wait for Soniox's final text and then act on it, so
       the transcription is never cut off by a send that raced it.  null means
       nothing is recording, which lets the caller keep its normal synchronous
       path.  The promise resolves once the final text is in the textarea and
       the form is restored, and rejects when the recording failed; the caller
       must not send then, and the error is already on the page.  A stop during
       the microphone permission prompt is remembered and applied as soon as the
       recorder exists, because the dictation button is disabled until then. */
    function finishActive() {
      var session = active;
      if (!session || session.finished) {
        return null;
      }
      if (!session.done) {
        session.done = {};
        session.done.promise = new Promise(function (resolve, reject) {
          session.done.resolve = resolve;
          session.done.reject = reject;
        });
      }
      var promise = session.done.promise;
      if (!session.stopping && !session.stopRequested) {
        stop();
      }
      return promise;
    }

    Sym.finishDictation = finishActive;

    button.addEventListener("click", function () {
      if (!active) {
        start();
      } else if (active.recorder && !active.stopping && !active.finished) {
        stop();
      }
    });

    /* Typing and dictating at once is never wanted, so reaching for the text
       box ends the recording the same way the Stop button does, keeping what
       was said.  A completed tap or click and a typing key are the signals.
       The focus event is not used: the browser fires it again on a box that
       kept focus when the tab or window regains focus, which would stop a
       recording nobody touched, and the box often keeps focus while recording
       starts (Safari does not focus a clicked button, and a phone may keep
       its keyboard up).  pointerdown is not used either, because a touch on
       the box can turn into a scroll.  Tabbing into the box does not stop the
       recording; the first key typed there does.  stop() itself handles a tap
       during the microphone permission prompt and ignores a session already
       stopping.  The box stays read-only until Soniox returns the final text,
       so text typed in that short wait cannot collide with the transcript. */
    var NON_TYPING_KEYS = ["Tab", "Shift", "Control", "Alt", "Meta"];

    function stopForTyping() {
      if (active && !active.finished) {
        stop();
      }
    }
    target.addEventListener("click", stopForTyping);
    target.addEventListener("keydown", function (event) {
      if (NON_TYPING_KEYS.indexOf(event.key) === -1) {
        stopForTyping();
      }
    });
  }

  document.querySelectorAll("[data-dictation]").forEach(wire);
})();

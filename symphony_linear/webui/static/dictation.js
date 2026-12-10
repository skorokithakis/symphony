/* Live dictation through the Soniox WebSocket API.
 *
 * The long-lived Soniox key never leaves the daemon.  Each recording asks
 * POST /api/soniox-key for a single-use temporary key, then streams the
 * microphone directly to Soniox; the daemon only relays the key request.
 *
 * The session core is exposed as ``Sym.dictate(options)`` so a page can run
 * one recording without a textarea and a button: voice mode uses the same
 * key, recorder, socket and timers instead of copying them.  It returns a
 * handle at once:
 *
 *   var handle = Sym.dictate({
 *     autostop: false,               // 10 s before the first token, 3 s after
 *     onText: function (text) {},    // full recognised text, preview included
 *     onStart: function () {},       // microphone recording; button may act
 *     onReady: function () {},       // socket open and audio flowing
 *     onStop: function () {},        // a stop began (manual, Send or autostop)
 *     onAutoStop: function () {},    // that stop was the silence deadline
 *   });
 *   handle.stop();      // finish normally; the promise resolves with the text
 *   handle.cancel();    // end now, no text; the promise rejects (AbortError)
 *   handle.promise      // resolves with the final text, "" when nothing was
 *                       // heard, so the 10 s no-token case is an empty string
 *
 * The call throws when the browser lacks the microphone or a supported
 * recording format.  The promise rejects with a readable ``message`` on every
 * failure; the caller shows it, because the core is not tied to this page.
 *
 * Tones are not part of the core: the caller plays ``Sym.playTone`` when
 * ``onReady`` or ``onAutoStop`` says so.  The tone element in app.js is
 * separate from speech.js's, so on an iPhone a cue may take the audio session
 * from a reply being read aloud and pause it; the alternative, one shared
 * element, would let a cue replace the reply's source outright.  Only a cue
 * that coincides with playback is affected, and neither script is left in a
 * broken state.
 *
 * The tones and the silent unlock clip need ``media-src`` in the CSP; without
 * it the browser refuses them silently, which is why every tone failure here is
 * swallowed.
 *
 * Everything below is optional on the page: the button is rendered hidden and
 * stays hidden when the page is not a secure context, the browser has no
 * microphone API or no supported recording format, or the daemon has no
 * Soniox key (in which case the template does not render the button at all).
 * */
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

  function noop() {}

  /* One recording, from the microphone request to Soniox's final response.
     The returned handle is the only way to stop it and the promise is the only
     way to read the result, so a page that shows no textarea still gets the
     audio and the teardown this file already had. */
  function dictate(options) {
    var settings = options || {};
    var mimeType = pickMimeType();
    if (!supported() || !mimeType) {
      throw new Error("Dictation is not supported.");
    }
    var reportText =
      typeof settings.onText === "function" ? settings.onText : noop;
    var reportStart =
      typeof settings.onStart === "function" ? settings.onStart : noop;
    var reportReady =
      typeof settings.onReady === "function" ? settings.onReady : noop;
    var reportStop =
      typeof settings.onStop === "function" ? settings.onStop : noop;
    var reportAutoStop =
      typeof settings.onAutoStop === "function" ? settings.onAutoStop : noop;

    var session = {
      socket: null,
      recorder: null,
      stream: null,
      stopping: false,
      stopRequested: false,
      recorderStopped: false,
      endSent: false,
      pending: [],
      committed: "",
      preview: "",
      chunksSent: false,
      readyReported: false,
      settled: false,
      connectTimer: null,
      finishTimer: null,
      autostop: settings.autostop === true,
      autostopTimer: null,
      heardToken: false,
      screenOn: null,
    };

    var resolvePromise;
    var rejectPromise;
    var promise = new Promise(function (resolve, reject) {
      resolvePromise = resolve;
      rejectPromise = reject;
    });

    function stopTracks() {
      if (!session.stream) {
        return;
      }
      session.stream.getTracks().forEach(function (track) {
        track.stop();
      });
      session.stream = null;
    }

    function clearTimers() {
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
    function clearAutostop() {
      if (session.autostopTimer !== null) {
        window.clearTimeout(session.autostopTimer);
        session.autostopTimer = null;
      }
    }

    /* Restarts the silence deadline from the last change in the recognised
       text, which is when the human last said something new. */
    function armAutostop() {
      if (!session.autostop) {
        return;
      }
      clearAutostop();
      session.autostopTimer = window.setTimeout(function () {
        session.autostopTimer = null;
        /* A Send or a finished stream may have ended the session meanwhile;
           stop() itself also refuses to stop twice. */
        if (session.settled || session.stopping) {
          return;
        }
        /* The cue is decoration: a caller's broken cue must never leave the
           microphone recording, and a stop that throws is a failure, not a
           cue. */
        if (stop()) {
          try {
            reportAutoStop();
          } catch (error) {
            /* Nothing to do: the recording has already been ended. */
          }
        }
      }, session.heardToken ? AUTOSTOP_AFTER_TOKEN_MS : AUTOSTOP_BEFORE_TOKEN_MS);
    }

    function emitText() {
      reportText(session.committed + session.preview);
    }

    /* Every ending path runs this exactly once.  An empty transcript resolves
       with "", which is how a caller tells the 10 s no-token case apart from a
       failure without looking at the page. */
    function teardown(error) {
      if (session.settled) {
        return;
      }
      session.settled = true;
      clearTimers();
      clearAutostop();
      if (session.screenOn) {
        session.screenOn.release();
        session.screenOn = null;
      }
      if (session.recorder && session.recorder.state !== "inactive") {
        try {
          session.recorder.stop();
        } catch (stopError) {
          /* Already stopped; nothing to release. */
        }
      }
      session.recorder = null;
      /* A session being torn down never sends its audio, so the queue goes
         with it instead of holding the recorded blobs until the page collects
         them. */
      session.pending = [];
      stopTracks();
      if (session.socket) {
        var closing = session.socket;
        session.socket = null;
        try {
          closing.close();
        } catch (closeError) {
          /* The socket was already closing. */
        }
      }
      if (error) {
        rejectPromise(error);
      } else {
        resolvePromise(session.committed);
      }
    }

    function fail(message) {
      if (session.settled) {
        return;
      }
      /* Never keep text the service had not confirmed. */
      session.preview = "";
      emitText();
      teardown(new Error(message));
    }

    function onMessage(event) {
      if (session.settled) {
        return;
      }
      var payload;
      try {
        payload = JSON.parse(event.data);
      } catch (parseError) {
        return;
      }
      if (!payload || typeof payload !== "object") {
        return;
      }
      if (payload.error_code || payload.error_message) {
        fail(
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
        emitText();
        /* Soniox re-sends the provisional tokens in every response until it
           confirms them, and confirming moves the same text from preview to
           committed, so neither "a token arrived" nor "a final token arrived"
           means new speech: both kept the deadline moving through a pause.
           Only a change in the recognised text does. */
        if (session.committed + session.preview !== heardBefore) {
          session.heardToken = true;
          armAutostop();
        }
      }
      if (payload.finished === true) {
        /* After the finished response there is nothing more to confirm; a
           dangling preview would be text the service never finalised. */
        session.preview = "";
        emitText();
        teardown(null);
      }
    }

    /* The stream may only be ended after the socket has the config and every
       queued chunk, so this runs both when the recorder stops and when a
       socket that was still connecting finally opens. */
    function finishIfReady() {
      if (
        session.settled ||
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
        fail("Soniox did not finish the transcription.");
      }, FINISH_TIMEOUT_MS);
    }

    /* "Ready" is the cue the button uses for its start tone: the socket has
       taken the config and at least one audio chunk, and the recorder is still
       running.  Announcing on the handshake alone would let a cue play before
       any audio had gone out, including when the human had already asked to
       stop. */
    function maybeReady() {
      if (session.readyReported || session.settled) {
        return;
      }
      if (!session.chunksSent) {
        return;
      }
      if (!session.socket || session.socket.readyState !== WebSocket.OPEN) {
        return;
      }
      if (
        !session.recorder ||
        session.recorder.state !== "recording" ||
        session.stopping ||
        session.stopRequested
      ) {
        return;
      }
      session.readyReported = true;
      reportReady();
    }

    function onOpen() {
      if (session.settled || !session.socket) {
        return;
      }
      clearTimers();
      /* The key travels in the connection's subprotocol list, not here. */
      /* The model is also TRANSCRIPTION_MODEL in webui/dictation.py, which the
         agent API's dictation endpoint reports; change the two together. */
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
        session.chunksSent = true;
      });
      finishIfReady();
      maybeReady();
    }

    function onClose() {
      if (session.settled) {
        return;
      }
      /* Reaching here means the server closed the stream before the finished
         response, while connecting, recording or stopping.  The error frame
         that normally precedes it was handled in onMessage; anything else is
         an unexpected stop. */
      fail("Dictation stopped before the transcription finished.");
    }

    function stop() {
      if (session.settled || session.stopping) {
        return false;
      }
      if (!session.recorder) {
        /* The microphone is still being acquired, which only a Send or Start
           does while it is happening (the button is disabled until then).
           Ending the recording the moment it exists keeps the microphone from
           running on after the reply was requested. */
        session.stopRequested = true;
        return false;
      }
      session.stopping = true;
      reportStop();
      try {
        session.recorder.stop();
      } catch (error) {
        fail("Recording stopped unexpectedly.");
        return false;
      }
      return true;
    }

    function cancel() {
      if (session.settled) {
        return;
      }
      var error = new Error("Dictation cancelled.");
      /* A cancellation is the caller's own choice, not a failure to show; the
         name lets it be told apart from a real error. */
      error.name = "AbortError";
      teardown(error);
    }

    /* The microphone is acquired first: the temporary key is good for 60
       seconds, and a slow permission prompt must not consume that. */
    navigator.mediaDevices
      .getUserMedia({ audio: true })
      .then(function (media) {
        if (session.settled) {
          media.getTracks().forEach(function (track) {
            track.stop();
          });
          return;
        }
        session.stream = media;
        /* Recording starts before the key request and the WSS handshake
           (~2s together) so onStart fires as soon as the microphone is live;
           those chunks wait in session.pending until the service can take
           them. */
        try {
          session.recorder = new MediaRecorder(session.stream, {
            mimeType: mimeType,
          });
        } catch (error) {
          /* A browser that advertises MediaRecorder can still reject this
             stream; leaving the microphone open would strand it. */
          fail("Could not start recording.");
          return;
        }
        session.recorder.addEventListener("dataavailable", function (event) {
          if (session.settled || !event.data || !event.data.size) {
            return;
          }
          if (session.socket && session.socket.readyState === WebSocket.OPEN) {
            session.socket.send(event.data);
            session.chunksSent = true;
            maybeReady();
            return;
          }
          /* Dropping a chunk here loses audio, and the first one carries
             the container header Soniox needs to decode the stream, so the
             queue is flushed in order before anything is sent live. */
          session.pending.push(event.data);
        });
        session.recorder.addEventListener("error", function () {
          fail("Recording failed.");
        });
        session.recorder.addEventListener("stop", function () {
          if (session.settled) {
            return;
          }
          if (!session.stopping) {
            fail("Recording stopped unexpectedly.");
            return;
          }
          session.recorderStopped = true;
          stopTracks();
          /* A stop while the socket is still connecting is not a failure:
             the end frame follows the queued audio once it opens. */
          finishIfReady();
        });
        try {
          session.recorder.start(TIMESLICE_MS);
        } catch (error) {
          fail("Could not start recording.");
          return;
        }
        /* The silence deadline starts with the recording, not with the
           microphone request: a permission prompt can stay open for as long
           as the human takes, and it must not count as silence. */
        armAutostop();
        /* Asked for once the recorder runs, not when the button is pressed: a
           permission prompt the human ignores can stay open for good, and
           nothing would end the session to release the lock.  teardown(),
           which every ending path runs, releases it. */
        session.screenOn = Sym.keepScreenOn();
        /* The connect deadline starts with the recording, not with the
           socket: it has to cover the key request as well as the handshake,
           because a key request that never answers would otherwise keep the
           microphone live and a waiting Send unresolved forever.  Expiry goes
           through fail() and its teardown like every other failure. */
        session.connectTimer = window.setTimeout(function () {
          fail("Could not connect to Soniox in time.");
        }, CONNECT_TIMEOUT_MS);
        reportStart();
        /* A Send during the permission prompt asked for the recording to
           end, so acquire the microphone and close the stream straight away
           instead of recording after the reply was requested. */
        if (session.stopRequested) {
          stop();
        }
        return Sym.postJSON(KEY_URL, {}).then(function (payload) {
          if (session.settled) {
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
            onOpen();
          });
          socket.addEventListener("message", function (event) {
            onMessage(event);
          });
          socket.addEventListener("error", function () {
            fail("Could not connect to Soniox.");
          });
          socket.addEventListener("close", function () {
            onClose();
          });
        });
      })
      .catch(function (error) {
        if (session.settled) {
          return;
        }
        var name = error && error.name;
        if (name === "NotAllowedError") {
          fail("Microphone access was denied.");
        } else if (name === "NotFoundError") {
          fail("No microphone was found.");
        } else {
          fail(
            error && error.message
              ? error.message
              : "Could not start dictation.",
          );
        }
      });

    return {
      stop: stop,
      cancel: cancel,
      promise: promise,
    };
  }

  Sym.dictate = dictate;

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

  /* The reply box and the editor's box: the same core, with the textarea and
     the buttons this page owns wrapped around it.  Exactly one session is live
     per button; every callback compares its captured session with ``active``,
     so a promise that settles after the page moved on cannot touch a newer
     recording. */
  function wire(button) {
    var target = document.getElementById(button.getAttribute("data-dictation"));
    var mimeType = pickMimeType();
    if (!target || !mimeType || !supported()) {
      return;
    }
    button.hidden = false;

    var active = null;

    function restoreForm(session) {
      target.readOnly = session.wasReadOnly;
      if (session.form) {
        session.form.removeEventListener("submit", session.submitGuard, true);
      }
      if (session.text === "") {
        /* An empty transcript must leave the original text and selection
           exactly as they were. */
        target.setSelectionRange(session.startIndex, session.endIndex);
      }
    }

    function render(session) {
      var value = session.prefix + session.text + session.suffix;
      if (target.value === value) {
        return;
      }
      var cursor = session.prefix.length + session.text.length;
      target.value = value;
      target.setSelectionRange(cursor, cursor);
      /* The reply autosave, the editor autosave and Send all read the
         textarea's current value; the input event is what tells them it
         changed. */
      target.dispatchEvent(new Event("input", { bubbles: true }));
    }

    function finalize(session, error) {
      if (active !== session || session.finished) {
        return;
      }
      session.finished = true;
      active = null;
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
        if (error) {
          done.reject(error);
        } else {
          done.resolve();
        }
      }
      if (error) {
        Sym.showError(error.message);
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
        prefix: target.value.slice(0, startIndex),
        suffix: target.value.slice(endIndex),
        startIndex: startIndex,
        endIndex: endIndex,
        form: target.form,
        wasReadOnly: target.readOnly,
        text: "",
        done: null,
        finished: false,
        handle: null,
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
      try {
        session.handle = Sym.dictate({
          autostop: button.hasAttribute("data-dictation-autostop"),
          onText: function (text) {
            if (active !== session) {
              return;
            }
            session.text = text;
            render(session);
          },
          onStart: function () {
            if (active !== session) {
              return;
            }
            /* The button turns into Stop as soon as the microphone is live,
               before the key request finishes. */
            setRecording(button, true);
            button.disabled = false;
          },
          onReady: function () {
            if (active !== session) {
              return;
            }
            /* The start cue is the page's, not the core's: voice mode has no
               dictation button and should decide for itself. */
            Sym.playTone("start");
          },
          onStop: function () {
            if (active !== session) {
              return;
            }
            button.disabled = true;
          },
          onAutoStop: function () {
            if (active !== session) {
              return;
            }
            /* Only the silence deadline beeps: a manual stop, Send, Start and
               an error are the human's or the network's doing and stay
               quiet. */
            Sym.playTone("stop");
          },
        });
      } catch (error) {
        finalize(session, error);
        return;
      }
      session.handle.promise.then(
        function () {
          finalize(session, null);
        },
        function (error) {
          finalize(session, error);
        },
      );
    }

    /* Ends an active recording from outside the dictation button.  The ticket
       page's Send and Ctrl+Enter and the editor's Start call this instead of
       being blocked: they wait for Soniox's final text and then act on it, so
       the transcription is never cut off by a send that raced it.  null means
       nothing is recording, which lets the caller keep its normal synchronous
       path.  The promise resolves once the final text is in the textarea and
       the form is restored, and rejects when the recording failed; the caller
       must not send then, and the error is already on the page.  A stop during
       the microphone permission prompt is remembered and applied as soon as
       the recorder exists. */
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
      session.handle.stop();
      return promise;
    }

    Sym.finishDictation = finishActive;

    button.addEventListener("click", function () {
      if (!active) {
        /* The click is the gesture that unlocks the page's tone element for
           the autostop cue, which happens later with no gesture of its own.
           unlockAudio() runs before start() so nothing asynchronous can get
           between the gesture and play(). */
        Sym.unlockAudio();
        start();
      } else {
        active.handle.stop();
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
        active.handle.stop();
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

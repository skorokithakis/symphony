/* The editor: autosave the Draft's fields, and Start / Discard via fetch.
 *
 * The first autosave that carries content creates the Draft and the URL is
 * replaced with the Draft's without a reload.  There is no merge between two
 * open tabs: the last save wins and the saved text is loaded when the page
 * opens. */
(function () {
  "use strict";

  var Sym = window.Sym;
  var form = document.getElementById("editor");
  if (!Sym || !form) {
    return;
  }

  var SAVE_INTERVAL = 800;

  var title = document.getElementById("title");
  var description = document.getElementById("description");
  var repo = document.getElementById("repo");
  var repoButton = document.getElementById("repo-button");
  var repoButtonLabel = document.getElementById("repo-button-label");
  var repoNewUrl = document.getElementById("repo_new_url");
  var repoNewName = document.getElementById("repo_new_name");
  var noProjectCheck = document.getElementById("no_project");
  var tid = document.getElementById("editor-tid");
  var dialog = document.getElementById("discard-dialog");
  var startButton = document.getElementById("act-start");
  var discardButton = document.getElementById("act-discard");
  var uploadReason = document.getElementById("editor-upload-reason");

  var saveUrl = form.getAttribute("data-api-save");
  var startUrl = form.getAttribute("data-api-start");
  var discardUrl = form.getAttribute("data-api-discard");
  var uploadNewUrl = form.getAttribute("data-api-upload-new") || "/api/new/files";
  var pickerReady = false;

  var timer = null;
  var dirty = false;
  var inFlight = null;
  var saveRunning = false;
  var saveQueued = false;
  var created = Boolean(form.getAttribute("data-ticket-id"));
  /* The one "a Draft is being created" gate.  The first path that needs a
   * Draft -- the first autosave with content, or the first upload on /new --
   * claims it; the other waits for the id instead of creating a second Draft.
   * `draftCreating` is held by either path, `uploadClaimedDraft` says which
   * one must release it when its request settles. */
  var draftCreating = false;
  var uploadClaimedDraft = false;
  var saveDeferred = false;
  var uploader = null;
  var uploadBusy = false;
  var submitting = false;

  function fields() {
    var repoSelect = form.querySelector('select[name="repo"]');
    var newRepoUrl = form.querySelector('input[name="repo_new_url"]');
    var newRepoName = form.querySelector('input[name="repo_new_name"]');
    var modelSelect = form.querySelector('select[name="model"]');
    var selectedRepo = repoSelect ? repoSelect.value : "";
    var newUrl = newRepoUrl ? newRepoUrl.value.trim() : "";
    var noProject = Boolean(noProjectCheck && noProjectCheck.checked);
    return {
      title: title ? title.value : "",
      description: description ? description.value : "",
      // "Add a project…" has an empty value: the typed value is the repo.
      repo: noProject ? "" : selectedRepo === "" ? newUrl : selectedRepo,
      repo_new_url: noProject ? "" : newUrl,
      repo_new_name:
        !noProject && newRepoName ? newRepoName.value.trim() : "",
      no_project: noProject,
      model: modelSelect ? modelSelect.value : "",
    };
  }

  /* The repository and model do not count as content: /new preselects a
   * repository, so counting it would create a textless Draft on the first
   * autosave.  Files create the Draft through the upload path instead. */
  function empty(payload) {
    return !payload.title.trim() && !payload.description.trim();
  }

  /* The button that replaces the select shows the selected option's own text:
   * a managed repository's custom name and an "extra" option for a removed one
   * must read exactly as the native control shows them.  "Add a project…" is
   * a real label here, because it is the control's current value. */
  function updateRepoButton() {
    if (!repoButtonLabel || !repo) {
      return;
    }
    if (noProjectCheck && noProjectCheck.checked) {
      repoButtonLabel.textContent = "No project";
      return;
    }
    var option = repo.options[repo.selectedIndex];
    repoButtonLabel.textContent = option ? option.textContent.trim() : "";
  }

  function syncNoProject() {
    if (!noProjectCheck) {
      return;
    }
    var checked = noProjectCheck.checked;
    if (repo) {
      repo.disabled = checked;
    }
    if (repoButton) {
      repoButton.disabled = checked;
      if (pickerReady) {
        repoButton.hidden = checked;
      }
    }
    var keyHint = document.getElementById("repo-key-hint");
    if (keyHint) {
      keyHint.hidden = checked || !pickerReady;
    }
    updateRepoButton();
  }

  function applyActions(actions) {
    if (!actions) {
      return;
    }
    form.setAttribute("action", actions.save);
    form.setAttribute("data-api-save", actions.api_save);
    form.setAttribute("data-api-start", actions.api_start);
    form.setAttribute("data-api-discard", actions.api_discard);
    if (actions.api_upload) {
      form.setAttribute("data-api-upload", actions.api_upload);
    }
    var start = document.getElementById("act-start");
    if (start) {
      start.setAttribute("formaction", actions.start);
    }
    var request = document.getElementById("discard-request");
    if (request) {
      request.setAttribute("action", actions.discard);
    }
    if (actions.keep) {
      var keep = document.getElementById("act-keep");
      if (keep) {
        keep.setAttribute("href", actions.keep);
      }
    }
    if (dialog) {
      dialog.setAttribute("data-api-discard", actions.api_discard);
      var confirmForm = dialog.querySelector("form");
      if (confirmForm) {
        confirmForm.setAttribute("action", actions.discard);
      }
    }
  }

  function adoptDraft(data) {
    if (!data || !data.id || created) {
      return;
    }
    created = true;
    saveUrl = data.actions ? data.actions.api_save : saveUrl;
    startUrl = data.actions ? data.actions.api_start : startUrl;
    discardUrl = data.actions ? data.actions.api_discard : discardUrl;
    applyActions(data.actions);
    if (tid) {
      tid.textContent = data.id;
    }
    form.setAttribute("data-ticket-id", data.id);
    if (data.url && window.history && window.history.replaceState) {
      window.history.replaceState(null, "", data.url);
    }
  }

  function schedule() {
    dirty = true;
    window.clearTimeout(timer);
    timer = window.setTimeout(save, SAVE_INTERVAL);
  }

  /* One save at a time, with at most one queued.  Two overlapping first
   * saves on /new would create two Drafts, and two overlapping edits could
   * store an older text after a newer one. */
  function save() {
    window.clearTimeout(timer);
    if (draftCreating) {
      // Someone else is creating the Draft; save once it has an id.
      saveDeferred = true;
      return Promise.resolve();
    }
    if (submitting) {
      // No autosave while Start or Discard is being submitted; their failure
      // path reschedules one.
      return Promise.resolve();
    }
    if (!dirty) {
      return Promise.resolve();
    }
    if (saveRunning) {
      saveQueued = true;
      return Promise.resolve();
    }
    var payload = fields();
    if (!created && empty(payload)) {
      // Nothing to store yet; an abandoned empty editor leaves no ticket.
      dirty = false;
      return Promise.resolve();
    }
    var claimsDraft = !created;
    if (claimsDraft) {
      draftCreating = true;
    }
    dirty = false;
    saveRunning = true;
    var sent = JSON.stringify(payload);
    inFlight = Sym.postJSON(saveUrl, payload)
      .then(function (data) {
        adoptDraft(data);
        if (data && data.saved_at) {
          Sym.showSaved("saved", data.saved_at);
        }
        if (JSON.stringify(fields()) !== sent) {
          dirty = true;
          schedule();
        }
      })
      .catch(function (error) {
        dirty = true;
        Sym.showNotSaved("saved");
        Sym.showError(error.message);
      });
    var attempt = inFlight;
    attempt.then(function () {
      if (inFlight === attempt) {
        inFlight = null;
      }
      saveRunning = false;
      if (claimsDraft) {
        draftCreating = false;
      }
      var again = saveDeferred || saveQueued;
      saveDeferred = false;
      saveQueued = false;
      if (again) {
        save();
      }
    });
    return attempt;
  }

  function retry() {
    if (dirty && !inFlight) {
      save();
    }
  }

  function applyUploadState() {
    /* A recording leaves Start usable: Start is what ends the recording and
     * starts the ticket with the final text (see start()).  Discard stays
     * blocked, because discarding mid-recording would drop the text still
     * being transcribed and nothing would wait for it.  This runs again when a
     * recording starts and ends. */
    var blocked = uploadBusy || submitting;
    if (startButton) {
      startButton.disabled = blocked;
    }
    if (discardButton) {
      discardButton.disabled = blocked || Sym.dictation.active;
    }
    if (uploadReason) {
      uploadReason.hidden = !uploadBusy;
      uploadReason.textContent = uploadBusy ? "Files are still uploading." : "";
    }
  }

  function onUploadBusy(busy) {
    uploadBusy = busy;
    applyUploadState();
  }

  function doStart() {
    window.clearTimeout(timer);
    dirty = false;
    saveQueued = false;
    var payload = fields();
    Sym.clearError();
    submitting = true;
    applyUploadState();
    if (uploader) {
      uploader.setLocked(true);
    }
    var waits = [inFlight || Promise.resolve()];
    if (uploader) {
      waits.push(uploader.whenIdle());
    }
    Promise.all(waits)
      .then(function () {
        return Sym.postJSON(startUrl, payload);
      })
      .then(function (data) {
        if (data && data.redirect) {
          // Replace, not assign: the editor URL of a started ticket redirects
          // to the ticket page, so leaving it in history made Back look like
          // it did nothing.  Back now goes to the page before the editor.
          window.location.replace(data.redirect);
        }
      })
      .catch(function (error) {
        Sym.showError(error.message);
        dirty = true;
      })
      .finally(function () {
        submitting = false;
        if (uploader) {
          uploader.setLocked(false);
        }
        applyUploadState();
        if (dirty) {
          // Start failed after the input changed: autosave it normally.
          schedule();
        }
      });
  }

  function start(event) {
    event.preventDefault();
    if (uploadBusy) {
      Sym.showError("Files are still uploading.");
      return;
    }
    if (submitting) {
      return;
    }
    /* Start is usable while dictation is recording: it stops the recording and
     * starts the ticket once Soniox has delivered the final text, so the
     * ticket never starts without it (doStart reads the fields after the
     * wait).  `submitting` covers the wait as well, which is what makes a
     * second Start, or Ctrl+Enter, during the wait a no-op and keeps Discard
     * blocked.  A failed recording rejects: its error is already shown, the
     * confirmed text stays in the box, and no ticket is started. */
    var finishing =
      typeof Sym.finishDictation === "function" ? Sym.finishDictation() : null;
    if (!finishing) {
      doStart();
      return;
    }
    submitting = true;
    applyUploadState();
    /* A file removal must not start while the recording is finishing: doStart
     * takes the lock itself on resolve, so only the reject path unlocks. */
    if (uploader) {
      uploader.setLocked(true);
    }
    finishing.then(
      function () {
        submitting = false;
        doStart();
      },
      function () {
        submitting = false;
        if (uploader) {
          uploader.setLocked(false);
        }
        applyUploadState();
        if (dirty) {
          // An autosave that fired during the wait returned early because
          // `submitting` was set, so the edits it saw are still unsaved.
          schedule();
        }
      },
    );
  }

  function doDiscard() {
    window.clearTimeout(timer);
    dirty = false;
    saveQueued = false;
    Sym.clearError();
    submitting = true;
    applyUploadState();
    if (uploader) {
      uploader.setLocked(true);
    }
    var waits = [inFlight || Promise.resolve()];
    if (uploader) {
      waits.push(uploader.whenIdle());
    }
    Promise.all(waits)
      .then(function () {
        return Sym.postJSON(discardUrl, {});
      })
      .then(function (data) {
        // Replace, not assign: the discarded Draft's editor URL is a 404 now,
        // so it must not stay in history for Back to reach.
        window.location.replace((data && data.redirect) || "/");
      })
      .catch(function (error) {
        Sym.showError(error.message);
        // The Draft still exists; do not lose the edits made before Discard.
        dirty = true;
      })
      .finally(function () {
        submitting = false;
        if (uploader) {
          uploader.setLocked(false);
        }
        applyUploadState();
        if (dirty) {
          schedule();
        }
      });
  }

  function discard(event) {
    if (event) {
      event.preventDefault();
    }
    if (uploadBusy) {
      Sym.showError("Files are still uploading.");
      return;
    }
    if (submitting) {
      return;
    }
    doDiscard();
  }

  [title, description, repo, repoNewUrl, repoNewName].forEach(function (field) {
    if (field) {
      field.addEventListener("input", schedule);
    }
  });
  form.querySelectorAll('select[name="repo"], select[name="model"]').forEach(
    function (select) {
      select.addEventListener("change", schedule);
    }
  );
  /* The Ctrl+K picker dispatches a real change event on the same select, so
   * this one listener covers both ways of choosing a repository. */
  if (repo) {
    repo.addEventListener("change", updateRepoButton);
  }
  if (noProjectCheck) {
    noProjectCheck.addEventListener("change", function () {
      syncNoProject();
      schedule();
    });
    syncNoProject();
  }

  form.addEventListener("submit", function (event) {
    if (event.submitter && event.submitter.id === "act-start") {
      start(event);
      return;
    }
    // Enter in a single-line field picks the first submit button, which is
    // Start.  Without the script the form still posts normally.
    if (!event.submitter) {
      start(event);
    }
  });

  /* Ctrl+Enter (Cmd+Enter on a Mac) in the description starts the ticket, the
   * same as the reply composer on the ticket page.  Clicking the button rather
   * than calling doStart keeps this on the one submit path: formaction, the
   * upload-busy guard and the disabled state all behave as they do for a real
   * click. */
  if (description) {
    description.addEventListener("keydown", function (event) {
      /* Enter confirms an IME candidate, so it must not start the ticket
         mid-composition. */
      if (event.isComposing) {
        return;
      }
      if (event.key !== "Enter" || !(event.ctrlKey || event.metaKey)) {
        return;
      }
      event.preventDefault();
      if (startButton && !startButton.disabled) {
        startButton.click();
      }
    });
  }

  if (dialog) {
    var confirmForm = dialog.querySelector("form");
    if (confirmForm) {
      confirmForm.addEventListener("submit", discard);
    }
  }

  /* ---------- The repository picker ----------
   *
   * A filtered view over the existing #repo <select>; the select stays the
   * source of truth and keeps its name, so the form post, the autosave and the
   * "new repository" field toggle are untouched.  Ctrl+K opens it, and so does
   * the button that takes the select's place (see below), because a native
   * select over tens of projects is unusable on a phone.  Picking sets the
   * option and dispatches a real change event, which is what makes the
   * autosave and the "new repository" toggle run exactly as they do for a pick
   * in the select itself. */
  var picker = document.getElementById("repo-picker");
  var pickerInput = document.getElementById("repo-picker-input");
  var pickerList = document.getElementById("repo-picker-list");
  var pickerCancel = document.getElementById("repo-picker-cancel");

  if (picker && pickerInput && pickerList && repo && repo.tagName === "SELECT") {
    var pickerEntries = [];
    var pickerVisible = [];
    var pickerActive = -1;
    var pickerReturnTo = null;
    var pickerCaret = null;

    /* In-order subsequence match, so "acb" matches "a-c-b".  Caller folds the
       case: both sides are lowercased once, not per character. */
    function isSubsequence(text, query) {
      var from = 0;
      for (var i = 0; i < query.length; i += 1) {
        from = text.indexOf(query.charAt(i), from);
        if (from === -1) {
          return false;
        }
        from += 1;
      }
      return true;
    }

    /* 0 prefix, 1 contiguous substring, 2 other subsequence, -1 no match.
       The name and the URL score the same; only the display order differs. */
    function matchRank(name, url, query) {
      if (name.indexOf(query) === 0 || url.indexOf(query) === 0) {
        return 0;
      }
      if (name.indexOf(query) !== -1 || url.indexOf(query) !== -1) {
        return 1;
      }
      if (isSubsequence(name, query) || isSubsequence(url, query)) {
        return 2;
      }
      return -1;
    }

    function pickerMatches() {
      var query = pickerInput.value.trim().toLowerCase();
      var add = null;
      var ranked = [];
      pickerEntries.forEach(function (entry, index) {
        if (entry.isAdd) {
          add = entry;
          return;
        }
        if (!query) {
          ranked.push({ entry: entry, rank: 0, index: index });
          return;
        }
        var rank = matchRank(
          entry.name.toLowerCase(),
          entry.url.toLowerCase(),
          query
        );
        if (rank !== -1) {
          ranked.push({ entry: entry, rank: rank, index: index });
        }
      });
      if (query) {
        ranked.sort(function (left, right) {
          /* Within a rank the shorter label comes first, because the same
             query covers more of it: with "stavrobot" and twenty
             "stavrobot-*-plugin" projects, typing "stavrobot" means the
             former, and the user would type "stavxyz" for a plugin.  This
             was chosen over an exact-name rank because that only helps once
             the whole name is typed.  The whole visible label is measured,
             owner included, so the order matches what the row shows.  Select
             order breaks ties, so recently used repositories still come
             ahead of the A-to-Z list among equal lengths. */
          return (
            left.rank - right.rank ||
            left.entry.name.length - right.entry.name.length ||
            left.index - right.index
          );
        });
      }
      var matches = ranked.map(function (item) {
        return item.entry;
      });
      /* "Add a project…" is the escape hatch, so it stays reachable no
         matter what the filter says. */
      if (add) {
        matches.push(add);
      }
      return matches;
    }

    function setPickerActive(index) {
      var rows = pickerList.children;
      if (pickerActive >= 0 && rows[pickerActive]) {
        rows[pickerActive].setAttribute("aria-selected", "false");
      }
      pickerActive = index;
      if (index >= 0 && rows[index]) {
        rows[index].setAttribute("aria-selected", "true");
        pickerInput.setAttribute("aria-activedescendant", rows[index].id);
        rows[index].scrollIntoView({ block: "nearest" });
      } else {
        pickerInput.removeAttribute("aria-activedescendant");
      }
    }

    function renderPicker() {
      pickerVisible = pickerMatches();
      pickerList.textContent = "";
      pickerVisible.forEach(function (entry, index) {
        var row = document.createElement("li");
        row.className = "repo-picker-option";
        row.id = "repo-picker-option-" + index;
        row.setAttribute("role", "option");
        row.setAttribute("aria-selected", "false");
        var name = document.createElement("span");
        name.className = "repo-picker-name";
        /* The server's option text, not a second label that could drift. */
        name.textContent = entry.name;
        row.appendChild(name);
        if (!entry.isAdd && entry.url !== entry.name) {
          var url = document.createElement("span");
          url.className = "repo-picker-url";
          url.textContent = entry.url;
          row.appendChild(url);
        }
        row.addEventListener("click", function () {
          choosePickerEntry(index);
        });
        pickerList.appendChild(row);
      });
      setPickerActive(pickerVisible.length ? 0 : -1);
    }

    function closePicker() {
      if (typeof picker.close === "function") {
        picker.close();
      } else {
        picker.removeAttribute("open");
      }
    }

    function choosePickerEntry(index) {
      var entry = pickerVisible[index];
      if (!entry) {
        return;
      }
      /* Setting the option does not fire a change event, so both the
         autosave listener and app.js's new-repository toggle need this one
         dispatched event to run. */
      if (noProjectCheck && noProjectCheck.checked) {
        noProjectCheck.checked = false;
        syncNoProject();
      }
      entry.option.selected = true;
      repo.dispatchEvent(new Event("change", { bubbles: true }));
      closePicker();
      if (entry.isAdd) {
        /* The URL is what the user must type next; the name is optional. */
        repoNewUrl.focus();
      } else {
        /* Writing the ticket is what comes next, so the description is the
           default.  Only the title and the description are given focus back,
           so Ctrl+K mid-title keeps typing there; any other opener (the page
           itself, the select, a new-repository field this pick just hid)
           would leave the user with nowhere to type. */
        var returning =
          (pickerReturnTo === title || pickerReturnTo === description) &&
          pickerReturnTo.getClientRects().length > 0;
        var target = returning ? pickerReturnTo : description;
        if (target) {
          target.focus();
          /* focus() alone is not enough.  Closing the modal dialog already
             hands focus back to the opener, so focus() is often a no-op, and
             in Vivaldi the field then reports focus while typing goes
             nowhere: the text caret stays behind in the closed dialog.
             Chrome does the same after a mouse pick without the mousedown
             guard below.  Setting the selection moves the caret into the
             field.  The opener gets its own caret position back; a field the
             user was not in gets the caret at the end. */
          if (returning && pickerCaret) {
            target.setSelectionRange(
              pickerCaret.start,
              pickerCaret.end,
              pickerCaret.direction
            );
          } else {
            var end = target.value.length;
            target.setSelectionRange(end, end);
          }
        }
      }
    }

    /* The opener decides where focus goes after a pick (see
       choosePickerEntry), so it is passed in rather than read here: a mouse
       click does not focus the button in every browser, and activeElement
       would then be a field the user left long ago. */
    function openPicker(opener) {
      if (noProjectCheck && noProjectCheck.checked) {
        return;
      }
      pickerReturnTo = opener;
      pickerCaret =
        pickerReturnTo === title || pickerReturnTo === description
          ? {
              start: pickerReturnTo.selectionStart,
              end: pickerReturnTo.selectionEnd,
              direction: pickerReturnTo.selectionDirection,
            }
          : null;
      /* A recent repository is listed twice in the select (in "Recent" and in
         "All projects").  Keep the first copy only, so the picker shows
         each repository once, with the recent ones first. */
      var seenUrls = new Set();
      pickerEntries = Array.prototype.filter
        .call(repo.options, function (option) {
          if (seenUrls.has(option.value)) {
            return false;
          }
          seenUrls.add(option.value);
          return true;
        })
        .map(function (option) {
          return {
            option: option,
            name: option.textContent.trim(),
            url: option.value,
            isAdd: option.value === "",
          };
        });
      pickerInput.value = "";
      renderPicker();
      if (typeof picker.showModal === "function") {
        picker.showModal();
      } else {
        picker.setAttribute("open", "");
      }
      pickerInput.focus();
    }

    document.addEventListener("keydown", function (event) {
      if (!(event.ctrlKey || event.metaKey) || event.altKey || event.shiftKey) {
        return;
      }
      if (event.key.toLowerCase() !== "k") {
        return;
      }
      /* Even with another dialog open, swallow the browser's own Ctrl+K (the
         search bar in Firefox) instead of letting it pull focus out of a
         modal.  The help, discard and picker dialogs all count. */
      event.preventDefault();
      if (noProjectCheck && noProjectCheck.checked) {
        return;
      }
      if (document.querySelector("dialog[open]")) {
        return;
      }
      /* The keyboard has no opener to name, so the focused field is it; that
         is what makes Ctrl+K mid-title keep typing in the title. */
      openPicker(document.activeElement);
    });

    pickerInput.addEventListener("input", renderPicker);

    /* A mouse press on a row would move focus and the text selection out of
       the search field and into the row.  The picker then closes and focuses
       the description, but Chrome keeps the selection in the closed dialog,
       so the field reports focus while typing goes nowhere.  Keeping the
       press from taking focus is the usual combobox pattern; the click still
       fires and picks the row. */
    pickerList.addEventListener("mousedown", function (event) {
      /* Only the primary button picks, so the middle button keeps its
         autoscroll. */
      if (event.button === 0) {
        event.preventDefault();
      }
    });

    pickerInput.addEventListener("keydown", function (event) {
      /* During an IME composition Enter confirms the candidate and the arrows
         walk the candidate list, so handling them here would pick a repository
         while the user is still composing the query. */
      if (event.isComposing) {
        return;
      }
      var count = pickerVisible.length;
      if (count === 0) {
        return;
      }
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        var step = event.key === "ArrowDown" ? 1 : -1;
        setPickerActive((pickerActive + step + count) % count);
      } else if (event.key === "Enter") {
        event.preventDefault();
        choosePickerEntry(pickerActive);
      }
    });

    /* The same backdrop click the help dialog has: a click on the backdrop is
       the one whose target is the dialog itself, but so is a click on the
       dialog's own padding, hence the position check. */
    picker.addEventListener("click", function (event) {
      if (event.target !== picker) {
        return;
      }
      var rect = picker.getBoundingClientRect();
      if (
        event.clientX >= rect.left &&
        event.clientX <= rect.right &&
        event.clientY >= rect.top &&
        event.clientY <= rect.bottom
      ) {
        return;
      }
      closePicker();
    });

    if (pickerCancel) {
      pickerCancel.addEventListener("click", closePicker);
    }

    /* The Project field's button.  With script the native select is hidden and
     * this is the visible control, on every device and pointer type: a phone
     * gets a system picker over tens of projects that truncates names and
     * covers the list with the keyboard, so the dialog is the only usable way
     * in.  The select is hidden rather than suppressed at the event level,
     * because iOS Safari does not honour preventDefault on touchstart or
     * mousedown and still opens its picker. */
    if (repoButton && repoButtonLabel) {
      var repoLabel = document.querySelector('label[for="repo"]');
      var repoKeyHint = document.getElementById("repo-key-hint");
      pickerReady = true;
      repo.hidden = true;
      repoButton.hidden = Boolean(noProjectCheck && noProjectCheck.checked);
      updateRepoButton();
      /* The label names the visible control; the select is out of the tree,
         so it needs no name of its own. */
      if (repoLabel) {
        repoLabel.htmlFor = "repo-button";
      }
      /* The server marks the select invalid and names its error message.  The
         button is the control people see and reach, so it carries the same
         state; the select itself is out of the tree once it is hidden. */
      if (repo.getAttribute("aria-invalid")) {
        repoButton.setAttribute("aria-invalid", "true");
      }
      var repoError = repo.getAttribute("aria-describedby");
      if (repoError) {
        repoButton.setAttribute("aria-describedby", repoError);
      }
      if (repoKeyHint) {
        var platform =
          (navigator.userAgentData && navigator.userAgentData.platform) ||
          navigator.platform ||
          "";
        repoKeyHint.textContent = /mac/i.test(platform) ? "\u2318K" : "Ctrl+K";
        repoKeyHint.hidden = Boolean(noProjectCheck && noProjectCheck.checked);
      }
      /* The button is the opener whatever the browser did with focus, so a
         pick cannot send the caret back to a field the user left earlier. */
      repoButton.addEventListener("click", function () {
        openPicker(repoButton);
      });
      syncNoProject();
    }
  }

  /* Resolve once no autosave is running.  A queued save starts when the
   * previous one settles, so the check is repeated after each wait: returning
   * early would let the upload and a queued create race for a second Draft. */
  function waitForAutosave() {
    if (created || !inFlight) {
      return Promise.resolve();
    }
    return inFlight.then(waitForAutosave);
  }

  function uploadTarget() {
    if (created) {
      return Promise.resolve(ticketUploadUrl());
    }
    if (!draftCreating && !inFlight && dirty) {
      // Prefer the autosave's create: it carries the text too.
      save();
    }
    return waitForAutosave().then(function () {
      if (created) {
        return ticketUploadUrl();
      }
      // Nothing is saving and no Draft exists (an empty editor with only a
      // file): the upload endpoint creates it, and autosaves wait on the gate.
      draftCreating = true;
      uploadClaimedDraft = true;
      return uploadNewUrl;
    });
  }

  function ticketUploadUrl() {
    var url = form.getAttribute("data-api-upload");
    if (url) {
      return url;
    }
    var id = form.getAttribute("data-ticket-id");
    return id ? "/api/tickets/" + id + "/files" : "";
  }

  function uploadSettled() {
    if (!uploadClaimedDraft) {
      return;
    }
    uploadClaimedDraft = false;
    draftCreating = false;
    if (saveDeferred) {
      saveDeferred = false;
      save();
    }
  }

  if (Sym.upload) {
    uploader = Sym.upload.init({
      form: form,
      zone: description ? description.closest(".field") : form,
      list: document.getElementById("editor-files"),
      picker: document.getElementById("description-file"),
      button: document.getElementById("description-attach"),
      getTarget: uploadTarget,
      onUploaded: function (data) {
        if (data && data.id && !created) {
          adoptDraft(data);
          /* A textless Draft created by the upload must still keep the
           * project or No project choice the form already has. */
          dirty = true;
          save();
        }
      },
      onSettled: uploadSettled,
      onBusyChange: onUploadBusy,
    });
  }

  applyUploadState();
  /* dictation.js reports a start and an end: Start stays usable either way,
     while Discard is disabled for the recording's duration. */
  Sym.dictation.onChange = applyUploadState;

  window.addEventListener("online", retry);

  // A Draft whose fields changed in another tab is loaded fresh on the next
  // open; last save wins while this page is open.
})();

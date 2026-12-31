# Web UI

Symphony can also be its own tracker. With the `webui:` block there is no
Linear or GitHub account involved: tickets live in the workspace's SQLite
database, uploaded files under `<workspace>/tickets/files/`, and a small web UI
served by the daemon is the front end.

Exactly one backend is active per daemon. Web UI tickets are not visible in
Linear or GitHub, and Linear or GitHub tickets are not visible in the web UI.
To use the web UI beside an existing Linear or GitHub daemon, run a second
daemon with its own workspace directory and its own port.

```yaml
webui:
  port: 8080
  host: 127.0.0.1          # default
  password: change-me
  # Optional. Enables automatic titles and reply summaries, and with the
  # Soniox key, reading agent replies aloud (see Titles and summaries and
  # Speech below).
  # anthropic_api_key: ${ANTHROPIC_API_KEY}
  # Optional. Base URL for the Messages API, e.g. an Anthropic-compatible
  # gateway (see Titles and summaries below).
  # anthropic_base_url: https://anthropic-gateway.example.com
  # Optional. Enables microphone dictation in the reply and ticket-text boxes,
  # and with the Anthropic key, reading agent replies aloud (see Dictation and
  # Speech below).
  # soniox_api_key: ${SONIOX_API_KEY}
  # Optional. Soniox project region: us (default), eu, jp or in. A key works
  # only on its own region's hosts; a key from another region is refused with
  # "Incorrect API key provided".
  # soniox_region: us
  # Optional. Bearer token for the JSON API at /api/v1, for an external agent
  # (see Agent API below). Unset disables the API: /api/v1 then answers 404.
  # api_token: ${SYMPHONY_WEBUI_API_TOKEN}
  # Optional. Public base URL of this UI, sent as the contact claim of a
  # Web Push notification's token (see Notifications below).
  # public_url: https://symphony.example.com
  # Optional. Sentry issue alert webhook; creates tickets for mapped projects
  # (see Sentry integration).
  # sentry:
  #   client_secret: ${SENTRY_CLIENT_SECRET}
  #   projects:
  #     12345: your-org/your-repo
```

The optional `sentry` block creates tickets from Sentry issue alerts; see
[Sentry integration](sentry.md).

Open `http://127.0.0.1:8080/`. The browser asks for a username and the
password once, using HTTP Basic auth; there is no login page. The username is
ignored (any value works, including an empty one), so only the password
matters. There is no `username` setting: older configs that still have
`webui.username` fail to load until you delete that line. Served over HTTPS, the UI can be installed as an app and then opens
standalone.

With HTTPS (or on localhost), the header shows a bell that subscribes this
browser to Web Push notifications for tickets that reach Needs Input; it hides
itself once the browser has subscribed, and the ticket page's notification is
suppressed while you are looking at it.

**Put HTTPS in front of the port before exposing it.** Basic auth sends the
password with every request, so plain HTTP is only reasonable on localhost.
Keep `host` on `127.0.0.1` and terminate TLS in a reverse proxy (nginx, Caddy,
Traefik, and so on).

The proxy must forward the original `Host` header: the server's same-origin
check compares it with the browser's `Origin`. Caddy and Traefik do this by
default; with nginx, set `proxy_set_header Host $http_host` (not `$host`,
which drops a non-default port and breaks every write) and
`proxy_set_header X-Forwarded-Proto $scheme` next to it, so the daemon knows
the browser is on TLS. `X-Forwarded-Proto: https` tells it to refuse posts
that come from the plain-http origin of the same host name. No other
forwarded header is trusted.

A proxy login service that adds Basic credentials after its own login works
without any Symphony change. For example, Tinyauth can inject an
`Authorization: Basic ...` header from its `basic-auth` response labels, and
the daemon sees an ordinary authenticated request.

A page on another origin can call the agent API (`/api/v1`) from a browser,
because that API sends CORS headers. Before such a call, the browser sends an
`OPTIONS` preflight request with no `Authorization` header. If the proxy puts a
login service in front of every request, it must let these preflights through
to Symphony, or the browser never sends the real request. Symphony answers a
preflight without credentials, and it still checks the bearer token on the real
request.

A one-time upload URL (`POST /api/v1/uploads/<token>`) carries no
`Authorization` header either, because the token in its path is the credential.
The proxy must let that POST through to Symphony unauthenticated as well, or
the login page answers `curl` and no file is attached. With Caddy's
`forward_auth`, for example:

```
symphony.example.com {
	@api_preflight {
		method OPTIONS
		path /api/v1 /api/v1/*
	}
	handle @api_preflight {
		reverse_proxy 127.0.0.1:8080
	}
	@upload_url {
		method POST
		path /api/v1/uploads/*
	}
	handle @upload_url {
		reverse_proxy 127.0.0.1:8080
	}
	handle {
		forward_auth <your login service> {
			uri <its verify path>
		}
		reverse_proxy 127.0.0.1:8080
	}
}
```

## Moving around

The web UI has two layouts. On a wide screen the left rail carries a search
field above the New ticket button, then Tickets, Archive, Parked, Projects and
Settings. On a phone the bottom dock keeps three controls within thumb reach:
Tickets, More and New ticket. **More** opens a small menu above the dock with
Archive, Parked and Projects. The link to the page you are on is hidden on a
phone and highlighted on the wide screen, and on a phone Search and Settings
move into the page header instead, as a magnifying glass and a gear. The ticket
page and the editor hide the phone dock and header, so search and settings are
reached from a list page there.

With a keyboard, `g` followed by `t`, `a`, `k`, `f`, `p` or `s` opens Tickets,
Archive, Parked, Search, Projects or Settings from any page. On a wide screen
`g f` puts the cursor in the rail's search field and selects its text, so typing
replaces the previous query; on a phone it opens the Search page
with its field focused. Those keys work on a phone too, including while the More
menu is closed, and `?` shows every shortcut.

## Tickets and states

Tickets are in one of six fixed states:

| State | What it means | Actions |
|---|---|---|
| Draft | an idea in the editor; nothing has run | Start, Discard |
| In Progress | the agent is working | Stop; [Send after finish](#send-after-finish) once you have written something |
| Needs Input | the agent has replied and is waiting for you | Send, Done, Park and, for a ticket with a project, Send to QA in the Change state menu; Retry in the newest error alert (after a failed turn) |
| QA | your `.symphony/serve` script is running | Send, Done, Park and Back to Needs Input in the Change state menu |
| Parked | set aside for later; the daemon has stopped working on it | Reopen |
| Done | finished and archived | Reopen |

- **Start** validates the editor and moves the Draft to In Progress. The
  daemon picks it up on the next poll tick. Start requires the ticket text and
  either a project or **No project**; a title too, unless automatic titles are
  enabled.
- **Send** posts the composer's text as a human comment and wakes the daemon.
  It does not change the state itself: the daemon resumes the session on the
  next tick and moves the ticket to In Progress, exactly as it does for a
  comment on Linear or GitHub.
- **Stop** moves an In Progress ticket back to Needs Input. Any in-flight turn
  is killed on the next tick.
- **Change state** is the button with two opposite arrows, to the right of the
  Model select. It opens the ticket's other state actions: Done, Park and Send
  to QA in Needs Input, Done, Park and Back to Needs Input in QA. It is absent
  in In Progress, and the `s d`, `s p`, `s q` and `s n` shortcuts work whether
  the menu is open or closed. A No project ticket has no Send to QA action.
- **Send to QA** moves a Needs Input ticket to QA without posting the composer
  text. If the repo has a `.symphony/serve` script, the daemon starts it, as
  described under [Manual QA](configuration.md#manual-qa); QA is always enabled for this
  backend. The action is refused and hidden for No project tickets.
- **Done** stops tracking the ticket and deletes its workspace. If the
  workspace has uncommitted or unpushed work, or a stash, the daemon refuses
  the first time: it posts a comment telling you what is at risk and moves the ticket
  back to Needs Input. Moving it to Done a second time deletes the workspace.
  For a No project ticket the check is the working directory itself: an empty
  directory is deleted without a warning, and any entry, including a hidden
  file, refuses once the same way.
- **Park** behaves like Done — it stops tracking the ticket and cleans up its
  workspace, with the same refusal while the workspace is dirty — but the
  ticket keeps its place on its own Parked page until you reopen it. Use it for
  work you are setting aside rather than finishing.
- **Reopen** moves a Done or Parked ticket back to work. If the daemon still
  tracks the ticket, it goes to Needs Input, so a reply resumes the session
  through the normal path. If it does not (the cleanup tick already ran), it
  goes to In Progress: the daemon's new-ticket pipeline picks it up and itself
  ends in Needs Input, with or without a session snapshot. On that path Send is
  unavailable until the first turn ends.
- **Discard** deletes a Draft, its text and its uploaded files. Its number is
  never reused.

The editor autosaves a Draft on the server as you type. A ticket only comes
into existence once the editor has some content or a file is attached, so an
abandoned empty form leaves nothing behind.

While a ticket is In Progress, its page shows the running turn's steps above
the working line: the agent's text between tool calls, and one line per tool
call with the tool's name and a short summary of its input. Consecutive tool
calls share one line, which shows the newest call of the run; the agent's text
ends a run. The page shows the last five steps and a **Show all N steps**
control reveals the rest until the turn ends, where N counts the steps still on
the page, so a call that a later call replaced is not counted and does not come
back. With OpenCode, a tool line appears only when the tool finishes, and
nothing appears while a subagent works, though a background wait shows a
`waiting` line naming the jobs the run waits on; pi, OMP and Claude Code show
a tool when it starts.
The steps are kept in memory for the length of the turn only, so a finished
turn shows its reply and no steps.

## Reading a ticket

`Alt+↑` and `Alt+↓`, and the two arrow buttons above the composer, go to the
start of the previous or next message. The buttons show only when the
conversation is taller than the window.

In a window 1504 px wide or more, a column between the rail and the
conversation holds the ticket's state, title and project, and under them an
outline of the conversation. The outline has one item for the ticket text, one
for each of your messages and one for each agent reply, with its time and one
line of text. For an agent reply that line is its one-line summary when
summaries are on (see [Titles and summaries](#titles-and-summaries)), and the
first line of the reply otherwise. The item you are reading is marked, and it
lists the sections of its reply. For the newest reply, a section that holds a
question says whether you have answered it. Click an item or a section to go
there; a closed section opens. While the agent works, the last item repeats the
working line. **Details**, under the outline, opens the ticket's id, branch,
stored model, the model the newest agent reply really ran on, its context size,
workspace path and session id.

In a narrower window and on a phone there is no column and no outline. The
state, title, project and Details sit above the conversation and scroll away
with it. Scroll up a little and a bar with the back link, the title and the
state slides in at the top; scroll down and it goes away.

## Search

The **Search** page (`/search`) finds tickets by what is in them. On a wide
screen the box is the field at the top of the left rail, so every page that
shows the rail has it, and the Search page itself shows only the heading and
the results. Voice mode has no rail, so there `g f` opens the Search page. On a
phone the Search page opens from the header's magnifying glass and carries its
own box and button. Every whitespace-separated word in the box must appear
somewhere in the ticket's title, description, your comments or the agent's
replies, case-insensitively; the words may be spread across fields, so
`importer dry-run` finds a ticket whose title says "Add --dry-run" and whose
description names the importer. There is no ranking, query syntax or paging:
results are newest activity first, and Done and Parked tickets are included, so
the state tag on each row tells you which state it is in.

A result says where the match was: **Title**, or a **Description** or
**Comment** excerpt around the first matching word, with every query word in
that excerpt highlighted. Search does not look at the daemon's own notices (the
workspace, cleanup, error and QA comments), and it ignores the
`*Symphony · ...*` footer on agent replies, so searching for "symphony" does not
return every ticket an agent has worked on.

The agent API's ticket list takes the same words as its `q` parameter, with the
same matching rule; see [Agent API](#agent-api).

## Reply composer

Every started ticket except a Done or Parked one has a reply box. It stays
editable while the agent works, and its text is saved on the server, so a reload
or another device sees the same draft. While the ticket is In Progress, **Stop**
replaces Send as the primary action; Send returns when the turn finishes. In QA,
sending resumes the agent, which pulls the ticket out of QA. On the next tick
the daemon stops the serve and runs the repo's `.symphony/stop` script, if
there is one.

### Send after finish

While the ticket is In Progress and the composer holds something to send (text,
question answers or notes), an arrow appears beside **Stop**. Its one item,
**Send after finish**, queues the reply to be posted when the running turn
succeeds. Attachments go with it, but files alone are not enough to send.

<img src="images/queued-mobile.png" alt="A queued reply above the composer toolbar on a phone" width="390">

The composer then shows the reply as it will be posted, marked **Queued**, and
cannot be edited, in this tab or any other, until you press **Cancel**, which
gives you the draft back. A ticket holds one queued reply, and it survives
closing or reloading the page. A tab that still holds text or notes the queued
reply does not carry keeps them, hidden while the reply waits. If the turn does
not succeed (it fails, or you press **Stop**), nothing is sent and the draft
becomes editable again.

When a turn fails, or the ticket's workspace cannot be prepared, the ticket
returns to Needs Input with an error comment. A failed `.symphony/setup` on a
new ticket is the exception: the agent's first turn runs anyway, with the error
in its prompt. While the newest **Symphony error** alert
can retry, it carries a **Retry** button. Retry posts the fixed comment
`Retry.`, which is exactly what resumes the agent; it deliberately does not use
the composer's text or its pending attachments, so the reply you are writing
stays where it is. A failed turn is never retried on its own, so Retry is the
quick path when nothing needs to change in your instructions.

The composer's **Model** dropdown lists Default plus the aliases under the
top-level `models:` map (the same control the editor has, and it is absent when
no aliases are configured). The choice is sent with Send and with Retry and
stored on the ticket, so it applies from the next turn; changing it does not
interrupt a turn that is already running, and like Send it is unavailable while
the agent works; a queued reply carries the choice the dropdown shows. Choosing **Default** returns the ticket to no override; if it
had started a turn on an override, the next turn sends the learned agent
default explicitly instead of leaving the session on the old model (see
[Models](#models)). The Details panel shows the model currently stored on the
ticket, under it **Last ran on**, the model the newest agent reply really ran
on, and under that the context size of the newest agent reply (for example
`37,074 tokens`). **Last ran on** shows `—` when that reply reported no model
or there is no reply, and the context row shows `—` when the newest reply
carries no count; neither falls back to an older reply's figure. The exact
context count is also the hover text of the count beside an agent reply's
header, and there it names the real model too (`37,074 tokens of context ·
anthropic/claude-opus-5`), because a phone cannot hover and the Details row is
its path to it.

## Questions

The daemon asks the agent to write each question for you as a callout, so
that a question stands apart from the rest of the reply:

```markdown
> [!QUESTION] Which database should the service use?
> - **PostgreSQL (recommended)**: already used by the other services.
> - **SQLite**: no server to run.
```

A plain list means one answer is expected, and the agent marks the option it
recommends with `(recommended)` and puts it first. A list of `- [ ]` items means
several answers may be chosen; a list that mixes the two forms is read the same
way. A callout with no list is an open question.

The ticket page shows each callout as a card: the question, then one row per
option, with round markers when one answer is expected and square markers when
several may be chosen. A section of the reply that holds a card starts open. A
callout that does not have this exact shape (for example a numbered list of
options) stays an ordinary quote, with all of its text.

An agent reply with headings is split into collapsible sections. A section's
header shows its title and word count; when the section holds questions it also
says how many, so you can spot them without opening it. A section that opens
with a paragraph shows the first two lines of that paragraph under the title,
clipped by the browser, so nothing is cut out of the reply. A section that
opens with a table, code block, list or quote shows no preview, because its
first line would not read as a sentence.

The marker becomes a small "recommended" tag on that option and is removed from
the option's text, so it is never part of your answer. Nothing is selected until
you choose it, so an untouched question is not sent. A tap on a listed option of
a one-answer question chooses it and moves on to the next question of its panel;
a tap on the option that already answers clears the answer and stays on the
question. A tap on a chosen **Other** with text clears that answer too and keeps
the text, and a tap on it again chooses it. The tag stays on the recommended
option whatever you choose.

When the newest reply has cards and no human message follows it, the cards are
live. Tap an option to choose it; in a choose-many card a tap toggles it. The
pencil beside an option selects it and replaces the whole option, bold label
and the explanation after it, with a text field holding that text, so you can
answer in your own words; clearing the field brings the agent's option back.
A chosen option you did not edit is sent as its whole text too. The last row of a card with options is **Other**,
for an answer that is not on the list, and a free-text card is just its text
field. The count next to Send says how many questions you have answered;
unanswered questions never block Send.

Cards that sit one after another with nothing between them share a tabbed
panel: a numbered strip above them, with one question shown at a time. Each tab
carries a check mark once its question has an answer. Every card but the last
in a panel also has a **Next** button under its options, which moves to the next
question without answering the current one. A panel opens on its first
question without an answer, or on its first question when every one has an
answer. A single card has no strip.

When a reply's cards fall into two or more groups, a short list of its
questions sits at the end of the reply, next to the composer, so you do not
have to scroll back up to find the questions again. Each item is a link to its
card, so the list works with no script; on the newest reply an item also gets
a check mark once its question has an answer, matching the marks on the card
tabs. Tapping an item switches the card's panel to that question, then the
page scrolls to it. Older replies keep the links without the marks.

On a device with a mouse or trackpad each option's marker shows its number.
With no field focused, the number keys choose options on the visible card of
the current group (1 to 9, then 0 for the tenth). On a choose-one card a pick
that answers the question moves to the next tab; a pick on the option that
already answers clears it and stays. The last tab stays where it is.
The number after the last option opens the **Other** field. ArrowLeft and
ArrowRight change tabs. A digit on a free-text card, or one past the last
option, starts a reply in the box as before. The keys
act on the group you last clicked or typed in; before that, on the first visible
group with an unanswered question, or the first visible group when every
question is answered.

Your answers are saved as you change them, beside the reply text, so a reload
or another browser shows the same choices. A question you leave unanswered
stays unanswered, and clearing an answer keeps it cleared. Answers belong to
that agent reply and are ignored once a newer reply arrives or a human message
follows it.
Send posts one comment: each answered question as a quote, then its answers,
then any [reply notes](#reply-notes), then whatever you wrote in the reply box. The box may be empty when at least one
question is answered. Sending clears both the answers and the reply text, and
the cards become static again until the agent replies.

The request is one fixed sentence at the end of every message the daemon sends
to the agent. It is not configurable, and it is sent only by the web UI
backend. An agent can still ignore it; the reply is then ordinary prose, as
before.

## Reply notes

You can comment on a passage of an agent reply. Select text in the reply and a
**Comment** button appears below the selection, where the phone's own selection
menu does not cover it. Tap it and an editor opens under the paragraph that
holds the end of the selection, with one clipped line of the passage above a
note field. **Add note**, or Ctrl+Enter (Cmd+Enter on a Mac), turns it into a
card in the same place, and Escape cancels. The card shows that
line of the passage and the note; tap the card to edit it, or the x to delete
it. The passage stays highlighted while its note exists. A selection counts
only inside a reply's own text: you cannot note a human message, a daemon
notice, a section preview, a question card or the composer, and dragging across
one of those quotes only the reply text it crosses; a drag that passes through
a closed section's body is ignored.

Notes are saved with the reply draft on the server, so a reload or another
device sees them. They may sit on any reply and survive a newer one. When the
page loads, and whenever a poll brings new replies, it finds each passage again
in the rendered reply; when the same words appear more than once it restores
the occurrence you selected, a closed section that holds a note opens, and a
passage it cannot find leaves the card at the end of that reply. Browsers
without the CSS Custom Highlight API show the cards and skip the highlight.

While you have notes, a line above the composer says how many will be sent.
Send works with only notes and no text, and it includes a note you were still
editing. It posts one comment: your question answers first, then each note in
reading order as its passage quoted line by line followed by the note, then the
text you typed. Sending clears the notes with the draft. A tab that had notes
open when another tab sent them drops its copy when the poll shows that Send,
so notes a Send carried never come back. If a Send's response is lost and you
retry, the notes clear even when the retry turns out to be a duplicate, because
the first attempt may have sent them; a note edited since is lost.

## Projects

The editor's Project field shows the current project on a button. Clicking or
tapping it opens a picker over the projects you have stored, managed from the
**Projects** page (`/projects`, also linked from the editor). The picker starts
in its filter field: type to narrow the list by name or URL, move with the
arrow keys and press Enter, or tap a row. With a keyboard, `Ctrl+K` (or `Cmd+K`
on a Mac) opens the same picker from anywhere in the editor, and choosing a
project puts the caret back where you were writing. On a phone the picker
fills the screen, with the filter at the top and a Cancel button, because the
keyboard would otherwise sit over a bottom sheet and cover the first matches.
Each entry has a name and a repo URL; the ticket references the project by
its id, and the name is only what the field shows. On a new ticket the field
starts at the project of the most recent ticket that is still in the active
list, or at the first entry. Without JavaScript the field is a plain dropdown
of the same list.

To add one while writing a ticket, choose **Add a project…** and type the repo
URL (and optionally a name). Saving or autosaving the Draft only keeps that
URL as a pending project, so the list is never filled with partial URLs typed
along the way; Start resolves it to a managed project, using an existing
active project with the same repository, restoring an archived one, or
creating a new active project. On reload the Draft shows the pending URL in the
inline fields; a Draft whose project is archived shows it as an extra option.
The list lives in the workspace database, so the sandbox's workspace masking
keeps it out of the agent's reach.

Removing an entry from `/projects` archives it: tickets that use it keep
working, its secrets stay editable, and it disappears from the active list.
Archived projects are listed at the bottom of `/projects` with a **Restore**
button. Adding an archived project's repo URL again on `/projects`, or adding
it in the editor, restores that project instead of creating a duplicate.

Each project's URL is editable on `/projects` (archived projects included).
Saving a new URL moves the project's secrets file to the new path, refuses a
URL whose canonical repository matches another project, and refuses when a
secrets file already exists at the target. Existing checkouts keep their old
remote; only new clones use the new URL. Tickets follow the change
automatically because they reference the project by id.

**No project** is the Project field's first option, in both the select and the
picker, and the picker always shows it at the top whatever the filter. In the
picker the URL line appears under repository rows only. Picking No project
works like picking a project: choosing a project afterwards switches back, and
with JavaScript the new-project fields stay hidden while it is selected
(without JavaScript they stay visible, so a typed URL can override the
select). A No project ticket runs in its own empty working directory instead
of cloning a repository: there is no Git checkout, project config,
`.symphony` script,
project secrets or QA, and the working directory keeps its files between turns
and restarts. Choose it for a task that needs a sandbox and a coding agent but
no repository. A ticket cannot have both a project and No project, and the
choice cannot be changed after Start. The agent API takes the same choice as
`"no_project": true`.

With several projects, a filter box above the saved list narrows it as you
type: each project's name and URL are matched case-insensitively, the count
reads how many of the projects are shown, and Escape clears the field. Filtering
is done in the browser and is not remembered.

### Project secrets

Each project on `/projects`, archived ones included, has a **Secrets** link
showing how many secrets it holds (`Secrets · 3`, or plain `Secrets` when it
holds none). It opens the project's secrets page, which edits the project's
[secrets file](configuration.md#secrets): the file that setup, serve and the
agent load from `$SYMPHONY_SECRETS_FILE`. Changing a project's URL on
`/projects` moves this file to the new URL's path; a project whose URL has no
remote host has no secrets file.

The page lists the names the file defines and nothing more. Values are
write-only: the page never shows a stored value, and it does not fill one back
in after a refused save. To change a value, save the same name again. The name
may use letters, digits and underscores and may not start with a digit; a value
is one line. A name the page refuses is kept in the form and marked.

The page edits the file line by line. A line such as `NAME=value` or
`export NAME=value` defines `NAME`; a save replaces the first such line and
removes any later ones, or adds a new line at the end, and every other line
(comments, entries you wrote by hand) is left as it was. Removing the last
entry that is not a comment or a blank line deletes the file.

A save takes effect on the next sandbox launch, with no restart. As with a
file edited by hand, the agent can read the values in its sandbox, so use
development credentials only. A project whose repo URL has no remote host (a
local path) has no secrets file, and its page says so. The same applies when
the place the file would be in is taken by something that is not a regular
file.

## Settings

The Settings link (shortcut `g s`) is in the rail on a wide screen and behind
the header's gear on a phone. The ticket page and editor hide their headers and
docks on a phone, so they reach settings by going back to a list first. The
page edits `config.yaml` from the browser; it is the only page that changes the
daemon's own configuration, and only the built-in backend has it.

It edits a fixed set of keys:

- `agent`, `poll_interval_seconds`, `turn_timeout_seconds`,
  `turn_idle_timeout_seconds` and `auto_branch`;
- `webui.password`, `webui.api_token` and `webui.public_url`;
- `webui.anthropic_api_key`, `webui.anthropic_base_url`,
  `webui.soniox_api_key`, `webui.soniox_region`, `webui.tts_voice` and
  `webui.tts_speed`;
- the aliases under `models:` (see [Models](#models)).

Everything else stays in the file. In particular `webui.port` and `webui.host`
are not on the page: a wrong port would remove the page you would fix it with.

Each field shows the file's value, or the daemon's default when the key is
missing. A value is shown the way the daemon reads it at startup, which can
differ from the file's spelling: `auto_branch: yes` shows as an enabled
checkbox, and editing another field does not rewrite it. A save rewrites only
the fields you changed, so comments, quoting and every line you did not touch
come back exactly as they were; the page is safe to use on a file you also
maintain by hand. A new text value that the YAML parser would otherwise read as
a number, boolean or null (a password of `0123`, `yes` or `null`) is written
quoted, so it is read back as the string you typed.

A value the file holds as `${VAR}` is read-only. The page shows which
environment variable it names instead of an input, and anything submitted for
it is ignored, because the daemon expands the reference from its own
environment at startup. Change that value by editing the file. The same applies
to a `models:` id that is a reference: the row cannot be edited, and removing
it in the browser does not delete it from the file. Other model rows are
changed one at a time, so their comments and quoting survive.

Secrets — the password, both API keys and the API token — are password inputs,
with a **Show** button that reveals the one you are editing. The rendered page
is marked `no-store`, so the browser does not keep those values in its disk
cache.

Saving checks the whole file with the same rules the daemon uses at startup,
plus that the selected `agent` binary is on the sandbox `PATH`. The checks run
even when the save changed nothing. A failed check writes nothing: the page
lists the problems and keeps what you typed. Refusals include a zero or
negative timeout, a required value whose `${VAR}` is empty because the variable
is unset, and an `agent` that is not installed where the sandbox would find it.
If `config.yaml` changed since the page was loaded (another tab, or an edit in
a terminal), the save is refused instead of overwriting that change; reload the
page and try again. The page also refuses to save when `config.yaml` is a
symbolic link or not a regular file, so it never writes through a link to a
file it did not show; edit the real file directly instead.

A successful save copies the replaced text to `config.yaml.previous` and then
replaces `config.yaml`; both files are mode 0600 and each is written to a
temporary file and moved into place. It then asks the daemon to restart and
shows **Restart pending** until it does. The restart waits for running turns to
finish, because re-executing the daemon kills them, so a busy workspace can
take a while. If the installed code itself changed since the daemon started (a
`git pull`), the new code is checked before the restart; a checkout that cannot
load its configuration keeps the old process running and leaves the restart
pending. The new values, including a new password, apply only after the
restart, and the restart is requested even when the save changed nothing.

A new password takes effect at that point: the browser's saved credentials no
longer match, it asks again, and the old password stops working. If you typo
the new one, you cannot get back into the page. The API keys are not checked
when saved; a wrong one is stored, the daemon restarts, and only the features
that use it (titles and summaries, dictation, speech, the agent API) fail.

If you cannot reach the page at all — a mistyped password, or a daemon that
exits at startup after a hand edit — fix it over SSH. `config.yaml.previous`
holds the text the last save replaced, so copying it back undoes that save. A
line you edited by hand has no such copy, so correct it directly; a
`webui.port` that the daemon rejects or that another process already holds is
one example, since the port is not on the page.

The page uses the same Basic auth as the rest of the UI, its POST is
same-origin checked, and it is not part of `/api/v1`.

## Models

The editor's Model dropdown lists the aliases under the top-level `models:`
map. Add, change or remove them on the [Settings page](#settings). What you
pick is stored on the ticket and presented to the orchestrator
as a `Model: <alias>` label, so the usual model resolution applies (see
[Model override](configuration.md#model-override)). Choosing "Default" uses the agent's own
default. A harness session keeps the model of the last override, so the daemon
learns the agent's own default from a successful new ticket that ran on
Default and sends that value explicitly when a previously overridden ticket
returns to Default; the rules and their limits are under [Model
override](configuration.md#model-override). The reply composer offers the same
dropdown on a started ticket, so the model can be changed with a Send or a
Retry; see [Reply composer](#reply-composer). The stored model only affects
turns that start after the change.

## Attachments

The editor and the reply box accept any file type, up to 50 MB each. PNG,
JPEG, GIF and WebP files are passed to the agent as image input. Every other
file is downloaded into the ticket's `attachments/` directory, which the
sandbox sees at `/tmp/symphony-attachments`, and the agent opens it with its
own tools. The daemon's existing per-message total of 50 MB applies: uploads
beyond it are skipped and the daemon posts a "skipped attachments" comment
naming them.

Only the allowlisted image, audio and video types are ever served inline.
Every other upload downloads as an attachment; an HTML or SVG file served
inline from the UI's origin would run with your credentials. Audio and video
responses honour a single byte range, so a player can seek without downloading
the whole file first.

An audio file shows as a player rather than a download chip, both under a
thread entry and inside a message: a Markdown link or image pointing at one of
the ticket's `/files/` audio uploads renders the same player, labelled with the
link text, the image's alt text or, failing both, the file name. Every player
carries a Download link that saves the file instead of opening it. The page's
security policy allows media from the UI's own origin only (`media-src
'self'`), so a player cannot load audio or video from somewhere else.

A video file (`.mp4`, `.m4v`, `.webm`, `.mov` or `.ogv`) shows the same way: an
inline `<video>` player rather than a download chip under a thread entry, and a
Markdown link or image to one of the ticket's `/files/` video uploads renders
the same player inside a message. It fills the content width with its height
capped at about 60% of the viewport, and carries the same Download link.

Text documents open as a page instead of downloading: Markdown, diffs and
plain text or code (`.md`, `.markdown`, `.diff`, `.patch`, `.txt`, `.log`,
`.py`, `.js`, `.json`, `.yaml`, `.yml`, `.toml`, `.csv`). Markdown is rendered
like a reply, with raw HTML left out; a diff has its added, removed and hunk
lines coloured; everything else is shown as plain text. Every such page has a
Raw link, which shows the file's exact text in the browser, and a Download
link, which saves it. Copy puts the document on the clipboard; from a
Markdown page a paste into an editor that reads formatting keeps the headings
and tables, and Copy raw copies the Markdown source. A file larger than about
2 MB, or a diff longer than 20,000 lines, is not shown on the page; use Raw or
Download for it.

A `.glb` or `.stl` file opens as an interactive 3D model instead: orbit and
zoom it with the mouse or a finger, and the viewer frames it when it loads.
Binary and ASCII STL files are shown too, with the vertices read as
millimetres and the model rotated upright (STL is Z-up, the viewer is Y-up),
drawn in a light neutral grey. A CAD-style grid floor is drawn under the model
in its real units: a fine line every cell, a heavier one every fifth cell,
fading out at the edges with no hard border. The file line names the cell size
(for example `Grid 1 cm`), so you can judge the model's scale. The viewer draws
no ground shadow of its own; shadows baked into the uploaded model still show.
The model is drawn by Google's `model-viewer` web component, loaded from
jsDelivr, so the page needs internet access; that one page's security policy
allows the CDN and the blob URLs the component uses for a model's embedded
textures, and no other page's policy changes. Draco- and KTX2-compressed models
do not load, because their decoders come from another host the policy does not
allow. An STL is converted in the browser, so its Download link still saves the
original file. A model page has only a Download link: there is no text to copy
and no raw view.

Long lines in a diff or a text file wrap by default. The Wrap button next to Copy
turns wrapping off, so that each line stays on its own row and the file's panel
scrolls sideways; the choice is remembered on your device for every such file. On
a wide screen a diff or a text file uses the whole width beside the rail, while a
Markdown document keeps the narrower reading column. File types the viewer does
not show, HTML and SVG included, still download.

The agent can attach files to its own reply. Every turn is told to save them
in the ticket's `tmp/symphony-outbox/` directory (the sandbox sees it at
`/tmp/symphony-outbox/`), creating it if it is missing, and to link to each
with its full path. When the final reply is posted, the daemon copies up to 20
of those files into the ticket and rewrites the links to `/files/`, so an
image shows inline and is not repeated as a chip. Only top-level, ordinary
files of at most 50 MB are taken; a directory, a symbolic link, a hard link or
a larger file is skipped and the reply gets one line saying why, as does a
link to a file the agent never wrote. When more than 20 files are waiting, the
reply says how many were left for the next one. Files left by a failed turn
stay in the outbox and are picked up by the next final reply.

## Titles and summaries

With `webui.anthropic_api_key` set, the editor hides the Title field. Start
stores an empty title and asks the Anthropic Messages API for one in the
background, using a model id fixed in `symphony_linear/anthropic.py`. Until
it arrives, and if the request fails, the first line of the ticket text is
shown as the title. Nothing is retried and no error is shown; the fallback just
stays.

Without the key, the editor shows the Title field and Start refuses an empty
one.

The `/api/v1` agent API follows the same rule. With the key set, it ignores a
`title` sent on create or edit, so a client can always send one without
knowing whether automatic titles are on.

The same key also turns on one-line summaries of agent replies. When the
daemon posts a reply, a background request asks for a single line saying what
the agent did and what it needs from you next, and that line appears under the
title on the ticket's row in the Needs Input list. It is absent while the
request runs, if it fails, and on any other list. The ticket page uses the same
line as the reply's label in the conversation outline (see
[Reading a ticket](#reading-a-ticket)). As with titles, nothing is retried, no error is
shown, and neither the prompt nor the model is configurable.

A second background request writes the spoken version of each new reply (see
[Speech](#speech)) and stores it with the reply. It runs with only the
Anthropic key set, and so adds one paid request per agent reply.

`webui.anthropic_base_url` points these requests at an Anthropic-compatible
gateway or proxy instead of `https://api.anthropic.com`. It takes the same
form as the SDK's `ANTHROPIC_BASE_URL`: everything before `/v1`, since
`/v1/messages` is always appended. The gateway must accept the `x-api-key`
header and the fixed model id. The key is still the on/off switch; setting
only the base URL does nothing.

## Dictation

With `webui.soniox_api_key` set, the ticket reply box and the editor's ticket
text box get a microphone button. It records from the microphone and streams
the audio to [Soniox](https://soniox.com)'s real-time Speech-to-Text API,
inserting the recognised words at the cursor as they arrive. Click it again to
stop: the last confirmed words stay in the box and the button returns to its
idle state. Tapping the text box or typing in it while recording also stops it
the same way. The box becomes editable once Soniox has
returned the final words, usually a second or two later.

The reply box also stops recording by itself when the speech pauses: ten
seconds after recording starts if nothing has been recognised yet, and three
seconds after the recognised text last changed. The final words stay in the box
and nothing is sent. The editor's ticket-text box keeps recording until you
click the button.

Recording beeps as well. One short tone sounds when the microphone is ready,
and another when the reply box stops by itself after the pause. A manual stop,
a Send or a Start stays quiet, because you asked for it. The tones are small
local audio files and the first tap on the page unlocks them; a browser that
blocks them still records normally.

The long-lived key stays on the daemon. Each recording first asks
`POST /api/soniox-key` for a single-use temporary key that has 60 seconds in
which to open the connection; the answer also names the WebSocket URL. The
browser then opens that WebSocket directly to Soniox; audio is not proxied
through Symphony. The route uses the same Basic auth and same-origin check as
every other page and is not registered at all without the key, and the
Content-Security-Policy allows the Soniox WebSocket origin only when dictation
is configured. The key needs the **Temporary API keys** permission and the
real-time speech-to-text permission.

Both dictation and speech follow `webui.soniox_region`: `us` (the default),
`eu`, `jp` or `in`. The region decides all three Soniox hosts — the one that
mints temporary keys, the dictation WebSocket and the text-to-speech API — and
nothing else changes. A Soniox key belongs to one project region and works
only there; a key from another region is refused, and Soniox's message says
"Incorrect API key provided". The WebSocket URL in the temporary-key answer is
the region's, so the page holds no host of its own.

The button stays hidden when dictation is not configured, when the page is not
on HTTPS (or localhost), when the browser has no microphone API, or when it
cannot record a format Soniox accepts. Dictation needs JavaScript; without it
both text boxes work as before.

## Speech

With both `webui.anthropic_api_key` and `webui.soniox_api_key` set, every agent
reply on the ticket page gets a speaker button beside its copy button. Click it
to hear the reply, and click it again to stop. Only one reply plays at a time:
starting another stops the first, and the button shows a stop square while it
plays. While the audio is being made the icon is dimmed, and it also pulses
unless your device asks for reduced motion. A click on the same button while
the audio is still being made or the stream is starting cancels that attempt
and returns the button to idle; a click on another reply's button cancels the
first and starts the second. A failure replaces the speaker with a red warning
triangle and puts the reason in the button's tooltip and screen-reader label;
the next click tries again. If the browser refuses the streamed audio, or the
audio has not started after eight seconds, the page downloads the whole clip
and plays that instead. The button appears on agent replies only, never
on your own comments, the ticket text or a notice.

You hear a summary, not the full text. The daemon asks the Anthropic
Messages API for a spoken version of the reply, written for a listener who
cannot see the screen: what the agent did, the context needed to decide, and
every question with its options. That version is stored with the reply. It is
written when the reply is posted; a reply that has none, such as an older one,
gets it on the first click. It asks for at most about 250 words, which was
97 seconds of speech with the default voice in a test. It then asks Soniox's
text-to-speech API, on the hosts of `webui.soniox_region`, for the audio in one
request. Soniox generates at about 1.2 times real time, with the first bytes in
under a second, so the page plays the audio as it arrives: sound starts a few
seconds after the click and continues while the rest downloads. Soniox
documents a two-minute cut on one request, but it was not observed: a 362 word
script returned 144 seconds. Keeping the summary to about 250 words stays well
inside that, and a longer script is not split.

`webui.tts_voice` selects the voice (default `Adrian`), either a built-in
Soniox voice name or the ID of a cloned voice; `webui.tts_speed` selects the
speed (default `1.15`). A zero, negative or non-finite speed fails at startup,
while a positive speed outside Soniox's 0.7-1.3 range is sent to Soniox and
refused there, with its message shown on the button. Both values are
read when the daemon starts, so a change takes effect after a restart, which
also clears the in-memory audio cache. Stored spoken versions survive it.

The first click on a reply therefore costs one Soniox call, plus one Haiku call
if no spoken version is stored yet; clicking the same reply again returns the audio already in memory.
Stopping the sound closes the stream but does not stop the generation: Soniox
finishes the clip in the background, so a later listen starts at once. Audio is
never written to disk and is kept only in memory, the newest 50 replies, until
the daemon restarts. Both keys stay on the daemon.

The Soniox key needs the **text-to-speech** permission as well as the dictation
permissions. Without it Soniox refuses the request and the button shows
Soniox's message, which says that the key does not have the permission. A
change to the key's permissions takes effect on the next click. Speech needs
JavaScript; without it the button does nothing.

Voice mode builds on the same two clips and the same dictation session to answer
from a phone: it reads each unread Needs Input reply, listens, and sends on a
tap. It is on its own page, [Voice mode](voice-mode.md).

## Notifications

Web Push is always on for the web UI backend and needs no configuration. The
header's bell subscribes the current browser; it needs HTTPS (or localhost),
because push subscriptions only work in a secure context. Once subscribed, the
daemon sends one browser notification each time a ticket actually changes to
Needs Input on its own initiative: when a turn ends, when a turn fails, when a
cleanup is refused because the workspace has uncommitted changes, and when a QA
serve dies. Only those daemon-driven transitions notify: moving a ticket to
Needs Input yourself with the web UI's Stop or Needs Input action sends nothing,
and neither does a transition that changes nothing (a ticket already in Needs
Input). The notification is suppressed only while that ticket's page is being
watched: the tab is visible, the window has focus, and you interacted with it in
the last 10 minutes. It is never suppressed by looking at another page.

```yaml
webui:
  # ... the rest of the webui block
  public_url: https://symphony.example.com   # optional
```

`public_url` is sent as the contact (`sub`) claim of the notification's VAPID
token. It does not change where a click goes: the notification opens the ticket
page relative to wherever this UI is served. Tapping the notification focuses an
already-open tab at that ticket's page when there is one, and otherwise opens a
new tab.

The notification's body is only the ticket's identifier and title (for example
`SYM-4: Fix the frobnicator`); it never contains comment or reply text.
Delivery is best-effort: a failure is one WARNING in the daemon log, and never
affects the turn. The icon is the copy of `static/icon.png` in the public
Symphony GitHub repository, because a notification's icon is fetched without
the page's Basic credentials.

## Metrics

The daemon records Prometheus metrics and serves them at `GET /metrics` on the
web UI port. There is nothing to configure: the endpoint is part of the web UI,
so it uses the same Basic auth as every page. A scraper sends any username (it
is ignored, like the browser's) and the `webui.password`:

```yaml
scrape_configs:
  - job_name: symphony
    scheme: https
    metrics_path: /metrics
    static_configs:
      - targets: ["symphony.example.com"]
    basic_auth:
      username: symphony
      password: <webui.password>
```

The names are `symphony_turns_total` (per agent, kind and outcome),
`symphony_turn_duration_seconds`, `symphony_tickets` (one series per internal
ticket status), `symphony_active_tasks`, `symphony_qa_serve_active`,
`symphony_tick_duration_seconds` and `symphony_last_tick_timestamp_seconds`.
The state gauges are sampled once per poll tick, so they can lag by up to
`poll_interval_seconds`. There are no per-ticket labels. Counters live in
memory and start at zero after a daemon restart. The Linear and GitHub
backends record the same metrics, but they have no web UI server, so nothing
serves them.

## Agent API

An external agent can drive the built-in tracker over HTTP instead of using
the browser. Set `webui.api_token` and point it at `<public_url>/api/v1` (or
`http://127.0.0.1:<port>/api/v1`):

```yaml
webui:
  # ... the rest of the webui block
  api_token: ${SYMPHONY_WEBUI_API_TOKEN}
```

```bash
curl -s "https://symphony.example.com/api/v1" \
  -H "Authorization: Bearer $SYMPHONY_WEBUI_API_TOKEN"
```

The [Symphony Capture](https://chromewebstore.google.com/detail/kblloeoafhcchlcfnmelfemfbdlhngmi)
Chrome extension is one such client: it files a screenshot of the current page
as a ticket through this API, using the same token.

`GET /api/v1` returns the whole guide as Markdown: what the states mean, every
endpoint with a `curl` example and a sample response, and the polling loop for
creating a ticket, waiting for the agent's reply and answering it. That one
request needs no token, so an agent can read the guide before it has the key;
every other `/api/v1` path requires it, except a one-time upload URL, whose
path token is its own credential. Speech and dictation have a second guide,
`GET /api/v1/voice`, with the same rule: the exact `/api/v1` path is the only
anonymous guide.

The same API is also served over the Model Context Protocol at
`<public_url>/api/v1/mcp`, for an MCP client instead of plain HTTP. Its tools
mirror the guide's endpoints one to one, take the same bearer token, and return
the same JSON and the same error and hint objects. Files have `upload_file`,
which mints a one-time upload URL and a command to run, and `delete_file`;
speech and dictation stay on their HTTP paths. The Settings page shows the API
token, the guide's address and this MCP address. The token lives in
`config.yaml`, which the sandbox masks from coding agents; Basic credentials
are not accepted on `/api/v1`, and the bearer token is not accepted anywhere
else. Leaving `api_token` unset disables the API: the whole namespace answers
`404`, the guides included. Anyone with the token can start coding agents on
any saved project, so treat it like the Basic password.

What an agent can do:

- **Tickets:** list them (filtered by `state`, `unread`, `updated_since` and
  `q`), read one with its comments, create one as a Draft or started straight
  away, edit, start or delete a Draft, stop it, send it to QA, mark it Done,
  park it, reopen it, and reply to the agent. Marking a ticket read is
  `POST /api/v1/tickets/{ticket_id}/seen`. A reply posted with an
  `idempotency_key` can be retried safely.
- **Speech and dictation:** make a clip of an agent reply, a ticket's title or
  a capped piece of text (`POST /api/v1/speech`), stream it from the address it
  answers, and mint a temporary Soniox key (`POST /api/v1/dictation-keys`) to
  record and transcribe an answer locally. The clips are shared with the
  browser's speaker button and voice mode, so nothing is generated twice. The
  speech routes answer `501` without both keys; the dictation route needs only
  `webui.soniox_api_key`.
- **Files:** upload one file per request to a Draft's description, delete a
  description file, and download any file registered on a ticket (including
  the files on its comments). A caller that should not put the bearer token in
  a shell command can mint a one-time upload URL instead
  (`POST /api/v1/tickets/{ticket_id}/upload-urls`) and run the command it
  returns. The files the agent sees are Markdown links
  appended to the description, so create the Draft, upload, then start it:
  `start: true` cannot carry files.
- **Projects:** list them at `/api/v1/projects`, add, rename (the name only,
  never the repo URL) and remove. `/api/v1/repos` is an older alias that still
  works, but it goes away at the end of January 2027, like the `repo` ticket
  field alias, after which only `projects` and `repo_url` remain.
- **Models:** list the aliases configured under `models:`.

The API is built to be used by an agent that has read nothing but the guide:

- Every ticket carries an `allowed_actions` list, so the caller never needs to
  know the state machine. `start` only appears when Start would succeed.
- Every error is `{"error": "...", "hint": "..."}`, and the hint says what to
  do next, for example to wait until the ticket is in Needs Input before
  replying.
- Every agent comment has a `kind` taken from its footer (`final`, `error`,
  `workspace` and so on). The guide tells the caller to wait for a
  turn-ending comment newer than the last one it saw, rather than trusting the
  latest comment: when a turn fails, the ticket moves to Needs Input before the
  error comment is posted.
- A reply sent over the API leaves your unsent browser composer text and its
  pending attachments alone.

Known limits:

- There is no pagination: a list returns every ticket and a ticket returns all
  of its comments.
- An upload is capped at 50 MB per file, and `start: true` cannot carry files:
  create a Draft, upload, then start it.
- Speech clips live in memory only: they are lost on a restart and evicted
  after the newest 50, and without the speech keys the speech routes answer
  `501`.

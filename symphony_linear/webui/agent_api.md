# Symphony agent API

Symphony is a daemon that runs a coding agent against a ticket: you describe a
task and a repository, or choose No project for a ticket with no repository,
Symphony runs the agent in a sandbox, posts the agent's reply as a comment, and
waits. You drive it by creating tickets, polling for the agent's reply and
answering it. This API is the machine-facing interface to Symphony's built-in
tracker; it is not the browser UI's `/api/*` endpoints and it does not touch
Linear or GitHub.

All examples use `BASE` for the web UI's base URL (`http://127.0.0.1:8080` or
your `public_url`) and `$SYMPHONY_TOKEN` for the token below. Every response is
JSON except this guide and the voice guide (`GET /api/v1/voice`), which are
Markdown, a successful file download or speech clip, which are the file's own
bytes and an audio stream, and the empty CORS preflight answer (see CORS below).
A download or clip *error* is still the JSON error object, so a caller can tell
a refusal from a file whose bytes happen to look like JSON.

## Authentication

Set `webui.api_token` in `config.yaml` (it supports `${VAR}` expansion) and
send it on every request:

```
Authorization: Bearer $SYMPHONY_TOKEN
```

Two routes need no bearer token. The first is this guide: `GET /api/v1` (and
`HEAD`), so you can read the API's shape before anyone gives you the key. The
second is `POST /api/v1/uploads/{token}`, a one-time upload URL minted by an
authenticated call: the token in its path is the credential, and it exists so a
shell command can send a file without the API token appearing in it (see
`upload_file` and the upload routes below). A browser's `OPTIONS` preflight
also needs no token (see CORS below). Every other request under `/api/v1`
needs the bearer token.

HTTP Basic credentials are not accepted on `/api/v1`, and the bearer token is
not accepted anywhere else in the web UI. If `webui.api_token` is unset the
whole namespace answers `404`, this guide included. A missing or wrong token on
any other `/api/v1` path answers `401` with the usual error object; an unknown,
expired or already used upload token answers `404`.

POST and PATCH always need a `Content-Length`-framed body, even when there is
nothing to pass: use `-d '{}'`. Chunked transfer encoding is not supported.

## CORS

When `webui.api_token` is set, every `/api/v1` response carries
`Access-Control-Allow-Origin: *`, so a page on another origin can call the API
from the browser. An `OPTIONS` preflight to any path under `/api/v1` gets a
`204` with no body and needs no token. It sends `Access-Control-Allow-Methods`,
`Access-Control-Allow-Headers` and `Access-Control-Max-Age: 86400`. The answer is
the same for every path, and the real request still gets the JSON `404` or
`405`. The wildcard is safe because the namespace accepts only credentials a
caller states explicitly — the bearer token, or a one-time upload URL whose
path token was minted with it — and never Basic credentials or cookies, which a
browser attaches by itself, so another origin has no ambient credential to
borrow.

If a forward-auth proxy sits in front of the web UI, let unauthenticated
`OPTIONS` requests under `/api/v1` through to Symphony. A preflight never
carries `Authorization`, so otherwise the proxy answers it and the browser
never sends the real request. The proxy must also let an unauthenticated
`POST /api/v1/uploads/{token}` through: the one-time URL carries no
`Authorization` header either, and a login page answered instead attaches
nothing.

## Errors

Every failure is an object with two strings:

```json
{
  "error": "Ticket SYM-7 cannot take a comment while it is in In Progress.",
  "hint": "Comments are accepted in Needs Input and QA only; the agent is likely still working. Poll GET /api/v1/tickets/SYM-7 until state is \"Needs Input\" or \"QA\", then post the comment again."
}
```

The hint says what to do next. When a call fails, read the hint and follow it
rather than guessing. An unknown path anywhere under `/api/v1` answers `404`
with a hint pointing back at this guide.

## States

| State | Meaning for you |
|---|---|
| `Draft` | Created but not started. The agent never sees it. Fix its fields, start it, or delete it. |
| `In Progress` | The agent is working or queued. Do not post comments; stop it if you must. |
| `Needs Input` | The agent has replied and is waiting for you. Read the last agent comment, then reply or finish the ticket. |
| `QA` | A `.symphony/serve` script from the repository is running for manual review. Comments are accepted and resume the agent, which ends the serve. |
| `Parked` | Set aside, not finished: the daemon has stopped working on it. Reopen it like a Done ticket when you want to continue. |
| `Done` | Finished and archived. Reopen it if more work is needed. |

`allowed_actions` on every ticket tells you exactly what is possible now, so
you never need to encode this table yourself. It includes `start` only while
the Draft passes the same validation Start would apply (a description, a
project or No project, and a title unless automatic titles are configured).
`qa` is absent for a No project ticket. The names mean:

| `allowed_actions` entry | Call |
|---|---|
| `reply` | `POST /api/v1/tickets/{ticket_id}/comments` |
| `edit` | `PATCH /api/v1/tickets/{ticket_id}` |
| `upload` | `POST /api/v1/tickets/{ticket_id}/files?name=<original name>`, or `POST /api/v1/tickets/{ticket_id}/upload-urls` for a shell command |
| `start` | `POST /api/v1/tickets/{ticket_id}/start` |
| `delete` | `DELETE /api/v1/tickets/{ticket_id}` |
| `stop`, `needs_input`, `qa`, `done`, `park`, `reopen` | `POST /api/v1/tickets/{ticket_id}/actions` with `{"action": "<name>"}` |

## The ticket object

A summary, returned by the list endpoint:

```json
{
  "id": "SYM-7",
  "title": "Add --dry-run to the importer",
  "state": "Needs Input",
  "project_id": 3,
  "repo_url": "acme/widgets",
  "repo": "acme/widgets",
  "no_project": false,
  "model": "sonnet-4.5",
  "created_at": "2026-11-25T09:00:00+00:00",
  "updated_at": "2026-11-25T09:41:12.345678+00:00",
  "state_changed_at": "2026-11-25T09:41:12.345678+00:00",
  "unread": true,
  "allowed_actions": ["qa", "done", "park", "reply"]
}
```

`repo_url` is the ticket's project: a clone URL or an `owner/name` shorthand.
`project_id` is the id of the managed project it resolves to, or `null` for
No project and for a Draft whose new repository URL is still pending until
Start. `repo` is a deprecated alias: input may use either name, and every
ticket object returns both with the same value. Sending both with different
values answers `400`; the same rule applies to `repo_url` and `url` on project
writes. On a Draft edit, `null` or an empty string clears the repo URL.
`repo` goes away at the end of January 2027, after which only `repo_url`
remains.

`no_project` is `true` only when the ticket explicitly chose No project. Its
`repo_url` and `repo` are empty, it runs without Git, project config,
`.symphony` scripts, project secrets or QA, and its working directory keeps
files between turns. `no_project` cannot be combined with a repository. On a
Draft, switch modes by clearing one field and setting the other in the same
request, for example `{"no_project": true, "repo_url": ""}`. The choice cannot
change after Start. An empty `repo_url` with `no_project: false` is an
incomplete selection, not No project. `no_project` is a boolean, not nullable:
send `false` (not `null`) to clear it on a Draft edit.

`title` falls back to the first line of the description while an automatic
title is pending. `model` is the configured alias, or `null` for the agent's
default. Timestamps are ISO-8601 with a UTC offset; compare them as strings
only after parsing, and keep the largest `updated_at` you have seen.

The detail endpoint adds the description, the daemon's view of the agent, and
every comment:

```json
{
  "id": "SYM-7",
  "title": "Add --dry-run to the importer",
  "state": "Needs Input",
  "project_id": 3,
  "repo_url": "acme/widgets",
  "repo": "acme/widgets",
  "model": "sonnet-4.5",
  "created_at": "2026-11-25T09:00:00+00:00",
  "updated_at": "2026-11-25T09:41:12.345678+00:00",
  "state_changed_at": "2026-11-25T09:41:12.345678+00:00",
  "unread": true,
  "allowed_actions": ["qa", "done", "park", "reply"],
  "description": "Add a --dry-run flag to the importer and a test.",
  "files": [
    {
      "name": "3f9a2b1c4d5e6f70-spec.pdf",
      "original_name": "spec.pdf",
      "size": 48102,
      "image": false,
      "url": "/api/v1/tickets/SYM-7/files/3f9a2b1c4d5e6f70-spec.pdf"
    }
  ],
  "agent_status": "needs_input",
  "comments": [
    {
      "id": "c-0f4a9b8e6d2c4f0e9a1b3c5d7e9f1a2b",
      "author": "agent",
      "kind": "final",
      "body": "Added the flag and one test; all tests pass.\n\n> [!QUESTION] Which storage should the cache use?\n> - **Redis (recommended)**: survives a restart.\n> - In-memory\n\n*Symphony · final*",
      "summary": "I added the flag and a test; pick the cache storage",
      "spoken_summary": "I added the dry run flag and one test, and all tests pass. Question one: which storage should the cache use? Redis, which I recommend because it survives a restart, or in memory?",
      "questions": [
        {
          "kind": "choose-one",
          "question": "Which storage should the cache use?",
          "options": [
            {"label": "Redis", "detail": "survives a restart.", "recommended": true},
            {"label": "In-memory", "detail": "", "recommended": false}
          ]
        }
      ],
      "files": [],
      "unread": true,
      "created_at": "2026-11-25T09:41:12.345678+00:00"
    }
  ]
}
```

`agent_status` is the daemon's internal status (`bootstrapping`, `working`,
`needs_input`, `failed`) or `null` when the daemon is not tracking the ticket.
It is read-only: use the ticket `state` to decide what to do. Comments are
oldest first; `author` is `agent` for anything Symphony posted (the reply
includes the `*Symphony · ...*` footer in `body`) and `human` otherwise.
`kind` is the footer label, `null` for a human comment: `final` (possibly
`final · model: ...`), a `context: ... tokens` label (possibly with
` · model: ...`), `error`, `cleanup`, `qa`, `restart`, `workspace`,
`attachments` or `ignored`. The polling rules below use it to tell a
turn-ending comment from a notice.

`summary` is a one-line account of an agent reply and `spoken_summary` is its
listening script, the text the `reply` speech clip reads. Both are present on
every comment and are `null` on anything but an agent reply. When an agent
reply posts, the daemon generates both in the background, usually within
seconds. Reading a ticket never generates either summary.

On an agent reply, `null` means the request is still running, the request
failed, the reply is older than this feature, or no Anthropic key is
configured. A missing `summary` is never generated again. A missing
`spoken_summary` can be generated on demand with the endpoint below, except
without an Anthropic key.

To get a missing `spoken_summary`, call
`POST /api/v1/tickets/{ticket_id}/comments/{comment_id}/spoken-summary` (or the
`get_spoken_summary` MCP tool). It returns the stored script or generates and
stores one, sharing any background request already in flight, and needs only
the Anthropic key, not a speech clip. A client should use the `spoken_summary`
field when it is a string; otherwise, for an agent reply with a body, POST the
endpoint, and if that answers `501` or `502`, summarise the reply locally
instead. Notices, empty replies and other non-reply comments answer `404`.

`unread` is the browser's New badge. On a ticket it is `true` when an agent
reply or an `error` was posted after the ticket's seen marker; on a comment it
is `true` only for those comments. A notice such as `workspace` or `ignored`
never makes a ticket unread. A GET never changes the marker; mark the ticket
read with `POST /api/v1/tickets/{ticket_id}/seen` below.

`questions` is present on every comment. It is `[]` for a human comment, for a
notice and for an agent reply with no question cards. Otherwise it lists the
reply's question cards in order, each as:

```json
{
  "kind": "choose-many",
  "question": "Which should I remove?",
  "options": [
    {"label": "The retry loop", "detail": "it hides real failures.", "recommended": true},
    {"label": "The cron shim", "detail": "", "recommended": false}
  ]
}
```

`kind` is `choose-one` (pick one of `options`), `choose-many` (pick any) or
`free-text` (answer in your own words); a `free-text` question has
`options: []`. `question` and the option fields are visible plain text without
Markdown markup. `detail` is the text after a leading bold label, without the
separator (`**Redis**: survives a restart.` gives `"survives a restart."`), and
`""` when the option has no leading bold label. `recommended` is `true` for the
option the agent marked `(recommended)`; the marker is removed from `label`, so
a consumer answering with a label must send it without `(recommended)`. Only
well-formed `> [!QUESTION]` callouts are listed: a malformed one stays an
ordinary quote on the ticket page, and is absent here too.

`files` is present on the ticket and on every comment. On the ticket it lists
the files attached to the description; on a comment it lists the files attached
to that message. An agent reply's `body` usually links those files already
(with `![]` for images), so this array is the reliable way to find them. Each
entry is:

```json
{
  "name": "3f9a2b1c4d5e6f70-spec.pdf",
  "original_name": "spec.pdf",
  "size": 48102,
  "image": false,
  "url": "/api/v1/tickets/SYM-7/files/3f9a2b1c4d5e6f70-spec.pdf"
}
```

`name` is the stored name and is what the delete and download URLs take.
`original_name` is what the uploader called the file, for display.
`image` is `true` for the four types served inline (`.png`, `.jpg`, `.jpeg`,
`.gif`, `.webp`); every other type downloads as
`application/octet-stream` with `Content-Disposition: attachment`. `url` is the
bearer-authenticated download path for this API. A comment the API itself posts
has `files: []`, because the API cannot attach files to a comment.

### Answering questions

Answer with a normal POST comment; there is no separate structured answer
field. Agents are asked to write each question as a `> [!QUESTION]` callout
with its options as `> - a` for choose-one or `> - [ ] a` for choose-many, the
recommended option first and marked `(recommended)`. A free-text question has
no options and no list.

Use the layout the browser's Send builds, because it keeps each answer next to
its question:

```
> Which storage should the cache use?

Redis

> Which should I remove?

- The retry loop
- The cron shim

Anything else you need from me goes last.
```

That is, for each question you answer: a `> ` line holding the question text, a
blank line, then the answer, either as one line or as `- ` items when you pick
several. Put any free text after the answers. Leave out the questions you are
not answering.

When you copy a question or an option label into your answer, keep it plain
text and replace any `*` with `∗` (U+2217), the way the browser does: a
comment whose body contains `*Symphony · ` is treated as a bot comment and
ignored.

## Speech and dictation

Reading replies aloud and recording answers have their own guide:
`GET /api/v1/voice`. It documents `POST /api/v1/speech`,
`GET /api/v1/speech/{clip_id}` and `POST /api/v1/dictation-keys`, the audio
stream, the `501` you get when the keys are not configured, and the whole
listen-and-answer loop.

## MCP

`POST /api/v1/mcp` offers the same API over the Model Context Protocol. It uses
the Streamable HTTP transport in its JSON-only form: send one JSON-RPC message
per POST and read one JSON body back. The server keeps no session state, so
there is no session id to carry and no event stream to read. Send the same
`Authorization: Bearer $SYMPHONY_TOKEN` header as every other bearer route;
the CORS rules and the error object above apply unchanged.

The tools mirror the endpoints in this guide one to one. Each tool is one HTTP
method and path under `/api/v1`, its arguments are that call's body or query
parameters, and its result is the same JSON. A refused tool call answers with
`isError` set, and its text is the same `{"error": ..., "hint": ...}` object, so
read the hint as you would over HTTP. `get_guide` returns this document, so call
it first. Speech and dictation have no tools; use their HTTP paths for those.
`get_spoken_summary` wraps
`POST /api/v1/tickets/{ticket_id}/comments/{comment_id}/spoken-summary`.

`upload_file` is the one tool whose useful answer is a command rather than a
result: it mints a one-time upload URL, and you run the command it returns in
your shell with `<path>` replaced by the local path shell-quoted as one
argument (`--data-binary @'my spec.pdf'`), so the file never enters your
context. It worked only if `curl` prints the file JSON with `201 Created`;
anything else, a proxy's login page for example, means no file was attached.
`delete_file` removes a Draft's description file by its stored name.

Point an MCP client at `<BASE>/api/v1/mcp`.

## Endpoints

### `GET /api/v1`

Returns this guide as `text/markdown; charset=utf-8`.

```bash
curl -s "$BASE/api/v1" -H "Authorization: Bearer $SYMPHONY_TOKEN"
```

The response body is this document.

### `GET /api/v1/tickets`

List ticket summaries, newest `updated_at` first. All filters are optional.

- `state`: one of `Draft`, `In Progress`, `Needs Input`, `QA`, `Parked`, `Done`.
- `unread`: `true` or `false`. `true` keeps tickets with an agent reply or
  error after their seen marker, `false` keeps the rest; any other value is a
  `400`.
- `updated_since`: an ISO-8601 timestamp. Only tickets whose `updated_at` is
  strictly greater are returned, so poll with the largest `updated_at` you
  have already seen.
- `q`: search words. A ticket matches when every whitespace-separated word
  appears, case-insensitively, somewhere in its title, description, human
  comments or agent replies; the words may be spread across fields. There is
  no ranking or query syntax, and the order is still newest `updated_at`
  first. An empty or absent `q` means no search filter. Search covers Done and
  Parked tickets too, so combine it with `state` when you want a narrower
  result.

```bash
curl -sG "$BASE/api/v1/tickets" \
  --data-urlencode "state=Needs Input" \
  --data-urlencode "updated_since=2026-11-25T08:00:00+00:00" \
  --data-urlencode "q=importer dry-run" \
  -H "Authorization: Bearer $SYMPHONY_TOKEN"
```

```json
{
  "tickets": [
    {
      "id": "SYM-7",
      "title": "Add --dry-run to the importer",
      "state": "Needs Input",
      "project_id": 3,
      "repo_url": "acme/widgets",
      "repo": "acme/widgets",
      "model": "sonnet-4.5",
      "created_at": "2026-11-25T09:00:00+00:00",
      "updated_at": "2026-11-25T09:41:12.345678+00:00",
      "state_changed_at": "2026-11-25T09:41:12.345678+00:00",
      "unread": true,
      "allowed_actions": ["qa", "done", "park", "reply"]
    }
  ]
}
```

### `POST /api/v1/tickets`

Create a ticket. It is a Draft unless `start` is `true`.

```json
{
  "description": "Add a --dry-run flag to the importer and a test.",
  "repo_url": "acme/widgets",
  "title": "Add --dry-run to the importer",
  "model": "sonnet-4.5",
  "start": true
}
```

`description` is required. Always send `title`. When automatic titles are
configured, Symphony ignores it and writes one from the description when the
ticket starts. Otherwise Start requires it. You do not need to know which case
applies.
`model` is a configured alias; omit it for the agent's default. `repo_url` is
the ticket's project, a clone URL or an `owner/name` shorthand. Send
`"no_project": true` instead for a ticket with no repository. On a Draft,
`repo_url` is linked to an existing active project by its canonical repository
form; an unknown or archived URL stays pending on the Draft until Start.
`start` follows the editor's Start rules: description, a project or No project
and (when automatic titles are off) title are required, and the ticket enters
In Progress. Start resolves `repo_url` to a managed project: an active match
is linked, an archived match is restored, and an unknown URL creates an active
project. A projectless ticket touches nothing in the project list.

`start: true` cannot carry files. To attach them, create the ticket as a Draft
(omit `start`), upload each file with
`POST /api/v1/tickets/{ticket_id}/files`, then call
`POST /api/v1/tickets/{ticket_id}/start`. A started ticket refuses new files.

```bash
curl -s -X POST "$BASE/api/v1/tickets" \
  -H "Authorization: Bearer $SYMPHONY_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "description": "Add a --dry-run flag to the importer and a test.",
    "repo_url": "acme/widgets",
    "title": "Add --dry-run to the importer",
    "model": "sonnet-4.5",
    "start": true
  }'
```

`201 Created` returns the ticket detail. A started ticket looks like:

```json
{
  "id": "SYM-7",
  "title": "Add --dry-run to the importer",
  "state": "In Progress",
  "project_id": 3,
  "repo_url": "acme/widgets",
  "repo": "acme/widgets",
  "no_project": false,
  "model": "sonnet-4.5",
  "created_at": "2026-11-25T09:00:00+00:00",
  "updated_at": "2026-11-25T09:00:00+00:00",
  "state_changed_at": "2026-11-25T09:00:00+00:00",
  "unread": false,
  "allowed_actions": ["stop"],
  "description": "Add a --dry-run flag to the importer and a test.",
  "files": [],
  "agent_status": null,
  "comments": []
}
```

Without `"start": true`, the result has `"state": "Draft"` and
`"allowed_actions": ["edit", "upload", "start", "delete"]`. A Draft is invisible
to the agent until started.

### `GET /api/v1/tickets/{ticket_id}`

Return one ticket as the detail object above, including every comment.

```bash
curl -s "$BASE/api/v1/tickets/SYM-7" \
  -H "Authorization: Bearer $SYMPHONY_TOKEN"
```

Poll this while the agent works. A turn is ready when the state is
`Needs Input` (or `QA`) **and** there is an `agent` comment after your comment
cursor whose `kind` is turn-ending: `final` or `final · model: ...`, a
`context: ... tokens` label, `error`, `cleanup`, `qa` or `restart`. The state
alone is not enough: on
failure the daemon moves the ticket to `Needs Input` *before* it posts the
error comment, so a bare state change can show your previous reply. The other
kinds are notices: `workspace` (workspace ready), `attachments` (skipped
uploads) and `ignored` (a mid-turn comment the daemon will not read). A
`restart` comment saying "no reply needed" is a re-run notice; only the
"reply to continue" and give-up variants wait for you. The response is the
detail object shown under "The ticket object".

### `PATCH /api/v1/tickets/{ticket_id}`

Edit a Draft. Any of `title`, `description`, `repo_url`, `no_project` and
`model` may be sent; omitted fields keep their value. `null` clears a field,
and `"model": null` returns to the agent's default. When automatic titles are
configured, `title` is ignored and the stored title is kept. `repo_url` is
linked to an existing active project; an unknown or archived URL stays pending
until Start. Sending a repository together with `no_project: true` answers
`400`; switch modes by clearing one and setting the other in the same request.
Editing a started ticket answers `409`.

```bash
curl -s -X PATCH "$BASE/api/v1/tickets/SYM-7" \
  -H "Authorization: Bearer $SYMPHONY_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"title": "Add --dry-run and a test", "repo_url": "acme/widgets"}'
```

The response is the updated ticket detail, in the same shape as
`GET /api/v1/tickets/{ticket_id}`.

### `POST /api/v1/tickets/{ticket_id}/start`

Validate a Draft and start it, using exactly the editor's Start rules. The body
is ignored, but POST still needs `Content-Length`, so send `-d '{}'`.

```bash
curl -s -X POST "$BASE/api/v1/tickets/SYM-7/start" \
  -H "Authorization: Bearer $SYMPHONY_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{}'
```

Returns the ticket detail in `In Progress`, in the same shape as
`GET /api/v1/tickets/{ticket_id}`. Starting a non-Draft answers `409`; a
validation failure answers `400` with the reason in `error`.

### `DELETE /api/v1/tickets/{ticket_id}`

Delete a Draft, its text and its uploaded files. Its number is never reused.
Started tickets answer `409`.

```bash
curl -s -X DELETE "$BASE/api/v1/tickets/SYM-7" \
  -H "Authorization: Bearer $SYMPHONY_TOKEN"
```

```json
{"deleted": "SYM-7"}
```

### `POST /api/v1/tickets/{ticket_id}/actions`

Apply one state action from `allowed_actions`:

```bash
curl -s -X POST "$BASE/api/v1/tickets/SYM-7/actions" \
  -H "Authorization: Bearer $SYMPHONY_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"action": "done"}'
```

The response is the updated ticket detail, so read the new `state` and
`allowed_actions` from it; it has the same shape as
`GET /api/v1/tickets/{ticket_id}`. `qa` starts the repository's `.symphony/serve`
script (a pure transition: it does not post a comment). A No project ticket
cannot enter QA, so `qa` is absent from `allowed_actions` and answers `409`.
`reopen` returns a Done or Parked ticket to `Needs Input` when the daemon still
tracks it, otherwise to `In Progress`. An action that is not allowed in the
current state answers `409` with the list that is.

### `POST /api/v1/tickets/{ticket_id}/comments`

Post a reply as a human comment. The same rule as the web UI's Send applies:
comments are accepted in `Needs Input` and `QA`, and refused while the agent is
working. The call does not change the state; the daemon's resume pipeline moves
the ticket to `In Progress` on its next poll.

```bash
curl -s -X POST "$BASE/api/v1/tickets/SYM-7/comments" \
  -H "Authorization: Bearer $SYMPHONY_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"body": "Please also cover the CSV path."}'
```

`201 Created` returns the stored comment:

```json
{
  "id": "c-8b1d4c6e2f0a4b3c9d7e5f1a2b4c6d8e",
  "author": "human",
  "kind": null,
  "body": "Please also cover the CSV path.",
  "summary": null,
  "spoken_summary": null,
  "questions": [],
  "files": [],
  "unread": false,
  "created_at": "2026-11-25T09:45:00+00:00"
}
```

If the ticket is `In Progress`, this answers `409`; the hint tells you to poll
until it is `Needs Input` (or `QA`) and retry.

Add an `idempotency_key` (a non-empty string of at most 200 characters you
choose) to make the call safe to retry:

```json
{
  "body": "Please also cover the CSV path.",
  "idempotency_key": "reply-42-attempt-1"
}
```

A repeat with the same key on the same ticket answers `200` with the comment
the first request stored, without posting a second one, and it succeeds even if
the ticket has since moved to a state that refuses comments. The first
request's `body` is the one returned; a later edit is ignored. Without the field
every request is a new comment.

### `POST /api/v1/tickets/{ticket_id}/comments/{comment_id}/spoken-summary`

Return the spoken summary of one agent reply, generating and storing it if it
is missing. No request body is needed; send an empty one.

```bash
curl -s -X POST "$BASE/api/v1/tickets/SYM-7/comments/c-0f4a9b8e6d2c4f0e9a1b3c5d7e9f1a2b/spoken-summary" \
  -H "Authorization: Bearer $SYMPHONY_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{}'
```

`200 OK` returns:

```json
{
  "spoken_summary": "I added the dry run flag and one test, and all tests pass."
}
```

A stored summary returns without an Anthropic request. When none is stored the
call generates one with Anthropic, sharing the background request started when
the reply posted if that is still running, so a call during it waits instead
of paying twice. It never makes a speech clip and needs only
`webui.anthropic_api_key`, not `webui.soniox_api_key`.

An unknown ticket, or a comment that is not an agent reply with a body, answers
`404`. Without `webui.anthropic_api_key` it answers `501`. If generation fails
it answers `502` and stores nothing, so the next call retries.

### `POST /api/v1/tickets/{ticket_id}/seen`

Advance the ticket's seen marker, which is what the browser's New badge reads.
`comment_id` must be one of the ticket's comments; the marker only moves forward,
so an older id never makes a newer reply unread again. The marker does not
change `updated_at` and does not wake the agent.

```bash
curl -s -X POST "$BASE/api/v1/tickets/SYM-7/seen" \
  -H "Authorization: Bearer $SYMPHONY_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"comment_id": "c-0f4a9b8e6d2c4f0e9a1b3c5d7e9f1a2b"}'
```

The response is the ticket detail, with the resulting `unread` flags, in the
same shape as `GET /api/v1/tickets/{ticket_id}`. An unknown ticket answers
`404`; a missing or unknown `comment_id` answers `400`.

### `POST /api/v1/tickets/{ticket_id}/files`

Attach one file to a Draft's description. The body is the file's raw bytes, not
multipart or base64, and `?name=` carries the original name. Send one file per
request, up to 50 MB, with a `Content-Length` header; chunked bodies are not
supported. Only a Draft accepts files: once the ticket starts, its description
has already gone to the agent, so a later file could never reach it and the
call answers `409` with a hint.

The files become Markdown links appended to the description the agent sees on
Start, so they arrive with the task.

```bash
curl -s -X POST "$BASE/api/v1/tickets/SYM-7/files?name=spec.pdf" \
  -H "Authorization: Bearer $SYMPHONY_TOKEN" \
  -H "Content-Type: application/octet-stream" \
  --data-binary @spec.pdf
```

`201 Created` returns just the file entry:

```json
{
  "name": "3f9a2b1c4d5e6f70-spec.pdf",
  "original_name": "spec.pdf",
  "size": 48102,
  "image": false,
  "url": "/api/v1/tickets/SYM-7/files/3f9a2b1c4d5e6f70-spec.pdf"
}
```

Keep `name`; it is what the delete and download calls take.

### `POST /api/v1/tickets/{ticket_id}/upload-urls`

Mint a one-time URL for the same Draft upload, for a caller that should not put
the bearer token in a shell command and must not pull the file's bytes into its
own context. Send the original file name as JSON:

```bash
curl -s -X POST "$BASE/api/v1/tickets/SYM-7/upload-urls" \
  -H "Authorization: Bearer $SYMPHONY_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"name": "spec.pdf"}'
```

`201 Created` returns the URL, when it stops working, and a command to run with
the local path in place of the literal `<path>`:

```json
{
  "upload_url": "https://symphony.example.com/api/v1/uploads/xQ7...",
  "expires_at": "2026-12-13T16:09:04+00:00",
  "command": "curl -sf --data-binary @<path> 'https://symphony.example.com/api/v1/uploads/xQ7...'"
}
```

Replace `<path>` with the local path, shell-quoted as one argument so a name
with spaces stays one argument; the placeholder is literal, and the file's
name never reaches the daemon:

```bash
curl -sf --data-binary @'my spec.pdf' 'https://symphony.example.com/api/v1/uploads/xQ7...'
```

The upload worked only if that command prints the file JSON with `201 Created`.
Anything else, a proxy's login page for example, means no file was attached.

An unknown ticket answers `404` and a ticket that is not a Draft answers `409`,
like the bearer upload. The URL works once, for ten minutes, and needs no
`Authorization` header. Mint one URL per file; the upload it names takes the
same 50 MB limit as the bearer upload.

### `POST /api/v1/uploads/{token}`

The upload itself: the raw file body, exactly as `POST
/api/v1/tickets/{ticket_id}/files` takes it, with one `Content-Length` header
and no bearer token, up to 50 MB. The token in the path is the credential, and
one request spends it, so mint a new URL for the next file. A successful upload
answers the same file entry `201 Created` the bearer upload returns.

The token is spent by the request that reaches this route, whether or not the
upload then succeeds: a body that ends early and a file the daemon cannot
store both still use it. A request the server refuses before it gets here — a
missing, malformed or oversized `Content-Length`, or a chunked body — never
reaches the upload and leaves the token valid until it expires.

An unknown, expired or already used token answers `404`; mint a new URL and run
its command instead. A ticket that has left Draft since the URL was minted
answers `409` and spends the token, like any other request that reaches the
route.

### `GET /api/v1/tickets/{ticket_id}/files/{name}`

Download any file registered on the ticket: a description file, a pending reply
file, or one attached to a comment. `{name}` is the `name` field of the file's
entry, percent-encoded like any path segment.

```bash
curl -s "$BASE/api/v1/tickets/SYM-7/files/3f9a2b1c4d5e6f70-spec.pdf" \
  -H "Authorization: Bearer $SYMPHONY_TOKEN" \
  -o spec.pdf
```

Only registered files are served. An unknown name, or a file sitting in the
ticket's directory that no ticket metadata refers to, answers `404` in the
usual error shape rather than bytes. The allowlisted image, audio and video
types come back with their own content type; every other type is
`application/octet-stream` with `Content-Disposition: attachment`, so an HTML
or SVG file can never render inline from the daemon. This download does not
answer `Range` requests; the browser's `/files/...` route does, for audio and
video.

### `DELETE /api/v1/tickets/{ticket_id}/files/{name}`

Remove one description file from a Draft and delete its bytes. `{name}` is the
stored name, as in the download call.

```bash
curl -s -X DELETE \
  "$BASE/api/v1/tickets/SYM-7/files/3f9a2b1c4d5e6f70-spec.pdf" \
  -H "Authorization: Bearer $SYMPHONY_TOKEN"
```

```json
{"deleted": "3f9a2b1c4d5e6f70-spec.pdf"}
```

An unknown name answers `404`, and a ticket that is no longer a Draft answers
`409`. Files attached to a comment are not deleted by this call.

### `GET /api/v1/projects`

List the active managed projects. Archived projects are omitted; their tickets
keep working, and adding an archived project's `repo_url` again restores it.
`GET /api/v1/repos` is an older alias that still works and answers with the
same entries under the key `repos`. The `POST /api/v1/repos`,
`PATCH /api/v1/repos` and `DELETE /api/v1/repos` forms are older aliases too,
and they answer exactly as their `/api/v1/projects` counterparts do. All of the
`/api/v1/repos` forms go away at the end of January 2027, together with the
`repo` ticket field alias; use `/api/v1/projects`.

Every entry carries the project's `repo_url` and its `name`. It also carries
`url` with the same value as `repo_url`; `url` is a deprecated alias and goes
away at the end of January 2027, with the other aliases.

```bash
curl -s "$BASE/api/v1/projects" -H "Authorization: Bearer $SYMPHONY_TOKEN"
```

```json
{
  "projects": [
    {"repo_url": "acme/widgets", "url": "acme/widgets", "name": "Widgets"},
    {
      "repo_url": "https://github.com/acme/gadgets.git",
      "url": "https://github.com/acme/gadgets.git",
      "name": "Gadgets"
    }
  ]
}
```

### `POST /api/v1/projects`

Add an active project, or restore an archived one with the same repo URL. An
empty name is derived from the repo URL. Adding an existing active repo URL is
a no-op that keeps the original name. URLs are matched in canonical repository
form, so `owner/name`, `git@github.com:owner/name.git` and
`https://github.com/owner/name` name one project. Send `repo_url`; `url` is
accepted as its deprecated alias until the end of January 2027, and sending
both with different values answers `400`.

```bash
curl -s -X POST "$BASE/api/v1/projects" \
  -H "Authorization: Bearer $SYMPHONY_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"repo_url": "acme/widgets", "name": "Widgets"}'
```

`201 Created` returns the stored entry:

```json
{"repo_url": "acme/widgets", "url": "acme/widgets", "name": "Widgets"}
```

### `PATCH /api/v1/projects`

Rename a managed project's label and/or change its repo URL. The stored
`repo_url` (or the deprecated `url`) identifies the entry, archived projects
included, and does not change unless `new_repo_url` is sent. The body takes
`repo_url`, `name` and an optional `new_repo_url`; `name` may be omitted when
`new_repo_url` is given, which keeps the stored label.

```bash
curl -s -X PATCH "$BASE/api/v1/projects" \
  -H "Authorization: Bearer $SYMPHONY_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"repo_url": "acme/widgets", "name": "Widgets monorepo"}'
```

Changing `new_repo_url` moves the project's secrets file to the new URL's
path. An existing checkout keeps its old remote; only new clones use the new
URL. A new URL whose canonical form matches another project answers `409`, and
an existing secrets file already at the target path also answers `409`.

Returns the updated entry:

```json
{"repo_url": "acme/widgets", "url": "acme/widgets", "name": "Widgets monorepo"}
```

An unknown stored repo URL answers `404`.

### `DELETE /api/v1/projects`

Archive a project. Its tickets keep working, it disappears from
`GET /api/v1/projects`, and adding its `repo_url` again with
`POST /api/v1/projects` restores it. An unknown repo URL is a no-op.
`repo_url` is the query parameter; `url` is its deprecated alias.

```bash
curl -s -X DELETE "$BASE/api/v1/projects?repo_url=acme/widgets" \
  -H "Authorization: Bearer $SYMPHONY_TOKEN"
```

```json
{"deleted": "acme/widgets", "archived": "acme/widgets"}
```

`archived` names the new meaning; `deleted` is kept for compatibility with
callers that read the older response.

### `GET /api/v1/projects/secrets`

List the secret names in a managed project's per-repo secrets file, the same
file the web UI's secrets page edits. `repo_url` is a stored project URL, as
`GET /api/v1/projects` reports it; an archived project's URL also works, so its
tickets keep their secrets. Values are write-only: no response, error
responses included, ever carries a stored or submitted value.

```bash
curl -sG "$BASE/api/v1/projects/secrets" \
  --data-urlencode "repo_url=acme/widgets" \
  -H "Authorization: Bearer $SYMPHONY_TOKEN"
```

```json
{"repo_url": "acme/widgets", "names": ["DATABASE_URL", "TOKEN"]}
```

A repo URL that is not in the managed list answers `404`. A project whose repo
URL has no remote host, or whose mapped path is not a regular file, answers
`409`.

### `PUT /api/v1/projects/secrets`

Add or replace one secret in that file. Send `repo_url`, `name` and `value` as
a JSON object. A name uses letters, digits and underscores and cannot start
with a digit. A value is one line: it cannot contain a line break or a NUL
character. The value never appears in a response.

```bash
curl -s -X PUT "$BASE/api/v1/projects/secrets" \
  -H "Authorization: Bearer $SYMPHONY_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"repo_url": "acme/widgets", "name": "DATABASE_URL", "value": "postgres://host/db"}'
```

```json
{"repo_url": "acme/widgets", "name": "DATABASE_URL"}
```

An invalid name or value answers `400`; a missing or `null` `value` also
answers `400`, while an explicit `""` sets an empty value. A project not in the
managed list answers `404`; a project with no usable secrets file answers
`409`. The change takes effect on the next agent turn, `.symphony/setup` or QA
serve launch for the project; `.symphony/stop` reuses the serve's existing
copy.

### `DELETE /api/v1/projects/secrets`

Remove one secret name from that file. `repo_url` and `name` are query
parameters, and `name` follows the same rule as `PUT`: letters, digits and
underscores, not starting with a digit. Removing a valid name the file does not
define changes nothing.

```bash
curl -s -X DELETE \
  "$BASE/api/v1/projects/secrets?repo_url=acme/widgets&name=DATABASE_URL" \
  -H "Authorization: Bearer $SYMPHONY_TOKEN"
```

```json
{"deleted": "DATABASE_URL"}
```

A missing `repo_url` or `name`, or a `name` that breaks the rule, answers
`400`; the `404` and `409` cases are the same as for the other two secrets
calls.

### `GET /api/v1/models`

List the configured model aliases, in configuration order. Use one of these as
`model` when creating or editing a ticket; omit it for the agent's default.

```bash
curl -s "$BASE/api/v1/models" -H "Authorization: Bearer $SYMPHONY_TOKEN"
```

```json
{"models": ["sonnet-4.5", "strong"]}
```

## How to manage work

1. **Create and start a ticket.** Always send a short `title`. When the server
   has automatic title generation, it ignores your title and writes its own.
   Without it, Start rejects a ticket that has no title.

   ```bash
   curl -s -X POST "$BASE/api/v1/tickets" \
     -H "Authorization: Bearer $SYMPHONY_TOKEN" \
     -H "Content-Type: application/json" \
     -d '{
       "description": "Add a --dry-run flag to the importer and a test.",
       "repo_url": "acme/widgets",
       "title": "Add --dry-run to the importer",
       "start": true
     }'
   ```

   To hand the agent files, create the ticket as a Draft (omit `"start": true`),
   upload each file, then start it:

   ```bash
   curl -s -X POST "$BASE/api/v1/tickets" \
     -H "Authorization: Bearer $SYMPHONY_TOKEN" \
     -H "Content-Type: application/json" \
     -d '{
       "description": "Add a --dry-run flag to the importer and a test.",
       "repo_url": "acme/widgets",
       "title": "Add --dry-run to the importer"
     }'
   # Keep "id" from the response, then for each file:
   curl -s -X POST "$BASE/api/v1/tickets/SYM-7/files?name=spec.pdf" \
     -H "Authorization: Bearer $SYMPHONY_TOKEN" \
     -H "Content-Type: application/octet-stream" \
     --data-binary @spec.pdf
   # Then start it:
   curl -s -X POST "$BASE/api/v1/tickets/SYM-7/start" \
     -H "Authorization: Bearer $SYMPHONY_TOKEN" \
     -H "Content-Type: application/json" \
     -d '{}'
   ```

   The files arrive as links appended to the description, so the agent sees
   them with the task. `start: true` cannot carry files, and a started ticket
   refuses new ones. Over MCP, call `upload_file` for each file, run the
   command it returns, then call `start_ticket`.

   Keep the returned `id`, and keep a **comment cursor**: the `id` of the
   newest comment you have read so far. Start with none.

2. **Poll until there is a new agent comment.** `In Progress` means queued or
   working. `Needs Input` means a turn ended, but the ticket can be in
   `Needs Input` with only your previous reply visible for a moment: on
   failure the daemon moves the ticket there *before* it posts the error
   comment. So a turn is ready only when both hold:

   - the state is `Needs Input` (or `QA`), and
   - `comments` contains an `agent` comment that comes **after** your cursor
     in the array (comments are oldest first) whose `kind` is turn-ending:
     `final` or `final · model: ...`, a `context: ... tokens` label, `error`,
     `cleanup`, `qa` or `restart`.

   `workspace`, `attachments` and `ignored` comments are notices, not turn
   endings. A `restart` comment that says "no reply needed" is a re-run
   notice, not a turn end.

   ```bash
   curl -sG "$BASE/api/v1/tickets" \
     --data-urlencode "state=Needs Input" \
     --data-urlencode "updated_since=2026-11-25T08:00:00+00:00" \
     -H "Authorization: Bearer $SYMPHONY_TOKEN"
   ```

   Then `GET /api/v1/tickets/{ticket_id}` for the one you care about. Do not
   treat a bare state change as "the agent replied"; that stale-comment window
   is exactly what the cursor closes. A `failed` `agent_status` is still a
   finished turn: the failure is the new agent comment.

3. **Read the new agent comment** (the turn-ending one after the cursor) and
   move the cursor to its id. The `*Symphony · ...*` footer at its end is
   metadata, not part of the answer.

4. **Answer it or finish it.** If the work is incomplete, post a comment, move
   the cursor to the returned comment's `id`, and go back to step 2:

   ```bash
   curl -s -X POST "$BASE/api/v1/tickets/SYM-7/comments" \
     -H "Authorization: Bearer $SYMPHONY_TOKEN" \
     -H "Content-Type: application/json" \
     -d '{"body": "Please also cover the CSV path."}'
   ```

   If the work is done, move the ticket to `Done`:

   ```bash
   curl -s -X POST "$BASE/api/v1/tickets/SYM-7/actions" \
     -H "Authorization: Bearer $SYMPHONY_TOKEN" \
     -H "Content-Type: application/json" \
     -d '{"action": "done"}'
   ```

   `allowed_actions` is the authority at every step; if it lacks `reply`, `done`
   or `park`, follow the state it is in (and the `409` hint) instead of
   retrying the same call.

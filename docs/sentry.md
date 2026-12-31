# Sentry integration

With the built-in web UI backend, a Sentry issue alert can create a ticket.
Sentry posts the event to `POST /hooks/sentry`; Symphony verifies the
signature, maps the Sentry project to a repository and creates a ticket with
the error details. It needs the web UI backend only: a Linear or GitHub daemon
does not serve the endpoint.

There is no deduplication: every usable verified `event_alert` for a mapped
project creates a ticket; a malformed one answers `400` and creates nothing.
The alert rule's action interval is what limits how often that happens.
Nothing is written back to Sentry, and `issue.*` webhooks are not acted on.

## Configuration

```yaml
webui:
  # ... the rest of the webui block
  sentry:
    client_secret: ${SENTRY_CLIENT_SECRET}
    # Optional. Default false: the alert creates a Draft for you to review.
    # start: true
    projects:
      # Numeric Sentry project id -> the repository's clone URL or owner/name.
      12345: your-org/your-repo
```

`webui.sentry` is optional. Without it the route is not registered: requests
to `/hooks/sentry` go through the normal Basic auth and same-origin checks and
an authenticated request gets `404`.

`client_secret` is the internal integration's Client Secret. It must be
non-empty, and is normally supplied through an environment variable as above.
`start` defaults to `false`. `projects` must map at least one Sentry project id
to a repository. A project id may be written as a number or as a quoted string
of ASCII decimal digits (at most 20 digits), so `12345` and `"12345"` are the
same project; the incoming payload's `project` value is normalised the same
way. The repository is stored exactly as the editor's Project field stores it:
a clone URL or `owner/name`.

**Think carefully about `start: true`.** The error title, message and stack
trace in a Sentry event are text chosen by whoever can make your application
raise an error. With `start: true` that text reaches a coding agent with no
human reading it first. The agent runs in the sandbox, but the sandbox is not a
boundary against the agent: your `gh` login and SSH agent are reachable from it
(see [How it works](how-it-works.md)). A person who can trigger errors in your
application can therefore start work on your machine. Leave `start` off (the
default) so every alert arrives as a Draft you can read before starting it.

## What a ticket contains

- The ticket's title is the event's `title`, falling back to its `metadata`
  type and value. Even when automatic titles are on, the event title is used
  and no automatic title is generated; it is made single-line and cut to 200
  characters with `…`.
- The description starts with an **Open in Sentry** link to the event's
  `web_url` when it is an `http` or `https` URL that is no longer than 500
  characters after encoding; a longer URL is left out.
- It lists the triggered rule (`data.triggered_rule`), level, culprit,
  environment and release. Environment and release come from the event's own
  fields when present, otherwise from the same keys in its `tags` pairs. Each
  metadata value is cut to 300 characters.
- It lists each exception's type and value, then the stack frames in one
  fenced code block. Only the last 5 exception values are shown (the last is
  the one raised), each with its innermost 30 frames. An `in_app` frame is
  marked `[in_app]`; every frame line names `file:line in function` and is
  followed by its `context_line`. File names are cut to 180 characters,
  function names to 80 and line numbers to 20, so the other fields always
  survive; the context line is cut to 300 characters and then indented by four
  spaces.
- All payload text is untrusted. Text outside the code block is plain escaped
  Markdown, and the fence is made longer than any run of backticks in the
  trace, so an error message cannot close the block or inject Markdown. A link
  destination is restricted to `http`/`https` and percent-encoded.
- These caps are applied before the fence length is computed, and the whole
  description stays under 100,000 characters whatever the payload holds.

The project id in the event must match a key under `webui.sentry.projects`;
that repository becomes the ticket's project. With `start: false` the ticket is
created as a Draft and an unknown or archived URL stays pending until Start.
With `start: true` it is created In Progress, the same way Start creates a
started ticket: the repository is resolved to a managed project (created,
linked to an active match, or restored when archived), the orchestrator wakes
and the agent starts.

## Set up Sentry

These steps follow Sentry's documentation and were not tried against a live
Sentry account. Menu names differ between Sentry versions; look for the
closest equivalents.

1. In Sentry, open **Settings > Developer Settings** (newer versions:
   **Custom Integrations**) and choose **Create New Integration > Internal
   Integration**.
2. Give it a name, set the webhook URL to
   `https://<public host>/hooks/sentry`, and turn on **Alert Rule Action**.
   Set every permission to **No Access** and leave the webhook checkboxes off.
   Save the integration.
3. Copy the integration's **Client Secret** into
   `webui.sentry.client_secret`, preferably through `${SENTRY_CLIENT_SECRET}`.
4. Find the Sentry project id. It is the number at the end of the project's
   DSN, under **Project Settings > Client Keys**: in
   `https://<key>@<host>/<project id>`, it is the last path segment. Add it
   under `webui.sentry.projects` with the repository to use.
5. Restart the daemon once both the secret and at least one project are in the
   config; the `webui.sentry` block needs both before it loads.
6. Create the alert rule under **Alerts > Create Alert > Issues**. Pick the
   project and environment, set the condition to **When "A new issue is
   created"** (optionally with the regression condition), optionally filter by
   level, and choose **Then "Send a notification via <integration name>"**.
   Since Symphony does not deduplicate, set the action interval to about one
   day unless you want a new ticket on every trigger.

### Proxy

The Sentry request carries no Basic credentials; its signature header is the
only credential. While `webui.sentry` is configured, the web UI exempts a POST
whose parsed, still percent-encoded request path equals `/hooks/sentry` from
Basic auth and the same-origin check (a trailing slash or a percent-encoded
alias does not match), but a login proxy in front of Symphony must let that
POST reach the daemon without its own authentication, in the same way it must
pass the agent API's preflights and one-time upload URLs; see the reverse proxy
notes in [the web UI guide](web-ui.md).

### Testing

Use **Send Test Notification** in the alert rule editor to send a signed
sample alert to Symphony (the button's location varies by Sentry version). It
checks three things at once: the proxy lets the request through, the signature
verifies, and the project id is under `projects`. Read a delivery's result
through its status code:

- `201`: created a ticket; the JSON body is
  `{"id": "<ticket id>", "state": "Draft"}` (or `"In Progress"` with
  `start: true`).
- `200`: ignored and nothing created. This is the answer for any
  `Sentry-Hook-Resource` other than `event_alert` (installation webhooks
  included) and for a project id that is not under `projects`. An unmapped
  project logs one warning naming the project id.
- `401`: the signature is missing or wrong, and nothing was created. Check that
  `webui.sentry.client_secret` matches the integration's Client Secret and
  that nothing in front of Symphony changes the request body.
- `400` from the view, after the signature verified: the payload is not usable.
  That covers not JSON, JSON nested too deeply, no `data.event`, no usable
  title, an unusable project id, an empty description, or rendered text that
  is not valid Unicode.

The server can also refuse the POST before the view runs and before any
signature check: a missing `Content-Length` is `411`; a chunked body, a
duplicate or non-decimal `Content-Length`, a body that cannot be read or ends
before its `Content-Length` is `400`; and a body larger than 1 MiB is `413`.

The signature is the hex HMAC-SHA256 of the raw request body bytes with
`client_secret`, verified before the JSON is parsed. Symphony does not call
Sentry; a valid delivery only creates a ticket.

## What it does not do

- It does not deduplicate alerts or remember anything about Sentry; the alert
  rule's action interval is the limit.
- It does not write back to Sentry: no comments, status changes or API calls.
- It does not act on `issue.*` webhooks or installation webhooks.
- It does not work with the Linear or GitHub backends.
- `webui.sentry` is not on the Settings page. The page leaves the block
  untouched when it saves; edit it in `config.yaml` and restart the daemon.
- There is no replay protection. A captured valid request could be sent again.

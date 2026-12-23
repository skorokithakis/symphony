# Symphony voice guide

This is the voice loop for the `/api/v1` agent API: read a ticket's unread reply
aloud, record an answer, and post it. It assumes you have read `GET /api/v1`
(the main guide) and have the bearer token from `webui.api_token`. Everything
here is part of the same namespace: the same `Authorization: Bearer` header,
the same `{"error": ..., "hint": ...}` failures, and the same `OPTIONS`
preflight rule as the rest of `/api/v1`. `GET /api/v1/voice` needs the token
like every other path except the exact path `/api/v1`.

The clips are shared with the browser's speaker button and voice mode. A clip
that already exists for a reply, a title or a text is returned instead of being
generated again, so the two front ends never pay twice for the same audio. The
cache is in memory only, holds the newest 50 clips, and is empty after a
restart. A clip id is opaque and permanent for the entry's life: it says
nothing about the text, and it stops working when the entry is evicted, or
replaced because the text it was made from changed.

## Speech

### `POST /api/v1/speech`

Create a clip, or return the one already in the cache. Send one of three
bodies:

```json
{"source": "reply", "ticket_id": "SYM-7", "comment_id": "c-0f4a9b8e6d2c4f0e9a1b3c5d7e9f1a2b"}
```

```json
{"source": "title", "ticket_id": "SYM-7"}
```

```json
{"source": "text", "text": "Anything you want read back, at most 2000 characters."}
```

`reply` speaks the listening script of an agent reply: the same one the
browser's speaker button plays. It is the comment's `spoken_summary`; if that
is `null`, this call writes and stores it. It must name an `agent` comment with a body;
a human comment, a notice or an empty reply answers `404`. `title` speaks
`Project: <name>. Ticket: <title>`, which is the clip voice mode plays first.
`text` is spoken as written, apart from its surrounding whitespace, and it is
the only source that accepts text, so it is capped at 2000 characters; the
daemon is not a general speech service. The trimming is what lets the browser's
read-back and this call share one cache entry for the same words.

```bash
curl -s -X POST "$BASE/api/v1/speech" \
  -H "Authorization: Bearer $SYMPHONY_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"source": "reply", "ticket_id": "SYM-7", "comment_id": "c-0f4a9b8e6d2c4f0e9a1b3c5d7e9f1a2b"}'
```

`201` means this request started generation; `200` means the clip already
existed and nothing was generated or charged. Both answer the same object:

```json
{
  "id": "9c1f0b1d2e3f405162738495a6b7c8d9",
  "url": "/api/v1/speech/9c1f0b1d2e3f405162738495a6b7c8d9",
  "content_type": "audio/mpeg"
}
```

`url` is relative to the daemon's base URL. The generation has started but the
audio is still arriving; GET the URL to hear it. A failure before Soniox
accepts the request answers `502` with a readable message in `error` (Soniox's
own, or that the reply could not be summarised), and nothing is cached. A
failure after that point cannot be reported by the POST, which has already
answered `201`: the stream ends early, possibly before its first byte, the clip
id stops resolving, and the client POSTs again to make a new clip.

### `GET /api/v1/speech/{clip_id}`

Stream the clip. The response is `audio/mpeg`, has no `Content-Length`, and
carries `Cache-Control: no-store`. The body arrives while Soniox produces it,
and the connection closing ends it: consume it until EOF and do not assume a
length. `Range` is not supported; play the whole stream. The GET never calls
Anthropic or Soniox and never creates a clip, so it costs nothing and writes
nothing. A `HEAD` sends the headers only.

An unknown or evicted `clip_id` answers `404` in the JSON error shape, with a
hint to POST the clip again. The JSON error is not the clip: check the status
before treating the body as audio. If the producer behind a clip fails while
the body is streaming, the body simply ends early and the entry is removed; the
clip id then answers the same 404, so POST the clip again.

## Dictation

### `POST /api/v1/dictation-keys`

Mint a temporary Soniox key for a client that records its own audio. The
long-lived key never leaves the daemon; this one is single-use and short-lived,
so request a fresh key for every recording and keep it out of logs.

```bash
curl -s -X POST "$BASE/api/v1/dictation-keys" \
  -H "Authorization: Bearer $SYMPHONY_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{}'
```

```json
{
  "provider": "soniox",
  "api_key": "snx_temp_...",
  "websocket_url": "wss://stt-rt.soniox.com/transcribe-websocket",
  "expires_in_seconds": 60,
  "model": "stt-rt-v6"
}
```

Open `websocket_url` with the key in the WebSocket subprotocol list, not in a
header or the URL: the list is `["soniox-api-key", api_key]`. Then send the
first message as JSON with the model and the audio format:

```json
{"model": "stt-rt-v6", "audio_format": "auto"}
```

Send the recorded audio as binary WebSocket frames. `audio_format: "auto"`
means Soniox detects the container; the browser records `audio/webm;codecs=opus`
(or `audio/ogg;codecs=opus` where WebM is unsupported) and sends those frames
unchanged, including the first one with the container header. End the stream by
sending an empty text frame (`""`) after the last audio chunk; the final
recognised text and `finished: true` arrive on the socket afterwards. The
browser waits up to ten seconds for that final answer and treats a close
without it as a failure.

Soniox answers with JSON messages. A message with `tokens` carries the
recognised text, `is_final` marking the words it will not revise; a message
with `finished: true` ends the transcription; an `error_code` or
`error_message` ends it as a failure. The browser stops the recording after ten
seconds without a change in the recognised text before the first word (the
service needs a moment to answer) and after three seconds without one once
words are arriving. It measures the pause from the tokens, not from the audio.
This is a client-side rule of Symphony's, not a Soniox feature.

The exact protocol, the audio formats and the error codes are Soniox's own:
see its documentation at https://soniox.com/docs/. What is written above is
only what Symphony's page does, and a client is free to make different choices.

## Not configured

The speech and dictation routes always exist. When the daemon lacks the keys
they answer `501` with a hint that names the config keys. The gate runs before
the payload is validated, so an invalid body on an unconfigured daemon answers
`501` rather than `400`; the server has still read and size-capped the body by
then. The key sets are:

- `webui.anthropic_api_key` and `webui.soniox_api_key` are both required for
  the two speech routes.
- `webui.soniox_api_key` alone enables dictation.

After a change on the settings page the daemon restarts itself; after editing
`config.yaml` by hand, restart it. Retry once it is back. The browser's own
routes stay hidden in that state and answer `404`, because a page must not
offer a button that cannot work. This guide always answers, so read it before
you have the keys.

## The loop

1. **Find what to read.** The browser's Needs Input list is sorted by
   `updated_at`, newest first, and `GET /api/v1/tickets` returns the same
   order. Use it so the client hears the most recently changed ticket first.

   ```bash
   curl -sG "$BASE/api/v1/tickets" \
     --data-urlencode "state=Needs Input" \
     --data-urlencode "unread=true" \
     -H "Authorization: Bearer $SYMPHONY_TOKEN"
   ```

2. **Pick the reply.** `GET /api/v1/tickets/{ticket_id}` returns every comment
   oldest first, each with `author`, `kind` and `unread`. Take the newest
   `agent` comment with `unread: true` and a body; a notice (`workspace`,
   `ignored`) is not a reply to read. If there is none, that ticket is heard:
   skip it.

3. **Say what it is.** `POST /api/v1/speech` with `source: "title"` and speak
   the returned clip, then `source: "reply"` for the chosen `comment_id` and
   speak that one.

4. **Mark it heard.** Only after the reply's clip has played, `POST
   /api/v1/tickets/{ticket_id}/seen` with `{"comment_id": "<the reply>"}`. The
   marker only moves forward, so a later call with an older id cannot make the
   reply new again. Skip this when you skipped the clip.

5. **Record the answer.** `POST /api/v1/dictation-keys`, open the WebSocket as
   above, speak, and stop with the empty text frame. Keep the final text.

6. **Optionally read it back.** `POST /api/v1/speech` with `source: "text"` and
   the transcript, then play that clip and confirm it before sending.

7. **Send it.** `POST /api/v1/tickets/{ticket_id}/comments` with the transcript
   as `body`. Pass an `idempotency_key` you choose per answer, and reuse it on a
   retry: a repeat answers `200` with the first comment instead of posting a
   second one, even if the ticket has moved on. To finish instead of answering,
   `POST /api/v1/tickets/{ticket_id}/actions` with `{"action": "done"}`; the
   action must be in the ticket's `allowed_actions`.

The state rules are the browser's: a reply is accepted in Needs Input and QA.
After the comment the daemon moves the ticket to In Progress on its next poll,
so poll `GET /api/v1/tickets/{ticket_id}` for the next turn-ending comment
before reading again. `allowed_actions` is the authority at every step.

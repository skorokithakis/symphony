# Voice mode

Voice mode is one page in the built-in web UI that reads your unread Needs
Input replies aloud, one at a time, and turns your spoken answer into a reply.
It is for answering from a phone without typing. It needs the web UI backend:
there is no voice mode for a Linear or GitHub daemon.

It needs both `webui.anthropic_api_key` and `webui.soniox_api_key`. The
Anthropic key writes the listening script for each reply, the same one the
speaker button plays. The Soniox key speaks it and transcribes your answer.
Without both keys the daemon does not serve `/voice`, and the Voice mode
button is not rendered. The page also needs HTTPS (or localhost), because the
browser allows the microphone and a screen wake lock only in a secure context.
`webui.soniox_region` applies to the speech and dictation hosts, as it
does everywhere else in the web UI.

Open Voice mode with the speaker-with-waves button beside **New ticket**: it
is labelled **Voice mode** in the desktop rail and is icon-only on the phone's
bottom row. On a keyboard, `g` then `v` opens it from any page with the
dock. The page takes over the screen and hides the phone dock. Tap the
large **Start** button to turn it on; the **Off** switch at the top right turns
it off again.

The first tap unlocks the page's audio, so the clips a later request produces
are allowed to play. The microphone is not opened until the page starts
listening, and the browser asks for permission the first time.

## The queue

Voice mode works through the tickets that are in Needs Input and whose newest
agent reply you have not heard yet, in the same order as the Needs Input list on
the home page. A later error notice does not hide an earlier unread reply: that
reply is still read, while the error itself is never read. A ticket with no
agent reply to read is skipped. "Unheard" is the same marker the ticket list
uses to show a reply as new; an error can make the ticket list show a ticket as
unread even when there is no unheard reply to play.

While the page is open it checks the queue every three seconds, so a reply that
arrives during a session joins the queue without a reload. A ticket leaves the
queue once its reply has been read to the end or you have answered it. Skipping
a ticket before its reply has played leaves it unread, and it is offered again
the next time you open the page. Once the reply has played (to the end, or up
to **Answer now**) it is marked seen before listening, so skipping later in
Listening or Review does not make it unread again.

A ticket page carries a **Voice mode** link beside its state tag while the
ticket is in Needs Input or QA and has a reply to read. It opens this page
pinned to that ticket: the newest reply is read first even if you have already
heard it, and the normal unread queue follows.

## Reading, listening and review

- **Reading.** The page shows the ticket's identifier and title, plays a short
  clip that says the ticket's project and title, and then plays the reply's spoken summary. When the reply ends,
  it is marked seen and the page starts listening on the same ticket.
  **Answer now** does the same after stopping the audio part-way; either way,
  the reply counts as heard. **Skip ticket** moves on and leaves the reply
  unread. If a clip fails, stalls, or never starts while the page is in
  front, the ticket is skipped for the rest of this page session with a short
  message in the hint. It is not marked seen, so a later visit offers it
  again; nothing retries by itself. A locked screen is the one exception (see
  The screen below).
- **Listening.** A short tone marks the microphone becoming ready, and the
  recognised words appear as you speak. Listening stops by itself after three
  seconds without a new word, or ten seconds if nothing has been recognised, and
  a second tone marks that stop. The large button also stops it when you tap
  it. Say only "skip" to move to the next ticket without answering; punctuation
  and case do not matter.
- **Review.** The transcript is shown, a start tone marks a five-second
  countdown, and the large button reads **Sending in 5 s** / **Tap to cancel**
  with a progress bar that fills over those five seconds. When the countdown
  ends, the reply posts by itself, the same way **Send** does, and resumes the
  agent's session. Tapping the large button cancels the countdown and leaves
  the manual **Send** on screen: nothing is sent until you tap it again, and
  that transcript gets no new countdown. **Clear** throws the transcript away
  and listens again; **Read back** speaks the transcript; **Skip ticket** moves
  on without answering. Each of those, a state change, or turning voice mode
  off cancels the countdown first. If sending fails, the page shows the manual
  Review with the error and starts no new countdown. The countdown also runs
  while the page is hidden, including with the screen off, though a browser
  that suspends a hidden page may send only when it resumes. The reply was
  marked seen when its clip played, so this skip does not make it unread
  again.

Tap the ticket's title to open its ticket page. This turns voice mode off,
stops the audio and any open dictation, and throws away an unsent transcript.
Go back to the voice page and tap **Start** to continue.

The **Change state** button at the left of the small row moves the ticket to
**Done** or **Send to QA** without leaving the page. It offers the same two
items, in the same order, as the ticket page's own menu, and it is there in
Reading, Listening and Review. Choosing one stops the audio and any open
dictation, and a state change never posts a comment. When the change succeeds,
it discards the unsent transcript, marks the reply seen, and moves to the next
ticket, exactly as **Skip ticket** does. If the daemon refuses the change (for
example because the ticket moved meanwhile), its message appears in the hint,
the ticket stays on screen, and an unsent transcript in Review is kept so it
can still be sent; the countdown does not restart, so it waits for you to tap
**Send**.

The reply summary is the one the ticket page's speaker button plays, so it is
made and cached the same way: the spoken version is stored with the reply, the
first play costs one Soniox call (and one Anthropic call if no version is
stored yet), and the audio is kept in memory. See
[Speech](web-ui.md#speech) for the voice and speed settings.

Voice mode and the agent API share one implementation: the clip cache, the
listening script and the temporary dictation key are the same ones, and both
mark a reply seen with the same marker. This page is the browser's client; a
client of its own drives the same loop over `/api/v1`, as
[Agent API](web-ui.md#agent-api) and the voice guide at `GET /api/v1/voice`
describe.

## Tones

The tones let you use the page without looking at it. A short tone marks
listening starting, another marks the automatic stop at the pause, and a start
tone marks the review countdown beginning. The reply box and the editor's
ticket text also use tones for dictation: one when the microphone is ready and
one when the reply box stops by itself after the pause. A manual stop, a Send
or a Start stays quiet.

The tones are ordinary audio clips, so a browser that blocks autoplay keeps
working without them. The first tap on the page is what unlocks the audio
element they play through.

## The screen

While voice mode runs, the page asks the browser for a screen wake lock. The
lock only holds while the page is visible and in front: locking the phone,
switching to another app or tab, or closing the page releases it, and the
browser asks for it again when you come back. Keep the page open and in front
for a hands-free session.

Voice mode is still designed for a screen that stays on. If the phone locks
while it runs, a reply that cannot be played and a listen that hears nothing
do not skip the ticket: the page stays on that ticket and says what happened
in the hint. When you unlock the phone and come back, a reply that could not
be played is tried again from the start, one time; if that attempt also fails
with the page in front, the ticket is skipped as usual. A listen that heard
nothing waits for you to tap **Answer now**, because the microphone does not
restart on its own.
A reply that played to the end is still marked seen at that moment, and a
listen that did hear something still goes to Review. The review countdown
still runs while the screen is off, so an answer you finished giving is sent
without unlocking the phone; a browser that suspends a hidden page may send
only when it resumes.

## Testing

Voice mode has been tested on Android Chrome. The audio follows the same rules
as the ticket page's speak button, including a whole-file fallback when a
browser will not play the streamed clip, but iPhone Safari has not been tested.

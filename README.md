<p align="center"><img src="https://raw.githubusercontent.com/skorokithakis/symphony/master/symphony_linear/webui/static/icon.png" alt="Symphony icon" width="128"></p>

# Symphony

[![Vibe-coded: 5 out of 10](https://skorokithakis.github.io/viberater/keys/5.svg)](https://skorokithakis.github.io/viberater/)

**A self-hosted web UI that runs your coding agent on tickets, in a sandbox,
on your own machine.**

Write a ticket, press Start, and walk away. Symphony clones the repository,
runs [OpenCode](https://opencode.ai/), OMP, pi or Claude Code on it inside a
[bubblewrap](https://github.com/containers/bubblewrap) sandbox, and posts the
agent's reply on the ticket. Answer when you have a moment, from your desk or
your phone, and the agent continues the same session. Several tickets run at
the same time, so you can keep planning while the agents work.

<p align="center">
  <img src="https://raw.githubusercontent.com/skorokithakis/symphony/master/docs/images/home-desktop.png" alt="The Symphony ticket list, with tickets that wait for a reply, tickets in progress, and a ticket in QA" width="800">
</p>

It is one small Python daemon. There is no database server, no account and no
cloud service: the daemon keeps its state in one SQLite file in a directory you
choose, and the agent is the CLI you already use, with the login it already
has.

For a quick tour with more screenshots, see
[symphony.stavros.io](https://symphony.stavros.io).

## What you get

- **A thread for each task.** The ticket text is the prompt. The agent's reply
  arrives as a comment with rendered Markdown, and your reply resumes the same
  agent session with its full context.
- **Sandboxed turns.** Each turn runs in bubblewrap. It can write to the
  ticket's own checkout, your tool caches and the agents' own state, and the
  rest of the machine is read-only. Your SSH keys, the usual cloud credential directories,
  Symphony's own config and every other ticket are hidden.
- **Parallel work.** Up to ten turns run at once, each in its own clone of
  the repository and, by default, on its own branch.
- **Your agent and your models.** Use OpenCode, OMP, pi or Claude Code. Give
  your models short names in the config and pick one per ticket from a
  dropdown.
- **Made for the phone.** The layout fits a small screen, the UI installs as
  an app, and once you turn notifications on, a push notification tells you
  when a ticket needs you.
- **Dictation.** Speak the ticket or the reply instead of typing it (needs a
  [Soniox](https://soniox.com) key).
- **Voice mode.** On your phone, a single page reads each unread Needs Input
  reply aloud, listens to your answer and sends it after a 5-second countdown
  you can cancel (needs Anthropic and Soniox keys). See
  [Voice mode](https://github.com/skorokithakis/symphony/blob/master/docs/voice-mode.md).
- **Notes on the reply.** Select a passage in the agent's reply and write a
  note on it. Your notes go out with your next reply, each one quoting its
  passage.
- **Attachments.** Add screenshots and files to a ticket or a reply. Images go
  to the model as image input.
- **Titles and summaries.** With an Anthropic key, tickets get a title
  automatically, and each ticket that waits for you shows one line that says
  what the agent did and what it needs.
- **Light and dark.** The theme follows your system.
- **Autosave.** Drafts and half-written replies are saved on the server as
  you type, so you can start on one device and finish on another.
- **Manual QA.** If your repository has a `.symphony/serve` script, one
  button runs it in the sandbox, so you can try the agent's work before you
  accept it.
- **An API for agents.** A small JSON API with a built-in guide lets another
  agent file tickets, read the replies and answer them.

<p align="center">
  <img src="https://raw.githubusercontent.com/skorokithakis/symphony/master/docs/images/home-mobile.png" alt="The ticket list on a phone, in the dark theme" width="270">
  &nbsp;&nbsp;
  <img src="https://raw.githubusercontent.com/skorokithakis/symphony/master/docs/images/ticket-mobile.png" alt="A ticket thread on a phone, with the agent's reply and the reply box" width="270">
</p>

## Setup

You need:

- Python 3.11 or later and `git`.
- For the sandbox: Linux and `bwrap` (`apt install bubblewrap`,
  `dnf install bubblewrap` or `pacman -S bubblewrap`). The sandbox is
  bubblewrap, which is Linux only.
- One coding agent, installed and logged in: OpenCode V2 (the default), OMP,
  pi or Claude Code.

Symphony checks for `bwrap` and the selected agent when it starts, and
refuses to start if either is missing, so an incomplete install fails at once
instead of on the first ticket. There is one exception: the web UI started
from a terminal runs without `bwrap`. That is a quick trial on Linux, and it
is how Symphony runs on a Mac. It then has no sandbox, and it says so in a
warning at startup. See
[Running without bubblewrap](https://github.com/skorokithakis/symphony/blob/master/docs/how-it-works.md#running-without-bubblewrap).

Run it with nothing else to set up — in a terminal, from a directory with no
`config.yaml`:

```bash
uvx symphony-agent
```

The first run creates the workspace in `~/symphony`, picks the first coding
agent it finds (OpenCode, then OMP, then pi, then Claude Code), and writes a
config with a random password. It prints the address and the password, which
is also stored in `~/symphony/config.yaml`. Open <http://127.0.0.1:27149/>
and log in with it (the browser's username field is ignored, so any username
works). Then:

1. Press **New ticket**.
2. In **Project**, choose **Add a project…** and type `owner/name` or a
   clone URL, or choose **No project** for a ticket that needs a working
   directory without a repository. Symphony remembers a project for the next
   ticket.
3. Give the ticket a title, describe the task, and press **Start**.

The ticket moves to In Progress. When the agent finishes its turn, the ticket
moves to Needs Input and shows the reply. Reply to continue, or press **Done**.
If you want to set the work aside instead, **Park** it and reopen it later.

<p align="center">
  <img src="https://raw.githubusercontent.com/skorokithakis/symphony/master/docs/images/ticket-desktop.png" alt="A ticket thread, with the agent's reply in Markdown and the reply box below it" width="800">
</p>

<p align="center">
  <img src="https://raw.githubusercontent.com/skorokithakis/symphony/master/docs/images/images-desktop.png" alt="A ticket with a screenshot attached, and the agent's reply with an updated screenshot shown inline" width="800">
</p>

<p align="center">
  <img src="https://raw.githubusercontent.com/skorokithakis/symphony/master/docs/images/notes-desktop.png" alt="An agent reply with two passages highlighted and a note under each, above the reply box" width="800">
</p>

Some things to know:

- Symphony clones with your own git credentials, outside the sandbox. If
  `git clone` works in your shell, it works here, private repositories
  included.
- The work stays in the ticket's checkout, `~/symphony/SYM-1/repo` for the
  first ticket, on the branch `symphony/sym-1`. Push it yourself after you review it, or
  ask the agent to commit and push.
- `~/symphony` is the workspace: one directory per ticket, plus
  `symphony.db`, which holds execution state, tickets and project secrets,
  and `config.yaml`, which holds the password. Keep the workspace and its
  backups private.
- To change the agent, edit `agent:` in `~/symphony/config.yaml`.
- To use a workspace of your own, run Symphony from a directory that already
  holds a `config.yaml`, or pass `--workspace`.
- No `uv`? `pip install symphony-agent` installs the same `symphony-agent`
  command.

To keep the daemon running, see the `systemd` unit in
[Running Symphony](https://github.com/skorokithakis/symphony/blob/master/docs/running.md).
Every option is in
[Configuration](https://github.com/skorokithakis/symphony/blob/master/docs/configuration.md),
and every button is in the
[web UI guide](https://github.com/skorokithakis/symphony/blob/master/docs/web-ui.md).

### Use it from your phone

The quick start above listens on `127.0.0.1` only. To reach Symphony from
another device, put a reverse proxy with HTTPS in front of the port (Caddy,
nginx, Traefik and so on). Do not expose the plain HTTP port: the login is
HTTP Basic auth, which sends the password with every request. Use a long,
unique password: anyone who has it can start a coding agent on your machine.

HTTPS is also what makes the phone features work. Browsers allow app install,
push notifications and the microphone only on a secure page. The
[web UI guide](https://github.com/skorokithakis/symphony/blob/master/docs/web-ui.md)
has the proxy settings.

## Use Linear or GitHub Projects instead

Symphony started as a daemon for Linear, and it still works without its own
UI. One daemon uses one tracker: the web UI, Linear, or GitHub.

- **Linear.** Add the `Agent` label to an issue and move it to In Progress.
  Symphony works on it, posts the reply as a comment, and moves the issue to
  a Needs Input state. Your comment resumes the agent. See
  [Linear setup](https://github.com/skorokithakis/symphony/blob/master/docs/linear.md).
- **GitHub Projects.** Set the `Symphony` field of a project item to `on`
  and its Status to In Progress. The conversation happens in the issue's
  comments, and the Status field shows the state. See
  [GitHub setup](https://github.com/skorokithakis/symphony/blob/master/docs/github.md).

## About the sandbox

The sandbox gives the agent one writable checkout, writable cache
directories (`~/.cache`, `~/.local/share` and the agents' own state), and a
read-only view of the rest of your machine, with the usual credential
directories hidden. It protects you from an agent that makes a mistake: it
cannot edit another project, change your shell configuration or read your
SSH keys.

By default it does not stop the agent from using your GitHub login. The `gh`
credentials and your SSH agent stay reachable on purpose, so that the agent
can read issues and open pull requests. If you do not want that, add those
paths to `sandbox.hide_paths`, next to the default entries. The sandbox also
shares your network and runs as your user, so it is not a defence against an
agent that tries to get out.
[How it works](https://github.com/skorokithakis/symphony/blob/master/docs/how-it-works.md)
describes exactly what is and is not hidden.

## What it does not do

- It does not sandbox the agent outside Linux. On a Mac it runs without the
  sandbox, and only from a terminal. It was not tested on Windows.
- It does not let you steer a turn that is running. You can stop it, or wait
  and reply.
- It does not retry a failed turn by itself. The ticket comes back to you
  with the error and a Retry button.
- It does not combine trackers. Web UI tickets do not appear in Linear or
  GitHub, and the reverse.

The full list is in
[How it works](https://github.com/skorokithakis/symphony/blob/master/docs/how-it-works.md#limitations).

## Documentation

- [Web UI](https://github.com/skorokithakis/symphony/blob/master/docs/web-ui.md):
  ticket states, the reply box, projects, models, attachments, titles,
  dictation, notifications, the agent API and the reverse proxy.
- [Voice mode](https://github.com/skorokithakis/symphony/blob/master/docs/voice-mode.md):
  reading unread replies aloud from a phone, answering by voice, and what it
  needs.
- [Configuration](https://github.com/skorokithakis/symphony/blob/master/docs/configuration.md):
  the annotated `config.yaml`, model names, per-repository setup scripts,
  secrets and manual QA.
- [Running Symphony](https://github.com/skorokithakis/symphony/blob/master/docs/running.md):
  install options, `systemd`, where to keep credentials, and troubleshooting.
- [How it works](https://github.com/skorokithakis/symphony/blob/master/docs/how-it-works.md):
  the pipeline, the sandbox and the limitations.
- [Linear setup](https://github.com/skorokithakis/symphony/blob/master/docs/linear.md)
  and
  [GitHub setup](https://github.com/skorokithakis/symphony/blob/master/docs/github.md).
- [Development](https://github.com/skorokithakis/symphony/blob/master/docs/development.md):
  how to run the tests and work on Symphony itself.

## License

AGPL-3.0-only. See [LICENSE](https://github.com/skorokithakis/symphony/blob/master/LICENSE).

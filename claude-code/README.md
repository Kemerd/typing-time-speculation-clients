# Claude Code

Read-ahead for Claude Code running against a local [Basalt](https://github.com/jesdga95/basalt) server:
the message you are typing is read into the conversation before you press Enter.

Two pieces, both needed:

| Piece | What it is | Why |
|---|---|---|
| [`sidecar/messages_sidecar.py`](sidecar/messages_sidecar.py) | A proxy between Claude Code and Basalt. | It sees every request and reply, so it knows what Claude Code will send next. |
| [`mod/`](mod) | A Claude Code mod (a hooks module). | Claude Code has no documented hook on typing. The mod API's `prompt.edit` event has one, and the mod posts the prompt box to the sidecar on every edit. |

## What you need

- A Basalt build with `POST /v1/ahead/messages`. Today that is the
  [basalt-typ-spec](https://github.com/Kemerd/basalt-typ-spec) fork, branch `typ-spec-main`.
- Claude Code 2.1.333 or newer. The mod API is marked early access and may change between releases.
- Python 3.10 or newer. The sidecar is standard library only.

## Run it

```
python claude-code/sidecar/messages_sidecar.py --listen 127.0.0.1:8082 --upstream http://127.0.0.1:8080
```

Then start Claude Code through the sidecar, with the mod loaded:

```
set ANTHROPIC_BASE_URL=http://127.0.0.1:8082
set ANTHROPIC_AUTH_TOKEN=local-basalt
set ANTHROPIC_MODEL=<the model name your server reports>
claude --plugin-dir <clients>/claude-code/mod
```

`<clients>` is where you cloned this repository. The mod talks to `http://127.0.0.1:8082` unless its
`sidecar` option says otherwise (`/config`, or `pluginConfigs` in `settings.json`).

Sidecar switches, the same as the opencode sidecar's:

| Switch | Does |
|---|---|
| `--expert-index` | Names each session's working directory as its project, for a server run with its expert index. |
| `--rehearse` | Prediction++: after a draft is read, the reply is rehearsed as a fork. Implies `--expert-index`. |
| `--no-ahead` | Pure pass-through. The A/B baseline. |
| `--log FILE` | Appends the log lines to a file. |

`GET http://127.0.0.1:8082/ahead/stats` shows what happened: drafts received and sent, tokens read ahead,
and how many predictions the real request confirmed.

## How the prediction is made

The sidecar builds the request Claude Code will send next and has the server read it:

1. the last request's messages, as sent;
2. the assistant reply, block for block as the stream delivered it (thinking, text, tool calls);
3. a user message holding the draft.

This holds because Claude Code puts its reminders and environment notes in `system` messages *after* the
user's text, so the typed text is a clean start of the real message. Cache marks move between requests
and change nothing the model reads; the self-check ignores them.

Every real request is checked against the prediction made for it. `predictions_prefix` counts the ones
that held, `mismatches_context` the ones where something before the draft differed, `mismatches_draft`
the ones where you changed the message after the draft was read.

## What has and has not been run

| | Status |
|---|---|
| Sidecar logic | 10 tests against a scripted Messages server pass. |
| Real Claude Code traffic | Claude Code 2.1.336 in print mode, through the sidecar, against a stand-in server with no model: a tool round and a second turn. The prediction for the second turn was confirmed by the request that followed. |
| The mod | Passes `claude plugin validate` and its 2 tests under `claude plugin test`. |
| The server route | Its test passes on Basalt's mock engine. |
| **The whole chain on a GPU** | **Not run.** Nothing here has been timed, and the interactive TUI has not been driven end to end. |

## Known gaps

- **The first message of a session is not read ahead.** Claude Code puts a reminder block in front of the
  first user text, so a draft there stops being a prefix where the message starts.
- **A rewind is not seen.** A draft typed right after Esc Esc is built on the old history. The read is
  wasted and the self-check counts a context mismatch.
- **Requests the TUI makes on its own** (anything beyond the conversation and its subagents) were not
  observed in print mode. A request without tools is left alone, and one that carries the whole history
  without tools is taken for a compaction. If `mismatches_context` climbs in normal use, this is the
  first place to look.

## Tests

```
python -m unittest discover -s claude-code/tests -v
claude plugin validate claude-code/mod
claude plugin test claude-code/mod
```

No model and no GPU. The sidecar tests bind ports 18230 to 18249.

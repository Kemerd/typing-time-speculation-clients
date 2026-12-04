# Typing Time Speculation: clients

You type slower than a GPU reads. These clients put that gap to work: they hand a
[Basalt](https://github.com/jesdga95/basalt) server the message you are still writing, so by the time
you press Enter the model has already read it.

The engine side and the measurements live elsewhere:

- **Research, paper, benchmark harness:** [Kemerd/typing-time-speculation](https://github.com/Kemerd/typing-time-speculation)
- **Engine and server:** [Kemerd/basalt-typ-spec](https://github.com/Kemerd/basalt-typ-spec), a fork of Basalt, until it is merged upstream

## Clients

| Client | Folder | What it does | Status |
|---|---|---|---|
| [opencode](https://opencode.ai) 1.19.5 | [`opencode/`](opencode/README.md) | A TUI plugin that watches the prompt and a sidecar proxy that turns each draft into the request opencode will send. Optional: project naming for the expert index, and Prediction++ (the reply rehearsed ahead as a fork). | Tested against scripted servers and Basalt's mock engine. See its README for what has and has not run on a GPU. |

That is the whole list. A client for your editor or chat front end belongs here: open a pull request.

## Writing a client

A client has one job: while the user types, tell the server what the next request will look like.
Everything below is plain HTTP against a Basalt server. `GET /props` lists `"ahead_prefill"` (and
`"expert_index"` when the index is on) under `basalt.capabilities`, so a client can check before it
sends anything.

**1. Read the draft ahead.** `POST /v1/ahead/prefill` with exactly the `/v1/chat/completions` body the
real request will carry, except that the last message is the text typed so far. Same API key, same
session header (`x-session-id`). The server reads it into the conversation and generates nothing. It
answers `done`, `skipped` (busy; harmless) or `cancelled`.

**2. Get the prefix right.** The read only pays off when the real request starts with the same bytes:
same system prompt, same tools, same history, same field order. Rebuild the request the way your
client will really send it. The opencode sidecar checks every prediction against the request that
follows and counts the misses; do the same, or you will be reading text the model never sees again.

**3. Send the real request as usual.** No flag, no handshake. A request that extends the draft its
session is reading waits for that read and continues from it. Any other request stops the draft.
Hanging up on a draft stops it too.

**4. Stay out of the way.** One draft per session, newest wins. Do not send drafts while a reply is
streaming or its tools are running: a read between two requests of a turn pushes that conversation
out of its slot.

**Optional: name the project.** With the server's expert index on, send `x-basalt-project: /abs/path`
on requests and drafts, and `POST /v1/project/open {"path": "/abs/path"}` when a session opens. The
server moves that project's experts into VRAM while it is idle.

**Optional: rehearse the reply.** After a draft is read, send the real request for it with
`"fork": true` and a small token cap. The server generates the reply that would open the turn, puts
the conversation back where the draft left it, and remembers where that reply routed. Stop it the
moment the user sends anything.

The server's own pages say the rest: `docs/configuration/ahead-prefill.md` and
`docs/configuration/expert-index.md` in the engine repository.

## Licence

MIT. See [LICENSE](LICENSE).

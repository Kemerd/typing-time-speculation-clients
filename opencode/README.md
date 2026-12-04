# Reading ahead in opencode

Basalt can read the message you are still typing into the conversation before you press enter
(`POST /v1/ahead/prefill`). Then the request that sends it has almost nothing left to read. On the
GPU this cut time to first token on a pasted 6K-token message from 2.8 s to 0.04 s (`docs/LOG.md` in the
[research repository](https://github.com/Kemerd/typing-time-speculation), 2026-12-01 08:05).

These pieces connect the opencode 1.19.5 TUI to that endpoint:

```
opencode TUI ──(plugin: draft text, on pause or paste)──► sidecar :8081 ──► /v1/ahead/prefill ─┐
opencode     ──(every model request, unchanged)─────────► sidecar :8081 ──► Basalt :8080 ◄─────┘
```

| Piece | File | What it does |
|---|---|---|
| Sidecar | `sidecar/ahead_sidecar.py` | A transparent proxy between opencode and Basalt. It forwards every request as is (method, path, headers, body) and streams the answer back chunk by chunk. It tracks each session's last request and the streamed reply. When a draft arrives, it builds the body opencode will send next and posts it to `/v1/ahead/prefill`. It checks every prediction against the request that really follows. Python 3.10, standard library only. |
| TUI plugin | `plugin/basalt-ahead.tsx` | Watches the prompt's textarea from outside (it does not replace the prompt). It posts the draft to the sidecar 400 ms after typing stops, at once after a paste, and when a session's prompt mounts or a reply ends. |
| Server plugin | `plugin/basalt-session-header.ts` | Sets `X-Session-Id` on every model request. **Optional for opencode 1.19.5**, which already sends it (see "Session header" below). |
| Tests | `tests/` | Unit tests against a scripted upstream, a replay of captured opencode traffic, the TUI plugin under Node against a scripted host, and Basalt's own server with its mock engine (no GPU). |

## How the sidecar predicts the next request

opencode's request bodies are compact `JSON.stringify` output. Within one opencode process, the next
request of a session is the last request with these changes:

- `messages` gets two more entries: the assistant reply, rebuilt from the stream as opencode sends it
  back (`content`, then `reasoning_content` if any, then `tool_calls` if any), and
  `{"role": "user", "content": <draft>}`.
- The last request's newest user message loses the reminders opencode adds to the newest user
  message of each request and never saves: the plan-mode reminder (plan agent) and the
  plan-to-build switch reminder (build agent in a session that has had a plan reply). With one text
  part left, the message becomes the plain string that opencode sends for it next time. A trailing
  part counts as such a reminder when it is one `<system-reminder>...</system-reminder>` block, or
  when the traffic has already shown that part dropped between two turns. A reminder-shaped part
  that the traffic shows was kept with the message is never stripped.
- Every other field stays the same, keys in the same order.

This matched opencode's real next request byte for byte in every plain-text case of the captures, and
in the live TUI run below. In the plan and build turns of the plan capture (phase-f), everything
before the user's message matched byte for byte (see "Known limits" for the message itself).

The rules around it:

- **Which requests count.** Only conversation requests are tracked: a body with `tools`, keyed by the
  `x-session-id` header. The title request (no `tools`, system prompt "You are a title generator.")
  is forwarded and otherwise ignored.
- **A compaction drops the base.** Any other request of a session without `tools` (a `/compact` or
  an automatic compaction) rewrites that session's history. The sidecar forgets the session's last
  request and reply, and drops its waiting draft. Until the session's next conversation request
  passes through, its drafts count as `drafts_no_base`. Without this, the next draft would read the
  whole pre-compaction conversation back into the slot.
- **Drafts wait while any conversation is mid-turn.** With one slot, a draft read between two
  requests of another session's turn would push that conversation out, and its next request would
  read everything again. So every draft, `/ahead/open` reads included, is held while any session has
  a reply streaming, or has a reply that ended in tool calls less than 120 s ago (its tools are
  running). The 120 s bound keeps a rejected or abandoned tool call from holding everyone forever.
  A session's own draft also waits for its own turn to end with a final reply. Held drafts go out,
  oldest first, once no turn is open.
- **One worker, newest draft wins.** A single worker thread sends the drafts. A newer draft for a
  session replaces one that is still waiting or held. A draft whose body equals the last one read
  is not sent again.
- **Undo.** The plugin reports how many messages the next request will carry: the messages before
  the revert point when an undo is in effect, since the TUI keeps reverted messages until the next
  prompt. After a reply, the highest count reported for the session is remembered. A draft with a
  lower count comes after an undo, and its history no longer exists, so it is not sent
  (`drafts_no_base`). The session's next real request becomes the new base.
- **New sessions.** A session the sidecar has not seen a request from gets the newest top-level
  request from the same working directory: every leading system message and the tools, plus the
  draft. Subagent (task tool) requests carry `x-parent-session-id` and have their own agent prompt
  and tools, so they never become this base. This happens only when the caller says the session is
  empty (`"messages": 0`). Otherwise nothing is sent: a session reopened from history would otherwise
  have its conversation pushed out of the slot.
- **Self-check.** When a session's next real request arrives, the sidecar compares it with the body
  the last draft predicted. The result is logged and counted:
  - `context`: something before the draft changed (system prompt, tools, history, the rebuilt reply).
    This is the detector for an unstable prompt prefix.
  - `draft`: the message itself differs (edited after the draft, or sent as a parts array because of
    an attachment or a plan or build-switch reminder).
- **Fail-open.** Any exception in this logic is logged and counted. A proxied request never sees it.
  `--no-ahead` turns all of it off, which makes the sidecar a pure pass-through (the A/B baseline).
- **Logging never stalls a request.** Request threads only queue log lines. One writer thread
  writes them to stderr and the `--log` file. If the console stops taking output (a QuickEdit
  selection in the console window, or a pipe nobody reads), only that thread waits. When its queue
  of 4,096 lines is full, new lines are dropped and counted (`log_lines_dropped` in the stats).
- **Nothing you wrote is written anywhere.** Drafts are held in memory only. Log lines carry lengths,
  statuses and token counts. A mismatch is logged as the message index, role, field, character
  position, each side's length and a 12-digit SHA-256 prefix. An excerpt of each side (60
  characters around the difference) is kept only in `/ahead/stats` memory, and only when the
  difference lies outside every user message: in the system prompt, the tools, a reply or a tool
  result.

## The expert index and Prediction++ (optional)

Two more sidecar flags, both off by default, for a Basalt server that runs its expert index
(`"expert-index": true` in the model entry, and `--expert-index-kinds` for the lookup by a reply's
place in the turn). Without that server setting they cost a little and gain nothing.

- **`--expert-index`.** The server's index learns nothing from a request that names no project, so
  the sidecar names one: the session's working directory, as the header `x-basalt-project`.
  - It is added to every conversation request forwarded, to every draft read and to every rehearsal.
    This is the one change the proxy ever makes to a request. A request that already carries the
    header is left alone, and so are title and compaction requests (another kind of work).
  - `/ahead/open` also announces the project (`POST /v1/project/open`) before its read, so the
    project's experts are placed before the first keystroke. A session in a directory the sidecar
    has seen no request of is still announced.
  - A working directory with a character outside Latin-1 cannot go in a header and is not named.
- **`--rehearse` (Prediction++; turns `--expert-index` on).** After a draft is read, the sidecar sends
  the request opencode would send for it now to `/v1/chat/completions`, with `"fork": true` and the
  token cap lowered to `--rehearse-max-tokens` (default 256). The server generates the reply that
  would open the turn, puts the conversation back where the draft read left it, and keeps where that
  reply routed as the session's prediction for the next placement.
  - A draft is rehearsed once it is 12 characters long, and again only after it changed by 24
    characters, counted from the first character that differs.
  - Any request opencode sends stops a running rehearsal at once: the sidecar closes its socket,
    which the server takes as the client leaving. A newer draft of the same session stops one that
    has not started to generate and lets one that has finish.
  - The reply is read and thrown away. Only its finish reason and its number of tool calls are
    logged.

`/ahead/stats` counts the announces and the rehearsals by outcome (`announces`, `rehearsals`:
`done`, `cut`, `error`, `http_NNN`).

**What this is measured on.** In the benchmark harness, read-ahead with the lookup and the rehearsal
took the first token from 412 ms to 114 ms at the median and the reply that opens a turn from 165.6
to 288.2 tokens per second on one card (the paper in the research repository, the section on the reply that opens a turn). Those
figures are the harness's, not opencode's. **The sidecar's version has only been run against the
scripted upstream of `tests/test_rehearse.py`, not against an engine.** Two things differ from the
harness: its rehearsals ran under a typing replay with a 1 ms timer, and it ran the rehearsed
reply's read-only tool calls ahead and kept their results. opencode runs its own tools, so the
sidecar hands nothing of the reply over.

## Install

Nothing in this repository changes your opencode config. These are the edits to make by hand.
`<clients>` below is the folder this repository is cloned into.

### 1. Run a Basalt server that has the endpoint

The endpoint is in the Basalt fork [Kemerd/basalt-typ-spec](https://github.com/Kemerd/basalt-typ-spec)
until it is merged upstream. Build it as Basalt's own docs describe and start it with your usual
config on port 8080:

```bat
bin\basalt.exe serve --config basalt_config.json
```

Check that it is the right build: `curl.exe -s http://127.0.0.1:8080/props` must list
`"ahead_prefill"` under `basalt.capabilities`. A build without the endpoint answers the drafts with
404. The sidecar counts those as `http_404` and keeps proxying normally.

Optional: with one slot and the default settings, a request from another conversation wipes the
main one from the slot. The LOG measured 3.3 s to re-read against 0.11 to 0.15 s with
`"conversation-cache-mib": 8192` in the `engine` section. That covers opencode's title request
and any draft that turns out wrong. These figures come from the harness, not from opencode.

### 2. Start the sidecar

```bat
python <clients>\opencode\sidecar\ahead_sidecar.py --listen 127.0.0.1:8081 --upstream http://127.0.0.1:8080
```

| Flag | What it does |
|---|---|
| `--log FILE` | Also appends the log lines to a file. |
| `--quiet` | Keeps stderr silent. |
| `--no-ahead` | Pure pass-through. |
| `--ahead-timeout S` | Timeout for one `/v1/ahead/prefill` call (default 60 s). |
| `--expert-index` | Names each session's working directory as its project and announces a session's open (see above). |
| `--rehearse` | Prediction++: rehearses the reply for each draft read (see above). Turns `--expert-index` on. |
| `--rehearse-max-tokens N` | Most tokens a rehearsed reply may run to (default 256). |

Stop the sidecar with Ctrl+C.

### 3. Point opencode's provider at the sidecar

In `%USERPROFILE%\.config\opencode\opencode.json`, change only the `baseURL` of the `basalt`
provider. Leave everything else as it is:

```json
"options": {
  "baseURL": "http://127.0.0.1:8081/v1",
  "apiKey": "local-basalt"
}
```

### 4. Load the TUI plugin

In `%USERPROFILE%\.config\opencode\tui.json`, add the second entry. The `live-tps` line is the one
already there:

```json
{
  "$schema": "https://opencode.ai/tui.json",
  "plugin": [
    "./plugins/live-tps.tsx",
    ["<clients>/opencode/plugin/basalt-ahead.tsx", { "sidecar": "http://127.0.0.1:8081" }]
  ]
}
```

The absolute path is the form tested in the live run. You can also copy the file into `plugins\` and
write `"./plugins/basalt-ahead.tsx"`. If `sidecar` is omitted, the plugin uses
`http://127.0.0.1:8081`.

### 5. Session header (optional on 1.19.5)

opencode 1.19.5 already sends `X-Session-Id`, `x-session-affinity` and `x-opencode-session-id` with
the session's own id on every model request, the title request included. This was verified in the
captures. Basalt reads the first two, so you do not need the server plugin. To pin the header anyway,
add this to `opencode.json`:

```json
"plugin": ["<clients>/opencode/plugin/basalt-session-header.ts"]
```

Do not also copy the file into `plugins\`, because opencode loads `plugins/*.ts` from the config
folder on its own. The plugin writes exactly `X-Session-Id`, the same key opencode uses, so the value
is replaced. A lowercase `x-session-id` would be a second key, and fetch would join the two into
`ses_x, ses_x`, which Basalt would read as a different session.

## Confirm it works

Open opencode, send one message, then type a second one and pause:

```bat
curl.exe -s http://127.0.0.1:8081/ahead/stats
```

Totals first, then one entry per session:

| Field | What it counts |
|---|---|
| `requests_main`, `requests_side` | Conversation requests, and title or other side requests |
| `history_resets` | Side requests other than the title (compactions) that dropped the session's base |
| `drafts_received` | Calls from the plugin |
| `drafts_sent` | Bodies posted to `/v1/ahead/prefill` |
| `drafts_held` | Drafts that waited while a session was mid-turn |
| `drafts_replaced` | Waiting or held drafts that a newer one replaced |
| `drafts_unchanged` | Drafts skipped because the body was identical to the last one read |
| `drafts_no_base` | Drafts with nothing to build on: no request seen, a compaction, or an undo |
| `drafts_dropped` | Waiting or held drafts that a real request made pointless |
| `replies` | Basalt's answers by status (`done`, `skipped`, `cancelled`, `error`, `http_NNN`), each with `count`, `read_tokens` and `ms` |
| `predictions_checked`, `predictions_prefix` | Predictions compared with the real next request, and how many were a true prefix |
| `mismatches_context`, `mismatches_draft` | Failed predictions by kind |
| `last_mismatch` | Message index (-1 for a top-level field), role, field, kind, character position, each side's length and short hash. For a difference outside every user message, also an `excerpt` of each side (this field only; never logged) |

At the top level, `log_lines_dropped` counts log lines dropped because the console was not taking
output.

What to expect on the real engine. These are estimates from the GPU measurements in the research repository's `docs/LOG.md`.
They were not measured through opencode.

- **When a session's prompt mounts or a reply ends** there is one `/ahead/open` read. In a fresh
  session it covers opencode's system prompt and tools, about 14K tokens, which is roughly 3 to 4 s of
  idle GPU time if the 5.5K-tokens-in-1.4 s rate holds. After a reply it covers only the re-rendered
  finished turn.
- **While typing**, each pause adds a `done` read of a few tokens in tens of ms.
- **On a paste**, one larger read.
- **`skipped`** means Basalt was busy, asleep or swapping. It is normal and harmless.
- **`predictions_prefix` should equal `predictions_checked`**, except for:
  - one `context` mismatch per session on its first turn after opencode restarts (see below);
  - one `context` mismatch on `tools` when a session switches between the plan and build agents;
  - a `draft` mismatch for messages with attachments, and for every message sent in the plan agent
    or in build after a plan reply (see "Known limits").

The sidecar logs one line per reply and per draft, and a `prediction ... prefix=yes|no` line for each
check.

## Turn it off

- Remove the `basalt-ahead.tsx` entry from `tui.json`. No more drafts are sent, and the proxy keeps
  working.
- Or restart the sidecar with `--no-ahead`. Everything is forwarded and nothing is read ahead. This
  is the baseline for an A/B comparison.
- Or set `baseURL` back to `http://127.0.0.1:8080/v1` to bypass the sidecar entirely.

## Tests

```bat
cd /d <clients>\opencode\tests
python -m unittest -v
```

The tests bind ports 18205 to 18229 only.

| File | What it checks |
|---|---|
| `test_proxy.py` | Streaming byte for byte with no buffering (the upstream holds the rest back until the client has the first piece); headers and body forwarded unchanged; keep-alive; a client hang-up reaching the upstream within 3 s; a 502 when the upstream is down, and when it breaks off while the request is being sent; fail-open when the request hook, the stream parser or the reply hook raises, or when the stream is malformed. |
| `test_ahead.py` | The prediction rule; newest draft wins; identical drafts not resent; a draft sent during a reply held until it ends; a turn that ended in tool calls; drafts and open reads of other sessions held while a session streams or runs tools, and released when the tool-call window runs out; a compaction dropping the base; an undone turn not read ahead; a subagent never becoming the directory base, and every leading system message copied; plan reminders left out of the resent history, unknown dropped parts learned from traffic, saved reminder-shaped parts kept; new sessions; `/ahead/open`; sessions with unseen history left alone; the title request ignored; the mismatch detector on a doctored system prompt; an edited draft reported without its text; no user text in the log file for an undo-shaped mismatch; a blocked console never stalling a request; `--no-ahead` sending nothing to `/v1/ahead/prefill`. |
| `test_rehearse.py` | `--expert-index`: the project header on a forwarded conversation request and nothing else changed; none on a title request; a client's own header kept; the announce before an open read, and for a directory never seen. `--rehearse`: the rehearsal is the read's body with the fork mark and the lower cap; short drafts and small changes not rehearsed; a real request stopping a generating rehearsal; a newer draft stopping one that has not generated and waiting for one that has; nothing rehearsed while a turn is open. Neither flag: nothing named, announced or rehearsed. |
| `test_replay.py` | Replays the 22 captured opencode 1.19.5 requests in `tests/captures` through the sidecar (see below), and the plan session alone. |
| `test_plugin.py` | Runs the TUI plugin's `tui` entry under Node (`plugin_harness.mjs`; Node 22.18 or later runs the TypeScript by stripping types, otherwise the test is skipped) against a scripted host whose prompt expands pastes as opencode 1.19.5's does. A paste holding `$$`, `$&`, `$'` and `` $` `` reaches the draft exactly as submit sends it; a paste without a paste event goes out only when the prompt's own expansion is provably exact; the message count stops at an undo's revert point. |
| `test_mock_basalt.py` | Runs Basalt's own server with `--mock-engine` on 18206 and 18207 (the Basalt checkout named by `BASALT_TREE`; skipped without it). Basalt accepts the sidecar's bodies (its own checks and the model's chat template, using the tokenizer folder named by `BASALT_TOKENIZER`; that part is skipped without it), answers `done` with tokens read, and its streams pass through intact. |

The replay test posts each typed message as a draft before the real request. Each turn's result:

- **5 turns: the body read ahead is byte-identical to what opencode sent.** These include the
  first turn of a new session.
- **3 turns from separate `opencode run` processes: a `context` mismatch** in the system prompt.
- **1 turn with an attached file: a `draft` mismatch.**
- **1 turn from the TUI path (11 tools against 10): a `context` mismatch on `tools`.**
- **The plan session (phase-f, captured from one `opencode serve` process):**
  - its first turn, a new session in another process: a `context` mismatch;
  - the second plan turn and the second build turn: everything before the user's message is
    byte-identical, and the message itself is a `draft` mismatch (it carries the reminder);
  - the switch from plan to build: a `context` mismatch on `tools`, since the two agents' tools
    differ.
- **The 4 title requests are ignored.**

## What was verified, and how

Verified by running:

- **The unit, replay, plugin and mock-server tests.** All 44 pass in about 25 s.
- **The plan and build reminders, in captured traffic.** A capture script ran one
  `opencode serve` in the lab (its own XDG directories) behind the capture proxy and Basalt's mock
  server, and sent two plan messages and two build messages in one session (`tests/captures/phase-f`).
  Each request's newest user message was a two-part array (the text, then the reminder), and every
  earlier user message was a plain string.
- **The plugin under Node against a scripted host** (`test_plugin.py`). The host's prompt reproduces
  opencode's `expandPastedTextPlaceholders`. With the old expansion through `getClipboardText`, the
  same harness fails on the `$` paste.
- **A live opencode 1.19.5 TUI.** It ran under a Windows pseudo console driven by a script
  with its own config and data directories (`XDG_*`) and a project of its own. Behind it were this
  sidecar and Basalt's mock server with the model's tokenizer. With the unwrapped plugin loaded from
  `tui.json`:
  - After the first reply, the plugin sent `/ahead/open` and the sidecar read the finished turn.
  - Typing `Now explain the debou` and pausing sent a 21-character draft.
  - A bracketed paste of 24 lines arrived as a paste event. The prompt showed `[Pasted ~24 lines]`
    and the plugin sent the expanded text at once (1,777 characters).
  - More typing sent a 1,790-character draft.
  - Enter sent the real request. The sidecar logged `prediction ... prefix=yes`.
  - After the reply, another `/ahead/open` went out.
  - Basalt (mock) answered `done` to every read, with no internal errors.
- **An opencode restart with `--continue` in the same session.** The plugin's open read was skipped
  as unchanged. The next draft's check reported `prefix=no index=0 field=content kind=context` at
  character 17,659, inside the skills block's `<location>` lines. This is the cross-process
  instability that research found.
- **The server plugin, through `opencode run` in a lab project.** Its hook ran on the title and main
  requests (checked with a lab-only probe wrapper), and each request still carried a single
  `x-session-id` value.
- **The TUI plugin typechecks against the installed `@opencode-ai/plugin` 1.19.5 declarations**
  (TypeScript 5.9.2 from VS Code). The `@opentui` types are
  stubbed because they are not installed there.

Not verified:

- **The real engine on the GPU.** Every Basalt answer above came from the mock. Its `read_tokens`,
  `reused_tokens` (always 0) and `ms` (always 1.0) are not engine figures. Not seen on real hardware:
  how the engine adopts or stops a draft when the real request arrives, the time saved, and how the
  title request interacts with a draft.
- **opencode 2.x.** The `setup` entry follows the 2.4.3 sources. It has never been loaded.
- **Switching sessions from the session list, and the first-message draft from the home screen.**
  The plugin attaches on the same focus-and-traits path that was exercised when a prompt mounted in
  the live run, but a switch was not driven.
- **Typing while a reply streams.** The plugin waits for `session.idle` and the sidecar holds the
  draft. Both are unit-tested only; the mock replied too fast to type during a reply.
- **A paste delivered as plain keystrokes (no bracketed paste).** The plugin treats a jump of 64 or
  more characters as a paste. That path was not exercised live.
- **The fixes since the live run, in a live TUI.** These were not driven in a real TUI: the
  recording of bracketed pastes from the renderer's paste event, the message count after `/undo`
  (read from the session's `revert` field), and holding drafts while another session is mid-turn.
  They are covered by the tests above only.
- **`/compact` and subagents through the sidecar.** The compaction reset and the subagent rule
  follow the 1.19.5 sources (`session/compaction.ts`, `session/llm/request.ts`) and the tests. No
  compaction or task-tool request was captured.
- **What Basalt does with a plan-mode message.** The sidecar reads the draft as a string, and the
  real message is a parts array with the reminder. Whether Basalt's chat template renders the two
  with the same leading tokens, so that the draft's tokens are reused, was not checked.

## Known limits

- **After an opencode restart, the first turn in an existing session reads part of the system prompt
  twice.** opencode rebuilds the system prompt in each process. The skills block lists skills from
  `%USERPROFILE%\.claude\skills\synced`, which holds several copies of each skill, and which copy's
  `<location>` is printed changes per process. So the draft read in that turn diverges from about
  character 17.6K of the system prompt, and the rest of the system prompt is read twice. The sidecar
  picks up the new system prompt from that turn's real request. Removing the duplicate skill copies
  would remove the cause; that folder was not touched.
- **A session's first message is never read ahead.** On the home screen there is no session id
  until enter.
- **Some sessions get no read ahead until their first request passes through the sidecar:**
  - a session opened from history that the sidecar has not seen (for example, after restarting the
    sidecar);
  - a session whose last turn ended without a final reply (a rejected tool call or an aborted reply);
  - a session right after a compaction or an undo.
- **Messages with attachments are mismatches.** `@file` mentions, attached files and editor context
  make opencode send the message as a parts array, so the check reports a `draft` mismatch and the
  read is wasted past the divergence. Images are not supported by Basalt drafts at all.
- **In the plan agent, and in build after a plan reply, each message is a `draft` mismatch.** opencode
  sends the message being written as a parts array (the text, then the reminder), while Basalt reads
  a draft only as a string. The history before it, which is most of the prompt, still matches and is
  read ahead.
- **A turn whose tool calls get no answer holds every draft for up to 120 s.** A rejected or
  abandoned tool call looks like running tools until then. The session's own drafts wait until its
  next real request.
- **Some pastes are not read ahead.** A paste that came without a bracketed-paste event (the paste
  command) is read only when its text has no `$`, since the prompt's own expansion alters `$`
  sequences. An SVG pasted as a file path, and two pastes of different text with the same line count
  shown at once, are not read either.
- **A rehearsal's tool calls are not run ahead.** The benchmark harness ran the rehearsed reply's
  read-only tool calls and kept their results for the turn. opencode runs its own tools, so the
  sidecar cannot hand a result over; the rehearsal only tells the server where the reply routes.
- **Some input is never read ahead:** shell mode (`!`), `/commands`, and `opencode run` (the plugin
  runs only in the TUI).
- **The title request runs in the conversation's own session.** opencode sends it with the same
  session id and `reasoning_effort: "high"` just before each new session's first turn. The sidecar
  passes it through unchanged.
- **Basalt's documentation is wrong about opencode's session header.** `docs/running.md` on the
  branch says opencode's `X-Session-Id` names the parent session. In 1.19.5 it is the session's own
  id; subagents add `x-parent-session-id`.

// Drives the basalt-ahead TUI plugin (its 1.x `tui` entry) against a scripted
// host: a renderer with a focused prompt textarea, the TUI state and event
// bus, and a fetch that records what the plugin posts to the sidecar.
//
//     node plugin_harness.mjs <plugin copied to a .mts file>
//
// The prompt stand-in behaves as opencode 1.19.5's does: a summarised paste is
// shown as "[Pasted ~N lines]", and getClipboardText expands placeholders with
// String.prototype.replace (prompt/part.ts expandPastedTextPlaceholders).
// Prints one line per check and exits 1 when any fails.

import { pathToFileURL } from "node:url"

const pluginPath = process.argv[2]
if (!pluginPath) {
  console.log("usage: node plugin_harness.mjs <plugin.mts>")
  process.exit(2)
}

// ---------------------------------------------------------------------------
// Checks
// ---------------------------------------------------------------------------

let failures = 0
function check(name, ok, detail) {
  if (!ok) failures++
  // JSON.stringify with ASCII escapes keeps the console output ASCII only.
  const shown = detail === undefined ? "" : " " + JSON.stringify(detail).replace(/[^\x20-\x7e]/g, (c) =>
    "\\u" + c.charCodeAt(0).toString(16).padStart(4, "0"))
  console.log(`${ok ? "ok  " : "FAIL"} ${name}${ok ? "" : shown}`)
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))

// ---------------------------------------------------------------------------
// A tiny event emitter with the on/off shape the plugin feature-checks
// ---------------------------------------------------------------------------

function emitter() {
  const handlers = new Map()
  return {
    on(name, fn) {
      if (!handlers.has(name)) handlers.set(name, new Set())
      handlers.get(name).add(fn)
    },
    off(name, fn) {
      handlers.get(name)?.delete(fn)
    },
    emit(name, ...args) {
      for (const fn of [...(handlers.get(name) ?? [])]) fn(...args)
    },
  }
}

// ---------------------------------------------------------------------------
// The scripted host
// ---------------------------------------------------------------------------

// opencode 1.19.5 prompt/part.ts, as shipped: the replacement string is subject to "$" patterns.
function expandPastedTextPlaceholders(text, parts) {
  return parts.reduce((result, part) => result.replace(part.source.text.value, part.text), text)
}

// The prompt textarea: its text, the prompt's paste parts, and its edit buffer's events.
const buffer = emitter()
const prompt = {
  traits: { owner: "opencode", role: "prompt" },
  isDestroyed: false,
  text: "",
  parts: [],
  get plainText() {
    return this.text
  },
  editBuffer: buffer,
  getClipboardText(text) {
    return expandPastedTextPlaceholders(text, this.parts)
  },
}

// Set the prompt's text and tell the listeners, as a keystroke or an insert does.
function setText(text) {
  prompt.text = text
  buffer.emit("content-changed")
}

// A bracketed paste the way the prompt handles one: the renderer's paste event goes out first,
// then the prompt stores the normalised, trimmed text and shows a placeholder for it.
function bracketedPaste(before, raw, after, withEvent = true) {
  if (withEvent) renderer.keyInput.emit("paste", { type: "paste", bytes: new TextEncoder().encode(raw) })
  const text = raw.replace(/\r\n/g, "\n").replace(/\r/g, "\n").trim()
  const placeholder = `[Pasted ~${(text.match(/\n/g)?.length ?? 0) + 1} lines]`
  prompt.parts.push({ type: "text", text, source: { text: { start: before.length, end: before.length + placeholder.length, value: placeholder } } })
  setText(before + placeholder + " " + after)
  return { text, placeholder }
}

const renderer = Object.assign(emitter(), { keyInput: emitter(), currentFocusedEditor: prompt })

const SESSION = "ses_harness000000000000000001"
const session = {
  info: { id: SESSION, directory: "L:/lab/proj-x" },
  messages: [],
  status: { type: "idle" },
}

const bus = emitter()
const disposers = []
const api = {
  route: { current: { name: "session", params: { sessionID: SESSION } } },
  state: {
    path: { directory: "L:/lab/proj-x" },
    session: {
      get: (id) => (id === SESSION ? session.info : undefined),
      messages: (id) => (id === SESSION ? session.messages : []),
      status: (id) => (id === SESSION ? session.status : undefined),
    },
  },
  event: {
    on(name, fn) {
      bus.on(name, fn)
      return () => bus.off(name, fn)
    },
  },
  lifecycle: { onDispose: (fn) => disposers.push(fn) },
  renderer,
}

// Every POST the plugin makes, as {path, body}.
const posts = []
globalThis.fetch = async (url, init) => {
  posts.push({ path: new URL(url).pathname, body: JSON.parse(init.body) })
  return { ok: true, arrayBuffer: async () => new ArrayBuffer(0) }
}
const drafts = () => posts.filter((p) => p.path === "/ahead/draft").map((p) => p.body)

// ---------------------------------------------------------------------------
// The run
// ---------------------------------------------------------------------------

const plugin = (await import(pathToFileURL(pluginPath).href)).default
check("default export has tui and setup", typeof plugin?.tui === "function" && typeof plugin?.setup === "function")

// Two finished turns in the session.
session.messages = [{ id: "msg_1", role: "user" }, { id: "msg_2", role: "assistant" },
                    { id: "msg_3", role: "user" }, { id: "msg_4", role: "assistant" }]
await plugin.tui(api, { sidecar: "http://127.0.0.1:18229" })
await sleep(150)
const open = posts.find((p) => p.path === "/ahead/open")
check("the mounted prompt asks for an open read", !!open, posts)
check("the open read carries the session's message count", open?.body?.messages === 4, open?.body)

// 1. A bracketed paste holding every "$" pattern, with CRLF line ends.
const raw = "echo $$ and $& here\r\nprintf '%s' \"$'\\n'\" end\r\nlast $` line $1\r\n"
const p1 = bracketedPaste("fix this ", raw, "")
await sleep(150)
const want1 = "fix this " + p1.text + " "
const buggy = prompt.getClipboardText(prompt.text)
check("opencode's own expansion alters such a paste", buggy !== want1)
check("the draft holds the pasted text exactly as submit sends it", drafts().at(-1)?.text === want1,
      { got: drafts().at(-1)?.text, want: want1 })
check("the draft is marked as a paste", drafts().at(-1)?.paste === true)

// 2. Typing after the paste keeps the expansion exact.
setText(prompt.text + "please")
await sleep(550)
check("typing after a paste keeps it exact", drafts().at(-1)?.text === want1 + "please", drafts().at(-1)?.text)

// 3. A paste with no event (the paste command) and a "$" in it: no exact expansion, so no draft.
setText("")
prompt.parts = []
await sleep(50)
const before3 = drafts().length
bracketedPaste("run ", "a $$ b\nc\nd", "", false)
await sleep(550)
check("a paste without an event that holds a $ sends nothing", drafts().length === before3, drafts().slice(before3))

// 4. A paste with no event and no "$": the prompt's own expansion is exact, so it is used.
setText("")
prompt.parts = []
await sleep(50)
const p4 = bracketedPaste("see ", "line one\nline two\nline three", "", false)
await sleep(550)
check("a paste without an event and no $ is read through the prompt", drafts().at(-1)?.text === "see " + p4.text + " ",
      drafts().at(-1)?.text)

// 5. An undo: the TUI keeps the reverted messages, the request carries those before the revert point.
setText("")
prompt.parts = []
session.info = { ...session.info, revert: { messageID: "msg_3" } }
setText("try that again")
await sleep(550)
check("after an undo the count stops at the revert point", drafts().at(-1)?.messages === 2, drafts().at(-1))
session.info = { ...session.info, revert: { messageID: "msg_1" } }
setText("try that again, all of it")
await sleep(550)
check("an undo of every message reports 0", drafts().at(-1)?.messages === 0, drafts().at(-1))

for (const fn of disposers) fn()
console.log(`posts: ${posts.length}`)
process.exit(failures ? 1 : 0)

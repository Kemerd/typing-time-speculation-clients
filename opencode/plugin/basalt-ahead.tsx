//
// basalt-ahead: sends the message being typed in opencode's prompt to the
// Basalt ahead sidecar, which reads it into the conversation before enter.
//
// One file, two plugin APIs, as live-tps.tsx does:
//   * OpenCode 1.18/1.19: listed in the "plugin" array of tui.json; the 1.x
//     loader calls `tui` and ignores the extra `setup` key.
//   * OpenCode 2.x: `setup(ctx)` wires the same watcher into the 2.x context.
//
// How the draft is read. A plugin cannot get the prompt's own handle without
// replacing the prompt, so the watcher observes the prompt's textarea from
// outside, through the renderer:
//   * the renderer's "focused_editor" event hands over each textarea that
//     takes focus; the prompt's is the one tagged traits {owner: "opencode",
//     role: "prompt"} (dialogs and question boxes carry no such tags). The
//     prompt takes focus before it sets those traits, so an untagged textarea
//     is watched ("traits-changed") until it turns out to be the prompt;
//   * its edit buffer emits "content-changed" to any number of listeners, so
//     listening never interferes with the prompt's own handler;
//   * the text is read once per pause. A "[Pasted ~N lines]" placeholder is
//     replaced by the text of the bracketed paste that made it, recorded from
//     the renderer's "paste" event and normalised as the prompt stores it, so
//     the draft is exactly what submit sends (it splices pasted text in as it
//     is). The prompt's own getClipboardText is not used for that: it expands
//     through String.prototype.replace, which rewrites "$$", "$&", "$'" and
//     "$`" inside the pasted text. It only serves as a check, and as the
//     source of a paste that came without an event (the paste command) when
//     its expansion provably contains no "$". A placeholder that cannot be
//     resolved exactly means no draft is sent.
// These are opentui internals, not documented plugin API: every one of them is
// feature-checked, and a missing one turns the plugin into a no-op.
//
// When a draft goes out:
//   * 400 ms after the last change (a typing pause);
//   * at once after a paste (the terminal's paste event, or a jump in length);
//   * when a session's prompt mounts (session opened or switched), and when a
//     session goes idle after a reply: an empty prompt then asks the sidecar
//     to read the finished turn ahead (/ahead/open);
//   * never while the session's reply is streaming, never for shell mode or a
//     /command, and never twice for the same text. Whether another session
//     is mid-turn is the sidecar's call: it sees every session's requests, and
//     holds the draft until no turn is open.
//
// Every network call is fire-and-forget with a short timeout. Failures are
// counted, never shown, and nothing here can throw into the host.
//

import type { TuiPluginApi, TuiPluginMeta } from "@opencode-ai/plugin/tui"

// ---------------------------------------------------------------------------
// Tuning
// ---------------------------------------------------------------------------

// Quiet time after the last keystroke before the draft is read.
const PAUSE_MS = 400

// Characters added by a single change that count as a paste.
const PASTE_JUMP = 64

// A paste is read after this delay: the prompt records the pasted part right
// after inserting its placeholder, and the expansion needs that part.
const PASTE_SETTLE_MS = 30

// Delay before reading a prompt that just mounted, so the route and the
// session data reflect the session it belongs to.
const OPEN_SETTLE_MS = 60

// Longest time one call to the sidecar may take (it answers 202 at once).
const REQUEST_TIMEOUT_MS = 1500

// After this many failures in a row, sending pauses for BACKOFF_MS.
const FAILURES_BEFORE_BACKOFF = 3
const BACKOFF_MS = 15000

const DEFAULT_SIDECAR = "http://127.0.0.1:8081"

// Pastes remembered for the prompt being watched (the oldest is forgotten first).
const MAX_PASTES = 16

// The placeholder the prompt shows for a summarised paste (opencode 1.19.5 pasteInputText).
const PASTE_PLACEHOLDER_RE = /\[Pasted ~\d+ lines\]/g

// The placeholder of an SVG file pasted as a path: its text is the file's, which only the prompt knows.
const SVG_PLACEHOLDER_RE = /\[SVG: [^\]]*\]/

// ---------------------------------------------------------------------------
// Types (the parts of the host this plugin touches, all optional)
// ---------------------------------------------------------------------------

type Reason = "pause" | "paste" | "open" | "idle"

// The session a draft belongs to, as the host describes it right now.
type SessionRef = {
  id: string
  directory?: string
  // Messages of the session the next request will carry (those before an undo's revert point).
  // Left out while the TUI holds no messages for it, which may only mean they are not loaded yet.
  messages?: number
}

// One bracketed paste: the placeholder the prompt shows for it and the text that placeholder stands for.
type Paste = { placeholder: string; text: string }

// What the watcher needs from the host, filled in differently by 1.x and 2.x.
type Host = {
  renderer: any
  session: () => SessionRef | undefined
  busy: (sessionID: string) => boolean
}

// ---------------------------------------------------------------------------
// Reading the prompt
// ---------------------------------------------------------------------------

// The host prompt's textarea carries these traits; nothing else does.
function isPromptEditor(r: any): boolean {
  return !!r && !r.isDestroyed && r.traits?.owner === "opencode" && r.traits?.role === "prompt"
}

// A /command as the first word (the host runs it instead of sending a message).
// A message that starts with a path such as /usr/lib/x has a second slash and is not one.
const COMMAND_RE = /^\/[^\s/]+(\s|$)/

// A bracketed paste's text as the prompt stores it: "\r\n" and "\r" become
// "\n", then the ends are trimmed. Undefined for an event without text.
function pastedText(event: any): string | undefined {
  let raw: unknown
  try {
    if (event?.bytes instanceof Uint8Array) raw = new TextDecoder().decode(event.bytes)
    else raw = event?.text
  } catch {
    return undefined
  }
  if (typeof raw !== "string") return undefined
  return raw.replace(/\r\n/g, "\n").replace(/\r/g, "\n").trim()
}

// The placeholder the prompt shows for a summarised paste of this text.
function placeholderFor(text: string): string {
  return `[Pasted ~${(text.match(/\n/g)?.length ?? 0) + 1} lines]`
}

// The text the prompt holds for the first paste shown as `placeholder`, when
// its getClipboardText gives it back unaltered; undefined otherwise. That
// expansion runs through String.prototype.replace, so the placeholder is
// wrapped in two sentinels: each "$" pattern then leaves a trace ("$$" a "$",
// "$&" the placeholder, "$`" and "$'" a sentinel), and an answer with no trace
// is the pasted text exactly.
function probePaste(r: any, placeholder: string): string | undefined {
  if (typeof r?.getClipboardText !== "function") return undefined
  let got: unknown
  try {
    got = r.getClipboardText("\u0001" + placeholder + "\u0002")
  } catch {
    return undefined
  }
  if (typeof got !== "string" || got.length < 2 || !got.startsWith("\u0001") || !got.endsWith("\u0002")) return undefined
  const inner = got.slice(1, -1)
  if (inner === placeholder || inner.includes(placeholder)) return undefined
  if (inner.includes("$") || inner.includes("\u0001") || inner.includes("\u0002")) return undefined
  return inner
}

// The prompt's text with each paste placeholder replaced by the text it
// stands for, spliced in as it is (no "$" patterns), as submit does; undefined
// when a placeholder cannot be resolved for certain.
function expandPastes(r: any, raw: string, pastes: readonly Paste[]): string | undefined {
  if (SVG_PLACEHOLDER_RE.test(raw)) return undefined
  const found = raw.match(PASTE_PLACEHOLDER_RE)
  if (!found) return raw
  const texts = new Map<string, string>()
  for (const placeholder of new Set(found)) {
    // The recorded pastes this placeholder can stand for; more than one text is ambiguous.
    const recorded = new Set(pastes.filter((p) => p.placeholder === placeholder).map((p) => p.text))
    const probed = probePaste(r, placeholder)
    let text: string | undefined
    if (recorded.size === 1) {
      text = recorded.values().next().value
      // The prompt holds a different paste under the same placeholder: not certain which one shows.
      if (probed !== undefined && probed !== text) return undefined
    } else if (recorded.size === 0 && found.filter((p) => p === placeholder).length === 1) {
      // A paste that came without an event (the paste command): only an exact expansion will do.
      text = probed
    }
    if (text === undefined) return undefined
    texts.set(placeholder, text)
  }
  // A function replacer inserts the text literally.
  return raw.replace(PASTE_PLACEHOLDER_RE, (m) => texts.get(m) ?? m)
}

// The draft exactly as the prompt would send it, or undefined when there is
// nothing to read ahead (no prompt, shell mode, a /command, a paste that
// cannot be expanded exactly).
function readDraft(r: any, pastes: readonly Paste[]): string | undefined {
  if (!r || r.isDestroyed) return undefined
  if (r.traits?.status === "SHELL") return undefined
  let raw: unknown
  try {
    raw = r.plainText
  } catch {
    return undefined
  }
  if (typeof raw !== "string") return undefined
  const text = expandPastes(r, raw, pastes)
  if (text === undefined) return undefined
  if (COMMAND_RE.test(text)) return undefined
  return text
}

// ---------------------------------------------------------------------------
// The sidecar client: fire-and-forget POSTs with a timeout and a backoff
// ---------------------------------------------------------------------------

function createClient(base: string) {
  const root = base.replace(/\/+$/, "")
  const counts = { sent: 0, failed: 0 }
  let failedInRow = 0
  let pausedUntil = 0

  function post(path: string, payload: Record<string, unknown>): boolean {
    if (Date.now() < pausedUntil) return false
    try {
      const signal =
        typeof AbortSignal !== "undefined" && typeof (AbortSignal as any).timeout === "function"
          ? (AbortSignal as any).timeout(REQUEST_TIMEOUT_MS)
          : undefined
      const pending = fetch(root + path, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
        signal,
      })
      pending
        .then((res) => {
          // The answer is a few bytes of JSON; drain it so the connection is reused.
          res.arrayBuffer().catch(() => undefined)
          if (res.ok) {
            counts.sent++
            failedInRow = 0
          } else fail()
        })
        .catch(() => fail())
      return true
    } catch {
      fail()
      return false
    }
  }

  function fail() {
    counts.failed++
    failedInRow++
    if (failedInRow >= FAILURES_BEFORE_BACKOFF) {
      pausedUntil = Date.now() + BACKOFF_MS
      failedInRow = 0
    }
  }

  return { post, counts }
}

// ---------------------------------------------------------------------------
// The watcher: one per plugin load, following whichever prompt has focus
// ---------------------------------------------------------------------------

function createWatcher(host: Host, client: ReturnType<typeof createClient>) {
  let editor: any
  let detach: (() => void) | undefined
  let timer: ReturnType<typeof setTimeout> | undefined
  let pastePending = false
  let lastLength = 0
  // The bracketed pastes made since the prompt was last empty, oldest first.
  const pastes: Paste[] = []
  // The last text sent per session; the same text is not sent twice.
  const lastSent = new Map<string, string>()

  // Read the prompt now and send what it holds, if anything changed.
  function fire(why: Reason) {
    timer = undefined
    const session = host.session()
    if (!session || host.busy(session.id)) return
    const text = readDraft(editor, pastes)
    if (text === undefined) return
    const empty = text.trim() === ""
    // An empty prompt is worth a read only when a session opens or a reply has
    // just ended; while typing it means the user cleared the box (or sent it).
    if (empty && why !== "open" && why !== "idle") return
    const key = empty ? "" : text
    if (lastSent.get(session.id) === key) return
    const payload: Record<string, unknown> = { session: session.id, cwd: session.directory ?? "" }
    // 0 is sent too: it then means an undo reverted every message, not "not loaded yet".
    if (typeof session.messages === "number" && session.messages >= 0) payload.messages = session.messages
    const ok = empty
      ? client.post("/ahead/open", payload)
      : client.post("/ahead/draft", { ...payload, text, paste: why === "paste" })
    if (ok) lastSent.set(session.id, key)
  }

  function schedule(why: Reason, ms: number) {
    if (timer) clearTimeout(timer)
    timer = setTimeout(() => {
      try {
        fire(why)
      } catch {
        // a host object that changed shape: skip this read
      }
    }, ms)
  }

  // Each change only restarts the timer; the text is read once per pause.
  function onContent() {
    let length = lastLength
    try {
      const raw = editor?.plainText
      if (typeof raw === "string") length = raw.length
    } catch {
      // keep the previous length
    }
    const jump = length - lastLength
    lastLength = length
    // An empty prompt (sent or cleared) holds no paste any more.
    if (length === 0) pastes.length = 0
    if (pastePending || jump >= PASTE_JUMP) {
      pastePending = false
      schedule("paste", PASTE_SETTLE_MS)
    } else schedule("pause", PAUSE_MS)
  }

  // A newly focused prompt (a session opened or switched) becomes the one watched.
  function attach(r: any) {
    if (r === editor) return
    const buffer = r?.editBuffer
    if (!buffer || typeof buffer.on !== "function" || typeof buffer.off !== "function") return
    detach?.()
    editor = r
    // Pastes belong to the prompt they were made in.
    pastes.length = 0
    try {
      lastLength = typeof r.plainText === "string" ? r.plainText.length : 0
    } catch {
      lastLength = 0
    }
    buffer.on("content-changed", onContent)
    detach = () => {
      try {
        buffer.off("content-changed", onContent)
      } catch {
        // the buffer is already gone with its textarea
      }
    }
    schedule("open", OPEN_SETTLE_MS)
  }

  // A textarea that took focus before its traits were set (the prompt tags itself in an effect
  // that runs after it mounts and focuses) is watched until its traits change.
  let untagged: { r: any; off: () => void } | undefined

  function forgetUntagged() {
    untagged?.off()
    untagged = undefined
  }

  function onFocus(r: any) {
    try {
      if (!r || r === editor) return
      forgetUntagged()
      if (isPromptEditor(r)) {
        attach(r)
        return
      }
      if (typeof r.on !== "function" || typeof r.off !== "function") return
      const onTraits = () => {
        try {
          if (!isPromptEditor(r)) return
          forgetUntagged()
          attach(r)
        } catch {
          // a textarea torn down mid-check
        }
      }
      r.on("traits-changed", onTraits)
      untagged = {
        r,
        off: () => {
          try {
            r.off("traits-changed", onTraits)
          } catch {
            // already destroyed
          }
        },
      }
    } catch {
      // never let a focus change fail inside the renderer
    }
  }

  // The renderer's paste event comes before the prompt's own handler, which then
  // inserts either the text or a placeholder standing for it.
  function onPaste(event: any) {
    pastePending = true
    try {
      const text = pastedText(event)
      if (!text) return
      pastes.push({ placeholder: placeholderFor(text), text })
      if (pastes.length > MAX_PASTES) pastes.shift()
    } catch {
      // an event of an unexpected shape: the paste is read through the prompt instead
    }
  }

  const renderer = host.renderer
  const canFocus = typeof renderer?.on === "function" && typeof renderer?.off === "function"
  const keyInput = renderer?.keyInput
  const canPaste = typeof keyInput?.on === "function" && typeof keyInput?.off === "function"
  if (canFocus) renderer.on("focused_editor", onFocus)
  if (canPaste) keyInput.on("paste", onPaste)
  onFocus(renderer?.currentFocusedEditor)

  return {
    // A session went idle: forget what was sent for it (the next turn starts) and read the prompt again.
    idle(sessionID: string | undefined) {
      if (!sessionID) return
      lastSent.delete(sessionID)
      // Read a moment later, once the session's status store has turned idle too.
      if (host.session()?.id === sessionID) schedule("idle", OPEN_SETTLE_MS)
    },
    dispose() {
      if (timer) clearTimeout(timer)
      forgetUntagged()
      detach?.()
      editor = undefined
      try {
        if (canFocus) renderer.off("focused_editor", onFocus)
        if (canPaste) keyInput.off("paste", onPaste)
      } catch {
        // the renderer is shutting down
      }
    },
  }
}

function sidecarFrom(options: unknown): string {
  const value = (options as any)?.sidecar
  return typeof value === "string" && /^https?:\/\//.test(value) ? value : DEFAULT_SIDECAR
}

// ---------------------------------------------------------------------------
// Entry 1 - OpenCode 1.18/1.19 (`tui` API: api.route / api.state / api.event)
// ---------------------------------------------------------------------------

async function tui(api: TuiPluginApi, options?: Record<string, unknown>, _meta?: TuiPluginMeta) {
  try {
    const client = createClient(sidecarFrom(options))

    const session = (): SessionRef | undefined => {
      const route: any = api.route?.current
      const id = route?.name === "session" ? route?.params?.sessionID : undefined
      if (typeof id !== "string" || !id) return undefined
      const info: any = api.state?.session?.get?.(id)
      const list: unknown = api.state?.session?.messages?.(id)
      // After an undo the TUI keeps the reverted messages (hidden) until the next prompt; the
      // next request carries only those before the revert point, as the session view shows.
      let messages: number | undefined
      if (Array.isArray(list) && list.length > 0) {
        const revertID = info?.revert?.messageID
        const cut = typeof revertID === "string" ? list.findIndex((m: any) => m?.id === revertID) : -1
        messages = cut >= 0 ? cut : list.length
      }
      return { id, directory: info?.directory ?? api.state?.path?.directory, messages }
    }

    // Busy, retrying or anything else that is not idle counts as a reply in progress.
    const busy = (id: string): boolean => {
      const type = api.state?.session?.status?.(id)?.type
      return type !== undefined && type !== "idle"
    }

    const watcher = createWatcher({ renderer: api.renderer, session, busy }, client)
    const off = api.event.on("session.idle", (event) => {
      try {
        // The SDK declares the id under .properties for bus events and under .data for the durable form.
        const e: any = event
        watcher.idle(e?.properties?.sessionID ?? e?.data?.sessionID)
      } catch {
        // an event of an unexpected shape
      }
    })

    api.lifecycle.onDispose(() => {
      try {
        off()
      } catch {
        // unsubscribe races are harmless during teardown
      }
      watcher.dispose()
    })
  } catch {
    // a host without the expected surface: the plugin stays inert
  }
}

// ---------------------------------------------------------------------------
// Entry 2 - OpenCode 2.x (`setup` API: ctx.renderer / ctx.ui.router / ctx.data)
// ---------------------------------------------------------------------------

function setup(ctx: any) {
  const cleanups: Array<() => void> = []
  try {
    const client = createClient(sidecarFrom(ctx?.options))

    const session = (): SessionRef | undefined => {
      const route = ctx?.ui?.router?.current?.()
      const id = route?.type === "session" ? route?.sessionID : undefined
      if (typeof id !== "string" || !id) return undefined
      let info: any
      try {
        info = ctx.data?.session?.get?.(id)
      } catch {
        info = undefined
      }
      return { id, directory: info?.directory ?? info?.location?.directory ?? ctx?.location?.directory }
    }

    const busy = (id: string): boolean => {
      try {
        const status = ctx.data?.session?.status?.(id)
        return status !== undefined && status !== "idle"
      } catch {
        return false
      }
    }

    const watcher = createWatcher({ renderer: ctx?.renderer, session, busy }, client)
    cleanups.push(() => watcher.dispose())

    // 2.x event names are matched loosely, as live-tps.tsx does: the payload may sit under .data or .properties.
    const stop = ctx?.data?.listen?.((frame: any) => {
      try {
        const event = frame?.details ?? frame
        const type = String(event?.type ?? "")
        const p = event?.data ?? event?.properties ?? {}
        if (type.includes("idle")) watcher.idle(p.sessionID ?? p.session_id)
      } catch {
        // an event of an unexpected shape
      }
    })
    if (typeof stop === "function") cleanups.push(stop)
  } catch {
    // a host without the expected surface: the plugin stays inert
  }

  return () => {
    for (const fn of cleanups) {
      try {
        fn()
      } catch {
        // teardown races are not worth crashing over
      }
    }
  }
}

// Dual-format default export: 1.x dispatches on `tui`, 2.x on `setup`.
export default { id: "basalt-ahead", tui, setup }

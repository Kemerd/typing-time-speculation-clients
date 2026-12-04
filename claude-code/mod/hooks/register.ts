import type { EngineInterface, Register } from 'claude-code'

/**
 * typing-time: the prompt box, sent to the sidecar while it is being typed.
 *
 * The sidecar (../../sidecar/messages_sidecar.py) sits between Claude Code and
 * a Basalt server. It knows the conversation, because every request passes
 * through it. The one thing it cannot see is the message that has not been
 * sent yet. This module is that missing half: each edit of the prompt box is
 * posted to the sidecar, which turns it into the request Claude Code will send
 * and has the server read it ahead.
 *
 * Nothing here is on the path of a keystroke. The edit hook has 50 ms and
 * spends none of them waiting: it lets the edit through, notes the text and
 * returns. The post happens later, from a timer, and a failure is dropped: a
 * sidecar that is not running costs a refused connection and nothing else.
 */

/** How long the box must stay still before its text is posted, in milliseconds. */
const QUIET_MS = 150

/** How long one post may take before it is given up, in milliseconds. */
const POST_TIMEOUT_MS = 2000

/** Where the sidecar listens when the option is left empty. */
const DEFAULT_SIDECAR = 'http://127.0.0.1:8082'

/** What one activation of the module remembers between hooks. */
type Drafts = {
  /** The sidecar's address, without a trailing slash. */
  sidecar: string
  /** The post that has not gone yet. */
  waiting: { cancel: () => void } | undefined
  /** The text last posted, to skip an identical one. */
  sent: string | undefined
}

/**
 * One POST to the sidecar: a draft when `text` is given, a session-open call
 * otherwise. Never rejects: read-ahead is a favour, not a duty.
 */
async function post($: EngineInterface, sidecar: string, path: string, text?: string): Promise<void> {
  try {
    // The session's id is the one Claude Code names in x-claude-code-session-id,
    // which is how the sidecar matches a draft to its conversation.
    const [session, cwd] = await Promise.all([$.session.id(), $.session.cwd()])
    const payload = text === undefined ? { session, cwd } : { session, cwd, text, paste: false }

    await $.http.fetch(sidecar + path, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify(payload),
      timeoutMs: POST_TIMEOUT_MS,
    })
  } catch {
    // No sidecar, a slow one, a refused request: the prompt is unaffected.
  }
}

/** Forget the draft: the box is empty, so the same words typed again are posted again. */
function forget(drafts: Drafts): void {
  drafts.waiting?.cancel()
  drafts.waiting = undefined
  drafts.sent = undefined
}

/** Post `text` once the box has been still for QUIET_MS; a newer text replaces a waiting one. */
function schedule($: EngineInterface, drafts: Drafts, text: string): void {
  drafts.waiting?.cancel()
  drafts.waiting = undefined

  // An empty box has nothing to read, and a text already posted needs no second post.
  if (text.length === 0 || text === drafts.sent) {
    return
  }

  drafts.waiting = $.clock.after(QUIET_MS, () => {
    drafts.waiting = undefined
    drafts.sent = text
    void post($, drafts.sidecar, '/ahead/draft', text)
  })
}

export const register: Register = (on, options) => {
  const configured = typeof options.sidecar === 'string' ? options.sidecar.trim() : ''
  const drafts: Drafts = {
    sidecar: (configured || DEFAULT_SIDECAR).replace(/\/+$/, ''),
    waiting: undefined,
    sent: undefined,
  }

  // -- a session opens: the sidecar announces its folder to the server's expert index --
  on('session.start', async ($, e, next) => {
    const started = await next(e)

    if (e.isInteractive) {
      void post($, drafts.sidecar, '/ahead/open')
    }

    return started
  })

  // -- every edit the person makes in the box --
  on('prompt.edit', async ($, e, next) => {
    const box = await next(e)

    schedule($, drafts, box.text)

    return box
  })

  // -- the box changed by something other than an edit: a recalled entry, a clear, a submit --
  on('prompt.change', ($, e, next) => {
    if (e.text.length === 0) {
      forget(drafts)
    } else {
      schedule($, drafts, e.text)
    }

    return next(e)
  })
}

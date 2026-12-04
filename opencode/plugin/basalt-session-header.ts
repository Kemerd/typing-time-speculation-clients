//
// basalt-session-header: names the opencode session on every model request,
// so Basalt (and the ahead sidecar) keep each conversation in its own slot.
//
// opencode 1.19.5 already sends "X-Session-Id: <sessionID>" (with
// x-session-affinity and x-opencode-session-id) to every provider whose id
// does not start with "opencode", so for that version this plugin changes
// nothing on the wire. It pins the header for builds or provider setups that
// do not send it.
//
// The key must be spelled exactly "X-Session-Id". The hook's headers are merged
// into one object after the host's own; a lowercase "x-session-id" would be a
// second key beside the host's, and fetch would join the two into
// "ses_x, ses_x", which Basalt would take for a different session.
//

import type { Plugin } from "@opencode-ai/plugin"

const HEADER = "X-Session-Id"

const server: Plugin = async () => ({
  "chat.headers": async (input, output) => {
    const id = input?.sessionID
    if (typeof id !== "string" || !id) return
    if (!output || typeof output !== "object") return
    if (!output.headers || typeof output.headers !== "object") output.headers = {}
    output.headers[HEADER] = id
  },
})

// Path plugins must export an id; the 1.x loader calls `server`.
export default { id: "basalt-session-header", server }

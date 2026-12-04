import { expect, test } from 'claude-code/testing'

/**
 * The mod against the engine's own test kit: nothing sits beneath it, so each
 * hook registered here stands for the engine. A call on `$` is answered
 * `{ value }`, an event by its own result. No sidecar and no server run.
 */

/** The engine's own answer to an edit: the splice applied, the cursor after what went in. */
const applied = (e: { text: string; start: number; end: number; inputText: string }) => ({
  text: e.text.slice(0, e.start) + e.inputText + e.text.slice(e.end),
  cursor: e.start + e.inputText.length,
})

/** Let work that was started and not awaited run on: the post happens after the hook has returned. */
const settled = async (): Promise<void> => {
  for (let turn = 0; turn < 200; turn += 1) {
    await Promise.resolve()
  }
}

/** One keystroke at the end of `text`. */
const typed = (text: string, inputText: string) => ({
  origin: { kind: 'composer' } as const,
  text,
  cursor: text.length,
  start: text.length,
  end: text.length,
  inputText,
})

test('the box is posted to the sidecar once per text, as a draft of its session', async ($, on) => {
  const posts: { url: string; body: unknown }[] = []

  on('session.id', () => ({ value: 'session-1' }))
  on('session.cwd', () => ({ value: '/work/project' }))
  // The timer fires at once here: what is under test is what it sends, not the wait.
  on('clock.after', () => ({ value: undefined }))
  on('prompt.edit', (_, e) => applied(e))
  on('prompt.change', () => ({}))
  on('http.fetch', (_, e) => {
    posts.push({ url: e.url, body: JSON.parse(String(e.init?.body)) })

    return { value: { status: 202, ok: true, headers: {}, text: '' } }
  })

  const box = await $.prompt.edit(typed('hell', 'o'))

  // The edit itself goes through untouched.
  expect(box.text).toBe('hello')
  await settled()
  expect(posts).toEqual([
    {
      url: 'http://127.0.0.1:8082/ahead/draft',
      body: { session: 'session-1', cwd: '/work/project', text: 'hello', paste: false },
    },
  ])

  // A cursor move leaves the text as it was: nothing more is posted.
  await $.prompt.edit({ ...typed('hello', ''), cursor: 5, start: 2, end: 2 })
  await settled()
  expect(posts.length).toBe(1)
})

test('a sidecar that is not there costs nothing', async ($, on) => {
  on('session.id', () => ({ value: 'session-1' }))
  on('session.cwd', () => ({ value: '/work/project' }))
  on('clock.after', () => ({ value: undefined }))
  on('prompt.edit', (_, e) => applied(e))
  on('http.fetch', () => {
    throw new Error('connection refused')
  })

  const box = await $.prompt.edit(typed('', 'h'))

  await settled()
  expect(box.text).toBe('h')
})

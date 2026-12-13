import { expect, mock, test } from 'claude-code/testing'
import type { TestBody } from 'claude-code/testing'
import type { On } from 'claude-code'

import type { Deck } from '../types'

const pr = { title: 'x', draft: false, review: '', merge: '', ci: 'green', reviewers: [], url: '', base: 'main', updated: '', proof: [] }
const PR57 = { ...pr, title: 'fix(login): rate-limit attempts', repo: 'acme/widgets', primary: true, num: 57, head: 'c', tag: 'w', ws: '5e6f7a8b', url: 'https://example.com/pr/57', proof: [{ label: 'page', url: 'https://example.com/page' }] } as Deck['prs'][0]
const DECK: Deck = {
  at: 0, next: '', attention: [], watchers: [], board: { mine: 2, p1: 1, inProgress: 1 },
  workers: [
    { ws: '1a2b3c4d', id: 'ws-1', term: 't', name: 'api', branch: 'b', task: 'retry-43', taskText: 'retry-43 (queued after fix-42)', ledger: 'QUEUED', date: '', state: 'working', watched: false, proof: [], stage: 'working', since: 0, boss: 'ws-me' },
    { ws: '5e6f7a8b', id: 'ws-2', term: 't', name: 'web-login', branch: 'c', task: 'fix-57', ledger: 'READY', date: '', state: 'idle', watched: false, proof: [{ label: 'page', url: 'https://example.com/page' }, { label: 'demo', url: 'https://example.com/run.mp4' }], stage: 'review', since: 0, prTag: '#57', pr: PR57, boss: 'ws-me' },
  ],
  prs: [
    { ...pr, repo: 'acme/widgets', primary: true, num: 7, head: 'a', tag: 'w' } as Deck['prs'][0],
    { ...pr, repo: 'acme/widgets-sdk', primary: false, num: 42, head: 'b', tag: 'ws' } as Deck['prs'][0],
    PR57,
  ],
  bosses: [
    { id: 'ws-me', workspace: 'ws-me', domain: '', me: true, next: '', working: 1, forYou: 0, heartbeat: 0, stale: false, state: [], sessions: [{ id: 'ab120000', title: 'api research', state: 'idle', ageS: 600, task: 'research-1: map the api' }] },
    { id: 'ws-co', workspace: 'ws-co', domain: 'checkout', me: false, next: 'merge #61', working: 1, forYou: 2, heartbeat: 0, stale: false, state: [] },
  ],
  others: [{ id: 'ws-a', project: 'gadgets', workspace: 'ws-a', working: 1, forYou: 0 }],
  mail: { count: 1, dir: '/nonexistent', items: [{ id: 'm1', kind: 'question', from: 'gadgets', subject: 'is #42 safe?' }] },
}

const SESSION = { kind: 'hosta', id: 'ws-me', terminal: '' }
const out = (v: unknown) => ({ value: { exitCode: 0, stdout: JSON.stringify(v), stderr: '', isStdoutTruncated: false, isStderrTruncated: false } })
/** A boss session: its CLAUDE.local.md has this session's marker, and the session has started. */
async function asBoss($: { session: { start: (e: { cwd: string; surface: 'terminal'; isInteractive: boolean }) => Promise<unknown> } }, on: On) {
  on('fs.read', async () => ({ value: '# Boss workspace ws-me\n' }))
  on('session.start', async () => ({ cwd: '/w/boss' }))
  on('command.register', async (_$, e) => ({ value: { command: e.name } }) as never)
  await $.session.start({ cwd: '/w/boss', surface: 'terminal', isInteractive: true })
}

test('the pane passes its workspace, and draws its inbox, its boss tree and the board', async ($, on) => {
  const runs: string[][] = []
  mock.clock(on)
  on('session.cwd', async () => ({ value: '/w/boss' }))
  on('ui.open', async () => ({ value: { isPlaced: true as const } }))
  on('process.run', async (_$, e) => {
    if (e.argv.includes('boss-host-session')) return out(SESSION)
    runs.push([...e.argv])
    return { value: { exitCode: 0, stdout: JSON.stringify(DECK), stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }
  })
  // The engine stamps origin and presentation.
  await asBoss($, on)
  await $.command.run({ command: 'boss-deck', args: '' } as Parameters<typeof $.command.run>[0])
  expect(runs.at(-1)?.slice(-4)).toEqual(['--cwd', '/w/boss', '--workspace', 'ws-me'])
  expect(runs.at(-1)?.slice(-6, -4)).toEqual(['--host-kind', 'hosta'])

  const ui = await $.ui.mount({ plugin: 'boss', surface: 'terminal', component: 'Pane', requestId: 'boss-deck', props: {} as never })
  const texts = (await ui.findAll({ type: 'Text' })).map(t => t.text)
  expect(texts).toContain('INBOX')
  expect(texts).toContain('gadgets: is #42 safe?')
  expect(texts.some(t => /gadgets · \d+ working/.test(t ?? ''))).toBe(false)  // other bosses are not listed
  const row = (start: string) => texts.find(t => (t ?? '').startsWith(start))?.replace(/ +/g, ' ')
  // no section headings past the inbox: one boss tree
  expect(texts.filter(t => /^[A-Z ]+$/.test(t ?? ''))).toEqual(['INBOX'])
  // quiet: no zero counts, no separators
  expect(row('main (this)')).toBe('main (this) 1 working')
  expect(row('checkout')).toBe('checkout 1 working 2 for you')
  // active first, then idle, then the PRs no workspace owns; a joined PR is not repeated
  const order = texts.filter(t => /^(api|web-login|#7|ws#42) /.test(t ?? '')).map(t => t?.split(' ')[0])
  expect(order).toEqual(['api', 'web-login', '#7', 'ws#42'])
  expect(row('web-login')).toBe('web-login #57 in review waiting on review')
  expect(row('ws#42')).toBe('ws#42 open')
  expect(texts.some(t => (t ?? '').startsWith('#57'))).toBe(false)
  expect(texts.some(t => /queued after/.test(t ?? ''))).toBe(false)
  // its accordion: the workspace's history and next, the PR's rows, then one link row (the ledger's and the PR's proof,
  // deduplicated), arrow last on each
  await ui.press({ key: 'peek-w-5e6f7a8b' })
  const open = (await ui.findAll({ type: 'Text' })).map(t => t.text ?? '')
  const from = open.indexOf('next')
  expect(open.slice(from, from + 4)).toEqual(['next', 'reviewer: review #57', 'pr', 'rate-limit attempts'])
  expect(open.filter(t => t.endsWith('↗'))).toEqual(['page ↗', 'demo ↗', 'open workspace ↗', 'open on GitHub ↗'])
  // one dim footer line: the tracker, then the data's age; no "press a row" hint
  expect(texts.filter(t => (t ?? '').startsWith('tracker:'))).toEqual(['tracker: 2 mine · 1 P0/P1 · 1 in progress · 0s ago'])
  expect(texts).not.toContain('press a row for details')
  // this boss's own workspace is never a worker; its other agent sessions sit in its BOSSES accordion
  await ui.press({ key: 'peek-b-ws-me' })
  const sess = (await ui.findAll({ type: 'Text' })).map(t => t.text ?? '')
  expect(sess).toContain('api research · idle · 10m · research-1: map the api')
})

test('the pane refreshes at once after the boss messages or dispatches through boss-host, skipping the PR cache', async ($, on) => {
  const runs: string[][] = []
  mock.clock(on)
  on('fs.read', async () => ({ value: '# Boss workspace ws-me\n' }))
  on('session.cwd', async () => ({ value: '/w/boss' }))
  on('session.start', async () => ({ cwd: '/w/boss' }))
  on('command.register', async (_$, e) => ({ value: { command: e.name } }) as never)
  on('ui.open', async () => ({ value: { isPlaced: true as const } }))
  on('process.run', async (_$, e) => {
    if (e.argv.includes('boss-host-session')) return out(SESSION)
    runs.push([...e.argv])
    return out(DECK)
  })
  on('tool.call', async () => ({ result: { stdout: '', stderr: '', interrupted: false }, text: '' }) as never)
  await $.session.start({ cwd: '/w/boss', surface: 'terminal', isInteractive: true })
  const before = runs.filter(r => r.includes('--fresh')).length
  await $.tool.call({ tool: 'Bash', command: 'boss-host send 1a2b3c4d-full --text "also cover 429"' })
  await $.tool.call({ tool: 'Bash', command: 'ls' })
  // The send's own refresh runs unawaited; one awaited refresh lets it settle before the test ends.
  await $.command.run({ command: 'boss-deck', args: '' } as Parameters<typeof $.command.run>[0])
  expect(runs.filter(r => r.includes('--fresh')).length).toBe(before + 1)
})

test('the boss pane shows an attention line once the kit on disk moves past the one it loaded, and the PR drift note on a row', async ($, on) => {
  let kit = 'a1b2c3d'
  const behind = { ...PR57, behind: 3 }
  mock.clock(on)
  on('fs.read', async () => ({ value: '# Boss workspace ws-me\n' }))
  on('session.cwd', async () => ({ value: '/w/boss' }))
  on('session.start', async () => ({ cwd: '/w/boss' }))
  on('command.register', async (_$, e) => ({ value: { command: e.name } }) as never)
  on('ui.open', async () => ({ value: { isPlaced: true as const } }))
  on('process.run', async (_$, e) => {
    if (e.argv.includes('boss-host-session')) return out(SESSION)
    const deck: Deck = { ...DECK, kit, workers: [DECK.workers[0]!, { ...DECK.workers[1]!, pr: behind }], prs: [DECK.prs[0]!, DECK.prs[1]!, behind] }
    return { value: { exitCode: 0, stdout: JSON.stringify(deck), stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }
  })
  const run = () => $.command.run({ command: 'boss-deck', args: '' } as Parameters<typeof $.command.run>[0])
  await $.session.start({ cwd: '/w/boss', surface: 'terminal', isInteractive: true })
  await run()
  const ui = await $.ui.mount({ plugin: 'boss', surface: 'terminal', component: 'Pane', requestId: 'boss-deck', props: {} as never })
  const texts = async () => (await ui.findAll({ type: 'Text' })).map(t => t.text ?? '')
  expect(await texts()).not.toContain('kit updated · restart: claude --continue')
  kit = 'e4f5a6b'
  await run()
  const after = await texts()
  expect(after).toContain('kit updated · restart: claude --continue')
  expect(after.find(t => t.startsWith('web-login'))?.replace(/ +/g, ' ')).toBe('web-login #57 in review 3 behind main waiting on review')
})

test('a boss button submits exactly its configured prompt to the session, once, and toasts it; a worker button fills its fields', async ($, on) => {
  const buttons = [{ label: 'Status', prompt: 'Status: what needs me, in plain words.' }, { label: 'Mail', prompt: 'Read the inbox.' }]
  const workerButtons = [{ label: 'Verify', prompt: 'Verify {name} ({id}) PR {pr} on {branch}. Ask before merging.' }]
  const sent: { text: string; origin?: unknown }[] = []
  const toasts: string[] = []
  const runs: string[][] = []
  mock.clock(on)
  on('session.cwd', async () => ({ value: '/w/boss' }))
  on('ui.open', async () => ({ value: { isPlaced: true as const } }))
  on('ui.toast', async (_$, e) => (toasts.push(e.text), { value: undefined }))
  on('prompt.submit', async (_$, e) => (sent.push({ text: e.text, origin: e.origin }), { text: e.text, origin: e.origin }))
  on('process.run', async (_$, e) => {
    if (e.argv.includes('boss-host-session')) return out(SESSION)
    runs.push([...e.argv])
    return out({ ...DECK, buttons, workerButtons })
  })
  await asBoss($, on)
  await $.command.run({ command: 'boss-deck', args: '' } as Parameters<typeof $.command.run>[0])
  const ui = await $.ui.mount({ plugin: 'boss', surface: 'terminal', component: 'Pane', requestId: 'boss-deck', props: {} as never })
  const texts = (await ui.findAll({ type: 'Text' })).map(t => t.text ?? '')
  expect(texts.slice(texts.indexOf('Status'), texts.indexOf('Status') + 2)).toEqual(['Status', 'Mail'])
  const before = runs.length

  await ui.press({ key: 'ask-Status' })
  expect(sent).toEqual([{ text: 'Status: what needs me, in plain words.', origin: { kind: 'plugin', name: 'boss', asUser: true } }])
  expect(toasts).toEqual(['sent: Status: what needs me, in plain…'])  // one line: clipped to the toast box
  expect(runs.length).toBe(before)  // nothing else ran: no process, no merge

  // A worker's accordion: its own buttons, fields filled; the PR-only rows have none.
  await ui.press({ key: 'peek-w-5e6f7a8b' })
  await ui.press({ key: 'ask-w-5e6f7a8b-Verify' })
  expect(sent[1]?.text).toBe('Verify web-login (ws-2) PR acme/widgets#57 on c. Ask before merging.')
  await ui.press({ key: 'peek-p-acme/widgets-7' })
  expect((await ui.findAll({ type: 'Text' })).map(t => t.text)).not.toContain('Verify')
})

test('the header names the page provider, a worker\'s accordion lists its pages and proof once each, and the boss lists its own', async ($, on) => {
  const pages = [{ url: 'https://example.com/page', title: 'after run', at: 2 }, { url: 'https://example.com/before', title: 'before run', at: 1 }]
  const deck: Deck = {
    ...DECK, pagesTo: 'acme-pages',
    workers: [DECK.workers[0]!, { ...DECK.workers[1]!, pages }],
    bosses: [{ ...DECK.bosses![0]!, pages: [{ url: 'https://example.com/review', title: 'review 2026-01-02', at: 3 }] }],
  }
  mock.clock(on)
  on('session.cwd', async () => ({ value: '/w/boss' }))
  on('ui.open', async () => ({ value: { isPlaced: true as const } }))
  on('process.run', async (_$, e) => (e.argv.includes('boss-host-session') ? out(SESSION) : out(deck)))
  await asBoss($, on)
  await $.command.run({ command: 'boss-deck', args: '' } as Parameters<typeof $.command.run>[0])
  const ui = await $.ui.mount({ plugin: 'boss', surface: 'terminal', component: 'Pane', requestId: 'boss-deck', props: {} as never })
  const texts = async () => (await ui.findAll({ type: 'Text' })).map(t => t.text ?? '')
  expect((await texts()).filter(t => t.startsWith('pages →'))).toEqual(['pages → acme-pages'])
  await ui.press({ key: 'peek-w-5e6f7a8b' })
  expect((await texts()).filter(t => t.endsWith('↗'))).toEqual(['after run ↗', 'before run ↗', 'demo ↗', 'open workspace ↗', 'open on GitHub ↗'])
  await ui.press({ key: 'peek-b-ws-me' })
  expect((await texts()).filter(t => t.endsWith('↗'))).toEqual(['review 2026-01-02 ↗', 'open workspace ↗'])
})

test('no provider set: no pages line', async ($, on) => {
  mock.clock(on)
  on('session.cwd', async () => ({ value: '/w/boss' }))
  on('ui.open', async () => ({ value: { isPlaced: true as const } }))
  on('process.run', async (_$, e) => (e.argv.includes('boss-host-session') ? out(SESSION) : out(DECK)))
  await asBoss($, on)
  await $.command.run({ command: 'boss-deck', args: '' } as Parameters<typeof $.command.run>[0])
  const ui = await $.ui.mount({ plugin: 'boss', surface: 'terminal', component: 'Pane', requestId: 'boss-deck', props: {} as never })
  expect((await ui.findAll({ type: 'Text' })).some(t => (t.text ?? '').startsWith('pages →'))).toBe(false)
})

test('a next line not written with bosskit.py next gets a quiet note under it', async ($, on) => {
  mock.clock(on)
  on('session.cwd', async () => ({ value: '/w/boss' }))
  on('ui.open', async () => ({ value: { isPlaced: true as const } }))
  on('process.run', async (_$, e) => (e.argv.includes('boss-host-session') ? out(SESSION) : out({ ...DECK, next: 'go 1', nextUnlinted: true })))
  await asBoss($, on)
  await $.command.run({ command: 'boss-deck', args: '' } as Parameters<typeof $.command.run>[0])
  const ui = await $.ui.mount({ plugin: 'boss', surface: 'terminal', component: 'Pane', requestId: 'boss-deck', props: {} as never })
  const texts = (await ui.findAll({ type: 'Text' })).map(t => t.text ?? '')
  expect(texts.slice(texts.indexOf('go 1'), texts.indexOf('go 1') + 2)).toEqual(['go 1', 'not written with bosskit.py next'])
})

test('a watcher is stale by its beat, and a live one that re-armed says how often', async ($, on) => {
  mock.clock(on)
  const watchers = [
    { ws: 'aaaa1111bb', term: 't', ageS: 9000, beatS: 300, stale: true, rearms: 0 },
    { ws: 'cccc2222dd', term: 't', ageS: 9000, beatS: 5, stale: false, rearms: 2 },
    { ws: 'eeee3333ff', term: 't', ageS: 60, beatS: 5, stale: false, rearms: 0 },
  ]
  on('session.cwd', async () => ({ value: '/w/boss' }))
  on('ui.open', async () => ({ value: { isPlaced: true as const } }))
  on('process.run', async (_$, e) => (e.argv.includes('boss-host-session') ? out(SESSION) : out({ ...DECK, watchers })))
  await asBoss($, on)
  await $.command.run({ command: 'boss-deck', args: '' } as Parameters<typeof $.command.run>[0])
  const ui = await $.ui.mount({ plugin: 'boss', surface: 'terminal', component: 'Pane', requestId: 'boss-deck', props: {} as never })
  const texts = (await ui.findAll({ type: 'Text' })).map(t => t.text ?? '').filter(t => t.includes('watcher '))
  expect(texts).toEqual(['! watcher aaaa1111 stale, no beat for 5m', 'watcher cccc2222 re-armed 2x'])
})

const moreLines = async ($: Parameters<TestBody>[0], on: On, deck: Deck) => {
  mock.clock(on)
  on('session.cwd', async () => ({ value: '/w/boss' }))
  on('ui.open', async () => ({ value: { isPlaced: true as const } }))
  on('process.run', async (_$, e) => (e.argv.includes('boss-host-session') ? out(SESSION) : out(deck)))
  await asBoss($, on)
  await $.command.run({ command: 'boss-deck', args: '' } as Parameters<typeof $.command.run>[0])
  const ui = await $.ui.mount({ plugin: 'boss', surface: 'terminal', component: 'Pane', requestId: 'boss-deck', props: {} as never })
  return (await ui.findAll({ type: 'Text' })).map(t => t.text ?? '').filter(t => /^\+\d+ more$/.test(t))
}

test('workers the deck left out past its cap show as one "+N more" line', async ($, on) => {
  expect(await moreLines($, on, { ...DECK, workersHidden: 2 })).toEqual(['+2 more'])
})

test('no "+N more" line when no worker is hidden', async ($, on) => {
  expect(await moreLines($, on, DECK)).toEqual([])
})

const W = DECK.workers[0]!
const NESTED: Deck = {
  ...DECK,
  workers: [
    ...DECK.workers,
    { ...W, ws: 'c0c0c0c0', id: 'ws-c', name: 'co-cart', task: 'cart-9', boss: 'ws-co' },
    { ...W, ws: 'f0f0f0f0', id: 'ws-f', name: 'orphan', task: 'old-1', state: 'idle', boss: '' },
  ],
}
const mountDeck = async ($: Parameters<TestBody>[0], on: On, deck: Deck) => {
  mock.clock(on)
  on('session.cwd', async () => ({ value: '/w/boss' }))
  on('ui.open', async () => ({ value: { isPlaced: true as const } }))
  on('process.run', async (_$, e) => (e.argv.includes('boss-host-session') ? out(SESSION) : out(deck)))
  await asBoss($, on)
  await $.command.run({ command: 'boss-deck', args: '' } as Parameters<typeof $.command.run>[0])
  const ui = await $.ui.mount({ plugin: 'boss', surface: 'terminal', component: 'Pane', requestId: 'boss-deck', props: {} as never })
  const lines = async () => (await ui.findAll({ type: 'Text' })).map(t => (t.text ?? '').replace(/ +/g, ' ').trim())
  return { ui, lines }
}
/** The first word of each boss header and worker row, in drawn order. */
const tree = (ls: string[]) => ls.filter(t => /^(main|checkout|unowned|api|web-login|co-cart|orphan|#7|ws#42)\b/.test(t)).map(t => t.split(' ')[0])

test('one tree: each worker sits under the boss in its Boss column, unknown ones under "unowned" last; no BOSSES table', async ($, on) => {
  const { lines } = await mountDeck($, on, NESTED)
  const ls = await lines()
  expect(ls.filter(t => /^[A-Z ]+$/.test(t))).toEqual(['INBOX'])
  expect(tree(ls)).toEqual(['main', 'api', 'web-login', '#7', 'ws#42', 'checkout', 'unowned', 'orphan'])
  expect(ls).toContain('main (this) 1 working')
  // a collapsed boss is one dim line: its counts only when not zero
  expect(ls).toContain('checkout 1 working 2 for you')
})

test('other bosses start collapsed to their header; pressing the header expands and collapses them', async ($, on) => {
  const { ui, lines } = await mountDeck($, on, NESTED)
  expect(tree(await lines())).not.toContain('co-cart')
  await ui.press({ key: 'boss-ws-co' })
  expect(tree(await lines())).toEqual(['main', 'api', 'web-login', '#7', 'ws#42', 'checkout', 'co-cart', 'unowned', 'orphan'])
  await ui.press({ key: 'boss-ws-me' })
  expect(tree(await lines())).toEqual(['main', 'checkout', 'co-cart', 'unowned', 'orphan'])
  await ui.press({ key: 'boss-ws-co' })
  expect(tree(await lines())).not.toContain('co-cart')
})

test('inside a group a done-today worker sorts after every unfinished one, a stuck conflicting draft included', async ($, on) => {
  const deck: Deck = {
    ...DECK,
    workers: [
      { ...W, ws: 'd0d0d0d0', name: 'shipped', stage: 'done', state: 'idle' },
      { ...W, ws: 'e0e0e0e0', name: 'stuck', state: 'idle', pr: { ...PR57, draft: true, conflicts: true } },
    ],
  }
  const { lines } = await mountDeck($, on, deck)
  expect((await lines()).filter(t => /^(shipped|stuck)\b/.test(t)).map(t => t.split(' ')[0])).toEqual(['stuck', 'shipped'])
})

test('a long multi-line worker message is one truncated line, the whole of it in a hover card', async ($, on) => {
  const msg = 'BOSS: F14 (the click-to-WhatsApp PR #2045) is MERGED.\nRebase on main, then\n\nre-run the e2e suite ' + 'and more '.repeat(30)
  const deck: Deck = { ...DECK, workers: [{ ...W, events: [{ at: 0, ws: W.ws, stage: 'working', note: msg, hm: '10:00' }] }] }
  const { ui } = await mountDeck($, on, deck)
  const rows = (await ui.findAll({ type: 'Text' })).filter(t => (t.text ?? '').startsWith('api'))
  expect(rows).toHaveLength(1)
  expect(rows[0]!.text).not.toContain('\n')
  expect(rows[0]!.props.wrap).toBe('truncate-end')
  expect(rows[0]!.text).toContain('BOSS: F14 (the click-to-WhatsApp PR #2045) is MERGED. Rebase on main, then re-run')
  const cards = (await ui.findAll({ type: 'Box' })).filter(b => b.props.display === 'none')
  // The kit leaves the surface's `hover` out of props; the engine refused the tree when that hover had no keyed Box.
  expect(cards).toHaveLength(1)
  expect(cards[0]!.text.replace(/\s+/g, ' ').trim()).toBe(msg.replace(/\s+/g, ' ').trim())
  expect((await ui.find({ key: `row-w-${W.ws}` }))?.text).toContain(cards[0]!.text)  // the row's keyed Box scopes the hover
})

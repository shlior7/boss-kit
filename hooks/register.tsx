import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register } from 'claude-code'

import type { Boss, Deck, DeckButton, Detail, Live, Pr, ProofLink, Worker, WorkerDeck } from '../types'
import { KIT_STALE, ago, bossDetails, buttons, bossRow, footer, isActive, isBoss, kitStale, mailContext, pageLinks, prDetails, prRow, rank, workerDetails, workerRow } from './details'
import type { PrView, Row } from './details'
import { activity, newMsgs, progress, prParts, stateParts, taskList, workerWarnings } from './worker'

const PANE = 'boss-deck'
const TITLE = 'Boss'
const WORKER_TITLE = 'Worker'
// The kit root as $K: $BOSS_KIT_HOME, else ~/.boss-kit, else ~/.claude/boss-kit until boss-migrate moves it
// (bosskit.kit_home()). A shell expands it so the mod needs no env access.
const KIT_SH = 'K="${BOSS_KIT_HOME:-$HOME/.boss-kit}"; [ -n "$BOSS_KIT_HOME" ] || [ -d "$K/bin" ] || [ ! -d "$HOME/.claude/boss-kit" ] || K="$HOME/.claude/boss-kit"; '
const DATA_CMD = ['sh', '-c', KIT_SH + 'exec python3 "$K/bin/boss-deck-data.py" "$@"', 'boss-deck-data']
// bin/boss-host as this session: its host plugin and id first, then boss-host's own arguments (open, screen).
const HOST_CMD = ['sh', '-c', KIT_SH + 'BOSS_HOST_KIND="$1" BOSS_SESSION_ID="$2"; export BOSS_HOST_KIND BOSS_SESSION_ID; shift 2; exec python3 "$K/bin/boss-host" "$@"', 'boss-host']
// This session on its host, {kind, id, terminal}: boss-host reads the env this process passes on, so the mod reads none.
const HOST_SESSION_CMD = ['sh', '-c', KIT_SH + 'exec python3 "$K/bin/boss-host" session', 'boss-host-session']
const REFRESH_MS = 60_000
// /boss-deck's answer in a session that is neither a boss nor a dispatched worker.
const NOT_BOSS = 'Not a boss here: run /boss to set one up.'
// The worker view's FROM BOSS rows.
const MSG_ROWS = 3
// A PR untouched this long folds into one 'stale' line.
const STALE_PR_DAYS = 10
// A toast's line in a terminal: longer wraps in the toast box.
const TOAST_COLS = 38
// Unread messages listed in the inbox before it folds the rest into "+N more".
const INBOX_ROWS = 5
// Change a tag when its value's fields change: it declines what an earlier version stored.
const deck = atom({ plugin: 'boss', key: 'deck' } as const, null, { shape: 'deck-11' })
const peek = atom({ plugin: 'boss', key: 'peek' } as const, null, { shape: 'peek-4' })
const mine = atom({ plugin: 'boss', key: 'mine' } as const, null, { shape: 'mine-3' })
const live = atom({ plugin: 'boss', key: 'live' } as const, null, { shape: 'live-1' })
// Boss groups the user opened (true) or closed (false); unset, this session's boss is open and the others closed.
const fold = atom({ plugin: 'boss', key: 'fold' } as const, null, { shape: 'fold-1' })
// Which pane this session draws: the boss's, a dispatched worker's own, or none. session.start sets it again on a reload.
let role: 'boss' | 'worker' | undefined
let workerShown = false
// The not-yet-boss session's tick (a worker's refresh, and the check for a new boss marker); cancelled once it is the boss.
let waitTimer: ReturnType<EngineInterface['clock']['every']> | undefined
// The kit's HEAD when this module loaded (the first one a refresh reports); the pane warns once the disk moves past it.
let loadedKit: string | undefined

// Quiet by design: grey text, color only where it means something: stage marks and what needs attention.

type Self = { id?: string; kind?: string; term?: string; failed?: true }
let hostSession: Promise<Self> | undefined
/** This session on its host (its plugin, id and own terminal), {} outside any; asked once per session start. A failed
 * lookup is `failed`, not outside a host, and is never kept: the next call asks again. */
function self($: EngineInterface): Promise<Self> {
  const asked = (hostSession ??= $.process.run(HOST_SESSION_CMD, { timeoutMs: 20_000 }).then(r => {
    try {
      if (r.exitCode !== 0) return { failed: true as const }
      const v = JSON.parse(r.stdout) as { kind?: string; id?: string; terminal?: string }
      return v?.id ? { id: v.id, kind: v.kind, term: v.terminal || undefined } : {}
    } catch {
      return { failed: true as const }
    }
  }))
  void asked.then(s => {
    if (s.failed && hostSession === asked) hostSession = undefined
  })
  return asked
}
let top: Promise<string | undefined> | undefined
/** This session's CLAUDE.local.md, at its worktree's top as bosskit reads the boss marker (worktree(), boss_marker), so a
 * session started in a subfolder still finds it; outside git, in the session's directory. The top is asked once per
 * session start; a failed ask (not a worktree yet, or git failed) is not kept: the next read asks again. */
async function localMd($: EngineInterface) {
  const asked = (top ??= $.session.cwd().then(cwd => $.process.run(['git', 'rev-parse', '--show-toplevel'], { cwd, timeoutMs: 10_000 })).then(r => (r.exitCode === 0 ? r.stdout.trim() : undefined), () => undefined))
  const dir = await asked
  if (!dir && top === asked) top = undefined
  return $.fs.read(dir ? `${dir}/CLAUDE.local.md` : 'CLAUDE.local.md').catch(() => '')
}
const kindArgs = (s: Self) => (s.kind ? ['--host-kind', s.kind] : [])
const idArgs = (s: Self) => (s.id ? ['--workspace', s.id] : [])

async function refresh($: EngineInterface, sessionStart = false, skipCache = false) {
  // The session's own workspace (or session) and directory, so the script resolves the boss the session's shell does,
  // and its own terminal, so the boss's sessions list leaves it out.
  const me = await self($)
  const argv = [...DATA_CMD, ...(me.term ? ['--terminal', me.term] : []), ...kindArgs(me), '--cwd', await $.session.cwd(), ...idArgs(me), ...(sessionStart ? ['--session-start'] : []), ...(skipCache ? ['--fresh'] : [])]
  const { exitCode, stdout, stderr } = await $.process.run(argv, { timeoutMs: 90_000 })
  const at = Math.floor((await $.clock.now()) / 1000)
  const fresh: Deck =
    exitCode === 0
      ? JSON.parse(stdout)
      : { at, next: '', attention: [], workers: [], watchers: [], prs: [], board: {}, error: stderr.slice(0, 200) }
  loadedKit ??= fresh.kit || undefined
  await update($, deck, () => fresh)
}

/** The worker's own session as the pane reads it: task list, latest step and context; `patch` sets the turn fields. */
async function track($: EngineInterface, patch: Partial<Live> = {}) {
  const msgs = await $.session.messages()
  // A host that refuses the read (a test runner's) leaves the context % out.
  const ctx = (await $.session.usage().catch(() => null))?.context.percent ?? null
  await update($, live, cur => ({ busy: false, turnAt: 0, ...cur, ...patch, tasks: taskList(msgs), now: activity(msgs), ctx }))
}

/** The worker view's data; its task progress goes along for the boss to read. Opens the pane once a dispatch row exists. */
async function workerRefresh($: EngineInterface, patch: Partial<Live> = {}) {
  const me = await self($)
  if (!me.id) return
  await track($, patch)
  const status = JSON.stringify(progress((await read($, live))?.tasks ?? []))
  const argv = [...DATA_CMD, ...kindArgs(me), '--worker', ...idArgs(me), '--cwd', await $.session.cwd(), '--status', status]
  const { exitCode, stdout, stderr } = await $.process.run(argv, { timeoutMs: 90_000 })
  // Promoted to the boss while this ran (up to 90 s): drop it, or the worker view and title would come back.
  if (!workerNow()) return
  const got: WorkerDeck | null = exitCode === 0 ? JSON.parse(stdout) : null
  loadedKit ??= got?.kit || undefined
  await update($, mine, cur => got ?? (cur ? { ...cur, error: stderr.slice(0, 200) } : null))
  if (got?.worker && !workerShown && workerNow()) {
    workerShown = true
    void $.ui.open({ id: PANE, title: WORKER_TITLE })
  }
}

async function openUrl($: EngineInterface, url: string) {
  await $.process.run(['open', url], { timeoutMs: 10_000 })
}

async function openWorkspace($: EngineInterface, id: string) {
  const me = await self($)
  await $.process.run([...HOST_CMD, me.kind ?? '', me.id ?? '', 'open', id], { cwd: await $.session.cwd(), timeoutMs: 20_000 })
}

/** A pane button's click: its prompt goes to this session as if the user typed it, and a toast shows what went.
 * It only asks: whatever the prompt leads to, the boss's own rules gate it (template section 3). */
async function send($: EngineInterface, prompt: string) {
  const line = `sent: ${prompt.replace(/\s+/g, ' ').trim()}`
  $.ui.toast(line.length > TOAST_COLS ? `${line.slice(0, TOAST_COLS - 1)}…` : line)
  await $.prompt.submit({ text: prompt, asUser: true })
}

/** Unread mail now: the inbox dir only, so a prompt costs one listing. */
async function unreadMail($: EngineInterface) {
  const d = await read($, deck)
  if (!d?.mail?.dir) return undefined
  const entries = await $.fs.list(d.mail.dir).catch(() => [])
  const count = entries.filter(f => f.kind === 'file' && f.name.endsWith('.json')).length
  return mailContext(count, d.mail.items)
}

/** Toggle one expanded row: a worker's, a PR's or a boss's details under it. */
async function toggle($: EngineInterface, key: string, load: () => Promise<{ rows: Detail[]; links?: ProofLink[] }>) {
  const shown = await read($, peek)
  if (shown?.key === key) return update($, peek, () => null)
  await update($, peek, () => ({ key, rows: [{ label: '', value: 'loading…' }] }))
  const got = await load().catch(() => ({ rows: [{ label: 'error', value: 'could not load', color: 'error' }] }))
  // Closed, or another row opened, while this one loaded: keep what is shown now.
  await update($, peek, cur => (cur?.key === key ? { key, ...got } : cur))
}

async function prView($: EngineInterface, p: Pr) {
  const fields = 'statusCheckRollup,mergeable,mergeStateStatus,additions,deletions,changedFiles,updatedAt,headRefOid,latestReviews,reviewRequests'
  const { stdout } = await $.process.run(['gh', 'pr', 'view', String(p.num), '--repo', p.repo, '--json', fields], { timeoutMs: 30_000 })
  return prDetails(p, JSON.parse(stdout) as PrView, Math.floor((await $.clock.now()) / 1000))
}

/** A workspace's details and its PR's, in one accordion; the proof links of both. */
async function workerPeek($: EngineInterface, w: Worker) {
  // The worker's screen where its host can read one; otherwise nothing, and the worker's status file says what it is doing.
  const me = await self($)
  const [read, pr] = await Promise.all([
    w.id && w.term ? $.process.run([...HOST_CMD, me.kind ?? '', me.id ?? '', 'screen', w.id, w.term], { cwd: await $.session.cwd(), timeoutMs: 20_000 }) : undefined,
    w.pr ? prView($, w.pr).catch(() => [{ label: 'pr', value: 'could not load', color: 'error' }]) : [],
  ])
  const screen = read?.exitCode === 0 ? read.stdout : ''
  return { rows: workerDetails(w, screen, pr), links: pageLinks(w.pages, w.proof, w.pr?.proof ?? []) }
}

/** Picks this session's role and starts its pane. A failed host lookup decides nothing: it asks again a minute later. */
async function start($: EngineInterface) {
  const local = await localMd($)
  const me = await self($)
  if (me.failed) {
    $.clock.after(REFRESH_MS, () => void start($))
    return
  }
  if (isBoss(local, me.id)) return startBoss($)
  // Not the boss (a copy of its CLAUDE.local.md, another workspace on its checkout, any other session): a host session
  // gets the worker view once a boss's ledger has its dispatch row; anything else stays quiet. Either re-checks on each
  // tick, so a session that `/boss onboard` makes the boss mid-session gets the boss pane, host id or not.
  role = me.id ? 'worker' : undefined
  workerShown = false
  loadedKit = undefined
  if (me.id) void workerRefresh($)
  waitTimer = $.clock.every(REFRESH_MS, () => void promote($).then(p => {
    if (!p && role === 'worker') return workerRefresh($)
  }))
}

async function startBoss($: EngineInterface) {
  role = 'boss'
  loadedKit = undefined
  // A worker deck from before (a promotion, or a reload that kept the atoms) is not this session's any more.
  void update($, mine, () => null)
  void $.ui.open({ id: PANE, title: TITLE })
  void refresh($, true)
  $.clock.every(REFRESH_MS, () => void refresh($))
}

/** Read through a call so the re-check after an await is not narrowed away. */
const bossNow = () => role === 'boss'
const workerNow = () => role === 'worker'

/** A session that is not the boss yet but whose CLAUDE.local.md now marks it the boss (`/boss onboard` mid-session)
 * becomes the boss, as start() would have made it; never the reverse. True when it switched. */
async function promote($: EngineInterface) {
  if (role === 'boss') return false
  const local = await localMd($)
  const me = await self($)
  // Re-checked after the awaits: a tick and /boss-deck may race here, and only the first switches.
  if (bossNow() || me.failed || !isBoss(local, me.id)) return false
  waitTimer?.cancel()
  waitTimer = undefined
  await startBoss($)
  return true
}

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    hostSession = undefined
    top = undefined
    // Every session has /boss-deck: outside a boss or a dispatched worker it says how to set one up.
    await $.command.register({ name: 'boss-deck', description: 'Open the boss pane (or this worker\'s) and refresh it now' })
    await start($)
    return next(e)
  })

  on('command.run', { command: 'boss-deck' }, async $ => {
    if (await promote($)) return { text: 'Boss pane opened.' }
    if (role === 'worker') {
      await workerRefresh($)
      const shown = (await read($, mine))?.worker
      // The timer promoted this session while the refresh ran.
      if (bossNow()) return { text: 'Boss pane opened.' }
      if (!shown) return { text: `${NOT_BOSS} No boss ledger has a dispatch row for this workspace either.` }
      await $.ui.open({ id: PANE, title: WORKER_TITLE })
      return { text: 'Worker pane refreshed.' }
    }
    if (role !== 'boss') return { text: NOT_BOSS }
    await $.ui.open({ id: PANE, title: TITLE })
    await refresh($)

    return { text: 'Boss pane refreshed.' }
  })

  // While boss mail is unread, every prompt carries one context line naming it (never shown to the user).
  on('prompt.submit', async ($, e, next) => {
    if (e.command || e.isMeta) return next(e)
    // A worker's turn begins: the boss's messages before it are read.
    if (role === 'worker') {
      const at = await $.clock.now()
      void update($, live, cur => ({ tasks: [], now: '', ctx: null, ...cur, busy: true, turnAt: at }))
    }
    const note = await unreadMail($)
    return next(note ? { ...e, context: [...(e.context ?? []), note] } : e)
  })

  // Refresh right after the boss dispatches, messages, merges or comments, not only on the timer (boss-host logs the messages).
  on('tool.call', { tool: 'Bash' }, async ($, e, next) => {
    const ran = await next(e)
    if (role !== 'boss') return ran
    if (/boss-host (send|create|archive)|boss-merge|gh pr (merge|edit|comment)|boss-sync/.test(e.command)) void refresh($, false, true)

    return ran
  })

  // A worker's own tool calls move its task list and "now" line; its turn's end refreshes the view and its status file.
  on('tool.call', async ($, e, next) => {
    const ran = await next(e)
    if (role === 'worker' && e.agentId === undefined) void track($)
    return ran
  })
  on('turn.complete', async ($, e, next) => {
    if (role === 'worker' && e.agentId === undefined) void workerRefresh($, { busy: false })
    return next(e)
  })

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const { Box, Text, Button } = $.ui.resolve(e)
    const now = Math.floor((await $.clock.now()) / 1000)

    const cell = (w: number, child: unknown) => (
      <Box width={w} flexShrink={0}>
        {child as string}
      </Box>
    )
    const rest = (child: unknown) => (
      <Box flexGrow={1} flexShrink={1}>
        {child as string}
      </Box>
    )
    const text = (v: string, dim: boolean, color?: string) => (
      <Text dimColor={dim} color={color} wrap="truncate-end">
        {v}
      </Text>
    )
    const section = (name: string, note: string) => (
      <Box flexDirection="row" justifyContent="space-between" marginTop={1}>
        <Text dimColor bold>
          {name.toUpperCase()}
        </Text>
        <Text dimColor>{note}</Text>
      </Box>
    )
    // A plain Button per link: terminals without OSC 8 would print a Link's whole URL.
    const linkButton = (k: string, label: string, url: string) => (
      <Button plain key={k} onPress={() => void openUrl($, url)}>
        <Text color="suggestion">{label}</Text>
      </Button>
    )
    const ask = (k: string, b: DeckButton) => (
      <Button plain key={k} onPress={() => void send($, b.prompt)}>
        <Text color="suggestion">{b.label}</Text>
      </Button>
    )
    const askRow = (k: string, bs: DeckButton[]) =>
      bs.length > 0 && (
        <Box flexDirection="row" columnGap={2} flexWrap="wrap">
          {bs.map(b => ask(`ask-${k}${b.label}`, b))}
        </Box>
      )
    type Open = { key: string; label: string; press: () => void }
    // The expanded row's ways out (proof, the workspace, GitHub) share one line, wrapping only when the pane is too narrow.
    // A worker's prompt buttons (asks) sit on their own line above them.
    const details = (rows: Detail[], links: ProofLink[], opens: Open[], asks: unknown) => (
      <Box flexDirection="column" paddingLeft={4} marginBottom={1}>
        {rows.map(r => (
          <Box flexDirection="row">
            {cell(9, text(r.label, true))}
            {rest(text(r.value, !r.color, r.color))}
          </Box>
        ))}
        {asks as string}
        {(links.length > 0 || opens.length > 0) && (
          <Box flexDirection="row" columnGap={2} flexWrap="wrap">
            {links.map((l, i) => linkButton(`proof-${l.url}-${i}`, `${l.label} ↗`, l.url))}
            {opens.map(o => (
              <Button plain key={o.key} onPress={o.press}>
                <Text color="suggestion">{o.label}</Text>
              </Button>
            ))}
          </Box>
        )}
      </Box>
    )
    const parts = (ps: { text: string; color?: string }[]) => (
      <Text dimColor wrap="truncate-end">
        {ps
          .filter(p => p.text)
          .map((p, n) => (
            <Text dimColor={!p.color} color={p.color}>{(n ? ' · ' : '') + p.text}</Text>
          ))}
      </Text>
    )

    // A worker session: its own dispatch, top to bottom; empty sections drop out. Never in the boss's session.
    const mw = await read($, mine)
    if (role !== 'boss' && (role === 'worker' || mw?.worker)) {
      const v = mw?.worker
      if (!v) return <Text dimColor>{mw?.error ? `data error: ${mw.error}` : 'loading…'}</Text>
      const l = await read($, live)
      const tasks = l?.tasks ?? []
      const fresh = newMsgs(v, l)
      const warn = workerWarnings(v, l, kitStale(loadedKit, mw?.kit))
      const field = (k: string, child: unknown) => (
        <Box flexDirection="row">
          {cell(7, text(k, true))}
          {rest(child)}
        </Box>
      )
      // Proof links not already listed under PAGES.
      const links = pageLinks(undefined, v.pr?.proof ?? [], v.proof).filter(x => !(v.pages ?? []).some(p => p.url === x.url))
      const MARK = { completed: ['✓', 'success'], in_progress: ['●', 'suggestion'], pending: ['○', undefined] } as const
      return (
        <Box flexDirection="column" paddingX={1}>
          {mw?.error && text(`data error: ${mw.error}`, false, 'error')}
          <Box flexDirection="row" justifyContent="space-between" columnGap={2}>
            <Box flexShrink={1}>
              <Text bold wrap="truncate-end">{`WORKER  ${v.name} · ${v.task}`}</Text>
            </Box>
            <Box flexShrink={0}>
              <Text dimColor>{`boss: ${v.project}`}</Text>
            </Box>
          </Box>
          {v.pagesTo && text(`pages → ${v.pagesTo}`, true)}
          {field('goal', text(v.goal, false))}
          {v.pr && field('pr', parts(prParts(v.pr)))}
          {field('state', parts(stateParts(v, l, ago, now)))}

          {tasks.length > 0 && section('tasks', `${tasks.filter(t => t.status === 'completed').length} of ${tasks.length} done`)}
          {tasks.map(t => (
            <Box flexDirection="row">
              {cell(2, text(MARK[t.status][0], t.status === 'pending', MARK[t.status][1]))}
              {rest(text(t.status === 'in_progress' ? t.active || t.subject : t.subject, t.status !== 'in_progress'))}
            </Box>
          ))}

          {v.delivered.length > 0 && section('delivered', `${v.delivered.length} newest`)}
          {v.delivered.map(r => field(r.hm, text(r.kind === 'commit' ? r.text : [r.kind, r.text].filter(Boolean).join('  '), true)))}

          {(v.pages?.length ?? 0) > 0 && section('pages', `${v.pages?.length} newest`)}
          {(v.pages ?? []).map((p, i) => field(p.at ? ago(Math.max(0, now - p.at)) : '', linkButton(`page-${p.url}-${i}`, `${p.title} ↗`, p.url)))}

          {v.notes.length > 0 && section('notes', '.boss-worker/notes.md')}
          {v.notes.map(n => text(n, true))}

          {v.msgs.length > 0 && section('from boss', `${fresh} new`)}
          {v.msgs.slice(0, MSG_ROWS).map((m, i) => field(m.hm, text(m.text, i >= fresh)))}

          {warn.length > 0 && <Box marginTop={1}>{text(`! ${warn.join(' · ')}`, false, 'warning')}</Box>}
          <Box flexDirection="row" justifyContent="space-between" columnGap={2} marginTop={1}>
            <Box flexDirection="row" flexWrap="wrap" columnGap={2} flexShrink={1}>
              {links.map((x, i) => linkButton(`proof-${x.url}-${i}`, `${x.label} ↗`, x.url))}
              {v.pr?.url && linkButton('pr', 'PR ↗', v.pr.url)}
              {v.boss.workspace && (
                <Button plain key="boss" onPress={() => void openWorkspace($, v.boss.workspace)}>
                  <Text color="suggestion">boss ↗</Text>
                </Button>
              )}
            </Box>
            <Box flexShrink={0}>
              <Text dimColor>{[l?.ctx != null ? `ctx ${l.ctx}%` : '', `${ago(Math.max(0, now - (mw?.at ?? now)))} ago`].filter(Boolean).join(' · ')}</Text>
            </Box>
          </Box>
        </Box>
      )
    }

    const d = await read($, deck)
    if (!d) return <Text dimColor>loading…</Text>
    const shown = await read($, peek)

    const openWs = (id: string): Open[] => (id ? [{ key: `open-${id}`, label: 'open workspace ↗', press: () => void openWorkspace($, id) }] : [])
    const openGh = (url?: string): Open[] => (url ? [{ key: `gh-${url}`, label: 'open on GitHub ↗', press: () => void openUrl($, url) }] : [])

    // A PR no workspace owns is its own row; one untouched for STALE_PR_DAYS folds into one quiet line.
    const loose = d.prs.filter(p => !p.ws)
    const cutoff = (now - STALE_PR_DAYS * 86400) * 1000
    const isStale = (p: Pr) => !!p.updated && Date.parse(p.updated) < cutoff
    const stale = loose.filter(isStale)
    // Live workers first, then idle ones, then stale drafts and conflicts; done today last. Row order is hotkey order.
    const stuck = (w: Worker) => !isActive(w) && w.stage !== 'done' && !!w.pr && (w.pr.draft || !!w.pr.conflicts || w.pr.merge === 'CONFLICTING')
    const order = (w: Worker) => (w.stage === 'done' ? 100 : rank(w) + (stuck(w) ? 10 : 0))
    const workers = [...d.workers].sort((a, b) => order(a) - order(b))
    type Item = { key: string; row: Row; load: () => Promise<{ rows: Detail[]; links?: ProofLink[] }>; opens: Open[]; asks?: DeckButton[] }
    const workerItem = (w: Worker): Item => ({ key: `w-${w.ws}`, row: workerRow(w, now), load: () => workerPeek($, w), opens: [...openWs(w.id), ...openGh(w.pr?.url)], asks: buttons(d.workerButtons, w) })
    const prItems: Item[] = loose
      .filter(p => !isStale(p))
      .map(p => ({ key: `p-${p.repo}-${p.num}`, row: prRow(p, now), load: async () => ({ rows: await prView($, p), links: p.proof }), opens: openGh(p.url) }))

    // One tree: each boss a header, its workers (its ledger rows' Boss cell) under it; rows naming no live boss under
    // "unowned" last. A row naming no boss is the only boss's while there is one, as the ledger has always read it.
    const bossList = d.bosses ?? []
    const ownerOf = (cell?: string) => (cell ? bossList.find(b => b.id === cell || b.id.slice(0, 8) === cell) : bossList.length === 1 ? bossList[0] : undefined)
    const me = bossList.find(b => b.me)
    const hiddenIn = (b?: Boss) =>
      d.hiddenBy ? Object.entries(d.hiddenBy).reduce((n, [cell, k]) => n + (ownerOf(cell) === b ? k : 0), 0) : b === me ? (d.workersHidden ?? 0) : 0
    // The PR-only rows are this boss's tracked PRs: they close its group.
    const group = (b?: Boss) => ({ b, items: [...workers.filter(w => ownerOf(w.boss) === b).map(workerItem), ...(b === me ? prItems : [])], hidden: hiddenIn(b) })
    const groups = [...bossList.map(group), group(undefined)].filter(g => g.b || g.items.length || g.hidden)
    const folds = (await read($, fold)) ?? {}
    const isOpen = (b?: Boss) => (b ? (folds[b.id] ?? b.me) : (folds[''] ?? true))
    let hotkeys = 0

    const flat = (s: string) => s.replace(/\s+/g, ' ').trim()
    // Quiet by design: one accent for what needs the user (your move, conflicts, blocked, CI red); a dim row stays dim
    // but for an error. "no DONE" repeats what a dim idle row already says, "working" what its ● does.
    const accent = (c?: string) => (c === 'warning' || c === 'error' ? 'warning' : undefined)
    const QUIET = new Set(['no DONE', 'working'])
    // One quiet line per row, never wrapping: the mark, then the whole row is a button that expands it. A long last part
    // (a worker's last message) is cut at the pane's edge; the whole of it shows in a card while the pointer is on the row.
    const row = (it: Item, hotkey?: number) => {
      const r = it.row
      const open = shown?.key === it.key
      const nameW = hotkey ? 13 : 16
      const full = r.parts.at(-1)?.text ?? ''
      return (
        <Box flexDirection="column" key={`row-${it.key}`}>
          {flat(full).length > 40 && (
            <Box position="absolute" bottom={1} left={4} right={0} display="none" hover={{ display: 'flex' }} borderStyle="round" paddingX={1} backgroundColor="inverseText">
              <Text wrap="wrap">{full}</Text>
            </Box>
          )}
          <Box flexDirection="row">
            {cell(2, text(r.mark, r.dim || !accent(r.markColor), r.dim ? undefined : accent(r.markColor)))}
            {/* A hotkey's "1: " takes 3 of the name's 16 cells. */}
            {rest(
              // A Box child makes the Button a block, whose Text truncates at the pane's edge (a plain label wraps).
              <Button plain key={`peek-${it.key}`} hotkey={hotkey ? String(hotkey) : undefined} onPress={() => void toggle($, it.key, it.load)}>
                <Box>
                  <Text dimColor={r.dim} bold={open} wrap="truncate-end">
                    {r.name.replace(/^[a-z]+\//, '').slice(0, nameW - 2).padEnd(nameW)}
                    {(r.tag === '—' ? '' : r.tag).slice(0, 6).padEnd(7)}
                    {r.parts
                      .filter(p => p.text && !QUIET.has(p.text))
                      .map((p, n) => (
                        <Text color={r.dim && p.color !== 'error' ? undefined : accent(p.color)}>{(n ? '  ' : '') + flat(p.text)}</Text>
                      ))}
                  </Text>
                </Box>
              </Button>,
            )}
          </Box>
          {open && shown && details(shown.rows, shown.links ?? [], it.opens, askRow(`${it.key}-`, it.asks ?? []))}
        </Box>
      )
    }

    return (
      <Box flexDirection="column" paddingX={1}>
        {d.error && text(`data error: ${d.error}`, false, 'error')}
        {d.review && linkButton('review', `review ↗ ${d.review.date}`, d.review.url)}
        <Text bold wrap="wrap">
          {d.next || 'Nothing needs you.'}
        </Text>
        {d.nextUnlinted && text('not written with bosskit.py next', true)}
        {d.pagesTo && text(`pages → ${d.pagesTo}`, true)}
        {askRow('', buttons(d.buttons))}
        {kitStale(loadedKit, d.kit) && (
          <Box flexDirection="row">
            {cell(2, text('›', false, 'warning'))}
            {rest(text(KIT_STALE, false, 'warning'))}
          </Box>
        )}
        {d.attention.map(a => (
          <Box flexDirection="row">
            {cell(2, text(a.level === 'act' ? '›' : '·', a.level !== 'act', a.level === 'act' ? 'warning' : undefined))}
            {rest(text(a.text, a.level !== 'act', a.level === 'act' ? 'warning' : undefined))}
          </Box>
        ))}

        {/* Input from outside this session, today boss mail: shown only while something is unread. */}
        {(d.mail?.count ?? 0) > 0 && (
          <Box flexDirection="column">
            {section('inbox', `${d.mail?.count} unread · boss-mail inbox`)}
            {(d.mail?.items ?? []).slice(0, INBOX_ROWS).map(m => (
              <Box flexDirection="row">
                {cell(10, text(m.kind, false, 'warning'))}
                {rest(text(`${m.from}: ${m.subject}`, false))}
              </Box>
            ))}
            {(d.mail?.count ?? 0) > INBOX_ROWS && text(`+${(d.mail?.count ?? 0) - INBOX_ROWS} more`, true)}
          </Box>
        )}

        {groups.map(({ b, items, hidden }) => {
          const key = b?.id ?? ''
          const open = isOpen(b)
          const head: Pick<Row, 'name' | 'dim' | 'parts'> = b ? bossRow(b, now) : { name: 'unowned', dim: true, parts: [{ text: `${items.length + hidden} worker${items.length + hidden === 1 ? '' : 's'}` }] }
          // A collapsed header is one dim line; a count shows only when it is not zero.
          return (
            <Box flexDirection="column" marginTop={b === groups[0]?.b ? 1 : 0}>
              <Box flexDirection="row">
                {cell(2, text(open ? '▾' : '▸', true))}
                {rest(
                  <Button plain key={`boss-${key}`} onPress={() => void update($, fold, cur => ({ ...cur, [key]: !open }))}>
                    <Box>
                      <Text dimColor={head.dim || !open} bold={!!b?.me && open} wrap="truncate-end">
                        {head.name.padEnd(18)}
                        {head.parts
                          .filter(p => p.text && !/^0 /.test(p.text))
                          .map((p, n) => (
                            <Text color={accent(p.color)}>{(n ? '  ' : '') + p.text}</Text>
                          ))}
                      </Text>
                    </Box>
                  </Button>,
                )}
                {/* The boss's own details (next, state, sessions, pages): one dim glyph, not a word. */}
                {b && (
                  <Box flexShrink={0}>
                    <Button plain dimColor key={`peek-b-${b.id}`} onPress={() => void toggle($, `b-${b.id}`, async () => ({ rows: bossDetails(b, now), links: pageLinks(b.pages) }))}>
                      …
                    </Button>
                  </Box>
                )}
              </Box>
              {b && shown?.key === `b-${b.id}` && details(shown.rows, shown.links ?? [], openWs(b.workspace), null)}
              {open && (
                <Box flexDirection="column" paddingLeft={2}>
                  {items.map(it => row(it, hotkeys < 9 ? ++hotkeys : undefined))}
                  {hidden > 0 && text(`+${hidden} more`, true)}
                </Box>
              )}
            </Box>
          )
        })}
        {stale.length > 0 && (
          <Box flexDirection="row" flexWrap="wrap">
            {text(`${stale.length} idle ${STALE_PR_DAYS}d+ `, true)}
            {stale.map(p => (
              <Button plain key={`stale-${p.num}`} onPress={() => void openUrl($, p.url)}>
                <Text dimColor color={p.ci === 'red' ? 'error' : undefined}>{`#${p.num} `}</Text>
              </Button>
            ))}
          </Box>
        )}
        {d.watchers
          .filter(w => w.stale)
          .map(w => text(`! watcher ${w.ws.slice(0, 8)} stale, no beat for ${ago(w.beatS)}`, false, 'error'))}
        {d.watchers
          .filter(w => !w.stale && w.rearms > 0)
          .map(w => text(`watcher ${w.ws.slice(0, 8)} re-armed ${w.rearms}x`, true))}

        {/* One dim line: the tracker, then the data's age. */}
        <Box marginTop={1}>{text([footer(d), `${ago(now - d.at)} ago`].filter(Boolean).join(' · '), true)}</Box>
      </Box>
    )
  })
}

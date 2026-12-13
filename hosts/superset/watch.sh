#!/bin/bash
# watch.sh <workspaceId> <terminalId> [<branch>] [--task <id>] [--session <Claude session id or Paradev agent id>]   the superset host plugin's watcher, started by `boss-host watch`
# (run with run_in_background; never edit while one runs)
# The boss ALWAYS watches for done with this script, never `superset terminals wait --match`. Three facts about the screen:
#  1. Claude Code draws the whole reply box at once, so the envelope's first line can land 48 rows above the bottom,
#     outside a `--max-lines 30` window (a one-line regex timed out at 30 and matched at once at 60).
#  2. Workers wrap the envelope: `BOSS_WORKER_DONE` on one line, `task: x` on the next, so a one-line regex never matches.
#     (The older token SUPERSET_WORKER_DONE / _BLOCKED counts the same, everywhere below.)
#  3. `terminals read` returns only the visible screen, which is as tall as the worker's pane (often 32 rows) even with
#     `--max-lines 600`; an envelope taller than the pane never shows its first line (a 46-row reply box in a 32-row pane
#     fired 17.7 h late, once the pane had grown taller).
# So: (a) `sig` strips the box and side pane, joins the token with the next non-empty line, and counts an envelope only when
# the token is directly followed by `task: <id>` (prose like "the BOSS_WORKER_DONE envelope for task x" never fires;
# templates whose field value is <placeholder> or literally "..." are skipped, and so is the PR comment's hidden marker
# <!-- BOSS_WORKER_DONE task: x -->, which a dispatch prompt quotes with the real id); (b) the optional <branch> adds a check that does not depend on the screen:
# about every 3rd poll, `gh pr list --head <branch> --state all` fires "PR READY #n" when a PR gets a comment holding a DONE
# envelope or its hidden marker, becomes non-draft or merges, and was not so at start (run from the repo, or set GH_REPO).
# (c) When the screen shows no new envelope, `said` reads the worker's last replies from its Claude Code transcript
# ($CLAUDE_CONFIG_DIR or ~/.claude, projects/<worktree path with every non-alphanumeric as ->/<newest>.jsonl) through the same `sig`,
# against its own baseline, so an envelope taller than the pane still fires.
# (d) The transcript read is pinned to the watched agent's own session: it is resolved from Claude Code's session
# registry ($CLAUDE_CONFIG_DIR or ~/.claude, sessions/<pid>.json) at start and again on every poll that reads the transcript
# (a pane registered first may be joined by the worker's): the live session in the worktree, the one started at or after the
# terminal's createdAt among several, else the transcript that changed last; never the session that runs this watcher (the boss's,
# which may share the worktree); `--session <id>` pins it to that Claude session's transcript and skips the registry; an id with no transcript is Paradev's own agent id (`agents create`'s sessionId, the terminal id): it resolves to the live session whose process env has SUPERSET_TERMINAL_ID=<id> (else, if none lived by then or it has not resolved yet, the one started at or after that terminal's creation; none otherwise), and one stderr line says which. The baseline is
# "<message uuid>|<sig>", so a follow-up's envelope word for word an old one still fires. Only when none is found does it read the newest transcript of the worktree (any session's, an old
# one's envelope can fire), and says so in one stderr line. (e) `--task <id>`: an envelope whose task: is another id never fires
# (screen or transcript); it is skipped when the last envelope is picked, so it never touches the baseline. `watch.sh --sig [--task <id>] < screen` applies the same filter.
# Workers keep their PR draft and post a status comment ending with the marker there; the boss marks it ready. `--ready < pr-list.json` prints the numbers (tests/test-watch.sh).
# Blocked: agent state `blocked`, or a permission prompt drawn as whole lines in the bottom 20 rows (asks); never answered.
# Idle fallback (for a worker that asks in plain text): 9 idle polls (3 min) with an unchanged screen (digits ignored: a status-line clock ticks every minute), 135 (45 min) while the bottom lines show a background shell or monitor ("1 shell": a worker waiting on its own yarn verify:pr, 10-30 min under load); envelopes fire at once, so a long fallback costs nothing.
# Manual mode: when the user types in the worker's own session, its prompt hook logs a `manual` event. `boss-event --manual`
# says "new" the first time any watcher asks about that event (recorded in the boss's cache: one wake per burst, also for a
# burst that landed before this watcher started), which fires "WORKER MANUAL" once; a manual burst changes nothing else: the idle fallback
# fires as for any worker (the boss manages it too).
# On a fire it logs the stage to the boss's events.jsonl through bin/boss-event (DONE, BLOCKED, PR READY or merged), for the boss-deck stages.
# Env: BOSS_HOST (default: first host), BOSS_HOST_CLI (default: superset); boss-host sets both to what the adapter resolved.
# Poll 20 s, a pass 3 h (BOSS_WATCH_POLL_S, BOSS_WATCH_POLLS: 540). Needs the superset CLI, jq (gh for <branch>).
# Liveness: every poll touches $BOSS_WATCHER_FILE (cache/watchers/<pid>.json, set by `boss-host watch`), the deck's beat. Self-heal: a pass
# that times out re-arms in place (same worker, terminal, branch and baselines) up to 3 times, counted as "rearms" in that file, then TIMEOUT.
# TERMINAL GONE needs `terminals list` to answer and show the terminal exited or absent: an empty read, or a CLI that fails (exit 137
# from a killed binary), is a failed read and the watcher keeps going; 9 in a row fire TERMINAL UNREADABLE.
# It reads the screen: this host's workers leave the envelope there.
# `sig` ignores any line whose box border starts past column 20 (the boss's own message box, which may quote a done-message with real values).
# `sig` is "DONE|<id>|<first 30 chars of summary>" (or BLOCKED), so a new envelope with an already-seen task id still differs from the
# baseline (a dispatch message that quotes the done-message once poisoned it). `watch.sh --sig < screen` prints it, nothing if none (tests/test-watch.sh).
sig(){ LC_ALL=C awk -v want="$K" '/^ {21,}(│|╭|╰)/ { l[NR] = ""; next }   # the boss'\''s own message box is drawn past column 20: never an envelope
  { gsub(/││.*$/, ""); gsub(/│|─|╭|╮|╰|╯|⏺/, " "); l[NR]=$0 }
  END { for (n = NR; n > 0; n--) if (match(l[n], /(BOSS|SUPERSET)_WORKER_(DONE|BLOCKED)/)) {
    if (substr(l[n], 1, RSTART - 1) ~ /<!--[ \t]*$/) continue   # the hidden marker of a PR comment (a prompt quotes it): never the envelope
    k = substr(l[n], RSTART, RLENGTH); sub(/^.*_WORKER_/, "", k); r = substr(l[n], RSTART + RLENGTH)
    for (m = n + 1; m <= NR && l[m] ~ /^[ \t]*$/; m++) ;
    if (m <= NR) r = r " " l[m]
    if (r !~ /^[ \t]*task:[ \t]*[A-Za-z0-9._-]/) continue
    b = ""; for (i = n; i <= n + 6 && i <= NR; i++) { if (i > n && l[i] ~ /(BOSS|SUPERSET)_WORKER_(DONE|BLOCKED)/) break; b = b " " l[i] }   # up to the next envelope
    if (b ~ /(task|summary|files|checks|proof|handoff|reason|needs):? *(<[a-z]|\.\.\.)/) continue
    sub(/^[ \t]*task:[ \t]*/, "", r); sub(/[^A-Za-z0-9._-].*$/, "", r)
    if (want != "" && r != want) continue   # --task: another task'\''s envelope is skipped, so the last one of the watched task is taken
    su = ""; if (match(b, /summary:? +/)) { su = substr(b, RSTART + RLENGTH, 30); gsub(/[ \t]+/, " ", su); sub(/ $/, "", su) }
    print k "|" r "|" su; exit } }'; }
# PR numbers that count as done: merged, open non-draft (unless BOSS_PR_DRAFT=0: workers open ready PRs, config github.draft),
# or carrying a comment whose line starts a DONE envelope or holds its hidden marker (<!-- BOSS_WORKER_DONE task: x -->, the
# human-readable status comment's last line)
pick(){ jq -r '.[] | select(.state == "MERGED" or (.state == "OPEN" and ((.isDraft == false and $ENV.BOSS_PR_DRAFT != "0")
    or any((.comments // [])[]; .body | test("(^|\n)[ \t>`]*(<!--[ \t]*)?(BOSS|SUPERSET)_WORKER_DONE\\s+task:[ \t]*[A-Za-z0-9._-]"))))) | .number'; }
[ "$1" = --ready ] && { pick; exit; }
# --task <id> and --session <id> may sit anywhere; the rest are the positional arguments
K=; SID=; a=(); while [ $# -gt 0 ]; do case "$1" in
  --task|--session) [ -n "${2:-}" ] || { echo "watch.sh: $1 needs a ${1#--} id" >&2; exit 2; }; [ "$1" = --task ] && K=$2 || SID=$2; shift 2;;
  *) a+=("$1"); shift;; esac; done; set -- ${a[@]+"${a[@]}"}
[ "$1" = --sig ] && { sig; exit; }
W=$1; T=$2; B=$3
# log a stage for the boss-deck; a failure here never stops the watcher
EV=${BOSS_BIN:-$(dirname "$0")/../../bin}/boss-event
ev(){ "$EV" "$W" "$@" >/dev/null 2>&1 || true; }
S=${BOSS_HOST_CLI:-superset}
H=${BOSS_HOST:-$("$S" hosts list --json | jq -r 'if type=="array" then .[0].id else .hosts[0].id end')}
WT=$("$S" workspaces list --host "$H" --json 2>/dev/null | jq -r --arg w "$W" '(if type == "array" then . else .workspaces end)[]? | select(.id == $w) | .worktreePath // empty')
TD=${CLAUDE_CONFIG_DIR:-$HOME/.claude}/projects/$(printf %s "$WT" | sed 's/[^A-Za-z0-9]/-/g')
# The agent's own session: among the live Claude sessions (registry sessions/<pid>.json) in this worktree with a transcript, the only
# one; of several, the one started at or after the terminal's createdAt (closest first), then up to 5 s before it; else (a host
# restart moves createdAt past startedAt) the one whose transcript changed last. Prints the transcript path, then a note line
# when it chose among several; nothing when there is none. Re-run every poll (a session may register after the watcher starts).
# The session that runs this watcher (the boss's) is never the agent's: $CLAUDE_SESSION_ID / $CLAUDE_CODE_SESSION_ID, and the
# registry file sessions/<pid>.json of any ancestor process. A boss watching a session in its own workspace shares the worktree.
ME=" ${CLAUDE_SESSION_ID:-} ${CLAUDE_CODE_SESSION_ID:-} "; p=$PPID
while [ "${p:-0}" -gt 1 ]; do [ -f "${TD%/projects/*}/sessions/$p.json" ] && ME="$ME$(jq -r '.sessionId // empty' "${TD%/projects/*}/sessions/$p.json" 2>/dev/null) "
  p=$(ps -o ppid= -p "$p" 2>/dev/null | tr -d ' '); done
own(){ local c f rows pick r m pid sid
  # --session <id>: a Claude session's transcript, in any project dir (the registry is not asked). An id with no transcript is
  # Paradev's own agent id (`agents create` prints the terminal id as sessionId): resolved below to the Claude session in that terminal.
  if [ -n "$SID" ]; then f=$(ls "${TD%/projects/*}"/projects/*/"$SID".jsonl 2>/dev/null | head -1); [ -n "$f" ] && { echo "$f"; return 0; }
    [ -n "$WT" ] || { echo "$TD/$SID.jsonl"; return 0; }; fi
  [ -n "$WT" ] || return 0
  c=$("$S" terminals list --workspace "$W" --host "$H" --json 2>/dev/null | jq -r --arg t "${SID:-$T}" '(.sessions // .)[]? | select(.terminalId == $t) | .createdAt // empty' | head -1)
  rows=$(for f in "${TD%/projects/*}"/sessions/*.json; do [ -f "$f" ] || continue
    jq -r --arg w "$WT" 'select(.cwd == $w) | "\(.pid) \(.sessionId) \(.startedAt // 0)"' "$f" 2>/dev/null; done |
    while read -r pid sid st; do case "$ME" in (*" $sid "*) continue;; esac; kill -0 "$pid" 2>/dev/null && [ -f "$TD/$sid.jsonl" ] && echo "$sid $st $pid"; done)
  if [ -n "$SID" ]; then   # a Paradev agent id: the live session whose process env names that terminal, else the one started closest after it
    while read -r sid _ pid; do [ -n "$sid" ] && ps -E -p "$pid" -o command= 2>/dev/null | grep -qF "SUPERSET_TERMINAL_ID=$SID" && m=$sid; done <<<"$rows"
    [ -n "${m:-}" ] && { echo "$TD/$m.jsonl"; echo "watch.sh: --session $SID is a Paradev agent id, not a Claude session; pinned Claude session $m (its process runs in that terminal)"; return 0; }; fi
  if [ -n "$SID" ]; then   # no env match. Once resolved the pin is kept, whether or not its process still lives (it may exit right after its last reply).
    [ -f "$OWN" ] && { echo "$OWN"; return 0; }
    # Not yet resolved: only a session that started at or after the terminal (same 5 s tolerance as below) can be that terminal's; none qualifies when the
    # terminal's createdAt is unknown or later than every session (a host restart moves it; the env match above covers a live session then). Else nothing
    # is read: the path below never exists, so another session's transcript is never taken for it.
    rows=$(echo "$rows" | awk -v c="${c:-0}" 'c > 0 && $2 >= c - 5000')
    [ -n "$rows" ] || { echo "$TD/$SID.jsonl"; return 0; }; fi
  [ -n "$rows" ] || return 0
  r=$(if [ "$(echo "$rows" | wc -l)" -gt 1 ]; then
    pick=$(echo "$rows" | awk -v c="${c:-0}" 'c > 0 && $2 >= c - 5000 { print ($2 >= c ? 0 : 1), ($2 >= c ? $2 - c : c - $2), $1 }' | sort -k1,1n -k2,2n | head -1 | cut -d' ' -f3)
    if [ -n "$pick" ]; then echo "$TD/$pick.jsonl"; echo "watch.sh: several live sessions in $WT; took the one started closest after the terminal"
    else echo "$rows" | while read -r sid _; do echo "$TD/$sid.jsonl"; done | xargs ls -t | head -1; echo "watch.sh: several live sessions in $WT; took the one whose transcript changed last"; fi
  else echo "$TD/${rows%% *}.jsonl"; fi)
  if [ -n "$SID" ]; then f=${r%%$'\n'*}; f=${f##*/}   # no env match: say which Claude session the id was taken for
    echo "${r%%$'\n'*}"; echo "watch.sh: --session $SID is a Paradev agent id, not a Claude session; pinned Claude session ${f%.jsonl} (no process with that terminal id; by start time)"
  else echo "$r"; fi; }
# resolve: set OWN from own(), and say on stderr (once per change) what it chose among several or that it found none
OWN=?; NOTE=; NOSAY=   # OWN starts as a sentinel so the first resolve always reports
resolve(){ local r p n; r=$(own); p=${r%%$'\n'*}; n=; case "$r" in *$'\n'*) n=${r#*$'\n'};; esac
  if [ "$p" != "$OWN" ]; then OWN=$p; tbase=$(said | tsig)   # a new session: its own baseline
    [ -z "$p" ] && [ -z "$NOSAY" ] && { echo "watch.sh: could not resolve the agent's own session; reading the newest transcript in $TD (any session's)" >&2; NOSAY=1; }; fi
  [ -n "$n" ] && [ "$n" != "$NOTE" ] && echo "$n" >&2; NOTE=$n; }
# said: the worker's last 5 reply texts, one JSON line each {u: the message's uuid, t: its text}; text prints the texts.
# tsig: "<uuid>|<sig>" of the newest text holding an envelope, so a follow-up's envelope word for word an old one still differs.
said(){ local f=$OWN; [ -n "$f" ] || { [ -n "$WT" ] && f=$(ls -t "$TD"/*.jsonl 2>/dev/null | head -1) && [ -n "$f" ]; } || return 0
  tail -n 400 "$f" 2>/dev/null | jq -cRn '[inputs | fromjson? | select(.type? == "assistant") | {u: (.uuid // .timestamp // ""), t: (.message.content[]? | select(.type? == "text") | .text | gsub("[*`]"; ""))}] | .[-5:][]' 2>/dev/null; }
text(){ jq -r .t; }
tsig(){ local j s; while IFS= read -r j; do s=$(printf %s "$j" | text | sig); [ -n "$s" ] && echo "$(printf %s "$j" | jq -r .u)|$s"; done | tail -1; }
# a permission or security prompt in the bottom rows (Claude Code's "Do you want to proceed?" or its numbered Yes/No menu),
# which the host may not report as blocked; each must be a whole line, so prose quoting them never counts. Never answered.
asks(){ tail -n 20 | sed 's/││.*$//; s/│/ /g' | grep -qE '^[ ]*Do you want to [^?]*\?[ ]*$|^[ ]*(❯|>)?[ ]*1\. Yes([ ,].*)?[ ]*$'; }
scr(){ "$S" terminals read --workspace "$W" --host "$H" --terminal "$T" --max-lines 600 --json 2>/dev/null | jq -r '.text // empty'; }
# numbers of this branch's PRs that count as done (pick); fails when gh does
ready(){ local j; j=$(gh pr list --head "$B" --state all --json number,isDraft,state,comments 2>/dev/null) || return 1
  echo "$j" | pick; }
# the terminal is confirmed gone: `terminals list` answered, and it is exited or not listed
gone(){ local j; j=$("$S" terminals list --workspace "$W" --host "$H" --json 2>/dev/null) || return 1
  echo "$j" | jq -e --arg t "$T" '(.sessions // .) | type == "array" and all(.[]; .terminalId != $t or .exited == true)' >/dev/null 2>&1; }
# the beat and the re-arm count, in the watcher's file (none when run by hand); a failure here never stops the watcher.
# rearmed stages <pid>.json.tmp beside it (the deck skips non-.json names) and fails when the write or the mv does.
beat(){ [ -n "${BOSS_WATCHER_FILE:-}" ] && touch "$BOSS_WATCHER_FILE" 2>/dev/null; return 0; }
rearmed(){ [ -n "${BOSS_WATCHER_FILE:-}" ] || return 0
  jq --argjson n "$1" '.rearms = $n' "$BOSS_WATCHER_FILE" > "$BOSS_WATCHER_FILE.tmp" 2>/dev/null && mv "$BOSS_WATCHER_FILE.tmp" "$BOSS_WATCHER_FILE"; }
tbase=; resolve; base=$(scr | sig); idle=0; unread=0; lasth=""; prbase=""; prok=0
[ -n "$B" ] && prbase=$(ready) && prok=1
polls=${BOSS_WATCH_POLLS:-540}
for i in $(seq 1 $((polls * 4))); do   # a pass is polls polls; 3 re-arms keep the baselines
  sleep "${BOSS_WATCH_POLL_S:-20}"
  beat; [ "$i" -gt 1 ] && [ $(((i - 1) % polls)) -eq 0 ] && rearmed $(((i - 1) / polls))
  txt=$(scr)
  if [ -z "$txt" ]; then gone && { echo "TERMINAL GONE (session ended or host restarted)"; exit 0; }
    unread=$((unread + 1)); [ "$unread" -ge 9 ] && { echo "TERMINAL UNREADABLE (no screen for $unread polls in a row, terminal not gone: check the host CLI)"; exit 0; }
    continue; fi
  unread=0
  cur=$(echo "$txt" | sig)
  if [ -z "$cur" ] || [ "$cur" = "$base" ]; then   # not on the screen: the transcript (an envelope taller than the pane)
    resolve; j=$(said); tk=$(echo "$j" | tsig); cur=${tk#*|}
    if [ -n "$tk" ] && [ "$tk" != "$tbase" ]; then txt=$(echo "$j" | text); else cur=; fi
  fi
  if [ -n "$cur" ]; then
    n=$(echo "$txt" | grep -nE "(BOSS|SUPERSET)_WORKER_" | tail -1 | cut -d: -f1)
    ev "${cur%%|*}" "$(echo "${cur#*|}" | sed 's/|/: /')"
    echo "ENVELOPE $cur"; echo "$txt" | tail -n +$n | sed 's/││.*$//' | head -60; exit 0
  fi
  if [ -n "$B" ] && [ $((i % 3)) -eq 0 ] && now=$(ready); then
    if [ "$prok" = 0 ]; then prbase=$now; prok=1   # first successful read becomes the baseline
    else new=$(comm -13 <(echo "$prbase" | sort) <(echo "$now" | sort) | grep . | head -1)
      [ -n "$new" ] && { [ "$(gh pr view "$new" --json state -q .state 2>/dev/null)" = MERGED ] && ev merged "PR #$new" || ev "PR READY" "PR #$new"
        echo "PR READY #$new"; echo "$txt" | tail -30 | sed 's/││.*$//'; exit 0; }
    fi
  fi
  m=$("$EV" --manual "$W" 2>/dev/null)
  case "$m" in
    new*) echo "WORKER MANUAL (the user is working in it by hand: ${m#new }; read its .boss-worker/notes.md and screen, keep managing it (send once it is idle), re-arm the watcher)"; exit 0;;
  esac
  st=$("$S" snapshot --host "$H" --json 2>/dev/null | jq -r --arg t "$T" '.. | objects | select(.terminalId? == $t or .id? == $t) | .agent.state // empty' | head -1)
  if [ "$st" = blocked ] || echo "$txt" | asks; then ev BLOCKED "blocked on input"; echo "AGENT BLOCKED ON INPUT"; echo "$txt" | tail -30 | sed 's/││.*$//'; exit 0; fi
  h=$(echo "$txt" | tail -25 | tr -d 0-9 | cksum)
  if [ "$st" = idle ] && [ "$h" = "$lasth" ]; then idle=$((idle+1)); else idle=0; fi
  lasth=$h
  need=9; echo "$txt" | tail -12 | grep -qE "[0-9]+ (shells?|monitors?)|Monitor event" && need=135
  if [ "$idle" -ge "$need" ]; then echo "AGENT IDLE WITHOUT ENVELOPE"; echo "$txt" | tail -40 | sed 's/││.*$//'; exit 0; fi
done
echo TIMEOUT

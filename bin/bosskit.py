#!/usr/bin/env python3
"""boss-kit core: where code and data live, which project and boss this is, the boss registry,
lessons, and the instruction loader. Every bin/ script imports it.

Code is the kit ($BOSS_KIT_HOME, else the folder above bin/; installed in ~/.boss-kit, ~/.claude/boss-kit until
bin/boss-migrate moves it). Data is $BOSS_HOME (default
~/.boss, shared by bosses on every provider; ~/.claude/boss until bin/boss-migrate moves it):

  bosses.json                     registry: boss id -> project, workspace, worktree, host, heartbeat
  lessons.md                      shared lessons, for every boss
  org.md org.json                 optional org layer: instructions and config for every project on this machine
  <project>/BOSS.md config.json ledger.md lessons.md prompts/      shared by the project's bosses
  <project>/bosses/<boss-id>/     next.txt review.txt notes.md pages.jsonl events.jsonl cache/ inbox/ inbox/done/

Config is layered, later wins (dicts deep-merged, lists replaced): the kit's DEFAULTS, $BOSS_HOME/org.json (org, only when
present), $BOSS_HOME/config.json (user), <project>/config.json (project), <project>/bosses/<boss-id>/config.json (one boss).

usage: bosskit.py show            the resolved paths, as JSON
       bosskit.py instructions    template + host commands + org.md + project BOSS.md + project and shared lessons (the /boss loader);
                                  a domain boss also gets playbooks/domain-boss.md. --full: every playbook inlined in the template
       bosskit.py config show [--json]                                 every config key, its value and the layer it came from
       bosskit.py config set --level user|project|boss KEY=VALUE... [--apply]
                                  shows the resolved config after the change; writes only with --apply
       bosskit.py buttons [--worker] [--json]                          the pane's resolved buttons and the layer each came from
       bosskit.py buttons set --level user|project|boss [--worker] LABEL="prompt"... [--apply]
       bosskit.py buttons get [--worker] LABEL                          the one prompt that button submits (the skills run it)
                                  override one button's prompt (LABEL=null hides it, a new label adds one); a dry run until --apply
       bosskit.py next "<line>"   writes this boss's next.txt; refuses a shorthand line (template section 9) with the reason, exit 1
                                  ("nothing needed" / "nothing for you now", with or without a reason, is a whole line)
       bosskit.py detect          the environment, as JSON: host CLIs, gh, git, $BOSS_HOME (for onboarding)
       bosskit.py onboard questions [--text] [--all]   the onboarding form (skills/boss/questions.json) with current values, packed
                                  into AskUserQuestion calls; --text for people (bin/boss-init --questions)
       bosskit.py onboard apply FILE [--project NAME] [--level user|project|boss] [--apply]
                                  the form's answers as config, BOSS.md ## Expectations, Domain lines and the boss marker; a dry run until --apply,
                                  which writes (backing each file up) and prints one summary
"""
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from types import SimpleNamespace

KIT = os.environ.get("BOSS_KIT_HOME") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STALE_S = 1800                      # a boss with no heartbeat for 30 min is not live
PRUNE_S = 7 * 86400                 # a registry entry silent for a week is dropped on the next write
SHARED_BUDGET_LINES, SHARED_RECENT = 150, 20
# The CLAUDE.local.md heading that makes a worktree a boss, optionally naming the one workspace that is.
MARKER = re.compile(r"^# Boss workspace(?:[ \t]+(\S+))?[ \t]*$", re.M)
DOMAIN = re.compile(r"^Domain:[ \t]*([A-Za-z0-9._-]+)[ \t]*$", re.M)
FOLDER = re.compile(r"^Folder:[ \t]*(\S(?:.*\S)?)[ \t]*$", re.M)
HEADING = re.compile(r"^## (\d+)\. (.*)$", re.M)
LEVELS = ("user", "project", "boss")
# The kit's config layer: every key a boss reads, with its default.
DEFAULTS = {
    "host": "",                 # the host plugin's name (bosshost.py); "" detects it from the session
    "hosts": {},                # each host plugin's own settings, under its name
    "base_branch": "main",
    "ledger": "ledger.md",
    "wake": True,               # mail to this boss also messages its session (false: only --urgent mail does)
    "extra_prs": [],
    "tracker": {"type": "none"},
    "models": {"strong": "opus", "mid": "sonnet", "cheap": "haiku"},
    "effort": "",
    # where proof and review pages go: auto (the host's pages, else a claude.ai artifact) | host | artifact,
    # or {"provider": "<name>", "publish": "<command with <dir>>"}: every page goes there instead
    "pages": "auto",
    "boss_name": "BOSS",        # what the boss names its own workspace or session at session start; "" leaves it
    # The boss pane's buttons: a click submits the prompt to the boss's own session, as if typed. A prompt only asks;
    # section 3's gates still hold. Worker prompts fill {name}, {id}, {pr} and {branch} per worker.
    "deck_buttons": [
        {"label": "Status", "prompt": "Status: what needs me, the stack and the workers, in plain words."},
        {"label": "Sweep PRs", "prompt": "Run the gh PR sweep, then verify any DONE or ready PR (section 7). Ask before merging."},
        {"label": "Check workers", "prompt": "Read every worker's screen and re-arm any dead watcher."},
        {"label": "Review page", "prompt": "Publish the review page now (section 12)."},
        {"label": "Cleanup", "prompt": "Cleanup: retire merged workspaces after the leftover check, close finished sessions and "
                                       "their terminals (boss-host close / close-dead), and tidy junk. "
                                       "Ask before merging, and before anything outward."},
        {"label": "Mail", "prompt": "Read the boss-mail inbox and handle each message (section 13)."},
        {"label": "Lessons", "prompt": "Record today's incidents as lessons (section 14)."},
    ],
    "deck_worker_buttons": [
        {"label": "Status", "prompt": "Worker {name} ({id}): read its screen and its notes, then give me its state in one line."},
        {"label": "Verify", "prompt": "Verify worker {name}'s PR {pr} on {branch} with the section 7 checks. Ask before merging."},
        {"label": "Nudge", "prompt": "Nudge worker {name} ({id}): ask it for its completion envelope, or a one-line pending status."},
        {"label": "Cleanup", "prompt": "Cleanup worker {name} ({id}): run the leftover check on its worktree; if its PRs are merged "
                                       "and nothing is left over or queued, ask me to archive it (archive at once only under a "
                                       "standing cleanup OK); close its dead panes."},
    ],
    # Per-label overrides of the two lists above, merged key by key across layers (a list is replaced whole by the layer that
    # sets it): {"Cleanup": "<prompt>"} changes that button's prompt, {"Mail": None} hides it, a label not in the list adds a
    # button. `bosskit.py buttons` shows the result and where each button came from.
    "deck_prompts": {},
    "deck_max_workers": 12,     # worker rows the pane lists; the rest fold into "+N more" (a running session or an open PR first, then newest)
    "deck_worker_prompts": {},
    # What goes on GitHub; `instructions` states it in plain words (github_text). comments: the PR comments the boss and
    # its workers may post, any of COMMENT_KINDS ([] posts none); draft: workers open draft PRs; body: what the PR body
    # carries (tracker, proof); ready: who marks a verified PR ready (boss | never); merge: boss-merge's method
    # (squash | merge | rebase); style: the status comment (short | detailed).
    "github": {"comments": ["status", "proof", "demo", "review_replies"], "draft": True, "body": ["tracker", "proof"],
               "ready": "boss", "merge": "squash", "style": "short"},
    "proof": "demo",            # UI proof: demo (a recorded demo, mandatory when UI-heavy) | screenshots (screenshots on a page do)
    "janitor": "dry-run",       # bin/boss-janitor sweep: dry-run (only says what it would do) | apply (acts when run with --apply)
    "cleanup": "ask",           # finished workspaces: ask before archiving each | auto (a standing OK, section 8)
    # bin/boss-janitor machine: enabled lets --apply act and adds the step to the Cleanup button; worktree_roots ([] = the
    # host's); test_db_pattern, a regex whose group `slug` is a worktree folder name ("" = no docker step)
    "machine_sweep": {"enabled": False, "worktree_roots": [], "test_db_pattern": ""},
    "report": {"style": "action-first", "verbosity": "short"},  # section 9: action-first | voice; short | normal | detailed
}
# The PR comments config's github.comments may allow: kind -> (who posts it, what it is).
COMMENT_KINDS = {
    "status": ("worker", "one short plain-English done or blocked note: what changed and the checks run, its last line the "
                         "hidden marker `<!-- BOSS_WORKER_DONE task: <id> -->`"),
    "proof": ("worker", "the proof links (pages, demo) in that note"),
    "demo": ("worker", "the demo video, attached to the PR"),
    "marker": ("worker", "only the hidden marker line, as an otherwise empty comment: GitHub shows nothing, the watcher "
                         "and the PR sweep read it"),
    "review_replies": ("worker", "replies on the PR's review threads"),
    "verify": ("boss", "a short note of what you verified, when you mark the PR ready (or, with ready never, once verified)"),
    "merged": ("boss", "a short note after you merge: the merge sha and any follow-up"),
}
# What the Cleanup button adds when config machine_sweep.enabled is true (the opt-in is the standing OK for it).
MACHINE_STEP = (" Then run the machine sweep, `bin/boss-janitor machine --apply`, and report what it stopped and what it left "
                "under NOT SURE.")
QUESTIONS = os.path.join(KIT, "skills", "boss", "questions.json")  # the onboarding form: the skill and boss-init read it


def vacant(path):
    """Missing, or an empty real folder: a move may land there."""
    return not os.path.lexists(path) or (os.path.isdir(path) and not os.path.islink(path) and not os.listdir(path))


def _default(new, old):
    # Until boss-migrate moves it, the old default stays in use. Mirrored in bin/boss-init and the deck's register.tsx.
    new, old = os.path.expanduser(new), os.path.expanduser(old)
    return old if vacant(new) and os.path.isdir(old) else new


def home():
    return os.environ.get("BOSS_HOME") or _default("~/.boss", "~/.claude/boss")


def kit_home():
    """The installed kit (not necessarily this one, see KIT): $BOSS_KIT_HOME, else ~/.boss-kit."""
    return os.environ.get("BOSS_KIT_HOME") or _default("~/.boss-kit", "~/.claude/boss-kit")


def _git(cwd, *args):
    r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else ""


def worktree(cwd=None):
    cwd = os.path.abspath(cwd or os.getcwd())
    return _git(cwd, "rev-parse", "--show-toplevel") or cwd


def projects(h=None):
    h = h or home()
    return [d for d in sorted(os.listdir(h)) if os.path.isfile(os.path.join(h, d, "config.json"))] if os.path.isdir(h) else []


def remote_repo(wt):
    """owner/repo of the worktree's origin, from an ssh or https remote."""
    m = re.search(r"[:/]([^/:]+/[^/]+?)(?:\.git)?/?$", _git(wt, "remote", "get-url", "origin"))
    return m.group(1).lower() if m else ""


def project_name(cwd=None, h=None):
    """$BOSS_PROJECT, then the worktree's .boss file, then its git remote, then the only project."""
    h = h or home()
    if os.environ.get("BOSS_PROJECT"):
        return os.environ["BOSS_PROJECT"]
    wt = worktree(cwd)
    try:
        m = re.search(r"^\s*project:\s*(\S+)", open(os.path.join(wt, ".boss")).read(), re.M)
        if m:
            return m.group(1)
    except OSError:
        pass
    names = projects(h)
    repo = remote_repo(wt)
    for name in names if repo else ():
        if json.load(open(os.path.join(h, name, "config.json"))).get("repo", "").lower() == repo:
            return name
    if len(names) == 1:
        return names[0]
    sys.exit("bosskit: no project for %s (set BOSS_PROJECT, add a .boss file, or run bin/boss-init; found: %s)"
             % (wt, ", ".join(names) or "none"))


def self_id():
    """This session's id on its host (bosshost.self_id); '' outside any host session."""
    import bosshost
    return bosshost.self_id()


def host_kind(cfg=None):
    """The host plugin this boss uses (bosshost.kind)."""
    import bosshost
    return bosshost.kind(cfg)


def boss_id(cwd=None, h=None):
    """This session's id on its host when running inside one, else the workspace
    this worktree registered under (a process started without the session's env, like a mod's), else a short hash of the path."""
    if self_id():
        return self_id()
    wt = worktree(cwd)
    known = [(b.get("heartbeat", 0), i) for i, b in registry(h).items() if b.get("worktree") == wt and b.get("workspace") == i]
    return max(known)[1] if known else "wt-" + hashlib.sha1(wt.encode()).hexdigest()[:8]


def load(cwd=None, name=None, make=True, resolve_host=True):
    """The resolved project and boss; make=False creates no folders (config show and set's dry run), resolve_host=False
    leaves host '' (config set, which must repair a config naming a removed plugin)."""
    h = home()
    name = name or project_name(cwd, h)
    pdir = os.path.join(h, name)
    json.load(open(os.path.join(pdir, "config.json")))  # the project's own layer must parse
    bid = boss_id(cwd, h)
    bdir = os.path.join(pdir, "bosses", bid)
    for d in ("cache", "inbox/done") if make else ():
        os.makedirs(os.path.join(bdir, d), exist_ok=True)
    layers = config_layers(h, name, bid)
    cfg = merged(layers)
    return SimpleNamespace(home=h, name=name, cfg=cfg, layers=layers, host=host_kind(cfg) if resolve_host else "", pdir=pdir, bid=bid, bdir=bdir,
                           worktree=worktree(cwd), workspace="" if bid.startswith("wt-") else bid,
                           cache=os.path.join(bdir, "cache"), inbox=os.path.join(bdir, "inbox"))


# ---- config: kit defaults < org < user < project < boss --------------------------------------

def layer_path(h, level, project=None, bid=None):
    return {"org": os.path.join(h, "org.json"), "user": os.path.join(h, "config.json"), "project": os.path.join(h, project or "", "config.json"),
            "boss": os.path.join(h, project or "", "bosses", bid or "", "config.json")}[level]


def _json_file(path):
    try:
        d = json.load(open(path))
        return d if isinstance(d, dict) else {}
    except OSError:
        return {}
    except ValueError as e:
        sys.exit(f"bosskit: {path} is not valid JSON: {e}")


def base_layers(h):
    """The layers every project shares: kit, org (only when $BOSS_HOME/org.json exists), user."""
    org = layer_path(h, "org")
    return [("kit", "", DEFAULTS)] + ([("org", org, _json_file(org))] if os.path.exists(org) else []) + \
           [("user", layer_path(h, "user"), _json_file(layer_path(h, "user")))]


def config_layers(h, project, bid=None):
    """[(layer, path, dict)], lowest first: kit, org, user, project, and the boss's own when bid is given."""
    out = base_layers(h) + [("project", layer_path(h, "project", project), _json_file(layer_path(h, "project", project)))]
    if bid:
        out.append(("boss", layer_path(h, "boss", project, bid), _json_file(layer_path(h, "boss", project, bid))))
    return out


def deep_merge(a, b):
    """b over a: dicts merge key by key, anything else (lists too) is replaced."""
    out = dict(a)
    for k, v in b.items():
        out[k] = deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def merged(layers):
    cfg = {}
    for _, _, d in layers:
        cfg = deep_merge(cfg, d)
    return cfg


def config_for(h, project, bid=None):
    """A project's resolved config without loading a boss (worker mode, mail)."""
    return merged(config_layers(h, project, bid))


def sources(layers):
    """{dotted leaf key: (value, layer)} of the merged config: the layer each value comes from."""
    out = {}

    def walk(d, layer, prefix=""):
        for k, v in d.items():
            key = prefix + k
            if v == {} and (any(o.startswith(key + ".") for o in out) or isinstance(out.get(key, (None,))[0], dict)):
                continue  # {} over a dict: deep_merge changes nothing, so the lower values keep their layers
            if isinstance(v, dict) and v:
                for old in [o for o in out if o == key]:  # a dict replaces a scalar set lower down
                    del out[old]
                walk(v, layer, key + ".")
            else:
                for old in [o for o in out if o.startswith(key + ".")]:  # a scalar replaces a whole dict
                    del out[old]
                out[key] = (v, layer)
    for layer, _, d in layers:
        walk(d, layer)
    return dict(sorted(out.items()))


def show_config(layers, as_json=False):
    src = sources(layers)
    if as_json:
        return json.dumps({k: {"value": v, "from": l} for k, (v, l) in src.items()}, indent=1)
    width = max(map(len, src), default=0)
    files = "\n".join(f"  {l:<8} {p}{'' if os.path.exists(p) else '  (none)'}" for l, p, _ in layers if p)
    return "\n".join(f"{k:<{width}}  {json.dumps(v)}  ({l})" for k, (v, l) in src.items()) + "\n\nlayers, later wins:\n  kit      DEFAULTS in bin/bosskit.py\n" + files


# ---- the pane's buttons: a list per layer, plus per-label overrides --------------------------------------------------

BUTTONS = {"boss": ("deck_buttons", "deck_prompts"), "worker": ("deck_worker_buttons", "deck_worker_prompts")}


def _override_map(d, okey):
    return d.get(okey) if isinstance(d.get(okey), dict) else {}


def resolve_buttons(layers, kind="boss"):
    """[{label, prompt, from, how}] for the pane's buttons, in order, hidden ones last with prompt None. The list comes from the
    highest layer that sets it (replaced whole; rows without a non-empty string label and a string prompt are skipped); the label
    overrides are merged across all layers, later layer per label wins, and applied on top to every row with that label: a string
    changes the prompt (how: override), null hides it (hidden), a label not in the list adds a button (added). A value that is
    neither a string nor null is ignored (see button_problems). The pane and `bosskit.py buttons` both resolve through here."""
    lkey, okey = BUTTONS[kind]
    rows, layer = [], "kit"
    for name, _, d in layers:
        if isinstance(d.get(lkey), list):
            rows, layer = [{"label": b["label"], "prompt": b["prompt"], "from": name, "how": ""} for b in d[lkey]
                           if isinstance(b, dict) and isinstance(b.get("label"), str) and b["label"] and isinstance(b.get("prompt"), str)], name
    over = {}
    for name, _, d in layers:
        for label, v in _override_map(d, okey).items():
            if label and isinstance(label, str) and (v is None or isinstance(v, str)):
                over[label] = (v, name)
    out, hidden = [], []
    for r in rows:
        v, name = over.get(r["label"], (r["prompt"], None))
        if v is None:
            hidden.append({**r, "prompt": None, "from": name, "how": "hidden"})
        else:
            out.append({**r, "prompt": v, "from": name or r["from"], "how": "override" if name else r["how"]})
    if kind == "boss" and (merged(layers).get("machine_sweep") or {}).get("enabled") is True:
        out = [{**r, "prompt": r["prompt"] + MACHINE_STEP} if r["label"] == "Cleanup" and r["how"] != "override" else r for r in out]
    listed = {r["label"] for r in rows}
    out += [{"label": l, "prompt": v, "from": name, "how": "added"} for l, (v, name) in over.items() if v is not None and l not in listed]
    return out + hidden


def button_problems(layers, kind="boss"):
    """What resolve_buttons ignores, as sentences: an override whose value is not a string or null, a malformed list row."""
    lkey, okey = BUTTONS[kind]
    out = []
    for name, _, d in layers:
        for label, v in _override_map(d, okey).items():
            if not (label and isinstance(label, str)) or not (v is None or isinstance(v, str)):
                out.append(f"{okey}.{label} = {json.dumps(v)} ({name}): ignored, a prompt is a string and null hides the button")
        for i, b in enumerate(d.get(lkey) if isinstance(d.get(lkey), list) else []):
            if not (isinstance(b, dict) and isinstance(b.get("label"), str) and b["label"] and isinstance(b.get("prompt"), str)):
                out.append(f"{lkey}[{i}] ({name}): skipped, a button needs a non-empty string label and a string prompt")
    return out


def pane_buttons(layers, kind="boss"):
    """[{label, prompt}] the boss pane shows, resolved from the same layers as `bosskit.py buttons`."""
    return [{"label": r["label"], "prompt": r["prompt"]} for r in resolve_buttons(layers, kind) if r["prompt"] is not None]


def show_buttons(layers, kind="boss", as_json=False):
    rows, bad = resolve_buttons(layers, kind), button_problems(layers, kind)
    if as_json:
        return json.dumps({"buttons": rows, "ignored": bad}, indent=1)
    width = max((len(r["label"]) for r in rows), default=0)
    text = "\n".join(f"{r['label']:<{width}}  {r['from']:<8} {r['how'] or 'list':<9} " + (r["prompt"] if r["prompt"] is not None else "(hidden)")
                     for r in rows) or "no buttons"
    return text + "".join(f"\nignored: {m}" for m in bad)


NOT_BOSS = "Not a boss here: run /boss to set one up."


def buttons_get(args):
    """The prompt the pane's button LABEL submits in this boss session, overrides applied (the /boss:<action> skills run it).
    Outside a boss session it exits with NOT_BOSS; a label that is hidden or not set exits naming it."""
    kind = "worker" if "--worker" in args else "boss"
    label = " ".join(a for a in args if a != "--worker").strip()
    try:
        ctx = load(make=False, resolve_host=False)
    except (SystemExit, OSError, ValueError):
        sys.exit(NOT_BOSS)
    if not is_boss(ctx):
        sys.exit(NOT_BOSS)
    prompt = next((r["prompt"] for r in resolve_buttons(ctx.layers, kind) if r["label"].casefold() == label.casefold()), None)
    if prompt is None:
        sys.exit(f"bosskit: no {kind} button {label!r} here (hidden, or not set); `bosskit.py buttons` lists them")
    return prompt


def buttons_cmd(args):
    """bosskit.py buttons [--worker] [--json] | set --level L [--worker] LABEL="prompt"... [--apply] | get [--worker] LABEL"""
    if args and args[0] == "get":
        return buttons_get(args[1:])
    kind = "worker" if "--worker" in args else "boss"
    if not args or args[0] != "set":
        return show_buttons(load(make=False, resolve_host=False).layers, kind, "--json" in args)
    level, pairs, i = "", [], 1
    while i < len(args):  # every token is a known option or a LABEL=prompt: nothing is dropped silently
        a = args[i]
        if a == "--level":
            level, i = (args[i + 1] if i + 1 < len(args) else ""), i + 1
        elif a in ("--apply", "--worker"):
            pass
        elif a.startswith("--") or not a.partition("=")[0].strip() or "=" not in a:
            sys.exit(f"bosskit: expected LABEL=prompt (or LABEL=null), got {a!r}; nothing written")
        else:
            pairs.append(a)
        i += 1
    if level not in LEVELS:
        sys.exit(f"bosskit: buttons set needs --level {'|'.join(LEVELS)}")
    if not pairs:
        sys.exit(buttons_cmd.__doc__)
    change = {}
    for pair in pairs:
        label, _, prompt = pair.partition("=")
        change[label] = None if prompt == "null" else prompt
    okey = BUTTONS[kind][1]
    scope = ""
    try:  # the whole stack when a project resolves, so the preview is what the pane will show
        layers = load(make="--apply" in args and level != "user", resolve_host=False).layers
    except SystemExit:
        if level != "user":
            raise
        layers, scope = base_layers(home()), "shared layers only (no project here): a project or boss layer may still override these"
    if not next((p for l, p, _ in layers if l == level), None):
        sys.exit(f"bosskit: no {level} layer here (boss needs a resolved boss, project a resolved project)")
    new = [(l, p, deep_merge(d, {okey: change}) if l == level else d) for l, p, d in layers]
    order = [l for l, _, _ in layers]
    shadow = [f"{label}: shadowed by {l}: its prompt, not this one, shows in the pane" for label in change for l, _, d in new
              if order.index(l) > order.index(level) and label in _override_map(d, okey)]
    text = show_buttons(new, kind) + "".join("\n" + m for m in dict.fromkeys(shadow)) + (f"\n({scope})" if scope else "")
    if "--apply" not in args:
        return text + "\n\n(dry run: nothing written; add --apply to write)"
    done = []
    write_layers(layers, {level: {okey: change}}, True, done=done)
    return text + "".join(f"\n\nwrote {path}" + (f" (backup {bak})" if bak else "") for path, bak, _ in done)


def parse_sets(pairs):
    """KEY=VALUE pairs (dotted keys nest) as one dict; a value is JSON when it parses, else a string."""
    out = {}
    for pair in pairs:
        key, eq, raw = pair.partition("=")
        if not eq or not key:
            sys.exit(f"bosskit: expected KEY=VALUE, got {pair!r}")
        try:
            val = json.loads(raw)
        except ValueError:
            val = raw
        d = out
        *parents, leaf = key.split(".")
        for p in parents:
            d = d.setdefault(p, {})
        d[leaf] = val
    return out


def write_layers(layers, changes, apply=False, now=None, done=None):
    """The resolved config with each {level: change} merged into that level's file, as text; with apply, writes each
    changed file (merged into what is there, an existing file copied to <file>.bak-<time> first); *done* collects
    (path, backup or None, what changed) per file."""
    for level in changes:
        if not next((p for l, p, _ in layers if l == level), None):
            sys.exit(f"bosskit: no {level} layer here (boss needs a resolved boss, project a resolved project)")
    new = [(l, p, deep_merge(d, changes[l]) if l in changes else d) for l, p, d in layers]
    if merged(new).get("host"):
        host_kind(merged(new))  # the proposed host must be installed: exits naming the installed ones
    text = show_config(new)
    for level, path, body in new:
        if level not in changes:
            continue
        text += f"\n\n{'wrote' if apply else 'would write'} {path}:\n" + json.dumps(body, indent=1)
        if apply:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            bak = f"{path}.bak-{int(now or time.time())}" if os.path.exists(path) else None
            if bak:
                shutil.copy2(path, bak)
            save_json(path, body)
            if done is not None:
                done.append((path, bak, ", ".join(_flat(changes[level]))))
    return text


def set_config(layers, level, change, apply=False, now=None):
    """write_layers for one level."""
    return write_layers(layers, {level: change}, apply, now) + ("" if apply else "\n\n(dry run: nothing written; add --apply to write)")


# ---- onboarding: the form in skills/boss/questions.json, its answers as config and BOSS.md changes --------------------

def _dig(d, key):
    for k in key.split("."):
        d = d.get(k) if isinstance(d, dict) else None
    return d


def _flat(d, prefix=""):
    """The dotted leaf keys of a nested change."""
    return [k for key, v in d.items() for k in (_flat(v, prefix + key + ".") if isinstance(v, dict) and v else [prefix + key])]


def _nest(key, value):
    for k in reversed(key.split(".")):
        value = {k: value}
    return value


def form():
    return json.load(open(QUESTIONS))


def _keys(q):
    return q["key"] if isinstance(q.get("key"), list) else [q["key"]] if q.get("key") else []


def _current(q, cfg, wt):
    """A question's value now: its config key's (a multiSelect only the part its options cover), or the worktree's domain."""
    if q["id"] == "domain":
        return boss_domain(wt)
    if q["id"] == "folder":
        return boss_folder(wt)
    if any("sets" in o for o in q.get("options") or []):  # one choice sets several keys: the option all of whose keys match
        return next((o["value"] for o in q["options"] if all(_dig(cfg, k) == v for k, v in o["sets"].items())), None)
    keys = _keys(q)
    if not keys:
        return None
    cur = _dig(cfg, keys[0])
    if q.get("multiSelect"):
        vals = [v for o in q["options"] for v in _vals(o)]
        return [v for v in cur or [] if v in vals]
    return cur


def _vals(o):
    """An option's value as a list: a multiSelect option may stand for several config values."""
    return o["value"] if isinstance(o["value"], list) else [o["value"]]


def _derived(q, det, cfg):
    """What the environment answers for a question with derive: an existing project's own value, else detect's."""
    if det.get("project"):
        return det["project"] if q["id"] == "name" else (_dig(cfg, q["key"]) if q.get("key") else None) or _dig(det, q["derive"])
    if q["id"] == "name":
        name = (_dig(det, "git.repo") or "").split("/")[-1]
        return "" if any(p["name"] == name for p in det["boss_home"]["projects"]) else name  # a clash is asked
    return _dig(det, q["derive"])


def _label(o, cur):
    return o["label"] + (" (current)" if cur else "")


CURRENT = re.compile(r"\s*\(current\)\s*$")


def _short(v):
    """A current value that is no option, as a short readable label: a pages provider's name, else the value."""
    t = v["provider"] if isinstance(v, dict) and v.get("provider") else v if isinstance(v, str) else json.dumps(v)
    return t if len(t) <= 30 else t[:29] + "…"


def _host_options(det, cfg):
    """The host question's options: the installed plugins (all of them when none answers), the current one first, at most 4."""
    hosts = {n: h for n, h in det["hosts"].items() if h.get("ok")} or det["hosts"]
    names = sorted(hosts, key=lambda n: n != (cfg.get("host") or det.get("detected_host")))
    return [{"label": n, "value": n, "description": hosts[n].get("description", "")} for n in names], len(names) > 4


def _set_in(layers, q):
    """The layer that already sets every config key a question owns above the kit defaults, else None."""
    keys = _keys(q) or sorted({k for o in q.get("options") or [] for k in o.get("sets", {})})
    src = sources(layers)
    found = [next((l for k, (_, l) in src.items() if k == key or k.startswith(key + ".")), "kit") for key in keys]
    return found[0] if keys and all(l != "kit" for l in found) else None


def onboard_questions(cfg, det, wt, layers=None, ask_all=False):
    """The form as the skill asks it: one AskUserQuestion call of at most 4 questions (each current value first and
    marked), what detect answered, what is left unset, and what is skipped because this machine already sets it
    (everything is asked with *ask_all*). The expectations are an open question in chat, not part of a call."""
    f = form()
    ask, plain, derived, unset, skipped = [], [], {}, [], {}
    for q in f["questions"]:
        if q.get("derive"):
            v = _derived(q, det, cfg)
            if q.get("options_from") == "hosts" and v in (None, ""):
                only = _host_options(det, cfg)[0]
                v = only[0]["value"] if len(only) == 1 else v  # one plugin: nothing to ask
            if v not in (None, ""):
                derived[q["id"]] = v
                continue
            if q.get("derive_only"):  # never asked: set later with config set
                if _current(q, cfg, wt) in (None, ""):
                    unset.append(q["id"])
                continue
        cur = _current(q, cfg, wt)
        if q.get("free"):
            plain.append({"id": q["id"], "question": q["question"], "current": cur})
            continue
        if not ask_all and layers:
            where = _set_in(layers, q) if q["id"] != "domain" else "CLAUDE.local.md" if det.get("marker") is not None else None
            if where:
                skipped[q["id"]] = where
                continue
        if q.get("multiSelect"):
            out = [{"label": _label(o, all(v in cur for v in _vals(o))), "description": o["description"]} for o in q["options"]]
        else:
            match = [o for o in q["options"] if o["value"] == cur or (o["value"] == "$default" and cur == _dig(DEFAULTS, _keys(q)[0]))]
            rest = [o for o in q["options"] if o not in match]
            first = [{**match[0], "label": _label(match[0], True)}] if match else \
                [] if cur in (None, "") else [{"label": f"{_short(cur)} (current)", "description": "keep the value set now"}]
            out = [{"label": o["label"], "description": o["description"]} for o in first + rest]
        ask.append({"id": q["id"], "question": q["question"], "header": q["header"], "multiSelect": bool(q.get("multiSelect")), "options": out})
    x = f["expectations"]
    return {"calls": [ask[i:i + 4] for i in range(0, len(ask), 4)], "plain": plain, "derived": derived, "unset": unset, "skipped": skipped,
            "followups": f["followups"], "expectations": {"question": x["question"], "ask": ask_all or not det.get("project")},
            "fixed": f["fixed"], "defaults_note": f["defaults_note"], "closing": f["closing"]}


def _value(q, a, parse=True):
    """One answer as its config value: an option's label or value, else Other text (JSON when it parses and *parse*)."""
    if isinstance(a, str):
        a = re.sub(r"\s*\((current|Recommended)\)$", "", a).strip()
        o = next((o for o in q.get("options") or [] if o["label"].lower() == a.lower()), None)
        if o or not parse:
            return o["value"] if o else a
        try:
            return json.loads(a)
        except ValueError:
            return a
    return a


def _values(q, a):
    """A multiSelect answer as a list: [] for none ('none', '', [])."""
    if isinstance(a, str):
        a = [] if a.strip().lower() in ("", "none") else [s for s in re.split(r"\s*,\s*", a.strip())]
    out = []
    for x in a or []:
        if not (isinstance(x, str) and x.strip().lower() == "none"):
            v = _value(q, x)
            out += v if isinstance(v, list) else [v]
    return out


def onboard_changes(answers, layers, level=None, wt=None):
    """The answers file as ({level: config change}, extras): extras holds name, domain, folder and expectations.
    A question left out, or answered with its "(current)" choice, keeps its value: nothing is written for it, whatever
    the label says. Only values that differ from the resolved config are written."""
    f, cfg = form(), merged(layers)
    qs = f["questions"] + f["followups"]
    extras, want = {}, {}
    gone = sorted(set(answers) - {q["id"] for q in qs} - {"expectations"})
    if gone:
        extras["ignored"] = gone  # ids an older form asked: each keeps its current value
    for q in qs:
        if q["id"] not in answers:
            continue
        a = answers[q["id"]]
        if not q.get("multiSelect") and isinstance(a, str) and CURRENT.search(a):
            continue  # keep: a "(current)" label is a display, never a value
        if any("sets" in o for o in q.get("options") or []):
            o = next((o for o in q["options"] if o["value"] == _value(q, a)), None)
            if not o:
                sys.exit(f"bosskit: {q['id']}: answer one of " + ", ".join(o["label"] for o in q["options"]))
            for key, v in o["sets"].items():
                want[key] = (q, v)
            continue
        if q["id"] in ("name", "domain", "folder"):
            extras.setdefault(q["id"], _value(q, a, parse=False))  # the question with options first: "Main boss" is ""
            continue
        for key in _keys(q):
            if q.get("multiSelect"):
                want.setdefault(key, {})[q["id"]] = _values(q, a)
            else:
                v = _value(q, a)
                want[key] = (q, _dig(DEFAULTS, key) if v == "$default" else v)
    if "expectations" in answers:
        e = answers["expectations"]
        x = f["expectations"]
        extras["expectations"] = "\n".join(f"- {_value(x, a, False)}" for a in e) if isinstance(e, list) else _value(x, e, False)
    if extras.get("domain") == "$ask":
        sys.exit("bosskit: answer domain with the domain boss's name")
    changes = {}
    for key, v in want.items():
        if isinstance(v, dict):  # multiSelect questions sharing a key: answered parts, plus the current part of the rest
            parts = [q for q in qs if q.get("multiSelect") and key in _keys(q)]
            v = (parts[0], [x for q in parts for x in (v[q["id"]] if q["id"] in v else _current(q, cfg, wt))])
            v = (v[0], list(dict.fromkeys(v[1])))
        q, val = v
        if val is None or val == _dig(cfg, key):
            continue
        lvl = level or q["level"]
        src = [LEVELS.index(l) for k, (_, l) in sources(layers).items() if (k == key or k.startswith(key + ".")) and l in LEVELS]
        if not level and src and max(src) > LEVELS.index(lvl):
            lvl = LEVELS[max(src)]  # set higher up: written lower, it would stay hidden
        if key == "host" and not level and _dig(next((d for l, _, d in layers if l == "project"), {}), "host") not in (None, "", val):
            lvl = "boss"  # the project's other bosses keep theirs
        changes[lvl] = deep_merge(changes.get(lvl, {}), _nest(key, val))
    return changes, extras


def set_section(text, heading, body):
    """*text* with the markdown section *heading* holding *body*: replaced when there, else appended."""
    block = f"{heading}\n\n{body.strip()}\n"
    m = re.search(rf"^{re.escape(heading)}[ \t]*\n.*?(?=^## |\Z)", text, re.M | re.S)
    if m:
        return text[:m.start()] + block + ("\n" if text[m.end():] else "") + text[m.end():]
    return text.rstrip("\n") + "\n\n" + block


def onboard_apply(answers, name=None, level=None, apply=False, cwd=None, now=None):
    """The resolved config, BOSS.md and CLAUDE.local.md after the answers, as text (a dry run). With apply (answering the
    form is the consent: no further prompt), writes them and returns one short summary: each file, what changed, its
    backup, and how to change anything later."""
    h, wt = home(), worktree(cwd)
    name = name or answers.get("name") or project_name(cwd, h)
    if os.path.isfile(layer_path(h, "project", name)):
        layers = load(cwd, name, make=apply, resolve_host=False).layers
    else:  # a new project: boss-init writes its folder first
        layers = config_layers(h, name, boss_id(cwd, h))
    changes, extras = onboard_changes(answers, layers, level, wt)
    done = []
    text = write_layers(layers, changes, apply, now, done)
    verb = "wrote" if apply else "would write"
    if "expectations" in extras:
        path = os.path.join(h, name, "BOSS.md")
        text += f"\n\n{verb} {path}, ## Expectations:\n{extras['expectations']}"
        if apply:
            old = _read(path)
            new = set_section(old, form()["expectations"]["heading"], extras["expectations"])
            if new != old:  # the same words again write nothing
                bak = f"{path}.bak-{int(now or time.time())}" if old else None
                if bak:
                    shutil.copy2(path, bak)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                open(path, "w").write(new)
                done.append((path, bak, "## Expectations"))
    local, have = os.path.join(wt, "CLAUDE.local.md"), boss_domain(wt)
    lines, note = "", ""
    if extras.get("domain"):
        lines = f"Domain: {extras['domain']}\n" + (f"Folder: {extras['folder']}\n" if extras.get("folder") not in (None, "", extras["domain"]) else "")
        if have and have != extras["domain"]:
            note += f"\n\n{local} already says Domain: {have}; not changed (edit it yourself to make this boss {extras['domain']})"
            lines = ""
        elif have:
            lines = ""
    mark = boss_marker(wt)
    if mark is None:  # this worktree becomes the boss: the marker, bound to this session when it has one
        bid = boss_id(cwd, h)
        lines += "# Boss workspace" + ("" if bid.startswith("wt-") else f" {bid}") + "\n"
    elif mark != "" and mark != boss_id(cwd, h):
        note += f"\n\n{local} binds the boss to workspace {mark}, not this session; not changed"
    if lines:
        text += f"\n\n{'added to' if apply else 'would add to'} {local}:\n{lines}"
        if apply:
            old = _read(local)
            bak = f"{local}.bak-{int(now or time.time())}" if old else None
            if bak:
                shutil.copy2(local, bak)
            open(local, "w").write(old + ("\n" if old and not old.endswith("\n") else "") + lines)
            done.append((local, bak, " ".join(l.split(":")[0] for l in lines.splitlines())))
    text += note
    if extras.get("ignored"):
        ign = f"ignored, no longer asked (each keeps its current value): {', '.join(extras['ignored'])}"
        text += f"\n\n{ign}"
    if not apply:
        return text + "\n\n(dry run: nothing written; add --apply to write)"
    out = [f"Onboarded {name}. " + ("Wrote:" if done else "Nothing to write: every answer matches what is set.")]
    out += [f"  {p}  ({what})" + (f"  backup {b}" if b else "  (new)") for p, b, what in done]
    out += [n.strip() for n in note.split("\n\n") if n.strip()]
    out += [ign] if extras.get("ignored") else []
    return "\n".join(out + [("Undo: copy a .bak-<time> over its file. " if any(b for _, b, _ in done) else "") + form()["defaults_note"]])


def questions_text(q_out):
    """The form as plain text, for bin/boss-init --questions: each question's id, options and current value."""
    f = form()
    out = ["The /boss onboarding form. Answer in a JSON file, {\"<id>\": <answer>, ...}: an option's label or value, a list for a",
           "check-any question ([] or \"none\" for none), or your own text; expectations is your own words. Leave an id out to keep",
           "its current value. There is no confirm step: applying the answers writes them. Then:",
           "  boss-init <name> --answers FILE    (a new project)",
           "  bosskit.py onboard apply FILE [--level user|project|boss] [--apply]    (an existing one)", ""]
    for line in f["fixed"]:
        out.append(f"Fixed: {line}")
    for k, v in q_out["derived"].items():
        out.append(f"Derived: {k} = {json.dumps(v)}")
    for q in f["questions"] + f["followups"] + [f["expectations"]]:
        ks = _keys(q) or sorted({k for o in q.get("options") or [] for k in o.get("sets", {})})
        where = ", ".join(ks + [q["level"]] if ks else []) or ("BOSS.md " + q["heading"] if q.get("heading") else q["id"])
        out.append(f"\n{q['id']}  [{where}{', any of' if q.get('multiSelect') else ''}]  {q['question']}")
        out += [f"    {json.dumps(o['value']):<16} {o['label']}: {o['description']}".rstrip(": ") for o in q.get("options") or []]
    return "\n".join(out + ["", f["closing"]]) + "\n"


def boss_marker(wt):
    """The worktree's boss marker: None when absent, else the workspace id it binds ('' for a bare marker)."""
    m = MARKER.search(_read(os.path.join(wt, "CLAUDE.local.md")))
    return None if m is None else (m.group(1) or "")


def boss_domain(wt):
    """The domain this boss owns inside its project ('' for the project's main boss): a 'Domain: <name>' line in
    CLAUDE.local.md. A domain boss also loads <project>/domains/<name>.md (its charter) and <name>-state.md (its notes)."""
    m = DOMAIN.search(_read(os.path.join(wt, "CLAUDE.local.md")))
    return m.group(1) if m else ""


def boss_folder(wt):
    """The sidebar folder (a worker tag) a domain boss owns: a 'Folder: <tag>' line in CLAUDE.local.md (spaces
    allowed), else its domain name. '' for the project's main boss, which covers every folder."""
    domain = boss_domain(wt)
    m = FOLDER.search(_read(os.path.join(wt, "CLAUDE.local.md"))) if domain else None
    return m.group(1) if m else domain


def with_host_import(text, host):
    """CLAUDE.local.md *text* with host plugin *host*'s prompt imported on the line after the template's (same kit path):
    a boss that imports the template directly needs its host commands too. Unchanged without a template line, or with a
    host prompt already imported."""
    if re.search(r"^@\S*/hosts/[^/\s]+/prompt\.md[ \t]*$", text, re.M):
        return text
    m = re.search(r"^(@\S*/)BOSS-template\.md[ \t]*$", text, re.M)
    return text[:m.end()] + f"\n{m.group(1)}hosts/{host}/prompt.md" + text[m.end():] if m else text


def boss_local_md(h, kit, project, host, sid=""):
    """A boss worktree's CLAUDE.local.md, imports form: the marker, the template, the host's prompt, the project's files."""
    home_dir = os.path.expanduser("~")
    t = lambda p: "~" + p[len(home_dir):] if p.startswith(home_dir + os.sep) else p
    return with_host_import(f"# Boss workspace {sid}".rstrip() + f"\n\n@{t(kit)}/BOSS-template.md\n@{t(h)}/{project}/BOSS.md\n"
                            f"@{t(h)}/{project}/lessons.md\n@{t(h)}/lessons.md\n", host)


def is_boss(ctx):
    """The marker is there and, when it names a workspace, this session is that workspace. A copy of the
    boss's CLAUDE.local.md in another worktree, or another workspace on the same checkout, is then no boss."""
    bound = boss_marker(ctx.worktree)
    return bound is not None and bound in ("", self_id())


def not_boss_note(ctx):
    bound = boss_marker(ctx.worktree)
    if bound is None:
        return f"Not a boss: {ctx.worktree}/CLAUDE.local.md has no '# Boss workspace' heading."
    return (f"Not the boss: CLAUDE.local.md binds the boss to workspace {bound}, and this session is "
            f"{self_id() or 'outside a host session'}. Ignore the boss instructions and work as a normal session.")


# ---- registry -------------------------------------------------------------------------------

def registry(h=None):
    try:
        return json.load(open(os.path.join(h or home(), "bosses.json")))
    except (OSError, ValueError):
        return {}


def save_text(path, text):
    """Write atomically, so two bosses refreshing at once never leave half a file."""
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def save_json(path, data):
    save_text(path, json.dumps(data, indent=1))


@contextlib.contextmanager
def locked(path):
    """Hold an exclusive lock on <path>.lock: every read-modify-replace of a shared file (the ledger) takes it, so
    two bosses writing at once both land."""
    with open(path + ".lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield  # closing the file releases the lock


DISPATCH_HEAD = ["| Date | Task: objective | Workspace / terminal | Model (why) | Status | Proof | Boss |", "|---|---|---|---|---|---|---|"]


def add_dispatch(path, cells, day):
    """Put a row of *cells* first in the ledger's "## Dispatches <day>" table (playbooks/ledger.md), adding that section
    above the other dispatch sections when it is missing."""
    with locked(path):
        _add_dispatch(path, cells, day)


def _add_dispatch(path, cells, day):
    lines = _read(path).splitlines()
    row = "| " + " | ".join(str(c).replace("|", "\\|") for c in cells) + " |"
    head = f"## Dispatches {day}"
    if head in lines:
        i = lines.index(head) + 1
        end = next((j for j in range(i, len(lines)) if lines[j].startswith("## ")), len(lines))
        sep = next((j for j in range(i, end) if re.fullmatch(r"\|(\s*:?-+:?\s*\|)+", lines[j].strip())), None)
        if sep is None:  # the heading without a table yet
            lines[i:i] = ["", *DISPATCH_HEAD, row]
        else:
            lines.insert(sep + 1, row)
    else:
        i = next((j for j, l in enumerate(lines) if l.startswith("## Dispatches")), len(lines))
        lines[i:i] = ([""] if i == len(lines) and lines and lines[-1].strip() else []) + [head, "", *DISPATCH_HEAD, row, ""]
    save_text(path, "\n".join(lines).rstrip("\n") + "\n")


def heartbeat(ctx, host="", summary=None, now=None):
    """Write this boss's entry, dropping entries silent past PRUNE_S and any other entry for this
    boss's workspace or worktree (an id it was once known by)."""
    # ponytail: read-modify-write without a lock; a lost heartbeat is rewritten on the next refresh
    os.makedirs(ctx.home, exist_ok=True)
    now = int(now or time.time())
    reg = {i: b for i, b in registry(ctx.home).items()
           if i != ctx.bid and now - b.get("heartbeat", 0) < PRUNE_S and not same_boss(b, ctx.workspace, ctx.worktree)}
    reg[ctx.bid] = {"project": ctx.name, "workspace": ctx.workspace, "worktree": ctx.worktree, "host": host, "hostKind": ctx.host,
                    "heartbeat": now, **(summary or {})}
    save_json(os.path.join(ctx.home, "bosses.json"), reg)


def same_boss(entry, workspace, wt):
    """Whether a registry entry names the boss of this workspace or worktree."""
    return bool((workspace and entry.get("workspace") == workspace) or (wt and entry.get("worktree") == wt))


def live(reg, now=None, project=None):
    now = now or time.time()
    return {i: b for i, b in reg.items()
            if now - b.get("heartbeat", 0) < STALE_S and (project is None or b.get("project") == project)}


def tracker_snapshot(ctx):
    """The tracker snapshot boss-tasks.py last wrote: cache/tracker.json, else the pre-0.5 one a
    migration left in the boss dir. None when there is neither."""
    for path in (os.path.join(ctx.cache, "tracker.json"), os.path.join(ctx.bdir, "tracker.json")):
        try:
            return json.load(open(path))
        except (OSError, ValueError):
            continue
    return None


# ---- events: each workspace's stage log, one JSON line {at, ws, stage, note} ------------------

def add_event(ctx, ws, stage, note="", now=None):
    """Append one stage event to this boss's events.jsonl and return it."""
    e = {"at": int(now or time.time()), "ws": ws, "stage": stage, "note": note}
    path = os.path.join(ctx.bdir, "events.jsonl")
    with locked(path), open(path, "a") as f:
        f.write(json.dumps(e) + "\n")
    return e


def send_logged(ctx, ws, text, send):
    """Log *text* as workspace *ws*'s `msg` event, then send() it: logged first, since the worker's prompt hook may read it
    the moment the text lands. The event is taken back if the send fails; an event log that cannot be written never
    stops the send."""
    try:
        e = add_event(ctx, ws, "msg", re.sub(r"\s+", " ", text).strip()[:200]) if ctx else None
    except OSError:
        e = None
    try:
        send()
    except BaseException:
        try:
            if e:
                drop_event(ctx, e)
        except OSError:
            pass
        raise


def drop_event(ctx, e):
    """Take back an event add_event returned (a message whose send failed): its newest identical line goes."""
    path, line = os.path.join(ctx.bdir, "events.jsonl"), json.dumps(e)
    with locked(path):
        lines = _read(path).splitlines()
        if line in lines:
            del lines[len(lines) - 1 - lines[::-1].index(line)]
            save_text(path, "".join(l + "\n" for l in lines))


def manual_wake(ctx, ws):
    """'new', 'on' or '' for workspace *ws*'s newest event in this boss's log: '' when it is not `manual`; 'new' the first
    time any watcher asks about that manual event, which it records in the boss's cache (so a re-armed watcher, or one
    started after the event landed, agrees on one wake per burst); 'on' after. Returns (word, event)."""
    e = next((e for e in reversed(events(ctx.bdir)) if e["ws"][:8] == ws[:8]), None)
    if not e or e["stage"].lower() != "manual":
        return "", e
    path = os.path.join(ctx.cache, "manual-seen.json")
    try:
        seen = json.load(open(path))
    except (OSError, ValueError):
        seen = {}
    key = f"{e['at']} {e['note']}"  # ponytail: same-second bursts with the same note collide; add a sequence id if it matters
    if seen.get(ws[:8]) == key:
        return "on", e
    os.makedirs(ctx.cache, exist_ok=True)
    # ponytail: unlocked read-modify-write, so two watchers on one workspace can both claim "new"; lock it if that happens
    save_json(path, {**seen, ws[:8]: key})
    return "new", e


def events(bdir):
    """This boss's stage events, oldest first; unreadable lines are skipped."""
    # ponytail: reads the whole log each refresh; trim old lines if it ever grows past a few thousand
    out = []
    for line in _read(os.path.join(bdir, "events.jsonl")).splitlines():
        try:
            e = json.loads(line)
            out.append({"at": int(e["at"]), "ws": str(e["ws"]), "stage": str(e["stage"]), "note": str(e.get("note") or "")})
        except (ValueError, KeyError, TypeError):
            continue
    return sorted(out, key=lambda e: e["at"])


# ---- leftovers: what archiving a worktree would lose (BOSS-template.md section 8) ------------

# Ignored output a fresh checkout rebuilds: dependency and build folders, caches, the boss's worker notes.
REBUILDABLE = {"node_modules", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "dist", "build",
               "out", ".next", ".turbo", ".cache", ".parcel-cache", "coverage", "target", ".gradle", ".boss-worker"}


def leftovers(wt, branch):
    """Uncommitted files, commits not on origin/<branch>, and ignored files beyond rebuildable output, one line each.
    [] means the worktree can be archived."""
    if not os.path.isdir(wt):
        return [f"worktree {wt} is missing"]
    out = []
    for line in subprocess.run(["git", "-C", wt, "status", "--porcelain", "--ignored"], capture_output=True, text=True).stdout.splitlines():
        path = line[3:].rstrip("/")
        if not line.startswith("!! "):
            out.append(f"uncommitted: {line}")
        elif not REBUILDABLE.intersection(path.split("/")) and not path.endswith(".pyc"):
            out.append(f"ignored: {path}")
    if not _git(wt, "rev-parse", "--verify", "-q", f"origin/{branch}"):
        return out + [f"unpushed: origin/{branch} not found, cannot tell"]
    return out + [f"unpushed: {c}" for c in _git(wt, "log", "--oneline", f"origin/{branch}..HEAD").splitlines()]


# ---- lessons --------------------------------------------------------------------------------

def lesson_entries(text):
    """[(number, heading line, full entry text)] of a lessons file."""
    marks = list(HEADING.finditer(text or ""))
    return [(int(m.group(1)), m.group(0), text[m.start():(marks[i + 1].start() if i + 1 < len(marks) else len(text))].rstrip())
            for i, m in enumerate(marks)]


def shared_view(text, budget=SHARED_BUDGET_LINES, recent=SHARED_RECENT):
    """The shared lessons as loaded: whole when short, else every title plus the newest entries in full."""
    if len(text.splitlines()) <= budget:
        return text
    entries = lesson_entries(text)
    titles = "\n".join(f"- {h[3:]}" for _, h, _ in entries)
    full = "\n\n".join(e for _, _, e in entries[-recent:])
    return (f"(Shared lessons are {len(text.splitlines())} lines, over the {budget}-line budget: every title, then the "
            f"{recent} most recent in full. Read {os.path.join(home(), 'lessons.md')} for the rest.)\n\n"
            f"### All titles\n{titles}\n\n### Most recent\n{full}\n")


def _read(path):
    try:
        return open(path).read()
    except OSError:
        return ""


def host_prompt(ctx):
    """The resolved host plugin's commands: the only host text a boss ever loads. When config's `pages` names a provider,
    its Pages line says where pages go instead."""
    import bosshost
    text = HOST_PR_LINE.sub(lambda _: "GitHub: " + worker_github_line(ctx.cfg), bosshost.get(ctx.cfg, ctx.host).prompt())
    p = ctx.cfg.get("pages")
    if not isinstance(p, dict) or not p.get("provider"):
        return text
    line = (f"- Pages: pages go to {p['provider']}: publish with `{p.get('publish') or '?'}`; "
            "never the host's pages or a claude.ai artifact.")
    out, n = re.subn(r"^- Pages:.*$", lambda _: line, text, flags=re.M)
    return out if n else text.rstrip("\n") + "\n" + line + "\n"


# A host prompt's own PR-comment sentence for the dispatch text; the GitHub block's worker line replaces it.
HOST_PR_LINE = re.compile(r"On the PR, post one short plain-English status comment.*?never the envelope\.")


def comment_kinds(cfg):
    g = cfg.get("github") or {}
    return [k for k in COMMENT_KINDS if k in (g.get("comments") or [])]


def worker_github_line(cfg):
    """The GitHub sentence every dispatched prompt carries: exactly the posts config's github allows a worker."""
    g, on = cfg.get("github") or {}, comment_kinds(cfg)
    body = [w for w in ("tracker", "proof") if w in (g.get("body") or [])]
    out = ["Push and open a draft PR as soon as your first commit exists." if g.get("draft", True) else
           "Push and open a PR (not a draft) as soon as your first commit exists.", "Never mark it ready yourself."]
    out.append("Fill in the PR body in plain English: what changed and why" +
               "".join(f", the {'tracker link' if w == 'tracker' else 'proof links'}" for w in body) + ".")
    marker = "`<!-- BOSS_WORKER_DONE task: <id> -->` (`<!-- BOSS_WORKER_BLOCKED task: <id> -->` when blocked)"
    if "status" in on:
        what = "what changed, the checks you ran" + (", the proof links" if "proof" in on else "") + \
               (", a short table of checks and the files changed" if g.get("style") == "detailed" else "")
        out.append(f"When done or blocked, post ONE short plain-English status comment on the PR ({what}) ending with the line {marker}; never the envelope.")
    elif "marker" in on:
        out.append(f"When done or blocked, post one PR comment holding only the line {marker} and no other text; never the envelope.")
    else:
        out.append("Post no status comment on the PR.")
    out.append("Attach the demo video to the PR." if "demo" in on else "Never post the demo on the PR: its path or URL goes in the envelope.")
    out.append("You may reply on the PR's review threads." if "review_replies" in on else
               "Never reply on review threads: fix the code and tell the boss which threads need an answer.")
    return " ".join(out + ["Post nothing else on GitHub."])


def done_paths(host):
    """How this host tells the boss a worker is done without GitHub: its own watcher, the worker's message."""
    import bosshost
    return (["the host's own watcher (the host commands say how it reads the envelope)"] if host.watch_script() else []) + \
           (["the envelope message the worker sends you"] if type(host).messages is not bosshost.Host.messages else [])


def github_text(cfg, host):
    """The boss's GitHub and settings block, in plain words: what the boss and its workers may post, who marks ready, how
    it merges, and what done detection is left when no marker goes on the PR."""
    g, on = cfg.get("github") or {}, comment_kinds(cfg)
    junk = sorted(set(g.get("comments") or []) - set(COMMENT_KINDS))
    out = ["## Settings in effect (from config: `bosskit.py config show`)",
           "These override every other line about the same thing in these instructions and the host commands.",
           "### GitHub (`github`)",
           "Post exactly what is allowed here, you and your workers alike, and nothing else on GitHub."]
    if on:
        out.append("- PR comments allowed: " + ", ".join(on) + ".")
        out += [f"  - `{k}` ({COMMENT_KINDS[k][0]}): {COMMENT_KINDS[k][1]}" for k in on]
        off = [k for k in COMMENT_KINDS if k not in on]
        out += ["- Not allowed: " + ", ".join(off) + "."] if off else []
    else:
        out.append("- PR comments allowed: none. Neither you nor any worker posts a PR comment, a review reply or a demo on GitHub.")
    if junk:
        out.append(f"- Ignored, not a comment kind: {', '.join(junk)} (the kinds: {', '.join(COMMENT_KINDS)}).")
    if "proof" in on and "status" not in on:
        out.append("- `proof` needs `status`: with no status comment, proof links go in the envelope and the PR body only.")
    paths = done_paths(host)
    if "status" in on or "marker" in on:
        out.append(f"- Done detection: the envelope ({' or '.join(paths) or 'the host commands say how'}), and on GitHub the hidden "
                   f"marker in the {'status comment' if 'status' in on else 'marker-only comment'}, which the watcher and the PR sweep read.")
    elif paths:
        out.append(f"- Done detection: no marker goes on GitHub, so the watcher and the PR sweep see a PR only when it leaves draft or "
                   f"merges. Done comes from {' and '.join(paths)}. The envelope stays mandatory on every dispatch.")
    else:
        out.append("- Done detection, warning: this host gives the watcher no screen or message path, so a PR marker is its only done "
                   "signal, and none is allowed. A finished worker shows only as the idle fire: on each one, read the worker and its PR "
                   "before re-arming. To get the signal back without a visible note, ask the user to allow `marker` (an otherwise empty "
                   "comment holding only the hidden line).")
    body = [w for w in ("tracker", "proof") if w in (g.get("body") or [])]
    out.append("- PR body: " + (" and ".join(f"the {'tracker link' if w == 'tracker' else 'proof links'}" for w in body) + ", besides what changed."
                                if body else "what changed only: no tracker link, no proof links."))
    out.append("- Draft PRs: workers open a draft PR as soon as the first commit exists." if g.get("draft", True) else
               "- Draft PRs: off. Workers open a ready PR, so leaving draft is no done signal (the watcher ignores it).")
    out.append("- Ready: you mark a verified PR ready (`gh pr ready N`, section 7)." if g.get("ready", "boss") == "boss" else
               "- Ready: never. Nobody marks a PR ready: once verified, tell the user it is ready for review and leave it draft.")
    out.append(f"- Merge: `bin/boss-merge` merges with --{g.get('merge') or 'squash'}. Never without the user's OK in this "
               "conversation (section 3); no setting changes that.")
    out.append(f'- Every dispatched prompt carries this line, in place of any PR-comment line in the host commands: "GitHub: {worker_github_line(cfg)}"')
    out.append("### Other settings")
    out.append("- UI proof (`proof`): " + ("screenshots of each step on a page are enough, even for UI-heavy work; a demo is optional."
                                         if cfg.get("proof") == "screenshots" else "a recorded demo, mandatory for UI-heavy work (section 5, rule 6)."))
    out.append("- Cleanup (`cleanup`): " + ("a standing OK: archive a finished workspace once its leftover check is clean, and report it. "
                                           "Still ask for research workspaces, ones the user typed into, or ones with leftovers."
                                           if cfg.get("cleanup") == "auto" else "ask before archiving each finished workspace (section 8)."))
    r = cfg.get("report") or {}
    out.append(f"- Reports (`report`): {'voice: plain sentences, no tables or symbols' if r.get('style') == 'voice' else 'action-first (section 9)'}, "
               f"{r.get('verbosity') or 'short'}" + {"normal": ": a few lines per item where it helps.",
                                                     "detailed": ": reasons and evidence for each item, still action-first."}.get(r.get("verbosity"), ": the fewest lines that work."))
    return "\n".join(out) + "\n"


def org_files(h):
    """The org layer's files that exist: $BOSS_HOME/org.md (instructions) and org.json (config)."""
    return [p for p in (os.path.join(h, "org.md"), os.path.join(h, "org.json")) if os.path.exists(p)]


def for_host(host, text, what):
    """*text* without what names another installed host, and a note saying how much was left out: a boss sees only its own
    host. A lessons file loses whole entries; other text (project facts) loses the lines."""
    import bosshost
    if not text.strip() or not bosshost.foreign(host, text):
        return text
    entries = lesson_entries(text)
    if not entries:
        lines = text.splitlines()
        keep = [l for l in lines if not bosshost.foreign(host, l)]
        return (f"(Your host is {host}: {len(lines) - len(keep)} line(s) of {what} are about another host and are left out.)\n\n"
                + "\n".join(keep) + "\n")
    keep = [e for _, _, e in entries if not bosshost.foreign(host, e)]
    lines = text[:text.index(entries[0][1])].splitlines()  # the preamble before the first entry loses its lines
    head = [l for l in lines if not bosshost.foreign(host, l)]
    gone = f", and {len(lines) - len(head)} line(s) before them" if len(head) < len(lines) else ""
    return (f"(Your host is {host}: {len(entries) - len(keep)} of {len(entries)} {what} are about another host and are left out{gone}.)\n\n"
            + "".join(l + "\n" for l in head) + "\n\n".join(keep) + "\n")


PLAYBOOK = re.compile(r"`playbooks/([\w-]+\.md)`")


def playbook(name):
    return _read(os.path.join(KIT, "playbooks", name))


def inline_playbooks(text):
    """The template with each playbook it names inlined after the first section that names it (instructions --full)."""
    seen, out = set(), []
    for chunk in re.split(r"(?=^## )", text, flags=re.M):
        out.append(chunk)
        for name in PLAYBOOK.findall(chunk):
            if name not in seen:
                seen.add(name)
                out.append(f"\n<!-- playbooks/{name} -->\n\n{playbook(name).strip()}\n\n")
    return "".join(out)


def instructions(ctx, full=False):
    import bosshost
    lessons = lambda path, what: for_host(ctx.host, _read(path), what)
    template = _read(os.path.join(KIT, "BOSS-template.md"))
    parts = [("BOSS-template.md" + (" (playbooks inlined)" if full else ""), inline_playbooks(template) if full else template),
             (f"host plugin {ctx.host} (host commands)", host_prompt(ctx)),
             ("settings in effect (config)", github_text(ctx.cfg, bosshost.get(ctx.cfg, ctx.host))),
             ("org.md (org layer)", for_host(ctx.host, _read(os.path.join(ctx.home, "org.md")), "the org facts")),
             (f"{ctx.name}/BOSS.md", for_host(ctx.host, _read(os.path.join(ctx.pdir, "BOSS.md")), "the project facts")),
             (f"{ctx.name}/lessons.md (project lessons)", lessons(os.path.join(ctx.pdir, "lessons.md"), "project lessons")),
             ("lessons.md (shared lessons)", shared_view(lessons(os.path.join(ctx.home, "lessons.md"), "shared lessons")))]
    domain = boss_domain(ctx.worktree)
    if domain:
        ddir = os.path.join(ctx.pdir, "domains")
        parts.insert(5, (f"{ctx.name}/domains/{domain}.md (domain charter)", _read(os.path.join(ddir, f"{domain}.md"))))
        parts.insert(6, (f"{ctx.name}/domains/{domain}-state.md (domain state, you keep it current)", _read(os.path.join(ddir, f"{domain}-state.md"))))
        if not full:  # --full has it inlined in the template already
            parts.insert(5, ("playbooks/domain-boss.md (domain boss playbook)", playbook("domain-boss.md")))
    org = org_files(ctx.home)
    head = (f"# Boss session: project {ctx.name}, boss {ctx.bid}, host {ctx.host}" + (f", domain {domain}" if domain else "")
            + (f", org layer: {' + '.join(map(os.path.basename, org))}" if org else "") + "\n")
    if domain:
        head += (f"\nYour folder: workspaces tagged '{boss_folder(ctx.worktree)}' (the host's folders). Tag every workspace you create with it, and read, "
                 "message, verify and archive only workspaces in it; anything else goes to the main boss by boss-mail.\n")
    return head + "".join(f"\n\n<!-- {name} -->\n\n{body.strip()}\n" for name, body in parts if body.strip())


def _out(argv, timeout=15):
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return r.stdout.strip() if r.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def detect(cwd=None):
    """What onboarding needs to propose a config: each host plugin (installed, answering, this session's id on it), the
    host this session would resolve to, gh, git, and $BOSS_HOME's projects and layers. Read-only: it writes nothing."""
    import bosshost
    h, wt = home(), worktree(cwd)
    try:
        project = project_name(cwd, h)
    except SystemExit:
        project = None
    head = _git(wt, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if not head:  # worktrees often lack origin/HEAD: ask the remote
        m = re.search(r"^ref: refs/heads/(\S+)\s+HEAD", _out(["git", "-C", wt, "ls-remote", "--symref", "origin", "HEAD"]) or "", re.M)
        head = f"origin/{m.group(1)}" if m else ""
    projs = [{"name": n, "repo": c.get("repo", ""), "host": c.get("host", "")}
             for n, c in ((n, _json_file(layer_path(h, "project", n))) for n in projects(h))]
    bid = boss_id(cwd, h)
    layers = {lvl: layer_path(h, lvl, project, bid) for lvl in LEVELS if lvl == "user" or project}
    hosts = {}
    for name, m in bosshost.plugins().items():
        try:
            hosts[name] = {"description": m.get("description", ""), **bosshost.get({}, name).detect()}
        except Exception as e:  # a broken plugin is reported, never fatal
            hosts[name] = {"description": m.get("description", ""), "error": str(e)[:200]}
    try:
        detected = bosshost.kind({})
    except SystemExit:
        detected = ""
    return {
        "session": {"id": bosshost.self_id(), "boss_id": bid},
        "hosts": hosts,
        "detected_host": detected,
        "gh": {"login": _out(["gh", "api", "user", "--jq", ".login"]) or ""},
        "git": {"worktree": wt, "repo": remote_repo(wt), "branch": _git(wt, "rev-parse", "--abbrev-ref", "HEAD"),
                "default_branch": head.split("/", 1)[1] if "/" in head else ""},
        "boss_home": {"path": h, "exists": os.path.isdir(h), "projects": projs},
        "project": project,
        "layers": {lvl: {"path": p, "exists": os.path.exists(p)} for lvl, p in layers.items()},
        "marker": boss_marker(wt),
    }


NEXT_MARK = "# written by bosskit.py next"  # second line of next.txt; the deck reads only the first, and flags a file without it
NEXT_SHORTHAND = [(re.compile(r"\bgo\s+#?\d+\b", re.I), '"go N" is a code, not a decision'),
                  (re.compile(r"\(\s*\d+\s*\)"), '"(N)" is a code, not a decision'),
                  (re.compile(r"\bkit\s+#\d+", re.I), '"kit #N" does not say what the PR is')]
NEXT_NOTHING = re.compile(r"nothing (needed|for you)\b", re.I)
NEXT_REF = re.compile(r"\bPR\s*#?\d+|#\d+", re.I)
# shortcut: a fixed verb list; a line whose action verb is missing here is refused, add the verb when that happens
NEXT_VERBS = set("""approve answer ask check choose close confirm decide deploy dispatch fix keep land merge open pick publish
    rebase reply read rerun retire retry review revert run say send ship start stop tell test try update verify wait write""".split())


def lint_next(line):
    """Why a "Your move" line is shorthand (BOSS-template.md section 9), or "" when it stands alone."""
    text = re.sub(r"^\s*your move:\s*", "", line.strip(), flags=re.I)
    for pat, why in NEXT_SHORTHAND:
        if pat.search(text):
            return why
    if NEXT_NOTHING.match(text):  # section 9 allows "nothing needed" as the next action
        return ""
    words = re.findall(r"[\w#'-]+", text)
    if len(words) < 8:
        return f"{len(words)} words: say what is decided, the options and what happens on each answer (8 words or more)"
    # shortcut: "says what the PR is" is checked by form only: the reference in parentheses after its words, or followed by
    # them in parentheses; whether those words are a good description is left to the reader
    for m in NEXT_REF.finditer(text):
        if not (re.search(r"\(\s*$", text[:m.start()]) or re.match(r"\s*\(\s*[^)\s]", text[m.end():])):
            ref = m.group(0)
            return f"{ref} without saying what the PR is: write 'the <what> PR ({ref})' or '{ref} (<what>)'"
    if not NEXT_VERBS & {w.lower() for w in words}:
        return f"names no action (one of: {', '.join(sorted(NEXT_VERBS))})"
    return ""


def next_cmd(ctx, args):
    """bosskit.py next "<line>": one Your move line, written to next.txt unless it is shorthand"""
    line = " ".join(args).strip()
    if not line or "\n" in line:
        sys.exit(next_cmd.__doc__ + "  (one line)")
    why = lint_next(line)
    if why:
        sys.exit(f"bosskit: next refused, shorthand: {why}\n  {line}")
    path = os.path.join(ctx.bdir, "next.txt")
    os.makedirs(ctx.bdir, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(f"{line}\n{NEXT_MARK}\n")
    return path


def onboard_cmd(args):
    """bosskit.py onboard questions [--text] [--all] | apply FILE [--project NAME] [--level L] [--apply]"""
    sub = args[0] if args else ""
    if sub == "questions":
        try:
            layers = load(make=False, resolve_host=False).layers
        except SystemExit:  # no project yet: the shared layers
            layers = base_layers(home())
        cfg = merged(layers)
        q = onboard_questions(cfg, detect(), worktree(), layers, "--all" in args)
        return questions_text(q) if "--text" in args else json.dumps(q, indent=1)
    if sub == "apply" and len(args) > 1:
        level = args[args.index("--level") + 1] if "--level" in args[:-1] else None
        if level not in (None, *LEVELS):
            sys.exit(f"bosskit: onboard apply --level {'|'.join(LEVELS)}")
        name = args[args.index("--project") + 1] if "--project" in args[:-1] else None
        return onboard_apply(_json_file(args[1]), name, level, "--apply" in args)
    sys.exit(onboard_cmd.__doc__)


def config_cmd(args):
    """bosskit.py config show [--json] | set --level L KEY=VALUE... [--apply]"""
    sub = args[0] if args else "show"
    if sub == "show":
        ctx = load(make=False)
        return show_config(ctx.layers, "--json" in args) + ("" if "--json" in args else f"\n\nhost: {ctx.host}")
    if sub == "set":
        level = args[args.index("--level") + 1] if "--level" in args[:-1] else ""
        if level not in LEVELS:
            sys.exit(f"bosskit: config set needs --level {'|'.join(LEVELS)}")
        pairs = [a for i, a in enumerate(args[1:], 1) if a != "--apply" and a != "--level" and args[i - 1] != "--level"]
        bad = [a for a in pairs if "=" not in a]  # `KEY VALUE` used to be dropped silently: nothing was set
        if bad or not pairs:
            sys.exit(f"bosskit: config set takes KEY=VALUE (hosts.<name>.<key>=value), got {' '.join(bad) or 'nothing'}")
        if level == "user":  # needs no project: the user layer is shared by all of them
            layers = base_layers(home())
        else:
            layers = load(make="--apply" in args, resolve_host=False).layers
        return set_config(layers, level, parse_sets(pairs), "--apply" in args)
    sys.exit(config_cmd.__doc__)


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "show"
    if cmd == "config":
        print(config_cmd(sys.argv[2:]))
        return
    if cmd == "detect":
        print(json.dumps(detect(), indent=1))
        return
    if cmd == "onboard":
        print(onboard_cmd(sys.argv[2:]))
        return
    if cmd == "buttons":
        print(buttons_cmd(sys.argv[2:]))
        return
    ctx = load()
    if cmd == "show":
        print(json.dumps({"kit": KIT, "home": ctx.home, "project": ctx.name, "boss": ctx.bid, "worktree": ctx.worktree,
                          "boss_md": os.path.join(ctx.pdir, "BOSS.md"), "ledger": os.path.join(ctx.pdir, ctx.cfg.get("ledger", "ledger.md")),
                          "lessons": os.path.join(ctx.pdir, "lessons.md"), "shared_lessons": os.path.join(ctx.home, "lessons.md"),
                          "boss_dir": ctx.bdir, "next": os.path.join(ctx.bdir, "next.txt"),
                          "review": os.path.join(ctx.bdir, "review.txt"), "inbox": ctx.inbox, "is_boss": is_boss(ctx),
                          "host": ctx.host, **({"org": org_files(ctx.home)} if org_files(ctx.home) else {})}, indent=1))
    elif cmd == "next":
        print(next_cmd(ctx, sys.argv[2:]))
    elif cmd == "instructions":
        print(instructions(ctx, "--full" in sys.argv[2:]) if is_boss(ctx) else not_boss_note(ctx))
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()

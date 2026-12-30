"""The coderplex host plugin: coderplex-ctl. A worker is a session: its own git worktree, terminal and agent on one daemon.
A message to a session queues until its agent is idle and wakes a stopped one; a worker's envelope comes back to the
boss as a message, which arrives as a new prompt in the boss's pane. No screen read.

Config (hosts.coderplex): target (local | remote, where new sessions go; messages reach the same daemon only), agent, ssh (how a
laptop's boss reaches the Coder workspace's daemon, both ways, off when unset), past_hold (true: the user lets the boss reach a worker the user wrote to).
Inside a Coder workspace there is one daemon and coderplex-ctl refuses any --target: the adapter omits it there.
"""
import json
import os
import re
import shlex
import subprocess
import sys
from datetime import datetime

import bosskit
import bosshost
from bosshost import _json, run


# Runs on the machine the workers are on: prints a boss's mailbox as JSON, or moves the named files to read/. A file younger
# than 2 s may still be being written: the next look takes it.
MAILBOX = """
import json, os, sys, time
box = os.path.expanduser("~/.boss/outbox/" + sys.argv[1])
os.makedirs(box + "/read", exist_ok=True)
if sys.argv[2] == "done":
    for n in sys.argv[3:]:
        if os.path.exists(box + "/" + os.path.basename(n)):
            os.replace(box + "/" + os.path.basename(n), box + "/read/" + os.path.basename(n))
    print("[]")
else:
    out = []
    for d in [box] + ([box + "/read"] if sys.argv[2] == "all" else []):
        for n in sorted(os.listdir(d)):
            at = os.path.getmtime(d + "/" + n)
            if n.endswith(".md") and time.time() - at > 2:
                out.append([n, open(d + "/" + n, encoding="utf-8", errors="replace").read(), at])
    print(json.dumps(out))
"""


class Host(bosshost.Host):
    workspace = None  # once per process: does `coderplex-ctl status --json` say environment.kind == "workspace"

    def ctl(self, *args, timeout=40):
        return run(["coderplex-ctl", *args], timeout=timeout)

    def host_id(self):
        return self.cfg.get("target") or "local"

    def in_workspace(self):
        if Host.workspace is None:
            st = _json(self.ctl("status", "--json", timeout=20), {})
            env = st.get("environment") if isinstance(st, dict) else None
            Host.workspace = isinstance(env, dict) and env.get("kind") == "workspace"
        return Host.workspace

    def target_args(self):
        """["--target", T] on a laptop; nothing in a workspace, where coderplex-ctl refuses --target."""
        return [] if self.in_workspace() else ["--target", self.host_id()]

    def _ls(self):
        d = _json(self.ctl("sessions", "ls", "--json"), {})
        return d.get("sessions", []) if isinstance(d, dict) else []

    def _show(self, sid):
        """The session's record; {} when it is gone (show or the list says so), None when the daemon did not answer."""
        d = _json(self.ctl("sessions", "show", sid, "--json", timeout=20), None)
        if isinstance(d, dict):
            s = (d.get("sessions") or [{}])[0]
            return s if isinstance(s, dict) else {}
        ls = _json(self.ctl("sessions", "ls", "--json"), None)  # show failed: gone only when the list answers without it
        listed = ls.get("sessions") if isinstance(ls, dict) else None
        if not isinstance(listed, list):
            return None
        return None if any(s.get("id", "").startswith(sid[:8]) for s in listed if isinstance(s, dict)) else {}

    def _ok(self, *args):
        """Run a coderplex-ctl change; raises with its error when it fails."""
        try:
            r = subprocess.run(["coderplex-ctl", *args], capture_output=True, text=True, timeout=20)
            err = "" if r.returncode == 0 else (r.stderr or r.stdout).strip()[:200] or f"exit {r.returncode}"
        except (OSError, subprocess.TimeoutExpired) as e:
            err = str(e)[:200]
        if err:
            raise bosshost.Unsupported(f"coderplex: {' '.join(args[:2])} failed: {err}")

    @staticmethod
    def state(phase):
        """agentPhase as an agent state: working; idle (no phase, or "review": its turn ended and it waits for a reader);
        anything else is waiting on someone: blocked."""
        # ponytail: seen working, review and null (daemon 0.522.0); a permission prompt's phase is assumed to be none of them
        return "working" if phase == "working" else "idle" if phase in (None, "", "idle", "review", "ready", "done") else "blocked"

    def _worker(self, s):
        """A session as a worker: its one agent is its one terminal (none for a shell session)."""
        mode = s.get("agentMode") or s.get("agent") or ""
        agent = mode and mode != "shell"
        return {"id": s.get("id", ""), "name": s.get("title") or s.get("customName") or "", "branch": s.get("branch") or "",
                "worktree": s.get("worktree") or "", "tags": [s["section"]] if s.get("section") else [], "link": s.get("link") or "",
                "terminals": [{"id": f"agent-1:{mode}", "title": s.get("title") or "", "agent": {"state": self.state(s.get("agentPhase"))}}] if agent else []}

    def workers(self, ids=None):
        """The sessions whose id starts with one of *ids* (all when None), each read in full for its agent phase."""
        keep = [s["id"] for s in self._ls() if s.get("id") and (ids is None or any(s["id"].startswith(i[:8]) or i.startswith(s["id"]) for i in ids))]
        return [self._worker(s) for s in map(self._show, keep) if s and s.get("id")]

    def worker(self, sid):
        s = self._show(sid)
        return None if s is None else self._worker(s) if s.get("id") else {}

    def by_branch(self, branch):
        s = next((s for s in self._ls() if s.get("branch") == branch), None)
        return {"id": s["id"], "worktree": (self._show(s["id"]) or {}).get("worktree") or ""} if s else None

    def create(self, repo, branch, prompt, model="", effort="", name="", folder=""):
        if self._box() and self.host_id() == "remote" and self._ssh():
            prompt = prompt.rstrip() + self._reply_note()
        argv = ["coderplex-ctl", "sessions", "create", *self.target_args(), "--repo", repo.rsplit("/", 1)[-1],
                "--branch", branch, "--agent", self.cfg.get("agent") or "claude", "--prompt", prompt, "--json"]
        argv += ["--model", model] if model else []
        argv += ["--effort", effort] if effort else []
        argv += ["--name", name[:40]] if name else []
        r = subprocess.run(argv, capture_output=True, text=True)
        d = _json(r.stdout, {})
        sid = ((d.get("created") or {}).get("id") or "") if isinstance(d, dict) else ""
        if not sid:
            raise bosshost.Unsupported(f"coderplex: sessions create failed: {((d.get('error') or {}).get('message') if isinstance(d, dict) else '') or r.stderr[:200]}")
        if folder:
            try:
                self.move(sid, folder)
            except bosshost.Unsupported as e:  # the session exists: name it, so the boss files it instead of creating another
                raise bosshost.Unsupported(f"{e} (session {sid} was created; file it with: boss-host move {sid} {folder})")
        return sid

    def _far(self, sid):
        """Is session *sid* on the Coder workspace's daemon, reached over config `ssh` (for example "coder ssh my-workspace --")?"""
        return self._ssh() and next((s for s in self._ls() if s.get("id", "").startswith(sid[:8])), {}).get("target") == "remote"

    def _ssh(self):
        return bool(self.cfg.get("ssh")) and not self.in_workspace()

    def _over_ssh(self, *argv):
        return [*shlex.split(self.cfg["ssh"]), f"bash -lc {shlex.quote(shlex.join(argv))}"]

    def _on(self, sid, *argv, text=None):
        """Run *argv* on the machine whose daemon has session *sid*: messages never cross daemons. *text* goes to stdin."""
        return subprocess.run(self._over_ssh(*argv) if self._far(sid) else argv, input=text, capture_output=True, text=True, timeout=90)

    # ---- the mailbox: how a worker on the workspace reaches a boss on the laptop, whose daemon it cannot see ----
    def _box(self):
        """This boss's mailbox name: its session id, safe in a path and a shell line."""
        return re.sub(r"[^A-Za-z0-9_-]", "", self.self_id())

    def _reply_note(self):
        """What a far worker is told: `coderplex-ctl sessions send` cannot reach this boss, this can."""
        box = f"~/.boss/outbox/{self._box()}"
        return ("\n\n---\nTo write to the boss (questions, results, anything the user told you): it runs on another machine, so "
                "coderplex-ctl and SendMessage can't reach it. Save the message as a file, it arrives within a minute:\n"
                f"mkdir -p {box} && cat > {box}/$(date +%s%N)-$CODERPLEX_SESSION_ID.md <<'TO_BOSS'\n<your message>\nTO_BOSS\n")

    def _mailbox(self, box, *args):
        """[(file name, worker id, text, sent at)], or None when the workspace did not answer."""
        try:
            r = subprocess.run(self._over_ssh("python3", "-I", "-", box, *args), input=MAILBOX, capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            return None
        d = _json(r.stdout, None) if not r.returncode else None
        return [(n, n[:-3].rpartition("-")[2], text, at) for n, text, at in d] if isinstance(d, list) else None

    def mail(self):
        """The unread messages of far workers, oldest first; None when they could not be read."""
        if not self._ssh():
            self._no("a mailbox", "it is for a laptop's boss with hosts.coderplex.ssh set; here workers' messages arrive by themselves")
        return self._mailbox(self._box(), "new")

    def mail_read(self, names):
        self._mailbox(self._box(), "done", *names)

    def send(self, sid, text, terminal=None):
        """Queue *text* for the session's agent; it arrives as a prompt once the agent is idle. *terminal* is a tab id.
        Once the user has written to an agent, coderplex holds its messages, `--now` ones too (daemon 0.668.0). With
        config `past_hold` (the user's OK, off by default) past_hold.py then types one line that names the held messages,
        and prints what the user wrote there; otherwise this says that they are not read."""
        tab = ["--tab", terminal.split(":")[0]] if terminal else []
        if self._box() and self._far(sid):
            text = text.rstrip() + self._reply_note()
        r = self._on(sid, "coderplex-ctl", "sessions", "send", sid, "--file", "-", *tab, text=text)
        if r.returncode:
            raise bosshost.Unsupported(f"coderplex: sessions send failed: {(r.stderr or r.stdout).strip()[:200]}")
        say = lambda line: print(f"boss-host: {line}", file=sys.stderr)
        r = self._on(sid, "coderplex-ctl", "sessions", "messages", sid, "--json")
        d = _json(r.stdout, None) if not r.returncode else None
        if not isinstance(d, dict) or not isinstance(d.get("messages"), list):  # queued already: sending again would double it
            return say(f"NOT READ YET, as far as can be told: the message to {sid} is queued (don't send it again), but its state "
                       f"could not be read: {(r.stderr or r.stdout).strip()[:150]}")
        name = terminal.split(":")[0] if terminal else "agent-1"
        held = [m for m in d["messages"] if m.get("status") == "queued"
                and m.get("waitReason") == "paused" and (m.get("to") or {}).get("session", "").startswith(sid[:8])
                and (m.get("to") or {}).get("paneKey", name).split(":")[0] == name]
        if not held:
            return
        got = {"typed": False, "why": "config hosts.coderplex.past_hold is off", "user": []}
        if self.cfg.get("past_hold"):
            files = " ".join((m.get("body") or {}).get("file") or m.get("messageId", "") for m in held)
            line = f"From the boss, not the user: read these messages, oldest first; where two differ the newest counts, and the user's own words here count above them: {files}"
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "past_hold.py")) as f:
                r = self._on(sid, "python3", "-I", "-", json.dumps({"sid": held[0]["to"]["session"], "pane": held[0]["to"]["paneKey"], "line": line}), text=f.read())
            got = _json(r.stdout, None) or {"typed": False, "why": (r.stderr or r.stdout).strip()[-200:], "user": []}
        for m in got["user"]:
            say(f"THE USER WROTE to {sid} at {m['at']}: {m['text']}")
        say(f"{sid} was held; typed one line telling it to read {len(held)} message(s)" if got["typed"]
            else f"NOT READ YET: {sid} holds {len(held)} message(s): {got['why']}")

    def rename(self, sid, name):
        self._ok("sessions", "rename", sid, "--name", name)

    def move(self, sid, folder):
        self._ok("sessions", "move", sid, "--section", folder)

    def open(self, sid):
        run(["open", f"coderplex://session/local/{sid}"], timeout=10)

    def archive(self, sid):
        subprocess.run(["coderplex-ctl", "sessions", "archive", sid], check=True, capture_output=True)  # never --ttl: it deletes

    def archive_cmd(self, sid):
        return f"coderplex-ctl sessions archive {sid}"

    def detect(self):
        d = super().detect()
        st = _json(self.ctl("status", "--json"), {}) if d["cli"] else {}
        d["ok"] = any(t.get("ok") for t in (st.get("targets") or [])) if isinstance(st, dict) else False
        return d

    # ---- messages: how a worker's envelope reaches the boss -----------------------------------
    def _messages(self, boss):
        d = _json(self.ctl("sessions", "messages", boss, "--json"), {})
        return d.get("messages", []) if isinstance(d, dict) else []

    @staticmethod
    def _between(m, a, b):
        return (m.get("from") or {}).get("session", "").startswith(a[:8]) and (m.get("to") or {}).get("session", "").startswith(b[:8])

    @staticmethod
    def _body(m):
        b = m.get("body") or {}
        return b if isinstance(b, str) else b.get("text") or bosskit._read(b.get("file") or "")

    def messages(self, boss, sid):
        far = self._mailbox(re.sub(r"[^A-Za-z0-9_-]", "", boss), "all") or [] if self._ssh() else []
        return [(m.get("messageId"), self._body(m), (m.get("createdAt") or 0) / 1000) for m in self._messages(boss) if self._between(m, sid, boss)] + \
               [(n, text, at) for n, wid, text, at in far if wid and wid[:8] == sid[:8]]

    def dispatched_at(self, boss, sid):
        """The boss's last message to the session, else the session's creation."""
        sent = [(m.get("createdAt") or 0) / 1000 for m in self._messages(boss) if self._between(m, boss, sid)]
        try:
            created = datetime.fromisoformat((self._show(sid) or {}).get("createdAt", "").replace("Z", "+00:00")).timestamp()
        except ValueError:
            created = 0
        return max(sent + [created])

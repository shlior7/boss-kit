"""bin/boss-janitor machine: the opt-in machine sweep. Each test plants its own processes (a sleeping python or a `claude`
symlink to sleep) under temp worktree roots, so the sweep can only ever match and signal what the test started.
Run: python3 -m unittest discover -s tests"""
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

BIN = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin")
sys.path.insert(0, BIN)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bosskit  # noqa: E402
from kit_testing import fake_cli  # noqa: E402
from test_kit import load_script  # noqa: E402

J = load_script("boss-janitor")
SLEEP = "import time; time.sleep(600)"


class Machine(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = os.path.join(self.tmp, "boss")
        os.makedirs(os.path.join(self.home, "widgets"))
        json.dump({"repo": "acme/widgets"}, open(os.path.join(self.home, "widgets", "config.json"), "w"))
        self.root = os.path.join(self.tmp, "worktrees", "acme-app")
        self.live = os.path.join(self.root, "live")
        os.makedirs(os.path.join(self.live, "app"))
        open(os.path.join(self.live, ".git"), "w").write("gitdir: /nowhere\n")
        os.makedirs(os.path.join(self.root, "feat", "kept", "app"))   # two-level layout: feat/kept is alive
        os.makedirs(os.path.join(self.root, "loose"))                 # a folder with no .git and nothing below: not sure
        self.env = mock.patch.dict(os.environ, {"BOSS_HOME": self.home, "BOSS_KIT_HOME": os.path.join(self.tmp, "kit"),
                                                "BOSS_PROJECT": "widgets", "BOSS_SESSION_ID": "b0551d00-0000"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.aged = set()
        real = J.procs
        # A planted process is seconds old and still shows its startup CPU; the idle rule wants 3 h under 1%. Only 'age'
        # and 'cpu' are faked: 'start' stays real, so the pid-reuse check before each signal still sees the true process.
        self.procs = mock.patch.object(J, "procs", lambda: {p: ({**r, "age": 4 * 3600, "cpu": 0.0} if p in self.aged else r)
                                                             for p, r in real().items()})
        self.procs.start()
        self.addCleanup(self.procs.stop)

    def config(self, **ms):
        json.dump({"machine_sweep": {"worktree_roots": [self.root], **ms}}, open(os.path.join(self.home, "config.json"), "w"))

    def plant(self, *args, cwd=None, exe=None, aged=False, script=None, args_before=()):
        """A sleeping process: `exe 600`, `python [args_before] <tmp>/bin/<script> args...` (what ps shows for a dev tool
        run by an interpreter), or `python -c ... args...`."""
        if script:
            path = os.path.join(self.tmp, "bin", script)  # an absolute script path is kept as is
            os.makedirs(os.path.dirname(path), exist_ok=True)
            open(path, "w").write(SLEEP + "\n")
        cmd = [exe, "600"] if exe else [sys.executable, *args_before, path, *args] if script else [sys.executable, "-c", SLEEP, *args]
        p = subprocess.Popen(cmd, cwd=cwd or self.tmp,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: p.poll() is None and (p.kill(), p.wait()))
        if aged:
            self.aged.add(p.pid)
        for _ in range(50):  # until ps lists it with its final command line
            if cmd[-1] in (J.sh(["ps", "-o", "args=", "-p", str(p.pid)]) or ""):
                break
            time.sleep(0.05)
        return p

    def orphan(self, name="gone"):
        """A dev server whose program lives in a worktree that is then deleted (what a removed worktree leaves behind)."""
        wt = os.path.join(self.root, name)
        script = os.path.join(wt, "node_modules", ".bin", "next")
        os.makedirs(os.path.dirname(script))
        p = self.plant("dev", script=script)
        time.sleep(0.5)  # python opens its script just after exec: delete the worktree only once it runs
        self.assertIsNone(p.poll())
        shutil.rmtree(wt)
        return p

    def claude(self, cwd):
        exe = os.path.join(self.tmp, "bin", "claude")
        if not os.path.exists(exe):
            os.makedirs(os.path.dirname(exe), exist_ok=True)
            os.symlink(shutil.which("sleep"), exe)
        return self.plant(cwd=cwd, exe=exe)

    def run_main(self, *argv):
        out = io.StringIO()
        with redirect_stdout(out):
            code = J.main(["machine", *argv])
        return code, out.getvalue()

    def sweep(self, *argv):
        code, out = self.run_main("--json", *argv)
        self.assertEqual(code, 0, out)
        return json.loads(out)

    @staticmethod
    def gone(p, wait=8):
        end = time.time() + wait
        while time.time() < end and p.poll() is None:
            time.sleep(0.1)
        return p.poll() is not None

    def kinds(self, res):
        return {a["target"]: a["kind"] for a in res["actions"]}

    def test_orphan_in_deleted_worktree_is_listed_then_stopped(self):
        self.config(enabled=True)
        p = self.orphan()
        shell = self.plant(f"cd {self.root}/feat/kept; ls `{self.live}`&&(cd {self.live}/app)|x")  # a live path inside shell syntax
        dry = self.sweep()
        self.assertEqual(self.kinds(dry).get(p.pid), "stop-orphan")
        self.assertNotIn(shell.pid, self.kinds(dry))
        self.assertIsNone(p.poll())  # a dry run signals nothing
        res = self.sweep("--apply")
        self.assertEqual(self.kinds(res).get(p.pid), "stop-orphan")
        self.assertTrue(self.gone(p))

    def test_dev_tool_in_live_worktree_with_session_is_not_stopped(self):
        self.config(enabled=True)
        self.claude(os.path.join(self.live, "app"))
        dev = self.plant("dev", os.path.join(self.live, "app"), script="next", aged=True)
        res = self.sweep("--apply")
        self.assertNotIn(dev.pid, self.kinds(res))
        self.assertTrue(any(str(dev.pid) in u for u in res["not_sure"]), res["not_sure"])
        time.sleep(0.5)
        self.assertIsNone(dev.poll())

    def test_idle_dev_tool_with_no_session_is_stopped(self):
        self.config(enabled=True)
        dev = self.plant("dev", os.path.join(self.root, "feat", "kept", "app"), script="next", aged=True)
        young = self.plant("--watch", os.path.join(self.live, "app"), script="vitest")  # not idle long enough
        res = self.sweep("--apply")
        self.assertEqual(self.kinds(res).get(dev.pid), "stop-idle")
        self.assertNotIn(young.pid, self.kinds(res))
        self.assertTrue(self.gone(dev))
        self.assertIsNone(young.poll())

    def test_session_in_deleted_worktree_is_stopped(self):
        self.config(enabled=True)
        cwd = os.path.join(self.root, "doomed")
        os.makedirs(cwd)
        s = self.claude(cwd)
        shutil.rmtree(cwd)
        res = self.sweep("--apply")
        self.assertEqual(self.kinds(res).get(s.pid), "stop-session")
        self.assertTrue(self.gone(s))

    def test_not_sure_is_printed_and_left_alone(self):
        self.config(enabled=True)
        p = self.plant(os.path.join(self.root, "loose"))
        code, out = self.run_main("--apply")
        self.assertEqual(code, 0, out)
        self.assertIn("NOT SURE", out)
        self.assertIn(f"pid {p.pid}", out)
        time.sleep(0.5)
        self.assertIsNone(p.poll())

    def test_apply_refused_when_opt_in_is_off(self):
        self.config()
        p = self.orphan()
        code, out = self.run_main("--apply")
        self.assertEqual(code, 1)
        self.assertIn("machine_sweep.enabled=true", out)
        time.sleep(0.5)
        self.assertIsNone(p.poll())
        self.assertEqual(self.kinds(self.sweep()).get(p.pid), "stop-orphan")  # the dry run still works

    def test_test_db_containers_only_with_a_pattern(self):
        # live: <root>/live has .git; kept: the two-level <root>/feat/kept, alive by the same rule as worktree_of()
        names = "c1 acme-app-test-db-0a1b-postgres-1\nc2 live-test-db-ff00-redis-1\nc3 kept-test-db-ab12-postgres-1\nc4 something-else\n"
        stubs = fake_cli(self.tmp, "docker", {"ps -a": names})
        with mock.patch.dict(os.environ, {"PATH": stubs + os.pathsep + os.environ["PATH"]}):
            self.config(enabled=True)
            self.assertFalse(any(a["kind"] == "rm-test-db" for a in self.sweep()["actions"]))
            self.assertFalse(os.path.exists(os.path.join(self.tmp, "calls")))  # no pattern: docker is never run
            self.config(enabled=True, test_db_pattern=r"^(?P<slug>.+)-test-db-[0-9a-f]+-(postgres|redis)-1$")
            res = self.sweep()
        self.assertEqual([a["target"] for a in res["actions"] if a["kind"] == "rm-test-db"], ["acme-app-test-db-0a1b-postgres-1"])
        self.assertNotIn("docker rm", open(os.path.join(self.tmp, "calls")).read())

    # ---- round 2: review findings ----

    def test_unknown_sessions_make_every_idle_candidate_not_sure(self):
        self.config(enabled=True)
        self.claude(os.path.join(self.live, "app"))
        dev = self.plant("dev", os.path.join(self.root, "feat", "kept", "app"), script="next", aged=True)
        with mock.patch.object(J, "cwds", lambda pids: {}):  # lsof missing, failed or timed out
            res = self.sweep("--apply")
        self.assertNotIn(dev.pid, self.kinds(res))
        self.assertTrue(any(str(dev.pid) in u for u in res["not_sure"]), res["not_sure"])
        self.assertIsNone(dev.poll())

    def test_symlink_alias_into_a_boss_worktree_is_protected(self):
        self.config(enabled=True)
        boss = os.path.join(self.tmp, "boss-wt")
        os.makedirs(os.path.join(boss, "app"))
        open(os.path.join(boss, ".git"), "w").write("gitdir: /nowhere\n")
        json.dump({"b0551d00": {"worktree": boss}}, open(os.path.join(self.home, "bosses.json"), "w"))
        os.symlink(boss, os.path.join(self.root, "alias"))
        dev = self.plant("dev", os.path.join(self.root, "alias", "app"), script="next", aged=True)
        res = self.sweep("--apply")
        self.assertNotIn(dev.pid, self.kinds(res))
        self.assertIsNone(dev.poll())

    def test_several_live_worktrees_one_with_a_session_is_not_sure(self):
        self.config(enabled=True)
        self.claude(os.path.join(self.live, "app"))
        dev = self.plant("dev", os.path.join(self.root, "feat", "kept", "app"), os.path.join(self.live, "app"),
                         script="next", aged=True)
        res = self.sweep("--apply")
        self.assertNotIn(dev.pid, self.kinds(res))
        self.assertTrue(any(str(dev.pid) in u for u in res["not_sure"]), res["not_sure"])
        self.assertIsNone(dev.poll())

    def test_dev_tool_is_known_by_its_program_not_an_argument(self):
        self.config(enabled=True)
        report = self.plant(os.path.join(self.root, "feat", "kept", "playwright-report", "index.html"), script="serve.py",
                            aged=True)
        yarn = self.plant("dev", os.path.join(self.root, "feat", "kept", "app"), script="yarn.js", aged=True)
        kinds = self.kinds(self.sweep())
        self.assertNotIn(report.pid, kinds)
        self.assertEqual(kinds.get(yarn.pid), "stop-idle")
        self.assertTrue(J.dev_tool("/x/node_modules/.bin/vitest --watch") and J.dev_tool("next-server (v15.1.0)")
                        and J.dev_tool("node /x/node_modules/next/dist/bin/next dev -p 3000")
                        and J.dev_tool("/x/chrome-headless-shell --headless --remote-debugging-port=0"))
        for args in ("node /x/server.js --name playwright", "vim next dev", "/x/vitest run", "/bin/zsh -c yarn dev"):
            self.assertFalse(J.dev_tool(args), args)

    def test_full_chrome_counts_only_when_headless(self):
        app = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
        pw = "/u/Library/Caches/ms-playwright/chromium-1140/chrome-mac/Chromium.app/Contents/MacOS/Chromium"
        for args in (f"{app} --headless=new --user-data-dir=/x", f"{pw} --headless --no-sandbox", "/usr/bin/chromium --headless"):
            self.assertTrue(J.dev_tool(args), args)
        for args in (f"{app} --profile-directory=Default", "/Applications/Notes.app/Contents/MacOS/Notes --headless",
                     "node /x/chrome.js --headless", "/usr/bin/chromium"):
            self.assertFalse(J.dev_tool(args), args)

    # ---- round 3 ----

    def test_cwd_in_a_protected_or_live_worktree_spares_it(self):
        self.config(enabled=True)
        boss = os.path.join(self.tmp, "boss-wt")
        os.makedirs(boss)
        json.dump({"b0551d00": {"worktree": boss}}, open(os.path.join(self.home, "bosses.json"), "w"))
        gone = os.path.join(self.root, "gone", "report.json")
        in_boss = self.plant("--output", gone, cwd=boss)
        in_live = self.plant("--output", gone, cwd=self.live)
        res = self.sweep("--apply")
        self.assertNotIn(in_boss.pid, self.kinds(res))
        self.assertNotIn(in_live.pid, self.kinds(res))
        self.assertIsNone(in_boss.poll())
        self.assertIsNone(in_live.poll())

    def test_root_inside_a_longer_path_is_not_a_match(self):
        self.config(enabled=True)
        p = self.plant(os.path.join(self.tmp, "backup") + self.root + "/gone/server.js")
        self.assertNotIn(p.pid, self.kinds(self.sweep()))

    def test_a_worktree_name_with_a_space_is_not_sure(self):
        self.config(enabled=True)
        spaced = os.path.join(self.root, "feature one")
        os.makedirs(os.path.join(spaced, "app"))
        open(os.path.join(spaced, ".git"), "w").write("gitdir: /nowhere\n")
        p = self.plant(os.path.join(spaced, "app", "server.js"))
        res = self.sweep()
        self.assertNotIn(p.pid, self.kinds(res))
        self.assertTrue(any(str(p.pid) in u for u in res["not_sure"]), res["not_sure"])

    # ---- round 4: codex review ----

    def test_roots_that_are_not_a_list_of_paths_plan_nothing(self):
        p = self.orphan()
        json.dump({"machine_sweep": {"enabled": True, "worktree_roots": self.root}}, open(os.path.join(self.home, "config.json"), "w"))
        res = self.sweep()
        self.assertEqual(res["roots"], [])
        self.assertNotIn(p.pid, self.kinds(res))

    def test_test_db_needs_the_named_slug_group_and_every_root(self):
        stubs = fake_cli(self.tmp, "docker", {"ps -a": "c0ffee01 acme-app-test-db-0a1b-postgres-1\n"})
        with mock.patch.dict(os.environ, {"PATH": stubs + os.pathsep + os.environ["PATH"]}):
            self.config(enabled=True, test_db_pattern=r"^(.+)-test-db-[0-9a-f]+-(postgres|redis)-1$")
            res = self.sweep()
            self.assertFalse(any(a["kind"] == "rm-test-db" for a in res["actions"]))
            self.assertTrue(any("acme-app-test-db" in u for u in res["not_sure"]), res["not_sure"])
            json.dump({"machine_sweep": {"enabled": True, "worktree_roots": [self.root, os.path.join(self.tmp, "unmounted")],
                                         "test_db_pattern": r"^(?P<slug>.+)-test-db-[0-9a-f]+-(postgres|redis)-1$"}},
                      open(os.path.join(self.home, "config.json"), "w"))
            res = self.sweep()
        self.assertFalse(any(a["kind"] == "rm-test-db" for a in res["actions"]))
        self.assertTrue(any("unmounted" in u for u in res["not_sure"]), res["not_sure"])

    def test_a_name_cut_at_any_delimiter_is_not_sure(self):
        self.config(enabled=True)
        odd = os.path.join(self.root, "feature(foo)")
        os.makedirs(os.path.join(odd, "app"))
        open(os.path.join(odd, ".git"), "w").write("gitdir: /nowhere\n")
        p = self.plant(os.path.join(odd, "app", "server.js"))
        self.assertNotIn(p.pid, self.kinds(self.sweep()))

    def test_idle_dev_tool_known_only_by_its_cwd(self):
        self.config(enabled=True)
        dev = self.plant("dev", cwd=os.path.join(self.root, "feat", "kept", "app"), script="yarn.js", aged=True)
        self.assertEqual(self.kinds(self.sweep()).get(dev.pid), "stop-idle")

    # ---- round 5: codex review ----

    def test_an_argument_alone_is_not_ownership(self):
        self.config(enabled=True)
        f = os.path.join(self.root, "gone", "notes.txt")
        editor = self.plant(f)  # an editor opened from elsewhere on a deleted worktree's file
        res = self.sweep("--apply")
        self.assertNotIn(editor.pid, self.kinds(res))
        self.assertTrue(any(str(editor.pid) in u for u in res["not_sure"]), res["not_sure"])
        self.assertIsNone(editor.poll())

    def test_an_unreadable_folder_is_not_a_deleted_one(self):
        self.config(enabled=True)
        locked = os.path.join(self.root, "locked")
        script = os.path.join(locked, "live", "serve.py")
        os.makedirs(os.path.dirname(script))
        p = self.plant("x", script=script)
        time.sleep(0.5)  # running before the folder is locked
        self.assertIsNone(p.poll())
        os.chmod(locked, 0)
        self.addCleanup(os.chmod, locked, 0o755)
        self.assertNotIn(p.pid, self.kinds(self.sweep()))

    def test_nested_live_worktree_keeps_its_test_db(self):
        nested = os.path.join(self.root, "feat", "team", "foo")
        os.makedirs(nested)
        open(os.path.join(nested, ".git"), "w").write("gitdir: /nowhere\n")
        stubs = fake_cli(self.tmp, "docker", {"ps -a": "c0ffee02 foo-test-db-ab12-postgres-1\n"})
        with mock.patch.dict(os.environ, {"PATH": stubs + os.pathsep + os.environ["PATH"]}):
            self.config(enabled=True, test_db_pattern=r"^(?P<slug>.+)-test-db-[0-9a-f]+-(postgres|redis)-1$")
            res = self.sweep()
        self.assertFalse(any(a["kind"] == "rm-test-db" for a in res["actions"]), res["actions"])

    def test_a_falsy_invalid_root_setting_does_not_fall_back_to_the_host(self):
        host = mock.Mock(worktree_roots=lambda: [self.root])
        with mock.patch.object(J.bosshost, "get", lambda cfg: host):
            for bad in (False, 0, "", {}):
                json.dump({"machine_sweep": {"enabled": True, "worktree_roots": bad}}, open(os.path.join(self.home, "config.json"), "w"))
                self.assertEqual(self.sweep()["roots"], [], bad)
            self.config(enabled=True, worktree_roots=[])  # an empty list asks the host
            self.assertEqual(self.sweep()["roots"], [self.root])

    # ---- round 6: codex review ----

    def test_a_deep_live_worktree_keeps_its_test_db(self):
        deep = os.path.join(self.root, "feat", "team", "component", "topic", "foo")
        os.makedirs(deep)
        open(os.path.join(deep, ".git"), "w").write("gitdir: /nowhere\n")
        stubs = fake_cli(self.tmp, "docker", {"ps -a": "c0ffee02 foo-test-db-ab12-postgres-1\n"})
        with mock.patch.dict(os.environ, {"PATH": stubs + os.pathsep + os.environ["PATH"]}):
            self.config(enabled=True, test_db_pattern=r"^(?P<slug>.+)-test-db-[0-9a-f]+-(postgres|redis)-1$")
            res = self.sweep()
        self.assertFalse(any(a["kind"] == "rm-test-db" for a in res["actions"]), res["actions"])

    def test_an_interpreter_option_value_is_not_its_program(self):
        self.config(enabled=True)
        p = self.plant(script="serve.py", args_before=["-W", os.path.join(self.root, "gone", "bootstrap.js")])
        self.assertNotIn(p.pid, self.kinds(self.sweep()))

    def test_an_lsof_diagnostic_is_not_a_cwd(self):
        out = mock.Mock(stdout="p123\nn/x/ok\np456\nnreadlink: Permission denied\n")
        with mock.patch.object(J.subprocess, "run", lambda *a, **k: out):
            self.assertEqual(J.cwds([123, 456]), {123: "/x/ok"})

    def test_a_process_tied_only_by_its_cwd(self):
        self.config(enabled=True)
        wt = os.path.join(self.root, "gone-cwd")
        os.makedirs(wt)
        server = self.plant(script="server.py", cwd=wt)
        exe = os.path.join(self.tmp, "bin", "zsh")
        os.symlink(shutil.which("sleep"), exe)
        shell = self.plant(exe=exe, cwd=wt)
        time.sleep(0.5)
        shutil.rmtree(wt)
        res = self.sweep()
        self.assertEqual(self.kinds(res).get(server.pid), "stop-orphan")
        self.assertNotIn(shell.pid, self.kinds(res))  # a terminal in a deleted folder is left to its user
        self.assertTrue(any(str(shell.pid) in u for u in res["not_sure"]), res["not_sure"])

    # ---- round 7: codex review ----

    def db_kept(self, slug):
        stubs = fake_cli(self.tmp, "docker", {"ps -a": f"c0ffee03 {slug}-test-db-ab12-postgres-1\n"})
        with mock.patch.dict(os.environ, {"PATH": stubs + os.pathsep + os.environ["PATH"]}):
            self.config(enabled=True, test_db_pattern=r"^(?P<slug>.+)-test-db-[0-9a-f]+-(postgres|redis)-1$")
            return not any(a["kind"] == "rm-test-db" for a in self.sweep()["actions"])

    def test_a_symlinked_worktree_keeps_its_test_db(self):
        outside = os.path.join(self.tmp, "checkout")
        os.makedirs(outside)
        open(os.path.join(outside, ".git"), "w").write("gitdir: /nowhere\n")
        os.symlink(outside, os.path.join(self.root, "feature"))
        self.assertTrue(self.db_kept("feature"))

    def test_an_entry_that_cannot_be_inspected_keeps_test_dbs(self):
        feat = os.path.join(self.root, "feat")
        os.chmod(feat, 0o444)  # listable, but its entries cannot be stat'ed
        self.addCleanup(os.chmod, feat, 0o755)
        self.assertTrue(self.db_kept("kept"))

    def test_a_program_alias_outside_the_roots_into_a_boss_worktree_is_protected(self):
        self.config(enabled=True)
        boss = os.path.join(self.tmp, "boss-wt")
        os.makedirs(boss)
        json.dump({"b0551d00": {"worktree": boss}}, open(os.path.join(self.home, "bosses.json"), "w"))
        alias = os.path.join(self.tmp, "alias")
        os.symlink(boss, alias)
        wt = os.path.join(self.root, "gone-alias")
        os.makedirs(wt)
        p = self.plant(script=os.path.join(alias, "server.py"), cwd=wt)
        time.sleep(0.5)
        shutil.rmtree(wt)
        self.assertNotIn(p.pid, self.kinds(self.sweep()))

    def test_an_interpreter_option_value_is_not_a_dev_tool(self):
        for args in ("node --require playwright server.js", "node -r next dev.js", "python -m vitest --watch"):
            self.assertFalse(J.dev_tool(args), args)
        self.assertTrue(J.dev_tool("node --max-old-space-size=4096 /x/node_modules/next/dist/bin/next dev"))

    # ---- round 8: codex review ----

    def test_a_symlinked_branch_folder_keeps_test_dbs_below_it(self):
        outside = os.path.join(self.tmp, "branches")
        os.makedirs(os.path.join(outside, "foo"))
        open(os.path.join(outside, "foo", ".git"), "w").write("gitdir: /nowhere\n")
        os.symlink(outside, os.path.join(self.root, "fix"))
        self.assertTrue(self.db_kept("foo"))

    def test_an_interpreter_launched_claude_is_a_session(self):
        self.config(enabled=True)
        cli = os.path.join(self.tmp, "lib", "node_modules", "@anthropic-ai", "claude-code", "cli.js")
        os.makedirs(os.path.dirname(cli))
        self.plant(script=cli, cwd=os.path.join(self.root, "feat", "kept", "app"))
        dev = self.plant("dev", os.path.join(self.root, "feat", "kept", "app"), script="next", aged=True)
        res = self.sweep()
        self.assertNotIn(dev.pid, self.kinds(res))
        self.assertTrue(J.claude_session("node /x/node_modules/@anthropic-ai/claude-code/cli.js --resume"))
        self.assertTrue(J.claude_session("/u/.local/bin/claude"))
        self.assertFalse(J.claude_session("node /x/claude-notes/server.js"))

    def test_an_argument_alias_into_a_boss_worktree_is_protected(self):
        self.config(enabled=True)
        boss = os.path.join(self.tmp, "boss-wt")
        os.makedirs(boss)
        json.dump({"b0551d00": {"worktree": boss}}, open(os.path.join(self.home, "bosses.json"), "w"))
        os.symlink(boss, os.path.join(self.tmp, "boss-alias"))
        wt = os.path.join(self.root, "gone-arg")
        os.makedirs(wt)
        p = self.plant(os.path.join(self.tmp, "boss-alias", "config.js"), script="server.py", cwd=wt)
        time.sleep(0.5)
        shutil.rmtree(wt)
        self.assertNotIn(p.pid, self.kinds(self.sweep("--apply")))
        self.assertIsNone(p.poll())

    def test_only_the_containers_own_compose_volumes_are_removed(self):
        own = '{"com.docker.compose.project":"acme-app-test-db-0a1b"}'
        stubs = fake_cli(self.tmp, "docker", {
            "ps -a": "c0ffee01 acme-app-test-db-0a1b-postgres-1\n",
            "inspect -f {{range": "acme-app-test-db-0a1b_pgdata acme-app-test-db-0a1b_backup shared-cache\n",
            "inspect -f {{index": "acme-app-test-db-0a1b\n",
            "volume inspect -f {{json .Labels}} acme-app-test-db-0a1b_pgdata": own})  # _backup: same prefix, no label
        with mock.patch.dict(os.environ, {"PATH": stubs + os.pathsep + os.environ["PATH"]}):
            self.config(enabled=True, test_db_pattern=r"^(?P<slug>.+)-test-db-[0-9a-f]+-(postgres|redis)-1$")
            res = self.sweep("--apply")
        a = next(a for a in res["actions"] if a["kind"] == "rm-test-db")
        self.assertEqual(a["volumes"], ["acme-app-test-db-0a1b_pgdata"])
        calls = open(os.path.join(self.tmp, "calls")).read()
        self.assertIn("docker rm -f c0ffee01", calls)  # by its id, never its name
        self.assertIn("volume rm acme-app-test-db-0a1b_pgdata", calls)
        self.assertNotIn("volume rm acme-app-test-db-0a1b_backup", calls)
        self.assertNotIn("volume rm shared-cache", calls)

    def test_a_container_recreated_under_the_same_name_is_spared(self):
        db = r"^(?P<slug>.+)-test-db-[0-9a-f]+-(postgres|redis)-1$"
        stubs = fake_cli(self.tmp, "docker", {"ps -a": "c0ffee01 acme-app-test-db-0a1b-postgres-1\n"})
        real = J.machine_plan

        def then_recreated(cfg, table=None):
            out = real(cfg, table)
            fake_cli(self.tmp, "docker", {"ps -a": "deadbeef acme-app-test-db-0a1b-postgres-1\n"})
            return out
        with mock.patch.dict(os.environ, {"PATH": stubs + os.pathsep + os.environ["PATH"]}), \
                mock.patch.object(J, "machine_plan", then_recreated):
            self.config(enabled=True, test_db_pattern=db)
            res = self.sweep("--apply")
        a = next(a for a in res["actions"] if a["kind"] == "rm-test-db")
        self.assertFalse(a["done"])
        self.assertNotIn(" rm ", open(os.path.join(self.tmp, "calls")).read())

    def test_a_path_cut_at_a_space_between_two_live_worktrees_is_not_sure(self):
        self.config(enabled=True)
        for name in ("feature", "feature one"):
            os.makedirs(os.path.join(self.root, name, "app"))
            open(os.path.join(self.root, name, ".git"), "w").write("gitdir: /nowhere\n")
        self.claude(os.path.join(self.root, "feature one", "app"))
        dev = self.plant("dev", os.path.join(self.root, "feature one", "app"), script="next", aged=True)
        res = self.sweep()
        self.assertNotIn(dev.pid, self.kinds(res))
        self.assertTrue(any(str(dev.pid) in u for u in res["not_sure"]), res["not_sure"])

    def test_an_app_bundle_counts_only_as_the_program_itself(self):
        app = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome --headless"
        for args in (f"open -W {app}", f"/usr/bin/open -W {app}", f"/usr/bin/env FOO=1 {app}"):
            self.assertFalse(J.dev_tool(args), args)
        self.assertTrue(J.dev_tool(app))

    def test_each_action_is_rechecked_right_before_it(self):
        self.config(enabled=True)
        dev = self.plant("dev", os.path.join(self.live, "app"), script="next", aged=True)
        real, calls = J.machine_plan, []

        def plan_then_a_session_starts(cfg, table=None):
            out = real(cfg, table)
            if not calls:
                self.claude(os.path.join(self.live, "app"))
            calls.append(1)
            return out
        with mock.patch.object(J, "machine_plan", plan_then_a_session_starts):
            res = self.sweep("--apply")
        a = next(a for a in res["actions"] if a["target"] == dev.pid)
        self.assertEqual(a["kind"], "stop-idle")
        self.assertFalse(a["done"])
        self.assertIn("changed", a.get("skipped", ""))
        time.sleep(0.5)
        self.assertIsNone(dev.poll())


class Button(unittest.TestCase):
    def layers(self, on):
        return [("kit", "", bosskit.DEFAULTS), ("user", "u", {"machine_sweep": {"enabled": on}})]

    def test_cleanup_prompt_gains_the_step_only_when_on(self):
        off = next(b["prompt"] for b in bosskit.pane_buttons(self.layers(False)) if b["label"] == "Cleanup")
        on = next(b["prompt"] for b in bosskit.pane_buttons(self.layers(True)) if b["label"] == "Cleanup")
        self.assertNotIn("boss-janitor machine", off)
        self.assertIn("boss-janitor machine --apply", on)
        self.assertTrue(on.startswith(off))

    def test_onboarding_asks_it_default_no(self):
        q = next(q for q in bosskit.form()["questions"] if q["id"] == "machine_sweep")
        self.assertEqual(q["key"], "machine_sweep.enabled")
        self.assertEqual(q["options"][0]["value"], False)
        self.assertIs(bosskit.DEFAULTS["machine_sweep"]["enabled"], False)


if __name__ == "__main__":
    unittest.main()

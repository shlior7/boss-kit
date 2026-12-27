"""The coderplex host plugin: sessions as workers, messages as the envelope channel, against a fake `coderplex-ctl`."""
import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
KIT = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
sys.path[:0] = [os.path.join(KIT, "bin"), os.path.join(KIT, "tests")]
import bosshost  # noqa: E402
import bosskit  # noqa: E402
from kit_testing import fake_cli  # noqa: E402


class Coderplex(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.env = mock.patch.dict(os.environ, {"BOSS_HOME": os.path.join(self.tmp, "boss"), "BOSS_HOST_PATH": ""})
        self.env.start()
        self.calls = os.path.join(self.tmp, "calls")

    def tearDown(self):
        self.env.stop()

    def ctl(self, cases, fails=()):
        stubs = fake_cli(self.tmp, "coderplex-ctl", cases, fails)
        p = mock.patch.dict(os.environ, {"PATH": f"{stubs}:/usr/bin:/bin"})
        p.start()
        self.addCleanup(p.stop)
        h = bosshost.get({}, "coderplex")
        type(h).workspace = None  # the per-process environment cache starts empty in each test
        self.addCleanup(setattr, type(h), "workspace", None)
        return h

    def logged(self):
        return open(self.calls).read().splitlines() if os.path.exists(self.calls) else []

    def test_sessions_are_workers(self):
        show = lambda sid, phase, mode="claude": json.dumps({"sessions": [{"id": sid, "title": f"t-{sid}", "branch": f"b-{sid}", "agentMode": mode,
                                                                            "agentPhase": phase, "worktree": f"/wt/{sid}", "section": "UI" if sid == "aaaa1111" else None}]})
        h = self.ctl({"sessions ls": json.dumps({"sessions": [{"id": "aaaa1111", "branch": "b-aaaa1111"}, {"id": "bbbb2222"}, {"id": "cccc3333"}, {"id": "dddd4444"}]}),
                      "sessions show aaaa1111": show("aaaa1111", "working"), "sessions show bbbb2222": show("bbbb2222", "permission"),
                      "sessions show cccc3333": show("cccc3333", None, "shell"), "sessions show dddd4444": show("dddd4444", "review")})
        ws = {w["id"]: w for w in h.workers(["aaaa1111", "bbbb2222", "cccc3333", "dddd4444"])}
        self.assertEqual([w["id"] for w in h.workers(["aaaa1111"])], ["aaaa1111"])  # only the dispatched ones are read in full
        self.assertEqual(h.by_branch("b-aaaa1111"), {"id": "aaaa1111", "worktree": "/wt/aaaa1111"})
        h.send("aaaa1111", "hi there")
        state = lambda sid: ws[sid]["terminals"][0]["agent"]["state"]
        self.assertEqual((state("aaaa1111"), state("bbbb2222"), state("dddd4444")), ("working", "blocked", "idle"))  # review: its turn ended
        self.assertEqual((ws["aaaa1111"]["tags"], ws["aaaa1111"]["worktree"]), (["UI"], "/wt/aaaa1111"))
        self.assertEqual(ws["cccc3333"]["terminals"], [])  # a shell session has no agent
        self.assertIn("coderplex-ctl sessions send aaaa1111 --file -", self.logged())
        self.assertNotIn("--ttl", h.archive_cmd("aaaa1111"))
        self.assertIsNone(h.screen("aaaa1111", "agent-1"))

    HELD = json.dumps({"messages": [
        {"messageId": "m1", "status": "delivered", "to": {"session": "aaaa1111", "paneKey": "agent-1:claude"}},
        {"messageId": "m2", "status": "queued", "waitReason": "paused", "body": {"file": "/m/m2.md"}, "to": {"session": "aaaa1111", "paneKey": "agent-1:claude"}},
        {"messageId": "m3", "status": "queued", "waitReason": "paused", "body": {"file": "/m/m3.md"}, "to": {"session": "aaaa1111", "paneKey": "agent-2:claude"}},
        {"messageId": "m4", "status": "queued", "waitReason": "busy", "body": {"file": "/m/m4.md"}, "to": {"session": "aaaa1111", "paneKey": "agent-1:claude"}}]})

    def said(self, h):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            h.send("aaaa1111", "hi")
        return err.getvalue()

    def test_a_paused_inbox_is_reported_as_not_read(self):
        said = self.said(self.ctl({"sessions messages": self.HELD}))
        self.assertIn("NOT READ YET", said)
        self.assertIn("1 message(s)", said)  # not another tab's, nor one that only waits for its turn

    def test_past_a_hold_only_with_the_users_ok(self):
        h = self.ctl({"sessions messages": self.HELD})
        h.cfg = {"past_hold": True}
        real, seen = h._on, []

        def on(sid, *argv, text=None):
            if argv[0] != "python3":
                return real(sid, *argv, text=text)
            seen.append(json.loads(argv[-1]))
            return mock.Mock(stdout=json.dumps({"typed": True, "why": "", "user": [{"at": "T", "text": "use opus"}]}), stderr="")
        with mock.patch.object(h, "_on", on):
            said = self.said(h)
        self.assertIn("THE USER WROTE to aaaa1111 at T: use opus", said)
        self.assertNotIn("NOT READ YET", said)
        self.assertEqual(seen[0]["pane"], "agent-1:claude")
        self.assertIn("/m/m2.md", seen[0]["line"])
        self.assertNotIn("/m/m3.md", seen[0]["line"])

    def past_hold(self):
        spec = importlib.util.spec_from_file_location("past_hold", os.path.join(os.path.dirname(HERE), "past_hold.py"))
        ph = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ph)
        return ph

    def test_an_unreadable_message_list_is_not_a_delivery(self):
        for h in (self.ctl({"sessions messages": "not json"}), self.ctl({}, fails=("sessions messages",))):
            self.assertIn("NOT READ YET", self.said(h))
        self.assertEqual(len([c for c in self.logged() if "sessions send" in c]), 2)  # once each: never sent again

    def test_typed_only_when_tmux_confirms_it(self):
        ph, ok = self.past_hold(), lambda out="", rc=0: mock.Mock(stdout=out, stderr="gone" if rc else "", returncode=rc)
        a = {"sid": "aaaa1111", "pane": "agent-1:claude", "line": "From the boss, x"}
        for calls, typed in (([ok("❯ "), ok(), ok(), ok("❯ ")], True), ([ok("❯ "), ok(), ok(), ok(rc=1)], False),
                             ([ok("❯ "), ok(rc=1), ok(), ok("❯ ")], False), ([ok("❯ "), ok(), ok(), ok("❯ From the boss, x")], False),
                             ([ok("❯ my draft")], False), ([ok(rc=1)], False)):
            with mock.patch.object(ph, "tmux", side_effect=calls), mock.patch.object(ph.time, "sleep"):
                out = ph.main(a)
            self.assertEqual((out["typed"], bool(out["why"])), (typed, not typed))

    def test_the_users_words_stay_whole_and_in_order(self):
        ph = self.past_hold()
        say = lambda t, text, **k: {"type": "user", "timestamp": f"2026-01-02T00:00:0{t}Z", "message": {"content": text}, **k}
        put = lambda t, text: {"type": "queue-operation", "operation": "enqueue", "timestamp": f"2026-01-02T00:00:0{t}Z", "content": text}
        long = "x" * 900 + " but not on Friday"
        rows = [put(1, "stop"), say(2, "stop"), say(3, "go on"), say(4, "stop"), say(5, "<b>bold</b> ask"), say(6, long), say(7, "auto", promptSource="system")]
        path = os.path.join(self.tmp, "u.jsonl")
        open(path, "w").write("\n".join(map(json.dumps, rows)))
        self.assertEqual([m["text"] for m in ph.user_words(path, 1767312000)], ["stop", "go on", "stop", "<b>bold</b> ask", long])

    def test_the_input_box_and_the_users_words(self):
        ph = self.past_hold()
        self.assertEqual(ph.in_box("x\n\x1b[38;5;248m❯\xa0\x1b[39m\n"), "")
        self.assertEqual(ph.in_box("❯ \x1b[2ma suggestion\x1b[0m"), "")
        self.assertEqual(ph.in_box("❯\xa0half a dra"), "half a dra")
        self.assertEqual(ph.in_box("Allow?\n ❯ 1. Yes\n   2. No"), "1. Yes")
        self.assertIsNone(ph.in_box("no box here"))
        rows = [{"type": "user", "timestamp": "2026-01-01T00:00:00Z", "message": {"content": "too old"}},
                {"type": "queue-operation", "operation": "enqueue", "timestamp": "2026-01-02T00:00:01Z", "content": "use opus"},
                {"type": "user", "timestamp": "2026-01-02T00:00:02Z", "message": {"content": "use opus"}},
                {"type": "queue-operation", "operation": "enqueue", "timestamp": "2026-01-02T00:00:03Z", "content": "<task-notification>"},
                {"type": "user", "timestamp": "2026-01-02T00:00:04Z", "isMeta": True, "message": {"content": "system"}},
                {"type": "user", "timestamp": "2026-01-02T00:00:05Z", "message": {"content": "[coderplex msg m1 from b57d]"}}]
        path = os.path.join(self.tmp, "t.jsonl")
        open(path, "w").write("\n".join(map(json.dumps, rows)))
        self.assertEqual([m["text"] for m in ph.user_words(path, 1767312000)], ["use opus"])

    def test_an_idle_or_busy_worker_says_nothing(self):
        self.assertEqual(self.said(self.ctl({"sessions messages": json.dumps({"messages": []})})), "")

    def test_a_session_in_the_workspace_is_reached_over_ssh(self):
        h = self.ctl({"sessions ls": json.dumps({"sessions": [{"id": "aaaa1111", "target": "remote"}, {"id": "bbbb2222", "target": "local"}]})})
        fake_cli(self.tmp, "coder", {})
        h.cfg = {"ssh": "coder ssh ws --"}
        h.send("aaaa1111", "it's $HOME; hi")
        h.send("bbbb2222", "hi")
        log = self.logged()
        self.assertIn("coder ssh ws -- bash -lc 'coderplex-ctl sessions send aaaa1111 --file -'", log)
        self.assertIn("coderplex-ctl sessions send bbbb2222 --file -", log)
        self.assertFalse([c for c in log if "$HOME" in c])  # the text goes to stdin, never through a shell

    def test_a_failed_send_raises(self):
        h = self.ctl({}, fails=("sessions send",))
        with self.assertRaises(bosshost.Unsupported):
            h.send("aaaa1111", "hi")

    def test_create_goes_to_the_local_target_and_files_the_folder(self):
        h = self.ctl({"sessions create": json.dumps({"created": {"id": "f00d0001"}})})
        self.assertEqual(h.create("acme/boss-kit", "probe", "do it", model="haiku", name="probe", folder="Ops"), "f00d0001")
        self.assertIn("coderplex-ctl sessions create --target local --repo boss-kit --branch probe --agent claude --prompt do it --json "
                      "--model haiku --name probe", self.logged())
        self.assertIn("coderplex-ctl sessions move f00d0001 --section Ops", self.logged())

    def test_messages_and_the_dispatch_time(self):
        body = os.path.join(self.tmp, "m3.md")
        open(body, "w").write("BOSS_WORKER_DONE\ntask: fix-1\nsummary: ok")
        h = self.ctl({"sessions messages b0550000 --json": json.dumps({"messages": [
            {"messageId": "m0", "from": {"session": "b0550000"}, "to": {"session": "aaaa1111"}, "createdAt": 5_000_000},
            {"messageId": "m1", "from": {"session": "aaaa1111"}, "to": {"session": "ffff0000"}, "body": {"text": "not to me"}},
            {"messageId": "m2", "from": {"session": "cccc2222"}, "to": {"session": "b0550000"}, "body": {"text": "another worker"}},
            {"messageId": "m3", "from": {"session": "aaaa1111"}, "to": {"session": "b0550000"}, "body": {"file": body}, "createdAt": 9_000_000}]}),
            "sessions show aaaa1111": json.dumps({"sessions": [{"id": "aaaa1111", "createdAt": "1970-01-01T00:00:02Z"}]})})
        self.assertEqual(h.messages("b0550000", "aaaa1111"), [("m3", "BOSS_WORKER_DONE\ntask: fix-1\nsummary: ok", 9000)])
        self.assertEqual(h.dispatched_at("b0550000", "aaaa1111"), 5000)  # the boss's last message, not the session's creation

    def test_a_failed_read_is_not_a_gone_session(self):
        ls = lambda *ids: json.dumps({"sessions": [{"id": i} for i in ids]})
        self.assertIsNone(self.ctl({"sessions ls": ls("aaaa1111")}).worker("aaaa1111"))  # show failed, the list still has it
        self.assertEqual(self.ctl({"sessions ls": ls("bbbb2222")}).worker("aaaa1111"), {})  # show failed, the list confirms it is gone
        self.assertIsNone(self.ctl({}).worker("aaaa1111"))  # neither answered
        self.assertEqual(self.ctl({"sessions show": json.dumps({"sessions": []})}).worker("aaaa1111"), {})  # show answered: none

    def test_a_failed_move_fails_create_and_names_the_session(self):
        h = self.ctl({"sessions create": json.dumps({"created": {"id": "f00d0001"}})}, fails=("sessions move", "sessions rename"))
        with self.assertRaises(bosshost.Unsupported) as e:
            h.create("acme/widgets", "probe", "do it", folder="Ops")
        self.assertIn("sessions move failed: error: sessions move failed", str(e.exception))
        self.assertIn("session f00d0001 was created; file it with: boss-host move f00d0001 Ops", str(e.exception))
        with self.assertRaises(bosshost.Unsupported):
            h.rename("f00d0001", "probe")


    WORKSPACE = json.dumps({"environment": {"kind": "workspace"}, "targets": [{"name": "workspace", "ok": True}]})
    LAPTOP = json.dumps({"environment": {"kind": "laptop"}, "targets": [{"name": "local", "ok": True}]})

    def create_argv(self, status, cfg=None):
        h = self.ctl({"status": status, "sessions create": json.dumps({"created": {"id": "f00d0002"}})})
        if cfg:
            h.cfg.update(cfg)
        h.create("acme/boss-kit", "probe", "do it")
        h.create("acme/boss-kit", "probe2", "again")
        calls = self.logged()
        self.assertEqual(len([c for c in calls if c == "coderplex-ctl status --json"]), 1)  # cached per process
        return [c for c in calls if c.startswith("coderplex-ctl sessions create")]

    def test_create_in_a_workspace_omits_target(self):
        for argv in self.create_argv(self.WORKSPACE, {"target": "workspace"}):
            self.assertNotIn("--target", argv)
            self.assertIn("--repo boss-kit --branch probe", argv)

    def test_create_on_a_laptop_passes_the_target(self):
        self.assertTrue(all(" --target local " in a for a in self.create_argv(self.LAPTOP)))

    def test_create_on_a_laptop_passes_the_configured_target(self):
        self.assertTrue(all(" --target remote " in a for a in self.create_argv(self.LAPTOP, {"target": "remote"})))

    def test_config_set_persists_a_nested_host_key_and_refuses_key_space_value(self):
        home = os.path.join(self.tmp, "boss")
        os.makedirs(os.path.join(home, "p"))
        json.dump({"repo": "acme/p"}, open(os.path.join(home, "p", "config.json"), "w"))
        wt = os.path.join(self.tmp, "wt")
        os.makedirs(wt)
        with mock.patch.dict(os.environ, {"BOSS_PROJECT": "p", "BOSS_HOST": "coderplex"}):
            bosskit.config_cmd(["set", "--level", "project", "hosts.coderplex.target=workspace", "--apply"])
            layers = bosskit.load(make=False, resolve_host=False).layers
            self.assertEqual(bosskit.sources(layers)["hosts.coderplex.target"], ("workspace", "project"))
            self.assertIn("hosts.coderplex.target", bosskit.config_cmd(["show"]))
            for bad in (["hosts.coderplex.target", "local"], []):  # was dropped silently: printed the config, set nothing
                with self.assertRaises(SystemExit):
                    bosskit.config_cmd(["set", "--level", "project", *bad, "--apply"])
            self.assertEqual(bosskit.sources(bosskit.load(make=False, resolve_host=False).layers)["hosts.coderplex.target"][0], "workspace")

if __name__ == "__main__":
    unittest.main()

"""The coderplex mailbox: a worker in the Coder workspace writes to a boss on the laptop. `ssh` is a local shell here."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "bin"))
import bosshost  # noqa: E402

loader = SourceFileLoader("boss_host_cli", os.path.join(ROOT, "bin", "boss-host"))
cli = module_from_spec(spec_from_loader(loader.name, loader))
loader.exec_module(cli)


class Mailbox(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        env = {"HOME": self.home, "CODERPLEX_SESSION_ID": "b0550001"}
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        self.host = self.make({"ssh": "sh -c", "target": "remote"})

    def make(self, cfg, workspace=False):
        h = bosshost.get({"host": "coderplex", "hosts": {"coderplex": cfg}})
        h.in_workspace = lambda: workspace
        h._ls = lambda: [{"id": "fa400001", "target": "remote"}, {"id": "0ea40001", "target": "local"}]
        h._messages = lambda boss: []
        return h

    def reply(self, text, sid="fa400001", old=True):
        """Do what the note tells the worker to do, as the worker's shell would."""
        cmd = self.host._reply_note().split("within a minute:\n")[1].replace("<your message>", text)
        subprocess.run(["bash", "-c", cmd], check=True, env={**os.environ, "CODERPLEX_SESSION_ID": sid})
        if old:
            box = os.path.join(self.home, ".boss/outbox/b0550001")
            for n in os.listdir(box):
                if n.endswith(".md"):
                    os.utime(os.path.join(box, n), (time.time() - 5,) * 2)

    def test_a_reply_wakes_the_boss_once(self):
        self.reply("It's `$HOME` and \"quotes\"\n\nשלום")
        out = []
        self.assertEqual(0, cli.listen(self.host, out=out.append))
        self.assertIn("MESSAGE FROM fa400001", out[0])
        self.assertIn("It's `$HOME` and \"quotes\"\n\nשלום", out[0])
        self.assertEqual([], self.host.mail())

    def test_a_file_still_being_written_waits(self):
        self.reply("half", old=False)
        self.assertEqual([], self.host.mail())

    def test_watch_sees_read_and_unread_mail_of_its_worker_only(self):
        self.reply("BOSS_WORKER_DONE\ntask: t1\nsummary: ok")
        self.reply("other", sid="0ther001")
        self.host.mail_read([m[0] for m in self.host.mail()])
        self.assertEqual(["BOSS_WORKER_DONE\ntask: t1\nsummary: ok\n"], [m[1] for m in self.host.messages("b0550001", "fa400001")])

    def test_unreadable_mail_is_retried_then_reported(self):
        self.host.cfg["ssh"] = "false"
        out, waits = [], []
        self.assertIsNone(self.host.mail())
        self.assertEqual(1, cli.listen(self.host, out=out.append, pause=waits.append))
        self.assertEqual((29, True), (len(waits), out[0].startswith("MAILBOX UNREADABLE")))

    def test_only_a_far_worker_is_told_the_way_back(self):
        sent = []
        ok = subprocess.CompletedProcess([], 0, json.dumps({"messages": []}), "")
        self.host._on = lambda sid, *a, text=None: sent.append(text) or ok
        self.host.send("fa400001", "hi")
        self.host.send("0ea40001", "hi")
        self.assertRegex(sent[0], r"^hi\n\n---\n[\s\S]*outbox/b0550001/")
        self.assertEqual("hi", sent[2])

    def test_no_mailbox_where_messages_arrive_by_themselves(self):
        for h in (self.make({}), self.make({"ssh": "sh -c"}, workspace=True)):
            self.assertRaises(bosshost.Unsupported, h.mail)
            self.assertEqual([], h.messages("b0550001", "fa400001"))


if __name__ == "__main__":
    unittest.main()

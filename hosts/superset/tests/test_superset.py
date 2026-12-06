"""The superset host plugin: the commands boss-kit has always run, against a fake `superset` on PATH."""
import json
import os
import re
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
KIT = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
sys.path[:0] = [os.path.join(KIT, "bin"), os.path.join(KIT, "tests")]
import bosshost  # noqa: E402
from kit_testing import fake_cli  # noqa: E402


class Superset(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.env = mock.patch.dict(os.environ, {"BOSS_HOME": os.path.join(self.tmp, "boss"), "BOSS_HOST_PATH": ""})
        self.env.start()
        os.environ.pop("BOSS_HOST", None)
        self.calls = os.path.join(self.tmp, "calls")

    def tearDown(self):
        self.env.stop()

    def host(self, cfg, cases):
        stubs = fake_cli(self.tmp, "superset", cases)
        self.path = mock.patch.dict(os.environ, {"PATH": f"{stubs}:/usr/bin:/bin"})
        self.path.start()
        self.addCleanup(self.path.stop)
        return bosshost.get(cfg, "superset")

    def logged(self):
        return open(self.calls).read().splitlines() if os.path.exists(self.calls) else []

    def test_runs_the_same_commands_as_before(self):
        h = self.host({"superset_host": "h1"}, {  # the older top-level key still names the host
            "snapshot --host h1": json.dumps({"workspaces": [{"id": "w1", "name": "cart", "branch": "fix/a", "terminals": [{"id": "t1", "agent": {"state": "idle"}}]}]}),
            "workspaces list --host": json.dumps([{"id": "w1", "tags": "UI, Infra", "worktreePath": "/wt/w1"}]),
            "workspaces list --local": json.dumps([{"id": "w1", "branch": "fix/a", "worktreePath": "/wt/w1"}])})
        ws = h.workers()
        self.assertEqual((ws[0]["tags"], ws[0]["worktree"], ws[0]["terminals"][0]["agent"]["state"]), (["UI", "Infra"], "/wt/w1", "idle"))
        self.assertEqual(h.by_branch("fix/a"), {"id": "w1", "worktree": "/wt/w1"})
        h.send("w1", "hello", "t1")
        h.rename("w1", "BOSS")
        self.assertIn("superset terminals send --workspace w1 --terminal t1 --local --keys ctrl+u", self.logged())
        self.assertIn("superset terminals send --workspace w1 --terminal t1 --local --text hello", self.logged())
        self.assertIn("superset workspaces update w1 --host h1 --name BOSS", self.logged())
        self.assertEqual(h.archive_cmd("w1"), "superset workspaces archive w1 --local")
        self.assertEqual(bosshost.get({"hosts": {"superset": {"host_id": "h2"}}}, "superset").host_id(), "h2")

    def test_agent_runs_agents_create_in_the_workspace_and_returns_the_session_id(self):
        h = self.host({"host_id": "h1"}, {"agents create": json.dumps({"sessionId": "term-1"})})
        self.assertEqual(h.agent("w1", "review it", "opus"), "term-1")
        self.assertEqual(self.logged(), ["superset agents create --workspace w1 --agent claude --prompt review it --json --model opus"])
        h = self.host({"host_id": "h1"}, {"agents create": "{}"})
        with self.assertRaises(bosshost.Unsupported):
            h.agent("w1", "review it")

    def test_worktree_comes_from_the_workspaces_list_not_the_snapshot(self):
        h = self.host({"host_id": "h1"}, {
            "snapshot": json.dumps({"workspaces": [{"id": "w1", "name": "cart", "terminals": []}]}),  # no worktree path in it
            "workspaces list --local": json.dumps([{"id": "w1", "worktreePath": "/wt/w1"},
                                                   {"id": "w2", "worktreePath": "/wt/w2", "archivedAt": "2026-01-02"}])})
        self.assertNotIn("worktree", h.worker("w1"))
        self.assertEqual((h.worktree("w1"), h.worktree("w2"), h.worktree("w9")), ("/wt/w1", "", ""))  # archived: its folder is gone
        got = []
        h.sh = lambda *a, timeout=40: got.append(timeout) or ""  # a host that does not answer
        self.assertEqual((h.worktree("w1", timeout=3), got), ("", [3]))  # the prompt hook's lookup is capped

    def test_host_defaults_to_the_first_host(self):
        self.assertEqual(self.host({}, {"hosts list": json.dumps([{"id": "first"}, {"id": "second"}])}).host_id(), "first")

    def test_create_finds_the_project_by_repo(self):
        h = self.host({}, {"projects list": json.dumps([{"id": "p-other", "repo": "https://github.com/acme/other"},
                                                        {"id": "p-w", "repo": "https://github.com/acme/widgets.git"}]),
                           "workspaces create": json.dumps({"id": "ws-new"})})
        self.assertEqual(h.create("acme/widgets", "fix/a", "do it", model="opus", folder="UI"), "ws-new")
        self.assertIn("superset workspaces create --local --project p-w --branch fix/a --name fix/a --agent claude --prompt do it --json "
                      "--model opus --tag UI", self.logged())

    def test_dead_panes_and_terminal_prefixes(self):
        Host = bosshost.load(bosshost.plugins()["superset"])
        self.assertEqual(Host.dead_panes([("pane-a", "t-live"), ("pane-b", "t-dead"), ("pane-c", None)], {"t-live"}), ["pane-b"])
        self.assertEqual(Host.resolve("0a41", ["0a419636-x", "0a419636-x", "ffff"]), "0a419636-x")

    def test_the_envelope_alias_and_page_links_are_this_hosts(self):
        h = bosshost.get({}, "superset")
        self.assertEqual(h.envelope_prefixes(), ["BOSS", "SUPERSET"])
        self.assertEqual([l for l, _ in h.proof_links()], ["page"])


    def test_config_host_id_beats_the_env_and_the_watcher_gets_what_the_adapter_resolved(self):
        os.environ["BOSS_HOST"] = "env-host"
        h = self.host({"hosts": {"superset": {"host_id": "cfg-host"}}}, {})
        self.assertEqual(h.host_id(), "cfg-host")
        self.assertEqual(h.watch_env(), {"BOSS_HOST": "cfg-host", "BOSS_HOST_CLI": os.path.join(self.tmp, "stubs", "superset")})
        self.assertEqual(bosshost.get({}, "superset").host_id(), "env-host")  # no host_id: the env, as before

    def test_a_repo_match_beats_a_project_name_match(self):
        h = self.host({}, {"projects list": json.dumps([{"id": "p-fork", "name": "widgets", "repo": "https://github.com/jane/widgets"},
                                                        {"id": "p-w", "name": "acme-widgets", "repo": "git@github.com:acme/widgets.git"},
                                                        {"id": "p-scp", "name": "gadgets", "repo": "git@example.com:other.git"},
                                                        {"id": "p-bare", "name": "gizmos", "repo": None}]),
                           "workspaces create": json.dumps({"id": "ws-new"})})
        h.create("acme/widgets", "fix/a", "do it")
        h.create("acme/gizmos", "fix/b", "do it")  # a project without a repo still matches by name
        made = [c for c in self.logged() if "workspaces create" in c]
        self.assertIn("--project p-w ", made[0])
        self.assertIn("--project p-bare ", made[1])
        with self.assertRaises(bosshost.Unsupported):
            h.create("acme/fork-of-nothing", "fix/c", "do it")
        with self.assertRaises(bosshost.Unsupported):  # a repo that names something else never falls back to the name
            h.create("acme/gadgets", "fix/d", "do it")
        slug = h.slug
        self.assertEqual([slug("https://github.com/acme/widgets.git/"), slug("git@github.com:acme/widgets.git"),
                          slug("ssh://git@github.com/acme/widgets"), slug("acme/widgets"), slug("git@example.com:other.git"), slug("")],
                         ["acme/widgets"] * 4 + ["", ""])

    # `pages list --json` and `workspaces list --local --json` as the CLI prints them (fields trimmed, values made up).
    SPACES = json.dumps([
        {"id": "w1", "projectId": "p-widgets", "branch": "fix/a"},
        {"id": "w0", "projectId": "p-widgets", "branch": "fix/a", "archivedAt": "2026-01-01T00:00:00.000Z"},  # an earlier dispatch
        {"id": "x1", "projectId": "p-gadgets", "branch": "fix/a"},  # another repo, same branch name
        {"id": "m1", "projectId": "p-widgets", "branch": "main"}])

    @staticmethod
    def listed(*pages):
        return json.dumps({"items": [{"id": f"pg-{n}", "slug": slug, "title": title, "url": f"https://pages.example.com/page/{slug}",
                                      "createdAt": at, "publishedAt": at, "updatedAt": at, "archivedAt": None}
                                     for n, (slug, title, at) in enumerate(pages)], "nextCursor": None})

    def test_pages_lists_its_workspace_and_the_same_projects_branch_never_another_repo(self):
        h = self.host({}, {"workspaces list --local": self.SPACES,
                           "pages list --workspace w1 ": self.listed(("after", "after run", "2026-01-02T10:00:00.000Z")),
                           "pages list --workspace w0 ": self.listed(("before", "before run", "2026-01-01T10:00:00Z"),
                                                                    ("after", "dup", "2026-01-02T10:00:00Z")),
                           "pages list --workspace x1 ": self.listed(("other", "other repo", "2026-01-03T10:00:00Z"))})
        got = h.pages("w1", "fix/a", "main")
        self.assertEqual([(p["title"], p["at"]) for p in got], [("after run", 1767348000), ("before run", 1767261600)])
        self.assertEqual(got[0]["url"], "https://pages.example.com/page/after")
        self.assertFalse(any("x1" in c for c in self.logged()))
        h.pages("w1", "fix/a", "main")
        self.assertEqual(sum("workspaces list" in c for c in self.logged()), 1)  # one workspace list per process
        bare = self.host({}, {"pages list --workspace w9 ": json.dumps(json.loads(self.listed(("x", "bare list", "2026-01-02T10:00:00Z")))["items"])})
        self.assertEqual([p["title"] for p in bare.pages("w9")], ["bare list"])  # the CLI prints a bare list without --limit
        self.assertIn("superset pages list --workspace w1 --limit 20 --json", self.logged())

    def test_pages_on_the_base_branch_lists_only_its_own_workspace(self):
        h = self.host({}, {"workspaces list --local": self.SPACES,
                           "pages list --workspace m1 ": self.listed(("own", "own", "2026-01-02T10:00:00Z")),
                           "pages list --workspace w1 ": self.listed(("feature", "a feature's page", "2026-01-02T10:00:00Z"))})
        for base in ("main", "develop"):
            self.assertEqual([p["title"] for p in h.pages("m1", "main", base)], ["own"])
        self.assertEqual([p["title"] for p in h.pages("w1", "fix/a", "fix/a")], ["a feature's page"])  # a branch that is the base
        self.assertEqual(self.logged(), ["superset pages list --workspace m1 --limit 20 --json"] * 2
                         + ["superset pages list --workspace w1 --limit 20 --json"])

    def test_page_proof_links_match_both_page_domains(self):
        rxs = [re.compile(p) for label, p in bosshost.get({}, "superset").proof_links() if label == "page"]
        hit = lambda url: any(rx.search(url) for rx in rxs)
        self.assertTrue(hit("https://app.paradev.com/page/retry-timings-ab12cd"))  # what `pages publish` prints now
        self.assertTrue(hit("https://app.superset.sh/page/retry-timings"))  # older links in PRs and ledgers
        self.assertFalse(any(hit(u) for u in ("https://app.paradev.com/settings", "https://example.com/app.paradev.com/page/x",
                                              "https://app.paradev.com.evil.example/page/x")))

    def test_pages_is_none_when_the_cli_fails_or_is_too_slow(self):
        stubs = fake_cli(self.tmp, "superset", {"workspaces list --local": self.SPACES}, fails=("pages list",))
        with mock.patch.dict(os.environ, {"PATH": f"{stubs}:/usr/bin:/bin"}):
            self.assertIsNone(bosshost.get({}, "superset").pages("w1", "fix/a", "main"))
        slow = os.path.join(self.tmp, "slow")
        os.makedirs(slow)
        open(os.path.join(slow, "superset"), "w").write("#!/bin/sh\nexec sleep 5\n")
        os.chmod(os.path.join(slow, "superset"), 0o755)
        with mock.patch.dict(os.environ, {"PATH": f"{slow}:/usr/bin:/bin"}):
            start = time.time()
            self.assertIsNone(bosshost.get({}, "superset").pages("w1", "fix/a", "main", timeout=1))
            self.assertLess(time.time() - start, 3)


if __name__ == "__main__":
    unittest.main()

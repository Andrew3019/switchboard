"""Tasks: one per pull request, left only by a close, and kept when the store is rebuilt."""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from switchboard import store, tasks

PR = {"number": 7, "title": "Export reports", "url": "https://github.com/o/r/pull/7",
      "headRefName": "export", "reviewDecision": "", "isDraft": False,
      "createdAt": "2030-01-01T00:00:00Z", "statusCheckRollup": [],
      "isCrossRepository": False}


class TaskTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.db = store.connect(path=self.repo / "state.db")
        self.addCleanup(self.db.close)
        self.gh = {}
        patches = (mock.patch.object(tasks, "_gh", self.fake_gh),
                   mock.patch.object(tasks, "_git", lambda *a: None),
                   mock.patch.object(store, "main_checkout", lambda repo: self.repo))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def fake_gh(self, args, cwd):
        if self.gh is None:
            return None, "could not reach github.com"
        if args[:2] == ["pr", "view"]:
            return self.gh.get(args[2]), None if args[2] in self.gh else "no such PR"
        head = args[args.index("--head") + 1] if "--head" in args else None
        return [p for p in self.gh.values() if head in (None, p["headRefName"])
                and ("all" in args or p.get("state", "OPEN") == "OPEN")], None

    def agent(self, name, task=None, **kw):
        task = task or tasks.create(self.db, title=name, by="human")
        store.create_agent(self.db, name=name, role="worker", task_id=task, pane_id="p1", **kw)
        store.log_event(self.db, kind="delegate", agent=name, task_id=task)
        tasks.joined(self.db, name)
        return task

    def close(self, name):
        store.set_state(self.db, name, "done")
        store.update_agent(self.db, name, pane_id=None)

    def test_github_must_answer_after_the_close_not_after_the_report(self):
        tid = self.agent("a")
        with mock.patch.object(store, "now", lambda: 2_000_000_000):
            store.set_state(self.db, "a", "done")
            tasks.sync(self.db, self.repo)
        with mock.patch.object(store, "now", lambda: 2_000_000_100):
            store.update_agent(self.db, "a", pane_id=None)
            store.log_event(self.db, kind="cleanup", agent="a")
        self.assertFalse(self.task(tid)["finished"])
        with mock.patch.object(store, "now", lambda: 2_000_000_200):
            tasks.sync(self.db, self.repo)
        self.assertTrue(self.task(tid)["finished"])

    def test_a_slow_sync_does_not_undo_a_newer_answer_or_a_close(self):
        tid = self.agent("a")
        self.gh = {PR["url"]: {**PR, "state": "OPEN"}}
        tasks.link(self.db, PR["url"], me="a", cwd=self.repo)
        merged = {**PR, "state": "MERGED", "mergedAt": "2030-01-02T00:00:00Z"}
        later = store.now() + 60
        tasks._saw(self.db, merged, later)
        self.db.execute("UPDATE tasks SET closed_at=?, closed_by='human'", (later,))
        tasks._saw(self.db, PR, later - 30)
        t = self.task(tid)
        self.assertEqual((t["prs"][0]["state"], t["closed_by"]), ("merged", "human"))

    def test_a_dispatcher_keeps_sight_of_its_own_deleted_agents(self):
        tid = self.agent("a", parent="sb")
        self.agent("kid", task=tid, parent="a")
        self.agent("other", task=tid, parent="sb2")
        for name in ("a", "kid"):
            store.drop_agent(self.db, name)
        self.assertEqual(tasks.outside(self.task(tid)["agents"], {"sb"}), {"other"})

    def task(self, tid):
        return next(t for t in tasks.load(self.db) if t["id"] == tid)

    def test_a_pull_request_belongs_to_one_task_until_a_person_moves_it(self):
        first, second = self.agent("a"), self.agent("b")
        self.gh = {PR["url"]: {**PR, "state": "OPEN"}}
        tasks.link(self.db, PR["url"], me="a", cwd=self.repo)
        with self.assertRaisesRegex(ValueError, f"already belongs to task {first}"):
            tasks.link(self.db, PR["url"], me="b", cwd=self.repo)
        with self.assertRaisesRegex(ValueError, "only a person or a dispatcher"):
            tasks.move(self.db, PR["url"], second, me="b")
        tasks.move(self.db, PR["url"], second, me="human")
        self.assertEqual([len(self.task(t)["prs"]) for t in (first, second)], [0, 1])

    def test_only_a_close_finishes_a_task_and_only_once_github_has_answered(self):
        tid = self.agent("a")
        store.set_state(self.db, "a", "done")
        tasks.sync(self.db, self.repo)
        self.assertFalse(self.task(tid)["finished"], "a report is not a close")
        store.set_state(self.db, "a", "failed")
        tasks.sync(self.db, self.repo)
        self.assertFalse(self.task(tid)["finished"], "a crash is not a close")

        self.close("a")
        self.db.execute("DELETE FROM meta WHERE key=?", (tasks.OK_AT,))
        self.db.commit()
        self.gh = None
        tasks.sync(self.db, self.repo)
        self.assertEqual((self.task(tid)["finished"], self.task(tid)["unchecked"]),
                         (False, True))
        self.gh = {PR["url"]: {**PR, "state": "OPEN"}}
        tasks.link(self.db, PR["url"], me="human", cwd=self.repo, task=tid)
        tasks.sync(self.db, self.repo)
        self.assertFalse(self.task(tid)["finished"], "its pull request is open")
        self.gh[PR["url"]].update(state="MERGED", mergedAt="2030-01-02T00:00:00Z")
        tasks.sync(self.db, self.repo)
        self.assertTrue(self.task(tid)["finished"])

    def test_a_rebuild_keeps_tasks_their_links_and_who_worked_in_them(self):
        tid = self.agent("a", branch="export")
        self.gh = {PR["url"]: {**PR, "state": "OPEN"}}
        tasks.link(self.db, PR["url"], me="a", cwd=self.repo)
        note = self.repo / "note.md"
        note.write_text("hi")
        tasks.link(self.db, str(note), me="a", cwd=self.repo)
        store._reset(self.db, force=True)
        t = self.task(tid)
        self.assertIsNone(store.get_agent(self.db, "a"))
        self.assertEqual((t["title"], [m["name"] for m in t["agents"]],
                          [p["url"] for p in t["prs"]], [x["target"] for x in t["links"]]),
                         ("a", ["a"], [PR["url"]], [str(note.resolve())]))

    def test_a_branch_match_needs_one_task_and_leaves_an_ignored_or_forked_one_alone(self):
        tid = self.agent("a", branch="export")
        self.gh = {u: {**PR, "url": u, "number": n, **extra} for n, (u, extra) in enumerate((
            ("https://github.com/o/r/pull/1", {}),
            ("https://github.com/o/r/pull/2", {"isCrossRepository": True}),
            ("https://github.com/o/r/pull/3", {}),
            ("https://github.com/o/r/pull/4", {"headRefName": "shared"})), 1)}
        self.agent("b", branch="shared")
        self.agent("c", branch="shared")
        tasks.ignore(self.db, "https://github.com/o/r/pull/3", me="human")
        out = tasks.sync(self.db, self.repo)
        self.assertEqual([p["number"] for p in self.task(tid)["prs"]], [1])
        self.assertEqual(sorted(p["number"] for p in out["no_task"]), [2, 4])


if __name__ == "__main__":
    unittest.main()

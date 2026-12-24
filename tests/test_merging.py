"""`sb` merging an approved commit, and what is closed once GitHub says it merged."""

import unittest
from pathlib import Path
from unittest import mock

from switchboard import merging, pulls, stages, store, tasks, terminals
from test_pulls import NEW, OLD, URL, PullCase

MERGED = {"state": "MERGED", "mergedAt": "2020-01-02T00:00:00Z"}
CHECK = {"name": "tests", "status": "COMPLETED", "conclusion": "SUCCESS"}
RUNNING = {"name": "tests", "status": "IN_PROGRESS", "conclusion": ""}


class MergeTest(PullCase):
    def setUp(self):
        super().setUp()
        self.merged, self.shells, self.git = [], [], {}
        for p in (mock.patch.object(merging, "_merge", self.merge),
                  mock.patch.object(merging, "method", lambda *a: ("merge", None)),
                  mock.patch.object(terminals, "closing",
                                    lambda *a: {"close": self.shells, "keep": [], "other": []}),
                  mock.patch.object(tasks, "_git", self.run_git),
                  mock.patch.object(self.b, "_primary_checkout", lambda: str(self.repo)),
                  mock.patch.object(self.b, "_busy", lambda name: False),
                  mock.patch.object(self.b, "cleanup", self.cleanup)):
            p.start()
            self.addCleanup(p.stop)

    def merge(self, url, head, how, repo):
        self.merged.append(head)
        self.said = MERGED

    def run_git(self, cwd, *args):
        return self.git.get((Path(cwd).name, args[0]), {"status": "", "rev-list": "0\n"}.get(
            args[0]))

    def cleanup(self, names, **kw):
        names = [*(a["name"] for n in names for a in self.b._descendants(n)
                   if a["state"] == "done"), *names]
        for n in names:
            store.set_state(self.db, n, "done")
            store.update_agent(self.db, n, pane_id=None)
        return list(names)

    def helper(self, name, state="done", parent="lead"):
        self.agent(name, parent=parent)
        folder = self.repo / name
        folder.mkdir()
        store.update_agent(self.db, name, branch="one", cwd=str(folder))
        store.set_state(self.db, name, state)

    def look(self, times=1):
        """What the waiting process does between two sleeps."""
        for _ in range(times):
            for url in merging._merging(self.db):
                merging._step(self.b, url, self.__dict__.setdefault("seen", {}))
            for e in merging._unclean(self.db):
                merging._clean(self.b, e)

    def open(self):
        return {m["name"] for m in tasks.members(self.db)[self.tid] if not m["closed"]}

    def task(self):
        return next(t for t in tasks.load(self.db) if t["id"] == self.tid)

    def left(self):
        return next(x["text"] for x in stages.History(self.db).timeline(self.tid)
                    if (x["text"] or "").startswith("Task left open"))

    def said_last(self):
        self.ask("Merge it?", merge=True, last=True)

    def test_it_merges_the_approved_commit_once_the_checks_pass(self):
        self.said = {"statusCheckRollup": [CHECK, RUNNING]}
        pulls.approve(self.b, URL, head=OLD)
        self.assertEqual((self.stage(), self.launched), ("Merging", [["merges"]]))
        self.look(2)
        self.assertEqual((self.stage(), self.merged), ("Merging", []))
        self.said = {"statusCheckRollup": [CHECK, CHECK]}
        self.look()
        self.assertEqual((self.stage(), self.merged), ("Done", [OLD]))
        self.assertFalse(merging.pending(self.db))

    def test_what_stops_a_merge_goes_back_to_the_agent_and_closes_nothing(self):
        for said, why in (
                ({"statusCheckRollup": [{**CHECK, "conclusion": "CANCELLED"}]}, "cancelled: tests"),
                ({"mergeable": "CONFLICTING"}, "conflicts with main"),
                ({"headRefOid": NEW}, "newest commit is now bbbbbbb"),
                ({"state": "CLOSED"}, "closed without merging")):
            with self.subTest(why):
                self.said = {}
                pulls.approve(self.b, URL, head=OLD, close=True)
                self.said = said
                self.look()
                self.assertEqual((self.stage(), self.merged), ("Building", []))
                self.assertIn(why, self.mail("lead")[-1])
                self.assertIsNone(self.task()["closed_at"])

    def test_a_refusal_that_lasts_is_given_back_and_one_that_passes_is_not(self):
        pulls.approve(self.b, URL, head=OLD)
        with mock.patch.object(merging, "_merge", lambda *a: "Base branch was modified"):
            self.look(merging.TRIES - 1)
            self.assertEqual(self.stage(), "Merging")
            self.look()
        self.assertEqual(self.stage(), "Building")
        self.assertIn("Base branch was modified", self.mail("lead")[-1])

    def test_a_merge_taken_back_is_not_made(self):
        self.said = {"statusCheckRollup": [RUNNING]}
        pulls.approve(self.b, URL, head=OLD)
        self.look()
        pulls.take_back(self.b, URL, head=OLD)
        self.said = {}
        self.look()
        self.assertEqual((self.stage(), self.merged), ("Merge ready", []))

    def test_only_finished_helpers_with_nothing_unsaved_close_when_it_starts(self):
        self.helper("reviewer")
        self.helper("dirty")
        self.helper("busy", state="working")
        self.helper("one")                              # the branch was made for this one
        self.git = {("dirty", "status"): " M a.py\n"}
        self.said = {"statusCheckRollup": [RUNNING]}
        pulls.approve(self.b, URL, head=OLD)
        self.look()
        self.assertEqual(self.open(), {"lead", "dirty", "busy", "one"})

    def test_a_helper_above_an_agent_that_must_stay_open_stays_open_too(self):
        self.helper("research")
        self.helper("dirty", parent="research")
        self.helper("reviewer", parent="research")
        self.git = {("dirty", "status"): " M a.py\n"}
        self.said = {"statusCheckRollup": [RUNNING]}
        pulls.approve(self.b, URL, head=OLD)
        self.look()
        self.assertEqual(self.open(), {"lead", "research", "dirty"})

    def test_a_merge_made_on_github_gets_the_same_cleanup(self):
        self.helper("reviewer")
        self.said_last()
        self.said = MERGED
        tasks.sync(self.db, self.repo)
        self.look()
        self.assertEqual((self.open(), self.task()["closed_by"]), (set(), "sb"))
        self.assertEqual(store.open_questions(self.db), [])
        self.assertEqual([x["answer"] for x in stages.History(self.db).timeline(self.tid)
                          if x["answer"]], [])

    def test_a_merge_on_github_after_a_stopped_one_still_closes_the_task(self):
        self.said_last()
        pulls.approve(self.b, URL, head=OLD, close=True)
        self.said = {"mergeable": "CONFLICTING"}
        self.look()
        self.said = MERGED
        tasks.sync(self.db, self.repo)
        self.look()
        self.assertEqual(self.task()["closed_by"], "sb")

    def test_the_task_stays_open_unless_it_was_said_to_be_the_last(self):
        pulls.approve(self.b, URL, head=OLD)
        self.look()
        self.assertIsNone(self.task()["closed_at"])
        self.assertIn("Merged:", self.mail("lead")[-1])

    def test_the_persons_tick_closes_the_task_though_nobody_said_it_was_the_last(self):
        self.assertEqual(merging.closing(self.b, URL, OLD), {"in_the_way": [], "last": False})
        pulls.approve(self.b, URL, head=OLD, close=True)
        self.look()
        self.assertEqual(self.task()["closed_by"], "sb")

    def test_unfinished_work_of_a_closed_agent_counts_until_its_branch_has_landed(self):
        self.helper("second", state="working")
        store.update_agent(self.db, "second", branch="two")
        store.log_event(self.db, kind=stages.UPDATE, agent="second", task_id=self.tid,
                        text="x", stage="Building", branch="two", own=True)
        self.cleanup(["second"])
        self.said_last()
        way = merging.in_the_way(self.b, URL, OLD)
        self.assertEqual(way, ["The work on two is at Building"])
        with mock.patch.object(merging, "_landed", lambda *a: True):
            self.assertEqual(merging.in_the_way(self.b, URL, OLD), [])

    def test_a_merge_it_cannot_follow_is_given_back_after_an_hour(self):
        for broken in (lambda *a: (None, "HTTP 401"), mock.Mock(side_effect=OSError("no gh"))):
            with self.subTest(broken):
                pulls.approve(self.b, URL, head=OLD)
                with mock.patch.object(merging, "view", broken):
                    self.look(3)
                    self.assertEqual(self.stage(), "Merging")
                    now = store.now() + merging.LOST_FOR
                    with mock.patch.object(store, "now", lambda: now):
                        self.look()
                self.assertEqual(self.stage(), "Building")
                self.assertIn("could not go on for an hour", self.mail("lead")[-1])

    def test_a_running_merge_stops_even_with_an_older_approval_left(self):
        pulls.approve(self.b, URL, head=OLD)
        self.said = {"headRefOid": NEW}
        pulls.merge(self.b, URL, head=NEW, me="lead")
        pulls.take_back(self.b, URL, head=NEW)
        self.assertEqual(self.stage(), "Merge ready")

    def test_anything_left_to_lose_keeps_the_task_open_and_is_named(self):
        self.helper("second", state="working")
        self.git = {("second", "status"): " M a.py\n", ("second", "rev-list"): "2\n"}
        self.shells = [{"name": "dev", "running": "npm start", "agent": None}]
        pulls.approve(self.b, URL, head=OLD, close=True)
        self.ask("Which wording?")
        self.look()
        self.assertIsNone(self.task()["closed_at"])
        why = self.left()
        for part in ("second has not finished", "Which wording?", "1 uncommitted",
                     "2 unpushed", "npm start"):
            self.assertIn(part, why)
        self.assertEqual(self.open(), {"lead", "second"})

    def on_top_of(self, state, into=()):
        """Base the pull request on another one's branch. `into` has merged into that branch."""
        self.said = {"baseRefName": "zero"}
        self.low = {"number": 9, "title": "Import", "url": URL[:-1] + "9", "state": state,
                    "baseRefName": "main", "isCrossRepository": False, "mergedAt": None,
                    "closedAt": None}
        real, self.moved = tasks._gh, []

        def gh(args, cwd, send=None):
            if args[:2] == ["pr", "list"] and "--head" in args:
                return [self.low] if args[args.index("--head") + 1] == "zero" else [], None
            if args[:2] == ["pr", "list"] and "merged" in args:
                return list(into), None
            return real(args, cwd, send)

        def change(args, repo):
            self.moved.append(args)
            self.said = {"baseRefName": args[-1]}

        for name, fake in (("_gh", gh), ("_change", change)):
            p = mock.patch.object(tasks if name == "_gh" else merging, name, fake)
            p.start()
            self.addCleanup(p.stop)

    def end_lower(self, state):
        self.low.update(state=state, closedAt="2030-02-01T00:00:00Z",
                        mergedAt="2030-02-01T00:00:00Z" if state == "MERGED" else None)

    def test_one_on_top_of_another_waits_for_it_and_then_merges_into_main(self):
        self.on_top_of("OPEN")
        pulls.approve(self.b, URL, head=OLD)
        self.look(3)
        self.assertEqual((self.stage(), self.merged, self.moved), ("Merging", [], []))
        self.end_lower("MERGED")
        self.look()
        self.assertEqual((self.merged, self.moved), ([], [["edit", URL, "--base", "main"]]))
        self.look()
        self.assertEqual((self.stage(), self.merged), ("Done", [OLD]))

    def test_one_that_is_not_approved_follows_what_happens_to_the_one_under_it(self):
        self.on_top_of("CLOSED")
        self.end_lower("CLOSED")
        pr = [tasks.pr_line(self.gh(["pr", "view"], None)[0] | {"baseRefName": "zero"})]
        for _ in range(2):
            merging.follow(self.b, pr)
        self.assertEqual(len([m for m in self.mail("lead") if "closed without merging" in m]), 1)
        self.end_lower("MERGED")
        merging.follow(self.b, pr)
        self.assertEqual(self.moved, [["edit", URL, "--base", "main"]])

    def test_a_base_whose_pull_request_had_already_ended_is_asked_about_once(self):
        self.on_top_of("MERGED")
        self.low.update(closedAt="2029-01-01T00:00:00Z", mergedAt="2029-01-01T00:00:00Z")
        pulls.approve(self.b, URL, head=OLD)
        self.look()
        self.assertEqual((self.stage(), self.merged, self.moved), ("Building", [], []))
        self.assertIn(f"gh pr edit {URL} --base main", self.mail("lead")[-1])
        pulls.approve(self.b, URL, head=OLD)
        self.look()
        self.assertEqual((self.merged, self.moved), ([OLD], []))

    def test_one_aimed_at_a_release_branch_merges_there(self):
        self.on_top_of("OPEN", into=[{"number": 3}])
        pulls.approve(self.b, URL, head=OLD)
        self.look()
        self.assertEqual((self.merged, self.moved), ([OLD], []))

    def test_an_agent_cannot_set_or_change_merging(self):
        with self.assertRaisesRegex(stages.Refused, "only sb sets Merging"):
            stages.parse("merging")
        pulls.merge(self.b, URL, head=OLD, me="lead")
        stages.set_pr(self.db, URL, "Building", 1)
        self.assertEqual(self.stage(), "Merging")
        self.helper("other")
        with self.assertRaisesRegex(ValueError, "another agent's"):
            pulls.merge(self.b, URL, head=OLD, me="other")

    def test_one_process_waits_and_the_next_start_is_a_no_op(self):
        pulls.approve(self.b, URL, head=OLD)
        self.launched.clear()
        with merging._turn(self.db) as mine:
            self.assertTrue(mine)
            merging.wake(self.db, self.repo)
        self.assertEqual(self.launched, [])
        merging.wake(self.db, self.repo)
        self.assertEqual(self.launched, [["merges"]])


del PullCase


if __name__ == "__main__":
    unittest.main()

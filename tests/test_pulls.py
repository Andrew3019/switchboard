"""Approving a merge: only for the commit GitHub has, only by a person, closing only what was named."""

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from switchboard import broker, cli, newtask, pr_comment, pulls, stages, store, tasks

URL = "https://github.com/o/r/pull/1"
OLD, NEW = "a" * 40, "b" * 40


class PullCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name).resolve()
        self.db = store.connect(path=self.repo / "state.db")
        self.addCleanup(self.db.close)
        self.head, self.url = OLD, URL
        self.said, self.launched = {}, []
        for p in (mock.patch.object(tasks, "_gh", self.gh),
                  mock.patch.object(tasks, "_git", lambda *a: None),
                  mock.patch.object(newtask, "launch", lambda where, argv: self.launched.append(argv)),
                  mock.patch.object(store, "main_checkout", lambda repo: self.repo),
                  mock.patch.object(broker.Broker, "_ring", lambda *a, **kw: True)):
            p.start()
            self.addCleanup(p.stop)
        self.b = broker.Broker(self.db, mock.Mock(), repo=self.repo)
        self.tid = tasks.create(self.db, title="Export", by="human")
        self.agent("lead")
        tasks.link(self.db, URL, me="lead", cwd=self.repo)

    def gh(self, args, cwd, send=None):
        if args[:2] == ["api", "user"]:
            return {"login": "andrew"}, None
        if args[:2] == ["pr", "list"]:
            return [], None
        return {"number": 1, "title": "Export", "url": self.url, "headRefName": "one", "state": "OPEN",
                "author": {"login": "andrew"}, "isDraft": False, "headRefOid": self.head,
                "createdAt": "2030-01-01T00:00:00Z", "mergeable": "MERGEABLE",
                "mergeStateStatus": "CLEAN", "baseRefName": "main", "statusCheckRollup": [],
                **self.said}, None

    def agent(self, name, parent=None):
        store.create_agent(self.db, name=name, role="worker", task_id=self.tid, pane_id="p1",
                           parent=parent)
        store.log_event(self.db, kind="delegate", agent=name, task_id=self.tid)
        tasks.joined(self.db, name)

    def mail(self, to):
        return [r["body"] for r in self.db.execute(
            "SELECT body FROM messages WHERE to_agent=? ORDER BY id", (to,))]

    def stage(self):
        return tasks._pr_row(self.db, URL)["stage"]

    def ask(self, body, by="lead", prs=(URL,), **extra):
        qid = store.create_question(self.db, asker=by, target="human", body=body,
                                    task_id=self.tid)
        store.log_event(self.db, kind="question_asked", agent=by, task_id=self.tid,
                        question=qid, target="human", text=body, prs=list(prs), **extra)
        return qid


class ApproveTest(PullCase):
    def test_nothing_is_sent_when_the_commit_moved(self):
        self.head = NEW
        with self.assertRaisesRegex(ValueError, "newest commit is now bbbbbbb"):
            pulls.approve(self.b, URL, head=OLD)
        self.assertEqual(self.mail("lead"), [])
        pulls.approve(self.b, URL, head=NEW)
        self.assertIn(f"for commit {NEW}", self.mail("lead")[0])

    def test_a_question_closes_only_when_it_is_named(self):
        one, two = self.ask("Merge it?"), self.ask("Which wording?")
        pulls.approve(self.b, URL, head=OLD, answers=[one])
        states = [store.get_question(self.db, q)["state"] for q in (one, two)]
        self.assertEqual(states, ["resolved", "open"])
        self.assertEqual(len(self.mail("lead")), 1)
        self.assertIn('question 1 ("Merge it?")', self.mail("lead")[0])

    def test_approving_answers_the_question_that_asked_for_it(self):
        self.agent("helper", parent="lead")
        one = self.ask("Merge it?", by="helper", merge=True)
        pulls.approve(self.b, URL, head=OLD)
        self.assertEqual(store.get_question(self.db, one)["state"], "resolved")
        self.assertIn('("Merge it?"): Merge approved', self.mail("helper")[0])
        self.assertEqual(self.mail("lead"), [])

    def test_a_question_about_two_pull_requests_waits_for_both(self):
        with mock.patch.object(self, "url", URL[:-1] + "2"):
            tasks.link(self.db, self.url, me="lead", cwd=self.repo)
            both = self.ask("Merge both?", prs=[URL, self.url], merge=True)
            pulls.approve(self.b, self.url, head=OLD)
        self.assertEqual(store.get_question(self.db, both)["state"], "open")
        pulls.approve(self.b, URL, head=OLD)
        self.assertEqual(store.get_question(self.db, both)["state"], "resolved")

    def test_linking_tells_an_agent_how_to_write_the_comment(self):
        args = cli.build_parser().parse_args(["task", "link", URL])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli._task(args, self.b, self.db, None, "lead")
        for heading in pr_comment.HEADINGS:
            self.assertIn(f"`## {heading}`", out.getvalue())

    def test_an_agent_is_refused(self):
        args = cli.build_parser().parse_args(["task", "approve", URL, "--head", OLD])
        with mock.patch.dict("os.environ", {"SB_AGENT": "lead"}):
            for me in ("lead", "human"):
                with self.assertRaisesRegex(ValueError, "only a person"):
                    cli._task(args, self.b, self.db, None, me)
        self.assertEqual(self.mail("lead"), [])

    def test_the_same_commit_twice_needs_a_take_back(self):
        pulls.approve(self.b, URL, head=OLD)
        with self.assertRaisesRegex(ValueError, "already merging"):
            pulls.approve(self.b, URL, head=OLD)
        pulls.take_back(self.b, URL, head=OLD)
        self.assertIn("Approval taken back", self.mail("lead")[-1])
        self.assertEqual(self.stage(), "Merge ready")
        pulls.approve(self.b, URL, head=OLD)
        self.assertIn("Merge approved", self.mail("lead")[-1])

    def test_asking_for_changes_stops_the_merge(self):
        pulls.approve(self.b, URL, head=OLD)
        pulls.ask_changes(self.b, URL, "Rename it")
        self.assertIn("Rename it", self.mail("lead")[-1])
        self.assertIn("Approval taken back", self.mail("lead")[-1])
        self.assertEqual(self.stage(), "Merge ready")

    def test_a_typed_answer_to_a_merge_question_approves_nothing(self):
        one = self.ask("Merge it?", merge=True)
        self.b.answer(one, "Merge it", me="human")
        self.assertIn("approves no merge", self.mail("lead")[-1])
        self.assertEqual(stages.History(self.db).merging, {})

    def test_a_word_reaches_the_main_agent_behind_the_link_or_a_person_picks(self):
        def to():
            past = stages.History(self.db)
            return pulls.receiver(past, past.prs[URL], {})

        self.agent("helper", parent="lead")
        self.assertEqual(to(), "lead")
        for by, expected in (("helper", "lead"), (None, None)):
            self.db.execute("DELETE FROM events WHERE kind='pr_linked'")
            self.db.execute("DELETE FROM task_prs")
            self.db.commit()
            tasks.link(self.db, URL, me=by or "human", cwd=self.repo, task=self.tid)
            self.assertEqual(to(), expected)


if __name__ == "__main__":
    unittest.main()

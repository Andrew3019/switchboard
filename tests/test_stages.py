"""Stages: who must name one, which one a task shows, and what never reaches GitHub."""

import html
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from switchboard import pr_comment, stages, store, tasks

BODY = "## What you need to do\n- [ ] Try it\n\n## What changed\nIt.\n\n## Verified and reviewed\nYes."


def pull(n, branch, **extra):
    return {"number": n, "title": f"PR {n}", "url": f"https://github.com/o/r/pull/{n}",
            "headRefName": branch, "state": "OPEN", "author": {"login": "andrew"},
            "createdAt": "2030-01-01T00:00:00Z", "isDraft": False, "isCrossRepository": False,
            "reviewDecision": "", "statusCheckRollup": [], **extra}


class StageTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name).resolve()
        self.db = store.connect(path=self.repo / "state.db")
        self.addCleanup(self.db.close)
        self.prs, self.comments, self.branch, self.reflog = {}, {}, "main", ""
        for p in (mock.patch.object(tasks, "_gh", self.gh),
                  mock.patch.object(tasks, "_git", self.git),
                  mock.patch.object(store, "main_checkout", lambda repo: self.repo)):
            p.start()
            self.addCleanup(p.stop)

    def git(self, cwd, *args):
        if args[0] == "branch":
            return self.branch + "\n"
        if args[0] == "log":
            return self.reflog
        return "" if args[0] == "show-ref" and args[-1] != "refs/heads/elsewhere" else None

    def gh(self, args, cwd, send=None):
        if args[:2] == ["api", "user"]:
            return {"login": "andrew"}, None
        if args[:2] == ["pr", "view"] and args[-1] == "comments":
            return {"comments": [{"viewerDidAuthor": True, "body": b, "url": f"{args[2]}#issuecomment-{i}"}
                                 for i, b in self.comments.items()]}, None
        if args[:2] == ["pr", "view"]:
            return self.prs[args[2]], None
        if args[:2] == ["pr", "list"]:
            return [p for p in self.prs.values() if p["state"] == "OPEN"], None
        n = 1 if "POST" in args else int(args[-1].rsplit("/", 1)[1])
        if send:
            self.comments[n] = send["body"]
        return {"id": n, "body": self.comments[n]}, None

    def agent(self, name, task=None, parent=None, branch=None, **ran):
        task = task or tasks.create(self.db, title=name, by="human")
        store.create_agent(self.db, name=name, role="worker", task_id=task, pane_id="p1",
                           parent=parent, cwd=str(self.repo), branch=branch)
        store.log_event(self.db, kind="delegate", agent=name, task_id=task, stages=True, **ran)
        tasks.joined(self.db, name)
        return task

    def link(self, n, branch, me="lead", **extra):
        pr = pull(n, branch, **extra)
        self.prs[pr["url"]] = pr
        tasks.link(self.db, pr["url"], me=me, cwd=self.repo)
        return pr["url"]

    def update(self, text, stage=None, me="lead", **kw):
        landing = stages.update(self.db, me, text, stage=stage, cwd=self.repo, **kw)
        self.assertEqual(pr_comment.push(self.db, landing.prs, self.repo), [])
        return landing

    def timeline(self, url, *room):
        past = stages.History(self.db)
        return pr_comment.timeline(pr_comment._entries(past, url), past.prs[url], *room)

    def test_only_the_agent_its_branch_was_made_for_must_name_a_stage(self):
        tid = self.agent("lead", branch="lead")
        self.agent("reviewer", task=tid, parent="lead", branch="lead")
        self.agent("helper", task=tid, parent="lead", branch="helper")

        def must(me):
            return stages.plan(self.db, me, stage=None, cwd=self.repo, must=True)

        for me in ("lead", "helper"):
            with self.assertRaisesRegex(stages.Refused, "Merge ready"):
                must(me)
        must("reviewer")
        self.assertEqual(stages.hand_over(self.db, "lead", ["helper", "reviewer"]), "reviewer")
        with self.assertRaises(stages.Refused):
            must("reviewer")

    def test_a_branch_keeps_its_stage_when_its_pull_request_opens(self):
        tid = self.agent("lead", branch="lead")
        self.branch = "helper"
        self.agent("helper", task=tid, parent="lead", branch="helper")
        self.agent("reviewer", task=tid, parent="helper", branch="helper")

        def now():
            return stages.say(stages.History(self.db).stage(tid))

        self.assertEqual(now(), "Clarifying")

        for me, stage in (("helper", "Building"), ("reviewer", "In review"),
                          ("helper", "Building"), ("reviewer", "In review")):
            self.update("news", stage, me=me)
            self.assertEqual(now(), stage)
        url = self.link(1, "helper", me="helper")
        self.assertEqual(now(), "In review")
        row = self.db.execute("SELECT * FROM task_prs WHERE url=?", (url,)).fetchone()
        self.assertEqual(row["stage_assumed"], 0)
        self.assertEqual(self.update("passed", "Merge ready", me="reviewer").prs, [url])
        self.assertEqual(now(), "Merge ready")

    def test_a_closed_pull_request_leaves_its_branch_the_stage_it_had(self):
        tid = self.agent("lead", branch="lead")
        self.branch = "lead"
        one = self.link(1, "lead")
        self.update("review", "In review")
        self.prs[one].update(state="CLOSED", closedAt="2030-01-02T00:00:00Z")
        tasks.sync(self.db, self.repo)
        two = self.link(2, "lead")
        self.assertEqual(stages.say(stages.History(self.db).stage(tid)), "In review")
        self.prs[two].update(state="CLOSED", closedAt="2030-01-02T00:00:00Z")
        tasks.sync(self.db, self.repo)
        self.update("rework", "Building")
        self.prs[one].update(state="OPEN", closedAt=None)
        tasks.sync(self.db, self.repo)
        self.assertEqual(stages.say(stages.History(self.db).stage(tid)), "Building")

    def test_a_branch_without_a_given_stage_counts_only_when_the_rest_is_finished(self):
        tid = self.agent("lead", branch="lead")
        self.agent("helper", task=tid, parent="lead", branch="helper")
        self.branch = "helper"
        for stage, shows in (("Merge ready", "Merge ready"),
                             ("Done", "Clarifying, 1 done, 1 clarifying")):
            self.update("news", stage, me="helper")
            self.assertEqual(stages.say(stages.History(self.db).stage(tid)), shows)

    def test_linking_a_pull_request_from_another_branch_leaves_yours_alone(self):
        for n, extra in ((1, {}), (2, {"author": {"login": "stranger"}})):
            with self.subTest(**extra):
                self.agent(f"lead{n}", branch=f"b{n}")
                self.branch = f"b{n}"
                self.update("where I am", "In review", me=f"lead{n}")
                branch = "elsewhere" if n == 1 else self.branch
                self.link(n, branch, me=f"lead{n}", **extra)
                work = stages.History(self.db).work
                self.assertIn("In review", [x["stage"] for (_, b), x in work.items()
                                            if b == self.branch])
                self.assertEqual(self.update("more", me=f"lead{n}").prs, [])

    def test_your_branch_without_a_pull_request_follows_the_stage_you_give_yours(self):
        clock = iter(range(2 ** 31, 2 ** 32))
        self.enterContext(mock.patch.object(store, "now", lambda: next(clock)))
        for n, how, shows in ((1, "link", "Merge ready"), (2, "question", "Merge ready"),
                              (3, "newer work at Building", "Merge ready, 1 merge ready, 1 building"),
                              (4, "newer work at In review",
                               "Merge ready, 1 merge ready, 1 in review")):
            with self.subTest(how=how):
                tid = self.agent(f"lead{n}", branch=f"b{n}")
                self.branch = f"b{n}"
                self.update("a reviewer is reading it", "In review", me=f"lead{n}")
                pr = pull(n, f"feature{n}")
                self.prs[pr["url"]] = pr
                if how == "link":
                    tasks.link(self.db, pr["url"], me=f"lead{n}", cwd=self.repo,
                               stage="Merge ready")
                else:
                    tasks.link(self.db, pr["url"], me=f"lead{n}", cwd=self.repo)
                    if how != "question":
                        self.update("next part", how.split(" at ")[1], me=f"lead{n}")
                    landing = stages.plan(self.db, f"lead{n}", stage="Merge ready",
                                          cwd=self.repo, links=[pr["url"]])
                    store.log_event(self.db, kind="question_asked", agent=f"lead{n}",
                                    task_id=tid, question=n, target="human",
                                    **stages.save(self.db, landing))
                now = stages.History(self.db).stage(tid)
                self.assertEqual(stages.say(now), shows)
                self.assertEqual(len(now["latest"]), 0 if n < 3 else 2)

    def test_naming_the_same_stage_again_keeps_its_age(self):
        tid = self.agent("lead")
        self.branch = "one"
        for opened in (False, True):
            if opened:
                self.link(1, "one")
            with mock.patch.object(store, "now", lambda: 2 ** 31 + opened):
                self.update("news", "Building")
            self.assertEqual(stages.History(self.db).stage(tid)["at"], 2 ** 31)

    def test_a_renamed_branch_is_the_same_branch(self):
        tid = self.agent("lead")
        self.branch = "old"
        self.update("news", "In review")
        self.branch, self.reflog = "new", "Branch: renamed refs/heads/old to refs/heads/new"
        self.update("renamed it")
        self.assertEqual(stages.History(self.db).stage(tid)["stage"], "In review")
        url = self.link(1, "new")
        self.assertEqual(self.update("passed", "Merge ready").prs, [url])
        self.assertEqual(stages.say(stages.History(self.db).stage(tid)), "Merge ready")

    def test_a_task_shows_the_open_work_that_last_named_a_stage(self):
        tid = self.agent("lead")
        self.branch = "one"
        one = self.link(1, "one")
        self.update("passed", "Merge ready")
        self.assertEqual(stages.History(self.db).stage(tid)["stage"], "Merge ready")
        self.branch = "two"
        self.assertTrue(self.update("second job", "Building").own)
        now = stages.History(self.db).stage(tid)
        self.assertEqual(stages.say(now), "Building, 1 merge ready, 1 building")
        self.assertEqual([x["stage"] for x in now["latest"]], ["Building", "Merge ready"])
        self.branch = "one"
        self.update("checked it again", "Merge ready")
        self.assertEqual(stages.History(self.db).stage(tid)["stage"], "Merge ready")
        self.branch = "two"
        self.update("back on the second job")
        self.prs[one].update(state="MERGED", mergedAt="2030-01-02T00:00:00Z")
        tasks.sync(self.db, self.repo)
        self.assertEqual(stages.say(stages.History(self.db).stage(tid)), "Building")

    def test_a_pull_request_shows_questions_but_never_what_andrew_wrote(self):
        tid = tasks.create(self.db, title="Export", by="human")
        store.log_event(self.db, kind=stages.YOU_ASKED, task_id=tid, text="SECRET request")
        self.agent("lead", task=tid, branch="lead")
        self.branch = "lead"
        self.update("written before it opened", "Building")
        url = self.link(1, "lead")
        qid = store.create_question(self.db, asker="lead", target="human", body="Which day?",
                                    task_id=tid)
        store.log_event(self.db, kind="question_asked", agent="lead", task_id=tid, question=qid,
                        target="human", text="Which day?", stage="In review", prs=[url], own=False)
        store.log_event(self.db, kind=stages.APPROVED, task_id=tid, url=url, head="a" * 40,
                        to="lead", spawn=None, message=1)
        pr_comment.write(self.db, url, BODY, me="lead", cwd=self.repo)
        self.assertRegex(self.comments[1], r"IN REVIEW</b></kbd>\n.*Asked Andrew: Which day\?\n")
        store.end_question(self.db, qid, state=store.Q_RESOLVED, by="human", answer="SECRET day")
        store.log_event(self.db, kind="question_answered", agent="lead", task_id=tid,
                        question=qid, text="SECRET day")
        self.assertEqual(pr_comment.catch_up(self.db, self.repo), [])
        self.assertIn("Asked Andrew: Which day?  <i>Answered</i>\n", self.comments[1])
        self.assertRegex(self.comments[1], r"TASK CREATED</b></kbd>\n.*  Export\n┃\n"
                                           r".*BUILDING</b></kbd>\n.*Branch lead created\n"
                                           r".*written before it opened\n")
        for private in ("SECRET", "approved"):
            self.assertNotIn(private, self.comments[1])
        tasks.rename(self.db, "secret req...", me="human", task=tid)
        self.assertRegex(self.timeline(url), r"TASK CREATED</b></kbd>\n┃    .\d \w+ \d\d:\d\d\n┃\n")
        other = tasks.create(self.db, title="SECRET req...", by="human")
        self.assertTrue(stages.History(self.db).created(other)["typed"])
        self.assertIn("SECRET day", [x["answer"] for x in stages.History(self.db).timeline(tid)])

    def test_a_helper_that_finishes_does_not_change_the_status_of_the_branch(self):
        tid = self.agent("lead", branch="lead", provider="claude", model="claude-opus-5-6",
                         effort="medium")
        self.agent("reviewer", task=tid, parent="lead", branch="lead", provider="codex",
                   model="gpt-6.3-astra", effort="high")
        self.branch = "lead"
        self.update("built", "Building")
        url = self.link(1, "lead", createdAt="2020-01-01T00:00:00Z")
        store.log_event(self.db, kind=stages.SPAWNED, agent="lead", task_id=tid, branch="lead",
                        spawned="reviewer", stage="In review", prs=[url], own=False)
        self.update("writing the summary")
        store.log_event(self.db, kind="done", agent="reviewer", task_id=tid, branch="lead",
                        text="Good to go. The rest.", stage="Done", prs=[url], own=False)
        box, _ = stages.History(self.db).tree(tid)
        self.assertEqual([(x["text"], x["stage"], x["now"], x["helper"]) for x in box["rows"][:3]],
                         [("Good to go.", "In review", False, True),
                          ("writing the summary", "In review", False, False),
                          ("Started reviewer", "In review", True, False)])

        self.assertRegex(self.timeline(url),
                         r"BUILDING</b></kbd>\n(.*\n)*.*  built \(Opus 5\.6 medium\)\n┃\n"
                         r".*IN REVIEW</b></kbd>\n.*  Started reviewer \(GPT-6\.3 Astra high\)\n"
                         r".*  writing the summary\n.*    ↳ reviewer: Good to go\.\n</pre>")
        store.log_event(self.db, kind="restore", agent="lead", task_id=tid, provider="claude",
                        model="claude-sonnet-5-6", effort="high")
        self.update("fixing it", "Building")
        self.assertRegex(self.timeline(url), r"↳ reviewer: Good to go\.\n┃\n"
                                             r".*BUILDING</b></kbd>\n"
                                             r".*  fixing it \(Sonnet 5\.6 high\)\n</pre>")

    def test_an_agents_text_cannot_leave_the_block_and_long_lines_wrap(self):
        self.agent("lead", branch="lead")
        self.branch = "lead"
        url = self.link(1, "lead")
        self.update("`</pre>` for `@someone` " + "word " * 40, "Building", more="- one\n  - two <b>")
        out = self.timeline(url)
        self.assertEqual(out.count("</pre>"), 1)
        self.assertNotIn("@someone", out)
        self.assertEqual(out.count("word"), 40)
        self.assertRegex(out, r"  - one\n +  - two &lt;b&gt;\n")
        self.assertLessEqual(max(len(html.unescape(line)) for line in out.split("\n")
                                 if "<kbd>" not in line), pr_comment.WIDTH + 1)

    def test_the_times_add_up_and_only_finished_statuses_show_before_the_merge(self):
        begun = 2 ** 31
        clock = mock.patch.object(store, "now", side_effect=lambda: self.clock)
        self.enterContext(clock)
        self.clock = begun
        self.agent("lead", branch="lead")
        self.branch = "lead"
        url = self.link(1, "lead", createdAt="2038-01-19T03:14:08Z")
        for minute, stage in ((10, "Building"), (20, "In review"), (25, "Building"),
                              (35, "In review")):
            self.clock = begun + minute * 60
            self.update(f"at {minute}", stage)
        self.assertRegex(self.timeline(url), rf"<pre>\nClarifying {'█' * 8} 10m   "
                                             rf"Building {'█' * 16} 20m\n\n┏━")
        self.assertRegex(self.timeline(url), r"CLARIFYING</b></kbd>\n.*Branch lead created\n")
        self.prs[url].update(state="MERGED", mergedAt="2038-01-19T04:19:08Z")
        self.clock = begun + 65 * 60
        tasks.sync(self.db, self.repo)
        out = self.timeline(url)
        self.assertIn(f"<b>1h 05m</b> from task to merge\nClarifying {'█' * 5} 10m   "
                      f"Building {'█' * 9} 20m   "
                      f"In review {'█' * 16} 35m\n\n", out)
        short = self.timeline(url, len(out) - 1)
        self.assertLess(len(short), len(out))
        self.assertIn("older entries are left out", short)
        self.assertNotIn("TASK CREATED", short)
        self.assertIn(f'<a href="{url}">Pull request 1</a> merged\n</pre>', short)

    def test_a_second_pull_request_does_not_count_the_time_of_the_first(self):
        for n, state, ended in ((1, "MERGED", "mergedAt"), (3, "CLOSED", "closedAt")):
            with self.subTest(state=state), \
                    mock.patch.object(store, "now", side_effect=lambda: self.clock):
                self.clock, self.branch = 2 ** 31, f"b{n}"
                self.agent(self.branch, branch=self.branch)
                self.update("built", "Building", me=self.branch)
                one = self.link(n, self.branch, me=self.branch, createdAt="2038-01-19T03:14:08Z")
                self.prs[one].update(state=state, **{ended: "2038-01-19T03:54:08Z"})
                self.clock += 40 * 60
                tasks.sync(self.db, self.repo)
                self.clock += 60 * 60
                self.update("a follow up", "In review", me=self.branch)
                two = self.link(n + 1, self.branch, me=self.branch,
                                createdAt="2038-01-19T04:55:00Z")
                self.clock += 10 * 60
                self.update("passed", "Merge ready", me=self.branch)
                self.assertIn(f"<pre>\nIn review {'█' * 16} 10m\n\n", self.timeline(two))

    def test_handing_a_branch_on_does_not_make_its_first_agent_a_helper(self):
        tid = self.agent("lead", branch="lead")
        self.agent("next", task=tid, parent="lead", branch="lead")
        self.branch = "lead"
        self.update("built", "Building")
        stages.hand_over(self.db, "lead", ["next"])
        store.log_event(self.db, kind="done", agent="lead", task_id=tid, branch="lead",
                        text="Handed on. The rest.")
        box, _ = stages.History(self.db).tree(tid)
        self.assertEqual({x["text"]: x["helper"] for x in box["rows"]
                          if x["text"] in ("built", "Handed on.")},
                         {"built": False, "Handed on.": False})

    def test_an_edit_on_github_survives_updates_and_refuses_a_new_summary_once(self):
        self.agent("lead")
        self.branch = "one"
        url = self.link(1, "one")
        pr_comment.write(self.db, url, BODY, me="lead", cwd=self.repo)
        self.comments[1] = self.comments[1].replace("[ ]", "[x]").replace("\n", "\r\n")
        self.update("more news")
        self.assertIn("- [x] Try it", self.comments[1])
        self.assertIn("more news", self.comments[1])
        with self.assertRaisesRegex(ValueError, r"- \[x\] Try it"):
            pr_comment.write(self.db, url, BODY + " Again.", me="lead", cwd=self.repo)
        self.assertNotIn("Again.", self.comments[1])
        pr_comment.write(self.db, url, BODY + " Again.", me="lead", cwd=self.repo)
        self.assertIn("Again.", self.comments[1])
        self.assertEqual(len(self.comments), 1)

    def test_only_the_summary_is_replaced_whatever_else_stands_around_it(self):
        self.agent("lead")
        self.branch = "one"
        self.comments[7] = "The marker `<!-- sb:timeline -->` is how sb finds it."
        url = self.link(1, "one")
        pr_comment.write(self.db, url, BODY, me="lead", cwd=self.repo)
        self.assertEqual(self.comments[7], "The marker `<!-- sb:timeline -->` is how sb finds it.")
        self.comments[1] += " my own note"
        self.update("news")
        self.assertIn("news", self.comments[1])
        self.assertIn("my own note", self.comments[1])
        self.comments[1] = cut = self.comments[1].replace(pr_comment.END, "")
        stages.update(self.db, "lead", "more", cwd=self.repo)
        self.assertIn("lost its last line", pr_comment.push(self.db, [url], self.repo)[0])
        self.assertEqual(self.comments[1], cut)

    def test_a_summary_posted_without_sb_is_not_replaced_unseen(self):
        self.agent("lead")
        self.branch = "one"
        url = self.link(1, "one")
        self.comments[1] = BODY.replace("[ ]", "[x]")
        self.update("news")
        with self.assertRaisesRegex(ValueError, r"- \[x\] Try it"):
            pr_comment.write(self.db, url, BODY, me="lead", cwd=self.repo)

    def test_a_pull_request_merged_before_it_was_linked_is_left_alone(self):
        self.agent("lead")
        old = self.link(1, "old", state="MERGED", mergedAt="2020-01-02T00:00:00Z")
        new = self.link(2, "new")
        self.prs[new].update(state="MERGED", mergedAt="2030-01-02T00:00:00Z")
        tasks.sync(self.db, self.repo)
        self.assertEqual(stages.finished(self.db, "lead"), [new])
        self.db.commit()
        with self.assertRaisesRegex(ValueError, "already merged"):
            tasks.link(self.db, old, me="lead", cwd=self.repo, stage="Merge ready")

    def test_a_pull_request_has_its_branchs_stage_unless_that_is_done(self):
        for n, own, begins in ((1, "In review", ("In review", 0)), (2, "Done", ("Building", 1))):
            with self.subTest(own=own):
                tid, self.branch = self.agent(f"lead{n}"), f"b{n}"
                self.update("where I am", own, me=f"lead{n}")
                url = self.link(n, f"b{n}", me=f"lead{n}")
                row = self.db.execute("SELECT * FROM task_prs WHERE url=?", (url,)).fetchone()
                self.assertEqual((row["stage"], row["stage_assumed"]), begins)
                self.assertEqual(stages.History(self.db).stage(tid)["stage"], begins[0])


if __name__ == "__main__":
    unittest.main()

"""`sb new`: the text arrives unchanged, work starts once, another repo needs a click."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from switchboard import newtask, stages, store, tasks, web  # noqa: E402
from switchboard.broker import Broker  # noqa: E402

from test_broker import FakeHerdrAPI  # noqa: E402

TEXT = "  The export is slow.\n\n\tIt \"hangs\" on $HOME & 10% of rows \u2014 caf\u00e9\n"


def job(repo: str, title: str, **more) -> dict:
    return {"repo": repo, "task": "", "agent": "", "new_agent": False, "blank": False,
            "role": "worker", "title": title, "name": title, "part": "", "model": "",
            "procedure": "", **more}


class NewTaskTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.repos = {}
        for name in ("shop", "blog"):
            at = root / name
            at.mkdir()
            git = ["git", "-c", "user.email=t@t", "-c", "user.name=t"]
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=at, check=True)
            subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], cwd=at, check=True)
            self.repos[name] = web.Repo(name, at / ".git", at)
        for target, new in (("switchboard.web.Discovery.refresh", lambda _: self.repos),
                            ("switchboard.capacity.refusal", lambda *a, **k: None)):
            p = mock.patch(target, new)
            p.start()
            self.addCleanup(p.stop)
        env = mock.patch.dict(os.environ,
                              {"SWITCHBOARD_MODELS_CONFIG": str(root / "none.toml")})
        env.start()
        self.addCleanup(env.stop)
        self.repo = self.repos["shop"].checkout
        self.db = store.connect(path=root / "state.db")
        self.addCleanup(self.db.close)
        self.h = FakeHerdrAPI()

    def request(self, rid: str = "request-1") -> newtask.Request:
        return newtask.Request(Broker(self.db, self.h, repo=self.repo), rid)

    def agents(self) -> list:
        return self.db.execute("SELECT * FROM agents").fetchall()

    def decided(self, *jobs: dict, **more):
        return mock.patch("switchboard.dispatcher.decide", return_value={
            "jobs": list(jobs), "question": "", "choices": [], "not_work": "", **more})

    def test_the_text_reaches_the_agent_byte_for_byte(self):
        with self.decided(job("shop", "Slow export")):
            self.request().start(TEXT)
        [agent] = self.agents()
        brief = self.repo / ".switchboard" / "briefs" / agent["name"] / "brief.md"
        self.assertEqual(brief.read_bytes(), TEXT.encode())
        self.assertIn(str(brief), self.h.prompts[0][1])

    def test_a_task_an_agent_starts_is_separate_and_shows_the_words_it_was_told(self):
        mine = tasks.create(self.db, title="Export", by="human")
        store.create_agent(self.db, name="worker-a", role="worker", task_id=mine)
        with mock.patch("switchboard.dispatcher.decide") as decide:
            self.request().start("Fix the footer links", by="worker-a", title="Broken footer",
                                 said="yes,\nstart a new task for the footer")
        decide.assert_not_called()
        [agent] = [a for a in self.agents() if a["name"] != "worker-a"]
        self.assertIsNone(agent["parent"])
        self.assertNotEqual(agent["task_id"], mine)
        self.assertEqual(tasks.resolve(self.db, agent["task_id"])["title"], "Broken footer")
        brief = self.repo / ".switchboard" / "briefs" / agent["name"] / "brief.md"
        self.assertIn("Fix the footer links", brief.read_text())
        self.assertIn("start a new task for the footer", brief.read_text())
        self.assertIn("not to worker-a", self.h.prompts[0][1])
        said = [x["text"] for x in stages.History(self.db).timeline(agent["task_id"])]
        self.assertIn('worker-a started this task because you told it: '
                      '"yes, start a new task for the footer"', said)

    def test_a_request_starts_its_work_once_whoever_repeats_it(self):
        """Pressing again, trying again after a failure, and a run that died after the agent
        started but before it was written down."""
        real, calls = Broker.delegate, []

        def once(b, *a, **k):
            calls.append(k["name"])
            if len(calls) == 2:
                raise ValueError("no room")
            return real(b, *a, **k)

        with self.decided(job("shop", "Slow export"), job("shop", "Broken login")), \
                mock.patch.object(Broker, "delegate", once):
            self.request().start(TEXT)
            self.assertFalse(self.request().start(TEXT))
            self.assertEqual(len(self.agents()), 1)
            self.db.execute("DELETE FROM events WHERE kind=?", (newtask.STARTED,))
            self.db.commit()
            self.request().go_on()
            self.request().go_on()
        self.assertEqual([calls[0], calls[1], calls[1]], calls)
        self.assertEqual(sorted(a["name"] for a in self.agents()), sorted(set(calls)))

    def test_another_repo_waits_for_a_click_and_so_does_the_rest(self):
        with self.decided(job("shop", "Slow export"), job("blog", "Fix the footer")), \
                mock.patch("switchboard.newtask.launch") as launch:
            self.request().start(TEXT)
            self.request().go_on()
            launch.assert_not_called()
            self.assertEqual(self.agents(), [])
            [q] = store.open_questions(self.db)
            store.end_question(self.db, q["id"], state=store.Q_RESOLVED, by="human",
                               answer="Start in blog\n\nonly the footer")
            self.request().go_on()
        self.assertEqual(len(self.agents()), 1)
        [(checkout, argv)] = [c.args for c in launch.call_args_list]
        self.assertEqual(checkout, self.repos["blog"].checkout)
        self.assertEqual(argv[-1], TEXT)
        self.assertTrue([x for x in argv if x.startswith("--answered=") and "only the footer" in x])

    def test_a_failed_job_never_takes_another_agent_for_its_own(self):
        with self.decided(job("shop", "Slow export")):
            with mock.patch.object(Broker, "delegate", side_effect=ValueError("no room")):
                self.request().start(TEXT)
            b = Broker(self.db, self.h, repo=self.repo)
            other = b.delegate("something else", role="worker", topic="slow export", me="human",
                               about="Something else")
            [line] = self.request().readout()["jobs"]
            self.assertEqual((line["state"], line["can"]), ("failed", ["retry"]))
            self.request().go_on()
        mine = self.db.execute("SELECT name FROM agents WHERE request_id IS NOT NULL").fetchone()
        self.assertNotEqual(mine["name"], other)
        self.assertEqual(store.get_agent(self.db, other)["task"], "something else")

    def test_a_follow_up_skips_an_agent_that_never_started(self):
        with self.decided(job("shop", "Slow export")):
            self.request().start(TEXT)
        [real] = self.agents()
        store.claim_agent(self.db, name="worker-dead", role="worker", task_id=real["task_id"])
        store.set_state(self.db, "worker-dead", "failed")
        store.log_event(self.db, kind="spawn_failed", agent="worker-dead")
        self.db.execute("UPDATE events SET created_at=created_at+60 WHERE agent='worker-dead'")
        self.db.commit()
        Broker(self.db, self.h, repo=self.repo).cleanup([real["name"]], force=True, me="human")
        with self.decided(job("shop", "More", task=real["task_id"])):
            self.request("request-2").start("also this")
        [told] = self.db.execute("SELECT to_agent FROM messages WHERE kind='request'").fetchall()
        self.assertEqual(told["to_agent"], real["name"])


if __name__ == "__main__":
    unittest.main()

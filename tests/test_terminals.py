"""Which task a herdr terminal belongs to, and which terminals closing a task takes."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from switchboard import store, tasks, web
from switchboard.herdr import HerdrError


class Shells:
    """herdr with nothing but idle shells in it."""

    def __init__(self, panes, checkouts):
        self.panes, self.spaces = panes, checkouts

    def pane_list(self):
        return list(self.panes)

    def checkouts(self):
        return self.spaces

    def pane_process(self, pane):
        return {"shell_pid": 1, "foreground_processes": []}

    def close_pane(self, pane):
        self.panes = [p for p in self.panes if p["pane_id"] != pane]


class ClosingATask(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name).resolve() / "repo"
        self.git(None, "init", "-q", str(self.repo))
        self.git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                 "--allow-empty", "-m", "first")
        self.db = store.connect(path=self.repo / ".git" / "state.db")
        self.addCleanup(self.db.close)
        panes, spaces = [], {}
        for n, name in enumerate(("main", "own", "shared")):
            where = self.repo if name == "main" else self.repo.parent / name
            if name != "main":
                self.git(self.repo, "worktree", "add", "-q", "-b", name, str(where))
            spaces[f"w{n}"] = {"checkout_path": str(where), "repo_root": str(self.repo)}
            panes.append({"pane_id": f"w{n}:p9", "terminal_id": name, "workspace_id": f"w{n}",
                          "cwd": str(where)})
        self.h = Shells(panes, spaces)
        self.b = SimpleNamespace(db=self.db, h=self.h, _primary_checkout=lambda: str(self.repo),
                                 tree_of=lambda me: None, drop_task_questions=lambda t, by: None)
        here = mock.patch.dict("os.environ")
        here.start()
        self.addCleanup(here.stop)
        os.environ.pop("HERDR_PANE_ID", None)

    def git(self, where, *args):
        subprocess.run(["git", *(["-C", str(where)] if where else []), *args], check=True)

    def worked(self, task, branch):
        """An agent that worked for this task on this branch, and is closed and forgotten."""
        name = f"{task}-{branch}"
        where = self.repo if branch == "main" else self.repo.parent / branch
        store.create_agent(self.db, name=name, role="worker", task_id=task, branch=branch,
                           cwd=str(where))
        store.log_event(self.db, kind="delegate", agent=name, task_id=task)
        tasks.joined(self.db, name)
        store.drop_agent(self.db, name)

    def test_it_leaves_a_terminal_another_open_task_uses_and_the_main_checkouts(self):
        one, two = (tasks.create(self.db, title=t, by="human") for t in ("one", "two"))
        for branch in ("main", "own", "shared"):
            self.worked(one, branch)
        self.worked(two, "shared")

        tasks.close(self.b, one, me="human")
        self.assertEqual([p["terminal_id"] for p in self.h.panes], ["main", "shared"])
        tasks.close(self.b, two, me="human")
        self.assertEqual([p["terminal_id"] for p in self.h.panes], ["main"])


class ClosingATerminal(unittest.TestCase):
    def test_what_runs_is_read_again_at_the_close_and_an_unreadable_one_stays_open(self):
        h = mock.Mock()
        cache = mock.Mock(herdr=h)
        cache.list_terminals.return_value = [{"id": "t", "pane": "p", "agent": None, "running": None}]
        page = SimpleNamespace(server=SimpleNamespace(cache=cache))
        close = lambda: web.Handler._terminal(page, "t", "close", {"running": None})

        h.pane_process.return_value = {"shell_pid": 1, "foreground_process_group_id": 2,
                                       "foreground_processes": [{"pid": 2, "argv": ["sleep", "9"]}]}
        self.assertEqual(close()["running"], "sleep 9")
        h.pane_process.side_effect = HerdrError("timeout", "herdr did not answer")
        self.assertFalse(close()["ok"])
        h.close_pane.assert_not_called()


if __name__ == "__main__":
    unittest.main()

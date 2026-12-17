"""#328 — one `sb delegate` call sets a child's WHOLE initial configuration.

Two claims (migration_sb_v2.md §11, §8):

1. **One atomic call.** Role, model, presets, placement, assignment and handoff all in one
   `sb delegate`, so the test that matters most types all of it at once and then reads
   every one of those facts back.
2. **Placement is the delegator's choice, and today's default is untouched.** `--worktree`
   is one flag over the two that already existed; the regression that would matter is a
   spawn that used to share suddenly forking, so the default is pinned by itself.

Everything runs through `cli.main` against `test_workspace.FakeHerdr`.
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from switchboard import cli  # noqa: E402
from switchboard import store  # noqa: E402
from switchboard.herdr import section_body  # noqa: E402

from test_shipped_plugins import ShippedSandbox  # noqa: E402
from test_workspace import FakeHerdr  # noqa: E402


class SpawnConfigSandbox(ShippedSandbox):
    """A sandbox that can spawn."""

    def setUp(self) -> None:
        super().setUp()
        self.h = FakeHerdr(self.repo / "worktrees")

    def spawn(self, *argv) -> tuple[int, str, str]:
        with mock.patch.object(cli, "Herdr", lambda **kw: self.h):
            return self.sb("delegate", *argv, "--about", "a job")

    def spawned(self, *argv) -> dict:
        """One spawn that must succeed, as its `--json` receipt."""
        with mock.patch.object(cli, "Herdr", lambda **kw: self.h):
            code, out, err = self.sb("delegate", *argv, "--about", "a job", "--json")
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def row(self, name: str) -> dict:
        db = store.connect(self.repo)
        try:
            return dict(store.get_agent(db, name))
        finally:
            db.close()

    def live(self, *names: str) -> None:
        """Agent rows for the agents a test needs to already exist — a previous owner."""
        db = store.connect(self.repo)
        for name in names:
            store.create_agent(db, name=name, role="worker", cwd=str(self.repo))
            store.set_state(db, name, "working")
        db.close()


class OneCallTest(SpawnConfigSandbox):
    """Claim 1: everything §11 lists, typed once, and every fact read back."""

    def test_one_call_sets_role_model_presets_placement_assignment_and_handoff(self):
        """THE WHOLE SENTENCE, in one command. Read back from three different places on
        purpose — the agent row, the prompt herdr was handed and the first message it was
        sent — because a test that read one of them would pass on a spawn that had dropped
        the other two."""
        self.as_agent("lead-1")
        self.live("lead-1")
        got = self.spawned(
            "--assignment", "build the thing properly",
            "--role", "worker", "--model", "careful",
            "--preset", "be brief", "--preset", "and correct",
            "--worktree", "same",
            "--handoff", "the API client is half written in client.py",
            "--name", "the thing")
        name = got["name"]

        row = self.row(name)
        self.assertEqual(row["role"], "worker")
        self.assertEqual(row["tier"], "careful")          # --model, recorded on the claim
        self.assertIsNone(row["branch"])                  # --worktree same: no fork

        # The presets are in the standing payload, under their own labels (#327).
        prompts = [section_body(p) for p in self.h.started[-1]["prompts"]]
        self.assertTrue(any("be brief" in p for p in prompts), prompts)
        self.assertTrue(any("and correct" in p for p in prompts), prompts)

        # The assignment and the handoff are the FIRST MESSAGE, not the standing prompt —
        # §11 layer 3, and #327's separation. Both in it, and neither in the payload.
        first = [text for who, text in self.h.prompts if who == name][-1]
        self.assertIn("build the thing properly", first)
        self.assertIn("client.py", first)
        self.assertFalse(any("client.py" in p for p in prompts), prompts)
        db = store.connect(self.repo)
        try:
            (ev,) = store.history(db, kinds=["handoff"])
        finally:
            db.close()
        self.assertEqual((ev["agent"], json.loads(ev["payload"])["to"]), ("lead-1", name))

    def test_preset_is_the_same_flag_as_with_and_they_accumulate_together(self):
        """§11 spells it `--preset`; this repo shipped `--with`. One dest, so a caller
        mixing them gets four presets rather than two flags fighting over one list."""
        self.as_agent("lead-1")
        self.live("lead-1")
        got = self.spawned("do it", "--with", "alpha", "--preset", "beta", "--name", "x y")
        prompts = [section_body(p) for p in self.h.started[-1]["prompts"]]
        self.assertTrue(any("alpha" in p for p in prompts), prompts)
        self.assertTrue(any("beta" in p for p in prompts), prompts)
        self.assertTrue(got["name"])

    def test_assignment_beside_the_positional_task_is_refused(self):
        """Two tasks in one call is a caller that has said two things, and picking one
        silently is how a child does the job its parent did not send."""
        self.as_agent("lead-1")
        self.live("lead-1")
        code, _, err = self.spawn("do this", "--assignment", "no, this", "--name", "x y")
        self.assertEqual(code, 2)          # a usage error, like argparse's own
        self.assertIn("same thing", err)
        self.assertEqual(self.h.started, [])


class PlacementTest(SpawnConfigSandbox):
    """Claim 2: the delegator chooses, and the choice it does not make is unchanged."""

    def test_the_default_placement_is_still_the_callers_own_checkout(self):
        """THE REGRESSION THAT WOULD MATTER. `--worktree` exists now; a spawn that names
        no placement must still land exactly where it always did — a tab in the caller's
        space, no fork, no branch of its own."""
        self.as_agent("lead-1")
        self.live("lead-1")
        row = self.row(self.spawned("do it", "--name", "a thing")["name"])
        self.assertIsNone(row["branch"])
        self.assertEqual(row["cwd"], str(self.repo.resolve()))

    def test_worktree_same_is_that_default_said_out_loud(self):
        self.as_agent("lead-1")
        self.live("lead-1")
        row = self.row(self.spawned("do it", "--worktree", "same",
                                    "--name", "a thing")["name"])
        self.assertIsNone(row["branch"])

    def test_worktree_new_forks_a_worktree_and_branch_of_its_own(self):
        self.as_agent("lead-1")
        self.live("lead-1")
        name = self.spawned("do it", "--worktree", "new", "--name", "a thing")["name"]
        row = self.row(name)
        self.assertEqual(row["branch"], name)
        self.assertEqual(row["workspace"], name)

    def test_worktree_names_an_existing_workspace_to_join(self):
        """§8's third placement — "another isolated one" — and the one that must already
        exist: `--workspace` joins and never forks, and this resolves to it."""
        self.as_agent("lead-1")
        self.live("lead-1")
        first = self.spawned("do it", "--worktree", "new", "--name", "a thing")["name"]
        joiner = self.spawned("help out", "--worktree", first, "--name", "some help",
                              "--stage", "Building")
        self.assertEqual(self.row(joiner["name"])["workspace"], first)
        self.assertEqual(joiner["workspace"], first)

    def test_worktree_beside_isolation_or_workspace_is_refused(self):
        """One question, one flag. Two spellings of the same choice in one call is a
        caller that has not decided, and resolving it by precedence is how a child ends up
        somewhere nobody asked for."""
        self.as_agent("lead-1")
        self.live("lead-1")
        for extra in (("--isolation", "own"), ("--workspace", "elsewhere")):
            with self.subTest(extra=extra[0]):
                code, _, err = self.spawn("do it", "--worktree", "same", *extra,
                                          "--name", "a thing")
                self.assertEqual(code, 2)
                self.assertIn(extra[0], err)
                self.assertEqual(self.h.started, [])


if __name__ == "__main__":
    unittest.main()

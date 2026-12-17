"""Broker tests — the verb semantics.

A fake herdr records what would have been called, so these run fast and spawn nothing.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Optional
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from switchboard import guidance  # noqa: E402
from switchboard import status  # noqa: E402
from switchboard import store  # noqa: E402
from switchboard import tasks  # noqa: E402
from switchboard import broker as broker_mod  # noqa: E402
from switchboard.broker import (  # noqa: E402
    HUMAN, INTERRUPT, MAIN, MAIN_NAME, NEXT_TURN, Broker, PaneNotReady,
    SbUnpinned, TaskUndelivered, Undeliverable,
)
from switchboard.herdr import Agent, HerdrError, section_body  # noqa: E402

# The parts `sb ask` requires of a question that reaches the human (`validate.human_question`).
HUMAN_PARTS = {"about": "the auth split", "context": "the two options and their costs",
               "blocked": "the merge", "catch_up": "nothing new",
               "options": [{"label": "A", "detail": None, "recommended": True}], "links": []}


def bodies(prompts) -> list[str]:
    """The spawned fragments without their `## <label>` headings (INV-62).

    Every assertion below that names a sentence in the prompt goes through this. The label
    is the one thing the assembly adds to a fragment, so stripping it is what keeps these
    tests about the TEXT the config layer produced rather than about the heading the
    delivery layer puts over it — `broker.segment_label` and its own tests own that.
    """
    return [section_body(p) for p in prompts]


class FakeHerdrAPI:
    def __init__(self):
        self.prompts: list[tuple[str, str]] = []
        self.notifications: list[str] = []
        self.states: list[tuple[str, str, str]] = []
        self.closed: list[str] = []
        self.started: list[dict] = []
        self.keys: list[tuple] = []
        self.pane_prompts: list[tuple] = []
        self.pane_waits: list[tuple] = []
        self.unreachable: set = set()
        self.undeliverable: set = set()   # started, but never takes a task
        self.proofs: list[tuple] = []     # (name, the delivery proof it was given)
        self.states_by_name: dict = {}
        # Names herdr LISTS but no longer answers to — what `sb done` leaves behind. The
        # row comes back as `{"agent": "<name>"}` with no name binding, which is a
        # different fact from being absent and the one `Agent.bound` carries.
        self.evicted: set = set()
        self.list_error: Optional[HerdrError] = None   # herdr itself cannot be asked
        self.workspaces: list = []
        self.tabs: list = []
        self.bases: list[tuple[str, str]] = []   # (branch forked, what it was forked FROM)
        self.checks = 0
        self._wt = tempfile.TemporaryDirectory()   # where forked checkouts land
        self.check_error: Optional[HerdrError] = None   # a conflicting integration
        self.tab_envs: list[dict] = []
        self.workspace_envs: list[dict] = []
        self._n = 0

    def check(self, **kw):
        self.checks += 1
        if self.check_error:
            raise self.check_error

    def create_tab(self, *, workspace=None, env=None, **kw):
        self._n += 1
        self.tabs.append(workspace)
        # Kept because it is the one thing only the broker can get right: a pane's
        # environment is fixed when its shell launches, so anything an agent's process
        # must see has to be decided before `agent start` — see `Broker._spawn_env`.
        self.tab_envs.append(dict(env or {}))
        return f"{workspace or 'w1'}:p{self._n}"

    def start_agent(self, name, pane, *, prompts=(), model_args=(), spec=None,
                    resume=None, **kw):
        self.started.append({"name": name, "pane": pane, "prompts": list(prompts),
                             "model_args": list(model_args), "resume": resume,
                             "provider": getattr(spec, "provider", None),
                             "model": getattr(spec, "model", None)})
        return Agent(name=name, pane_id=pane, terminal_id=f"term_{name}",
                     session_id=f"sess-{name}")

    def prompt(self, name, text):
        if name in self.unreachable:
            from switchboard.herdr import HerdrError
            raise HerdrError("agent_not_found", f"agent target {name} not found")
        self.prompts.append((name, text))

    def deliver(self, name, text, *, proof=None, **kw):
        """The confirmed prompt. The confirming itself is `Herdr.deliver`'s own test —
        here it is a prompt that either lands or raises, which is all `delegate` sees.
        `proof` is kept so the one thing only the broker can get right — which agent's
        transcript is consulted — can be checked."""
        self.proofs.append((name, proof))
        if name in self.undeliverable:
            from switchboard.herdr import HerdrError
            raise HerdrError("not_delivered", f"{name}: never started a turn")
        self.prompt(name, text)

    def prompt_pane(self, pane, text): self.pane_prompts.append((pane, text))

    def wait_output(self, pane_id, match, *, timeout_ms):
        """A pane that answers. Every spawn now proves its pane before typing 12KB of
        system prompt into it (`Broker._ready_pane`), so a fake that could not answer
        would refuse every spawn in this file. The pane that will NOT answer is
        `PinningHerdr`, below, which is where that half is tested."""
        self.pane_waits.append((pane_id, match))
        return True

    def list_agents(self):
        from switchboard.herdr import Agent as _A
        if self.list_error:
            raise self.list_error
        return [_A(name=n, pane_id="w1:p0", state=st, bound=n not in self.evicted)
                for n, st in self.states_by_name.items()]

    def get_agent(self, name):
        """One name out of `list_agents`, which is exactly what the real one is
        (`Herdr.get_agent` — the same reading, narrowed). Not a capability of its own:
        `states_by_name` is still the only place a state comes from here."""
        return next((a for a in self.list_agents() if a.name == name), None)

    def create_worktree(self, branch, *, base="main", cwd=None, label=None):
        """A herdr that CAN fork.

        It has to be able to: the fork rule sends every child of a parent without a
        worktree to `_fork_for`, and a fork that fails now refuses the spawn rather than
        quietly putting the child in its parent's checkout (`ForkFailed`). A fake that
        cannot fork would make most of this file a test of that refusal.

        Real workspace identity — one workspace per branch, a second create refused — is
        `test_workspace`'s FakeHerdr. This one only needs to hand back the shape.
        """
        self._n += 1
        self.bases.append((branch, base))
        path = Path(self._wt.name) / branch
        path.mkdir(parents=True, exist_ok=True)     # a checkout anything can chdir into
        return {"workspace": {"workspace_id": f"wt{self._n}", "label": branch,
                              "worktree": {"checkout_path": str(path)}},
                "worktree": {"path": str(path), "branch": branch},
                "root_pane": {"pane_id": f"wt{self._n}:p1"}}

    def create_workspace(self, label, *, cwd=None, focus=False, env=None):
        self._ws = getattr(self, "_ws", 100) + 1
        self.workspaces.append(label)
        self.workspace_envs.append(dict(env or {}))
        return {"workspace": {"workspace_id": f"w{self._ws}"},
                "root_pane": {"pane_id": f"w{self._ws}:p1"}}
    def send_keys(self, name, *keys): self.keys.append((name, keys))
    def notify(self, text): self.notifications.append(text)
    def report_state(self, pane, name, state, seq, **kw): self.states.append((name, state, pane))
    def report_session(self, pane, name, sid, seq, **kw): pass
    def release_agent(self, pane, name, seq): pass
    def close_pane(self, pane): self.closed.append(pane)


class RestoreCleanupHerdr(FakeHerdrAPI):
    """Pane topology/process answers for restore-cleanup decision tests."""

    def __init__(self):
        super().__init__()
        self.restore_panes: list[dict] = []
        self.restore_shells: dict[str, Optional[int]] = {}

    def pane_list(self):
        return list(self.restore_panes)

    def pane_shell(self, pane):
        return self.restore_shells.get(pane)


class RestoreCleanupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        self.db = store.connect(path=self.repo / "state.db")
        self.h = RestoreCleanupHerdr()
        self.b = Broker(self.db, self.h, repo=self.repo)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def _agent(self, name="agent", pane="w1:p1", board=None):
        """The two ids a restore is entitled to close, recorded the way a spawn records
        them: the agent's own pane on the row, its board's in `meta`."""
        if board:
            self.db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
                            (f"board_pane:{name}", board))
            self.db.commit()
        return {"name": name, "pane_id": pane}

    def test_only_agents_the_restart_took_out_are_offered(self):
        self.h.started_at = lambda: 1_000_000.0
        for name, pane, terminal in (("long-dead", "w1:p1", "t1"), ("exited", "w1:p2", "t2"),
                                     ("lost", "w1:p3", "t3")):
            store.create_agent(self.db, name=name, role="worker", session_id=name,
                               cwd=str(self.repo), pane_id=pane, terminal_id=terminal)
        self.db.execute("UPDATE agents SET state='failed', ended_at=500000 "
                        "WHERE name='long-dead'")
        self.h.restore_panes = [
            {"pane_id": "w1:p2", "terminal_id": "t2", "cwd": str(self.repo)},
            {"pane_id": "w1:p3", "terminal_id": "t9", "cwd": str(self.repo)}]
        self.h.restore_shells = {"w1:p2": 1, "w1:p3": 2}
        self.assertEqual(
            list(self.b.restore_sweep(dry_run=True, after_restart=True)), ["lost"])

    def test_restore_cleanup_takes_this_agent_s_own_panes_and_no_others(self):
        """The tightening, and the whole reason it matters now: an idle shell in the same
        workspace and checkout may be an unrelated agent's leftover — or Andrew's own
        terminal parked in that checkout — and a herdr restart now runs this cleanup with
        nobody watching it (`collector.run_auto_restore`).

        Pane ids survive a herdr restart (measured against an isolated herdr 0.8.2:
        `kill -9` the server, restart, every pane back with its id, workspace and cwd, only
        `terminal_id` new), so the ids we recorded still name the panes to take.
        """
        cwd = str(self.repo)
        self.h.restore_panes = [
            {"pane_id": "w1:p1", "workspace_id": "ws", "cwd": cwd},   # the agent's
            {"pane_id": "w1:p2", "workspace_id": "ws", "cwd": cwd},   # its board
            {"pane_id": "w1:p9", "workspace_id": "ws", "cwd": cwd},   # somebody else's
        ]
        self.h.restore_shells = {"w1:p1": 101, "w1:p2": 102, "w1:p9": 103}

        self.b._close_restore_panes(self._agent(board="w1:p2"), "ws", cwd)

        self.assertEqual(sorted(self.h.closed), ["w1:p1", "w1:p2"])

    def test_restore_cleanup_closes_only_idle_matching_workspace_cwd(self):
        """The three checks that stand between a recorded id and a pane herdr has since
        handed to somebody else. Each refuses on its own."""
        cwd = str(self.repo)
        self.h.restore_panes = [
            {"pane_id": "idle", "workspace_id": "ws", "cwd": cwd},
            {"pane_id": "live", "workspace_id": "ws", "cwd": cwd},
            {"pane_id": "wrong-cwd", "workspace_id": "ws", "cwd": "/other"},
            {"pane_id": "wrong-workspace", "workspace_id": "other", "cwd": cwd},
        ]
        self.h.restore_shells = {"idle": 101, "live": None, "wrong-cwd": 102,
                                 "wrong-workspace": 103}

        for pane in ("idle", "live", "wrong-cwd", "wrong-workspace"):
            self.b._close_restore_panes(self._agent(pane=pane), "ws", cwd)

        self.assertEqual(self.h.closed, ["idle"])

    def test_the_new_tab_is_made_before_the_old_panes_are_closed(self):
        """A workspace whose last pane closes is destroyed by herdr, so closing this
        agent's pair first empties the space the restore is aiming at.

        Measured on herdr 0.8.2 with a real agent, before this order was fixed: both panes
        closed, `tab create --workspace w6A` came back `workspace_not_found`, the id was
        purged from every row holding it, and the agent came back in a bare tab — losing
        the placement `_restore_tab` exists to keep.
        """
        cwd = str(self.repo)
        order: list = []
        self.h.restore_panes = [{"pane_id": "w1:p1", "workspace_id": "w1", "cwd": cwd},
                                {"pane_id": "w1:p2", "workspace_id": "w1", "cwd": cwd}]
        self.h.restore_shells = {"w1:p1": 101, "w1:p2": 102}
        create, close = self.h.create_tab, self.h.close_pane
        self.h.create_tab = lambda **kw: (order.append("create"), create(**kw))[1]
        self.h.close_pane = lambda pane: (order.append(f"close {pane}"), close(pane))[1]

        row = self._agent(pane="w1:p1", board="w1:p2")
        row["workspace"] = "space"
        self.b._restore_tab(row, "w1", cwd)

        self.assertEqual(order, ["create", "close w1:p1", "close w1:p2"])

    def test_restore_cleanup_close_failure_is_nonfatal(self):
        cwd = str(self.repo)
        self.h.restore_panes = [{"pane_id": "idle", "workspace_id": "ws", "cwd": cwd}]
        self.h.restore_shells = {"idle": 101}

        def refuse(_pane):
            raise HerdrError("connection_refused", "herdr unavailable")

        self.h.close_pane = refuse
        self.b._close_restore_panes(self._agent(pane="idle"), "ws", cwd)

        self.assertEqual(self.h.closed, [])
        event = store.recent_events(self.db, agent="agent")[0]
        self.assertEqual(event["kind"], "restore_stale_pane_close_failed")


class EvictingHerdr(FakeHerdrAPI):
    """A herdr that charges the real price for reporting state.

    `pane report-agent` replaces the pane's named agent with a source-reported record, and
    a reported record is not a target — `agent prompt <name>` answers agent_not_found from
    then on, permanently (`Herdr.report_state` carries the measurement). The pane stays in
    `agent list`, which is why `_binding_lost` can tell this apart from a dead agent, so
    `states_by_name` is left alone.

    Only the tests that are about that price use this. Everywhere else the plain fake keeps
    reporting free, which is what makes those tests about their own subject.
    """

    def report_state(self, pane, name, state, seq, **kw):
        super().report_state(pane, name, state, seq, **kw)
        self.unreachable.add(name)


class SilentSessionHerdr(FakeHerdrAPI):
    """The herdr that is actually installed: `agent start` names no session.

    The plain fake hands one back, which is convenient everywhere else and is not what
    0.8.x does — checked against every stored reply in the live store's event log. Only
    the tests about where a session id comes from when herdr supplies none use this.
    """

    def start_agent(self, name, pane, **kw):
        a = super().start_agent(name, pane, **kw)
        return replace(a, session_id="")


def no_checkout(db, *names):
    """Make these rows NOT RESTORABLE, so an absence is written off as a real end.

    Liveness is three-valued since wave 4 (`status.liveness`, migration_sb_v2.md §9): a
    session herdr no longer lists is `restorable` while its checkout is still on disk, and
    only the other half is ever written back as `failed`. A test that wants a reaped row
    therefore has to say which half it is about, and the checkout is the durable
    difference — the one thing `restore` cannot rebuild.
    """
    for n in names:
        db.execute("UPDATE agents SET cwd=? WHERE name=?", ("/nonexistent/checkout", n))
    db.commit()


def reap_gone(db, h, *names):
    """Get an absent agent recorded as `failed` — two readings, a grace window apart.

    One `agent list` that comes back short only remembers the absence now; it takes a
    second look past `GONE_CONFIRM_GRACE` to write the verdict (`status._confirmed_gone`).
    Every test here that wants a reaped row wants both, and none of them care about the
    debounce itself — that is `test_status`'s subject.

    `names` are put out of restore's reach first (`no_checkout`), because since wave 4 a
    reading that comes back short is not on its own an end: an agent whose checkout is
    still there is `restorable` and nothing is written about it at all.
    """
    if names:
        no_checkout(db, *names)
    status.collect(db, h)
    status.collect(db, h, now=store.now() + int(status.GONE_CONFIRM_GRACE) + 1)


class BrokerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        # `.resolve()`, because the code under test resolves the main checkout before it
        # names it (see `_refuse_outside_main_checkout`). On macOS the temp root is
        # `/var/...`, a symlink to `/private/var/...`, so an assertion built from an
        # unresolved `self.repo` compares the two spellings of one path — and only passes
        # there because `/var/X` happens to be a substring of `/private/var/X`.
        self.repo = Path(self.tmp.name).resolve()
        # Point the global model config at a path inside the temp repo, i.e. at nothing.
        # Without this, a models.toml in the developer's own ~/.config decides what tier
        # the spawn assertions below see, and the suite passes or fails per machine.
        env = mock.patch.dict(
            os.environ, {"SWITCHBOARD_MODELS_CONFIG": str(self.repo / "none.toml")})
        env.start()
        self.addCleanup(env.stop)
        self.db = store.connect(path=self.repo / "state.db")
        self.h = FakeHerdrAPI()
        self.b = Broker(self.db, self.h, repo=self.repo)

    def tearDown(self):
        self.db.close(); self.tmp.cleanup()

    def restart_sb(self):
        """The next `sb` command is a new PROCESS, and herdr's answer is cached for the
        life of one. A test that reuses a Broker across two invocations is reading the
        world as it stood during the first."""
        self.b = Broker(self.db, self.h, repo=self.repo)
        return self.b

    def message_bodies(self, who):
        """Durable record, including mail already carried inline and marked read."""
        return [r["body"] for r in self.db.execute(
            "SELECT body FROM messages WHERE to_agent=? ORDER BY id", (who,)).fetchall()]

    # -- identity --------------------------------------------------------

    def test_whoami_is_human_outside_a_pane(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(self.b.whoami(), HUMAN)

    def test_a_finished_agent_is_still_itself(self):
        """Reporting done ends a TURN, not an existence.

        Resolving a finished agent to HUMAN made it attribute its messages to the human
        and be unable to call `sb done` at all. Observed in the wild with an agent given a
        follow-up task after reporting done.
        """
        store.create_agent(self.db, name="w", role="worker", pane_id="w1:p9")
        store.set_state(self.db, "w", "done")
        with mock.patch.dict(os.environ, {"HERDR_PANE_ID": "w1:p9"}, clear=True):
            self.assertEqual(self.b.whoami(), "w")
        a = store.get_agent(self.db, "w")
        self.assertIsNone(a["ended_at"])                  # revived: it is working again
        self.assertEqual(a["state"], "working")

    def test_session_id_wins_over_a_recycled_pane(self):
        """Pane ids are recycled once a pane closes; a stale row must not capture a new
        agent, so the unambiguous key is preferred."""
        store.create_agent(self.db, name="old", role="worker", pane_id="w1:p9",
                           session_id="sess-old")
        store.set_state(self.db, "old", "done")
        store.create_agent(self.db, name="new", role="worker", pane_id="w1:p9",
                           session_id="sess-new")
        with mock.patch.dict(os.environ, {"HERDR_PANE_ID": "w1:p9",
                                          "CLAUDE_CODE_SESSION_ID": "sess-new"}, clear=True):
            self.assertEqual(self.b.whoami(), "new")

    # -- delegate --------------------------------------------------------

    def test_delegate_lands_in_the_callers_own_workspace(self):
        """An empty workspace id means "wherever herdr is focused" — which is whatever
        was focused last, so a child would land in a stranger's workspace.

        Delegated by a parent that HAS a worktree, because that is the case with a tab in
        it: a parent without one forks, and a forked child gets the fresh workspace's own
        root pane rather than a tab anywhere.
        """
        self.h.tabs = []
        store.create_agent(self.db, name="lead", role="lead", workspace="api",
                           branch="api", cwd=str(self.repo))
        with mock.patch.dict(os.environ, {"HERDR_WORKSPACE_ID": "w1"}, clear=False):
            self.b.delegate("t", topic="t", role="worker", me="lead")
        self.assertEqual(self.h.tabs[-1], "w1")

    def test_delegate_records_parent_and_pokes_with_the_task(self):
        name = self.b.delegate("compute 2+2", topic="t", role="worker", me="orch")
        a = store.get_agent(self.db, name)
        self.assertEqual(a["parent"], "orch")
        self.assertEqual(a["session_id"], f"sess-{name}")
        self.assertIn((name, "compute 2+2"), self.h.prompts)

    def _shared_writer_parent(self) -> str:
        """A non-top lead with the capabilities needed for a shared writer fan-out."""
        store.create_agent(self.db, name="fanout-lead", role="lead",
                           workspace="fanout-lead", branch="fanout-lead",
                           cwd=str(self.repo))
        store.seed_capabilities(self.db, "fanout-lead", [
            broker_mod.CAP_SPAWN, broker_mod.CAP_FORK, broker_mod.CAP_WRITE_TRACKED,
        ])
        return "fanout-lead"

    def _capture_delegate(self, *, parent: str, topic: str, isolation=None) -> str:
        out = io.StringIO()
        kwargs = dict(task="t", topic=topic, role="worker", me=parent)
        if isolation is not None:
            kwargs["isolation"] = isolation
        with contextlib.redirect_stdout(out):
            self.b.delegate(**kwargs)
        return out.getvalue()

    def test_the_second_shared_writer_gets_a_nudge_before_provider_spawn(self):
        parent = self._shared_writer_parent()
        self._capture_delegate(parent=parent, topic="first")
        out = io.StringIO()
        seen_at_provider = []
        start = self.h.start_agent

        def start_after_nudge(*args, **kwargs):
            seen_at_provider.append("shared work may clobber" in out.getvalue())
            return start(*args, **kwargs)

        self.h.start_agent = start_after_nudge
        with contextlib.redirect_stdout(out):
            self.b.delegate("t", topic="second", role="worker", me=parent)

        self.assertIn("Separate PRs need separate branches", out.getvalue())
        self.assertEqual(seen_at_provider, [True])

    def test_a_single_shared_writer_gets_no_fan_out_nudge(self):
        out = self._capture_delegate(parent=self._shared_writer_parent(), topic="only")
        self.assertNotIn("Separate PRs need separate branches", out)

    def test_an_explicitly_isolated_writer_suppresses_the_fan_out_nudge(self):
        parent = self._shared_writer_parent()
        for topic in ("shared-one", "shared-two"):
            child = f"worker-{topic}"
            store.create_agent(self.db, name=child, role="worker", parent=parent,
                               workspace=parent, branch=parent, cwd=str(self.repo))
            store.seed_capabilities(self.db, child, [broker_mod.CAP_WRITE_TRACKED])
        out = self._capture_delegate(parent=parent, topic="isolated", isolation="own")
        self.assertNotIn("Separate PRs need separate branches", out)

    def test_role_selects_a_model_tier(self):
        """A role names a tier; what reaches the CLI is that tier's resolved flags.

        Effort rides along — the bug this replaces passed only the model id, so a tier's
        effort was silently dropped on every spawn.
        """
        self.b.delegate("t", topic="t", role="researcher", me="orch")   # cheap
        self.assertEqual(self.h.started[0]["model_args"],
                         ["--model", "claude-sonnet-5-5", "--effort", "medium"])

    def test_an_explicit_model_is_a_tier_name_too(self):
        """`--model strong` must be resolved, not handed to the CLI as a model id."""
        self.b.delegate("t", topic="t", role="worker", model="strong", me="orch")
        self.assertEqual(self.h.started[0]["model_args"],
                         ["--model", "claude-opus-5-5", "--effort", "medium"])

    def test_a_codex_tier_is_inherited_by_a_child_that_names_none(self):
        """A DeepSeek agent's whole subtree runs on DeepSeek, without anyone retyping it.

        The caller's own `--model` is on its row (`agents.tier`); a spawn that names no
        tier of its own takes it, and records it again — which is what carries the pin to
        the grandchildren.
        """
        # A real repo, because a codex spawn writes its `CODEX_HOME` under the store dir
        # and the store dir is found from the shared `.git` — the one thing this spawn
        # needs from disk that a claude one does not.
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.repo,
                       capture_output=True)
        store.create_agent(self.db, name="ds", role="lead", tier="deepseek",
                           cwd=str(self.repo))
        name = self.b.delegate("t", topic="t", role="worker", me="ds")
        self.assertEqual(self.h.started[0]["provider"], "codex")
        self.assertEqual(self.h.started[0]["model"], "deepseek-v4-flash")
        self.assertEqual(store.get_agent(self.db, name)["tier"], "deepseek")

    def test_a_claude_tier_is_not_inherited(self):
        """Only `codex_provider` tiers are sticky. A claude tier says which model to think
        with, and a child still gets its own role's — the behaviour before the codex tiers
        existed, deliberately unchanged."""
        store.create_agent(self.db, name="boss", role="lead", tier="strong",
                           cwd=str(self.repo))
        name = self.b.delegate("t", topic="t", role="researcher", me="boss")
        self.assertEqual(self.h.started[0]["model_args"],
                         ["--model", "claude-sonnet-5-5", "--effort", "medium"])   # researcher's own
        self.assertIsNone(store.get_agent(self.db, name)["tier"])

    def test_an_explicit_model_beats_an_inherited_codex_tier(self):
        """Inheritance is a default, not an override: what the caller TYPED still wins."""
        # A real repo for the same reason the inheritance test above gives: if this ever
        # regresses into a codex spawn, the failure should be the assertion below and not
        # a `not inside a git repo` from the `CODEX_HOME` the spawn would then need.
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.repo,
                       capture_output=True)
        store.create_agent(self.db, name="ds", role="lead", tier="deepseek",
                           cwd=str(self.repo))
        name = self.b.delegate("t", topic="t", role="worker", model="strong", me="ds")
        self.assertEqual(self.h.started[0]["model_args"],
                         ["--model", "claude-opus-5-5", "--effort", "medium"])
        self.assertEqual(store.get_agent(self.db, name)["tier"], "strong")

    def test_a_spawn_names_its_agent_in_its_pane_s_environment(self):
        """`SB_AGENT` for EVERY agent, whatever the provider, and before `agent start`
        types the provider's command line into that shell.

        Asserted on the READY-PANE command rather than on `--env`, because that is the one
        channel every pane has: `--env` reaches every pane switchboard creates, and the
        root pane of a forked worktree is handed over ready-made by a `worktree create`
        that takes no `--env` at all. The export covers that one and costs nothing where
        `--env` already did the job.
        """
        name = self.b.delegate("t", topic="t", role="worker", me="orch")
        typed = " ".join(cmd for _, cmd in self.h.pane_prompts)
        self.assertIn(f"export SB_AGENT={name}", typed)

    def test_unknown_role_is_refused_before_a_spawn(self):
        """A typo cannot silently become a worker-shaped custom role."""
        with self.assertRaises(ValueError) as cm:
            self.b.delegate("t", topic="t", role="wizard", me="orch")
        self.assertIn("sb roles", str(cm.exception))
        self.assertEqual(self.h.started, [])

    def test_unique_role_spelling_variant_resolves_to_the_configured_role(self):
        name = self.b.delegate("t", topic="t", role="RE_VIEWER", me="orch")
        self.assertEqual(store.get_agent(self.db, name)["role"], "reviewer")

    # -- a spawn is not a success until the task is in ----------------------

    def test_a_task_that_never_arrives_fails_the_spawn_loudly(self):
        """The bug that quietly lost agents: `delegate` returned a name for an agent whose
        task was never delivered, so the caller believed it had delegated and the work was
        done by nobody. See BUILD-PLAN item 1.1."""
        self.h.undeliverable.add("ghost")
        with self.assertRaises(TaskUndelivered) as cm:
            self.b.delegate("do the thing", role="worker", name="ghost", me="orch")
        self.assertEqual(cm.exception.name, "ghost")
        self.assertIn("ghost", str(cm.exception))

    def test_an_agent_with_no_task_is_not_recorded_as_working(self):
        """It started, so it is not a husk — but it is not doing the work either, and a
        row saying `working` is the lie the whole fix exists to stop telling."""
        self.h.undeliverable.add("ghost")
        with self.assertRaises(TaskUndelivered):
            self.b.delegate("t", role="worker", name="ghost", me="orch")
        a = store.get_agent(self.db, "ghost")
        self.assertEqual(a["state"], "failed")
        self.assertTrue(a["pane_id"])          # something IS in that pane; keep the handle
        self.assertTrue(a["session_id"])
        kinds = [e["kind"] for e in store.recent_events(self.db, limit=50)]
        self.assertIn("task_undelivered", kinds)

    def test_an_unconfirmed_delivery_to_a_working_agent_is_not_a_failed_spawn(self):
        """The false failure: `sb delegate` exited 1 for an agent that was doing the work.

        The confirmation is the child's own transcript and the child flushes it when it
        feels like it — 35 s late, measured, under a six-way fan-out. Twice in a 42-agent
        acceptance run the spawn called that a lost task, recorded the agent `failed`, and
        told the caller to respawn the work and `sb cleanup --force` the pane. Both agents
        were running. An agent herdr has in a turn is not the dead pane that error
        describes, so it is returned with the caveat instead of raised over.
        """
        self.h.undeliverable.add("ghost")
        self.h.states_by_name["ghost"] = "working"
        name = self.b.delegate("do the thing", role="worker", name="ghost", me="orch")
        self.assertEqual(name, "ghost")
        a = store.get_agent(self.db, "ghost")
        self.assertEqual(a["state"], "working")        # never stamped over
        self.assertIsNone(a["ended_at"])
        note = self.b.delivery_note
        self.assertIn("not confirmed", note)           # and the caller is told so
        self.assertNotIn("--force", note)              # but not told to kill it
        kinds = [e["kind"] for e in store.recent_events(self.db, limit=50)]
        self.assertIn("task_unconfirmed", kinds)
        self.assertNotIn("task_undelivered", kinds)

    def test_an_agent_that_reported_done_is_never_recorded_failed(self):
        """The sharpest case in the acceptance run, to the second.

        `a4f5` wrote `done` with its summary at 05:02:32 and the spawn overwrote the row
        with `failed` at 05:02:33 — after which `sb status` printed the contradiction on
        two lines of one row and `sb cleanup` refused the row because "nobody reported
        this end". A row that says `done` was written BY the agent, through `sb`; it
        cannot have reported an end it never ran to.
        """
        class ReportsWhileWeWait(FakeHerdrAPI):
            """The child, not herdr: it finishes and reports mid-delivery, which is
            exactly the one-second race that was measured."""

            def __init__(self, db):
                super().__init__()
                self.db = db

            def deliver(self, name, text, *, proof=None, **kw):
                store.set_state(self.db, name, "done")
                super().deliver(name, text, proof=proof, **kw)

        self.h = ReportsWhileWeWait(self.db)
        self.h.undeliverable.add("ghost")
        self.b = Broker(self.db, self.h, repo=self.repo)
        name = self.b.delegate("do the thing", role="worker", name="ghost", me="orch")
        self.assertEqual(name, "ghost")
        self.assertEqual(store.get_agent(self.db, "ghost")["state"], "done")
        self.assertIn("reported done", self.b.delivery_note)

    def test_a_task_that_landed_just_too_late_is_not_a_failed_spawn(self):
        """The 0.9-second false negative: proof on disk, deadline already past.

        `deliver` polls for the task in the child's transcript and gives up on a clock;
        herdr's own state lags a prompt submitted a second ago and the row is not yet
        `done`. So both of the safety net's old questions answer no while the words are
        sitting in the child's transcript — measured, written at 00:16:32.619Z with the
        spawn giving up at 00:16:33.475Z. The safety net has to read the same evidence
        `deliver`'s proof reads, or a running agent is stamped gone.
        """
        home = Path(self.tmp.name) / "latehome"

        class WritesTheTranscriptTooLate(FakeHerdrAPI):
            """The child, not herdr: it submits the task while delivery is timing out,
            which is the whole of the race."""

            def deliver(self, name, text, *, proof=None, **kw):
                cwd = store.get_agent(broker_self.db, name)["cwd"]
                d = home / ".claude" / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", cwd)
                d.mkdir(parents=True, exist_ok=True)
                (d / "sess.jsonl").write_text(json.dumps({
                    "type": "user",
                    "message": {"role": "user", "content": text},
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }) + "\n")
                super().deliver(name, text, proof=proof, **kw)

        broker_self = self
        self.h = WritesTheTranscriptTooLate()
        self.h.undeliverable.add("ghost")          # every send timed out
        self.b = Broker(self.db, self.h, repo=self.repo)
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            name = self.b.delegate("do the thing", role="worker", name="ghost", me="orch")
        self.assertEqual(name, "ghost")
        a = store.get_agent(self.db, "ghost")
        self.assertEqual(a["state"], "working")    # never stamped gone
        self.assertIn("transcript", self.b.delivery_note)
        kinds = [e["kind"] for e in store.recent_events(self.db, limit=50)]
        self.assertIn("task_unconfirmed", kinds)
        self.assertNotIn("task_undelivered", kinds)

    def test_a_transcript_that_holds_nothing_still_fails_the_spawn(self):
        """The other side of the same line: a real transcript directory, and no task in
        it, is still a lost task. The new check must not be a way to pass by existing."""
        home = Path(self.tmp.name) / "emptyhome"
        self.h.undeliverable.add("ghost")
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            with self.assertRaises(TaskUndelivered):
                self.b.delegate("do the thing", role="worker", name="ghost", me="orch")
        self.assertEqual(store.get_agent(self.db, "ghost")["state"], "failed")

    def test_delivery_is_confirmed_against_the_childs_own_transcript(self):
        """The wiring only the broker can get right: WHOSE record proves the delivery.

        `deliver` is handed a callable, and the callable has to look in the child's own
        checkout — the transcript bucket is keyed by cwd, so a proof pointed anywhere
        else would answer for some other agent, or for nobody.
        """
        name = self.b.delegate("do the thing", topic="t", role="worker", me="orch")
        who, proof = self.h.proofs[-1]
        self.assertEqual(who, name)
        self.assertIsNotNone(proof)

        cwd = store.get_agent(self.db, name)["cwd"]
        home = Path(self.tmp.name) / "fakehome"
        now = time.time()
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            self.assertFalse(proof(now))       # nothing submitted anywhere yet
            d = home / ".claude" / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", cwd)
            d.mkdir(parents=True)
            (d / "sess.jsonl").write_text(json.dumps({
                "type": "user",
                "message": {"role": "user", "content": "do the thing"},
                "timestamp": datetime.fromtimestamp(now, tz=timezone.utc).isoformat(),
            }) + "\n")
            self.assertTrue(proof(now - 1))

    def _transcript(self, home: Path, cwd: str, session_id: str, text: str) -> Path:
        """A Claude Code transcript for `session_id`, holding `text` as a submitted turn.

        Stamped AHEAD of now — the record's own timestamp and the file's mtime with it.
        In life the child writes this record AFTER the send, so the scan's floor is always
        behind it; a fixture written before `delegate` is only inside the window while the
        machine gets from here to `delegate`'s own `time.time()` within
        `output._CLOCK_SLOP`. That is five seconds, and a `pytest -n auto` box hands them
        out — measured at 0.2 s idle and 1.8 s under load on twenty cores, so it is the
        machine that decides, which is what made these tests flaky. Past the floor the
        scan reads nothing, the row keeps a null session, and the failure says `None !=
        'sess-first'` about a clock rather than about the wiring.

        Whether a turn OLDER than the send is refused is `test_output`'s subject and stays
        there entirely — `test_the_same_words_in_an_older_turn_are_not_this_delivery` and
        `test_a_transcript_untouched_since_the_send_is_not_read_at_all`. What these tests
        are about is which transcript the captured id comes from.
        """
        at = time.time() + 3600      # an hour: no stall between here and the send crosses it
        d = home / ".claude" / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", cwd)
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"{session_id}.jsonl"
        p.write_text(json.dumps({
            "type": "user",
            "message": {"role": "user", "content": text},
            "timestamp": datetime.fromtimestamp(at, tz=timezone.utc).isoformat(),
        }) + "\n")
        os.utime(p, (at, at))
        return p

    def test_a_spawn_records_the_session_before_the_agent_runs_anything(self):
        """The gap two agents were permanently lost through on 2026-08-16.

        `session_id` is otherwise written only by `_claim_session`, off the agent's own
        first `sb` command — so an agent killed, interrupted or superseded before it ran
        one had no session on its row and `sb restore` had nothing to restore. The
        delivery proof has already found the right transcript by content; this keeps it.
        """
        self.b = Broker(self.db, SilentSessionHerdr(), repo=self.repo)
        store.create_agent(self.db, name="orch", role="lead", cwd=str(self.repo),
                           workspace="ws", branch="ws")
        home = Path(self.tmp.name) / "home-capture"
        self._transcript(home, str(self.repo), "sess-from-transcript", "do the thing")
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            name = self.b.delegate("do the thing", topic="t", role="worker", me="orch")
        # Nothing here ran `sb` as the child: the id came from its transcript.
        self.assertEqual(store.get_agent(self.db, name)["session_id"],
                         "sess-from-transcript")

    def test_two_children_in_one_cwd_each_get_their_own_session(self):
        """`delegate` shares one cwd between a parent and all its children, so the
        transcript bucket holds several live sessions at once. Matching on the task text
        is what keeps a child from claiming its sibling's session — the shape that made
        after-the-fact recovery by cwd plus timing unsound."""
        self.b = Broker(self.db, SilentSessionHerdr(), repo=self.repo)
        store.create_agent(self.db, name="orch", role="lead", cwd=str(self.repo),
                           workspace="ws", branch="ws")
        home = Path(self.tmp.name) / "home-siblings"
        self._transcript(home, str(self.repo), "sess-first", "review the design")
        self._transcript(home, str(self.repo), "sess-second", "rewrite the parser")
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            one = self.b.delegate("review the design", topic="t", role="worker", me="orch")
            two = self.b.delegate("rewrite the parser", topic="t", role="worker", me="orch")
        self.assertEqual(store.get_agent(self.db, one)["session_id"], "sess-first")
        self.assertEqual(store.get_agent(self.db, two)["session_id"], "sess-second")

    def test_a_session_herdr_reported_itself_is_not_overwritten(self):
        """If herdr ever starts answering with a real session id, its answer wins: this
        is a fallback for the hole, not a second opinion about a filled column."""
        home = Path(self.tmp.name) / "home-noclobber"
        store.create_agent(self.db, name="orch", role="lead", cwd=str(self.repo),
                           workspace="ws", branch="ws")
        self._transcript(home, str(self.repo), "sess-from-transcript", "do the thing")
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            name = self.b.delegate("do the thing", topic="t", role="worker", me="orch")
        self.assertEqual(store.get_agent(self.db, name)["session_id"], f"sess-{name}")

    def test_as_prompt_overrides_the_role_prompt(self):
        self.b.delegate("t", topic="t", role="worker", me="orch",
                        as_prompt="You are a haiku critic.")
        joined = " ".join(self.h.started[0]["prompts"])
        self.assertIn("haiku critic", joined)

    def test_a_role_nobody_defined_refuses_the_spawn_and_starts_nothing(self):
        """The vocabulary refusal where it actually costs something. A typo used to spawn:
        the unknown name inherited the fallback's profile and kept itself as the label, so
        the fleet gained an agent with a worker's authority under a role that exists
        nowhere. It is refused now, before herdr is touched and before a row is written,
        and the refusal names the near miss."""
        with self.assertRaises(ValueError) as cm:
            self.b.delegate("t", topic="t", role="wroker", me="orch")
        self.assertIn("wroker", str(cm.exception))
        self.assertIn("worker", str(cm.exception))
        self.assertEqual(self.h.started, [])
        self.assertEqual(store.live_agents(self.db), [])

    def test_the_manifest_reports_the_delivery_the_resolved_provider_uses(self):
        """Phase 1's renderer follows the real assembly, and assembly is provider-specific:
        a claude agent gets one flattened system-prompt file, a codex agent gets fragments
        in its own `AGENTS.md`. Rendering the same role twice, once per provider, is what
        proves the manifest reads the resolved spec rather than restating a constant."""
        claude = self.b.effective_instructions(role="worker")
        codex = self.b.effective_instructions(role="worker", model="gpt-5.6-sol")
        self.assertEqual(claude["resolved"]["provider"], "claude")
        self.assertEqual(codex["resolved"]["provider"], "codex")
        self.assertIn("--append-system-prompt-file",
                      claude["delivery"]["standing_instructions"])
        self.assertIn("AGENTS.md", codex["delivery"]["standing_instructions"])
        self.assertNotEqual(claude["rendered"], codex["rendered"])
        self.assertEqual(claude["delivery"]["characters"], len(claude["rendered"]))
        self.assertEqual(codex["delivery"]["characters"], len(codex["rendered"]))

    def test_instruction_renderer_is_the_live_spawn_assembly_without_the_spawn(self):
        store.create_agent(self.db, name="orch", role="lead", workspace="ws",
                           branch="ws", cwd=str(self.repo))
        manifest = self.b.effective_instructions(
            role="worker", name="worker-t", parent="orch", workspace="ws",
            path=self.repo, task="t")
        self.assertEqual(self.h.started, [])
        # The LABELLED sections, because that is what the spawn is handed: the two paths
        # share `broker.labelled_segments`, and comparing bare texts here would pass while
        # the live spawn delivered a shape the preview never showed (INV-62).
        expected = broker_mod.labelled_segments(manifest["segments"])
        self.b.delegate("t", topic="t", role="worker", me="orch")
        self.assertEqual(self.h.started[-1]["prompts"], expected)
        self.assertEqual(bodies(expected),
                         [s["text"] for s in manifest["segments"] if s["included"]])
        self.assertEqual(manifest["delivery"]["initial_task"],
                         "separate first user message")
        self.assertTrue(manifest["external_boundaries"])

    def test_every_role_and_provider_ends_its_standing_prompt_with_the_writing_rules(self):
        """The whole point of the `unslop` segment is "every single agent", so the guarantee
        is tested across the axes an agent can differ on: its role, and the provider that
        assembles its prompt. LAST is part of the guarantee too — a role prompt or a preset
        delivered after it would read as permission to ignore it."""
        for role in sorted(self.b.roles):
            for model in (None, "gpt-5.6-sol"):
                with self.subTest(role=role, model=model):
                    manifest = self.b.effective_instructions(role=role, model=model)
                    active = [s for s in manifest["segments"] if s["included"]]
                    self.assertEqual(active[-1]["kind"], "unslop")
                    self.assertEqual(active[-1]["condition"], "always")
                    self.assertIn("HOW YOU WRITE", manifest["rendered"])
                    self.assertIn("Cut AI tells", manifest["rendered"])

    def test_every_role_that_writes_code_carries_the_code_style_rules(self):
        """`code-style` is bound to `all`, so the guarantee is the same one `unslop` has and
        is tested on the same two axes: the role, and the provider that assembles the
        prompt. It is a global binding rather than a standing segment because it is prompt
        text a repo can replace by file, and it lands before `unslop` because prose rules
        are the ones that must read last."""
        for role in sorted(set(self.b.roles) - {"researcher", "reviewer"}):
            for model in (None, "gpt-5.6-sol"):
                with self.subTest(role=role, model=model):
                    manifest = self.b.effective_instructions(role=role, model=model)
                    active = [s for s in manifest["segments"] if s["included"]]
                    seg = next(s for s in active if s.get("binding") == "code-style")
                    self.assertEqual(seg["condition"], "global binding")
                    self.assertEqual(seg["ownership"], "switchboard-owned")
                    self.assertIn("do not use surrounding code as a quality standard",
                                  manifest["rendered"])
                    self.assertLess(active.index(seg),
                                    next(i for i, s in enumerate(active)
                                         if s["kind"] == "unslop"))

    def test_a_repo_rewords_the_writing_rules_like_any_other_prompt_entry(self):
        """It lives in `prompts.toml` rather than a file of its own so that a repo can
        replace it by entry, and so the manifest says whose text an agent is reading. A
        rule an agent cannot trace to a file is one it cannot argue with."""
        sw = self.repo / ".switchboard"
        sw.mkdir(parents=True, exist_ok=True)
        (sw / "prompts.toml").write_text('[spawn]\nunslop = "Write plainly."\n')
        segment = next(s for s in self.b.effective_instructions(role="worker")["segments"]
                       if s["kind"] == "unslop")
        self.assertEqual(segment["text"], "Write plainly.")
        self.assertEqual(segment["ownership"], "external-to-switchboard")
        self.assertEqual(segment["source"], str(sw / "prompts.toml"))

    def test_instruction_renderer_distinguishes_binding_and_caller_provenance(self):
        preset_dir = self.repo / ".switchboard" / "presets"
        preset_dir.mkdir(parents=True)
        (preset_dir / "local-rule.md").write_text("Repository rule.\n")
        manifest = self.b.effective_instructions(
            role="reviewer", as_prompt="Custom disposition.",
            with_=["one-off instruction", "local-rule"])
        role_prompt = next(s for s in manifest["segments"] if s["kind"] == "ad-hoc-prompt")
        literal = next(s for s in manifest["segments"]
                       if s.get("binding") == "one-off instruction")
        evidence = next(s for s in manifest["segments"] if s.get("binding") == "evidence")
        report_bug = next(s for s in manifest["segments"] if s.get("binding") == "@report-bug")
        local = next(s for s in manifest["segments"] if s.get("binding") == "local-rule")
        self.assertEqual(role_prompt["ownership"], "external-to-switchboard")
        self.assertEqual((literal["source"], literal["condition"], literal["ownership"]),
                         ("literal --with", "explicit --with", "external-to-switchboard"))
        self.assertEqual(evidence["condition"], "role binding:reviewer")
        self.assertEqual(report_bug["condition"], "global binding")
        self.assertEqual(report_bug["ownership"], "switchboard-owned")
        self.assertEqual(local["ownership"], "external-to-switchboard")
        self.assertEqual(local["source"], str(preset_dir / "local-rule.md"))

    # -- the inventory that is not prompt text (spec §8) --------------------

    def rules(self, *, kind: str = "guidance", key: str = "rule", **kw) -> dict:
        """The just-in-time rows of one preview, keyed by rule id or prompt name."""
        manifest = self.b.effective_instructions(**kw)
        return {r[key]: r for r in manifest["just_in_time"] if r["kind"] == kind}


    def test_the_manifest_reports_the_capability_seed_the_spawn_actually_writes(self):
        """A prompt inventory that lists only text describes half of what a spawn carries:
        the other half is what the agent may DO, and nothing in the manifest said. The
        assertion is against the seed the real spawn WROTE, not against a role bundle —
        a preview that agreed with the template and disagreed with the row would be worse
        than no preview at all."""
        store.create_agent(self.db, name="orch", role="lead", workspace="ws",
                           branch="ws", cwd=str(self.repo))
        manifest = self.b.effective_instructions(
            role="worker", name="worker-t", parent="orch")
        self.b.delegate("t", topic="t", role="worker", me="orch")
        self.assertEqual(manifest["capabilities"]["seed"],
                         sorted(store.held_capabilities(self.db, "worker-t")))
        self.assertFalse(manifest["capabilities"]["top"])
        self.assertEqual(manifest["capabilities"]["spawner"], "orch")

    def test_the_manifest_seed_is_the_full_template_whoever_spawns(self):
        """A spawn seeds the full role template now (§2.1), so the manifest's seed for a
        `lead` commissioned by a `worker` is the whole lead template — not narrowed by the
        worker's own set — and there is no "withheld by spawner" concept left to report."""
        store.create_agent(self.db, name="w", role="worker", cwd=str(self.repo))
        caps = self.b.effective_instructions(
            role="lead", name="lead-x", parent="w")["capabilities"]
        self.assertEqual(caps["seed"], self.b.seed_for("lead", False))
        self.assertEqual(set(caps["seed"]), set(caps["template"]))   # full template
        self.assertNotIn("withheld_by_spawner", caps)
        self.assertNotIn("spawner_passes", caps)

    def test_the_manifest_reports_later_grants_for_an_agent_that_has_them(self):
        """"Capability seed AND LATER GRANTS" — and a grant is a row with provenance, not
        a property of any template, so the only honest preview of one reads the rows of an
        agent that has it. `--name` naming a live agent is what makes that reachable."""
        store.create_agent(self.db, name="orch", role="lead", workspace="ws",
                           branch="ws", cwd=str(self.repo))
        # A capability this REPO mints: since #326 every shipped one is in every role's
        # seed, so a grant of one would be indistinguishable from the seed in this manifest.
        (self.repo / ".switchboard").mkdir(parents=True, exist_ok=True)
        (self.repo / ".switchboard" / "roles.toml").write_text(
            '[deployer]\ncapabilities = ["deploy"]\n')
        self.restart_sb()
        store.create_agent(self.db, name="orch2", role="deployer", workspace="ws",
                           branch="ws", cwd=str(self.repo), parent="orch")
        self.b.delegate("t", topic="t", role="worker", me="orch2")
        self.b.grant("worker-t", "deploy", me="orch2", reason="needs one helper")
        caps = self.b.effective_instructions(
            role="worker", name="worker-t", parent="orch2")["capabilities"]
        self.assertTrue(caps["live"])
        self.assertIn("deploy", caps["held"])
        self.assertNotIn("deploy", caps["seed"])
        self.assertEqual(
            [(g["capability"], g["granted_by"], g["reason"]) for g in caps["grants"]],
            [("deploy", "orch2", "needs one helper")])

    def test_the_manifest_lists_guidance_and_says_which_rows_can_reach_this_agent(self):
        """The ledger is deliberately NOT in the spawn prompt (`guidance.py`), which is
        exactly why it went missing from an inventory built around the concatenation. Four
        rows, one per way a row resolves at preview time: global fires on turn one, a
        capability key is answerable from the seed this same preview computed, a live-state
        key is not answerable at all, and another role's row is not this agent's business."""
        sw = self.repo / ".switchboard"
        sw.mkdir(parents=True, exist_ok=True)
        (sw / "guidance.toml").write_text(
            '[[rule]]\nid = "always"\ntext = "Global rule."\n\n'
            '[[rule]]\nid = "needs-fork"\nholds = ["fork"]\ntext = "Fork rule."\n\n'
            '[[rule]]\nid = "on-children"\n'
            'when = [{fact = "live_children", op = ">=", value = 1}]\n'
            'text = "Cohort rule."\n\n'
            '[[rule]]\nid = "reviewer-only"\nrole = "reviewer"\ntext = "Reviewer rule."\n')
        rows = self.rules(role="reviewer")
        self.assertTrue(rows["always"]["included"])
        self.assertEqual(rows["always"]["source"], str(sw / "guidance.toml"))
        self.assertEqual(rows["always"]["ownership"], "external-to-switchboard")
        self.assertTrue(rows["needs-fork"]["included"])        # every role is seeded `fork`
        self.assertFalse(rows["on-children"]["included"])
        self.assertIn("turn-conditional", rows["on-children"]["resolution"])
        self.assertIn("live_children >= 1", rows["on-children"]["condition"])
        self.assertIn("reviewer-only", rows)
        # Another role's row is not this agent's business. The capability-keyed row is
        # included for everybody since #326 — every role is seeded every shipped string —
        # so the row that resolves to "not yours" is the role-keyed one.
        worker = self.rules(role="worker")
        self.assertTrue(worker["needs-fork"]["included"])
        self.assertNotIn("reviewer-only", worker)

    def test_just_in_time_rows_never_enter_the_standing_prompt(self):
        """The one property the whole addition rests on. Guidance and doorbells are bought
        at the turn they apply to; a renderer that folded them into `rendered` would be
        describing the prompt the redesign exists to have stopped sending."""
        manifest = self.b.effective_instructions(role="lead")
        self.assertTrue(manifest["just_in_time"])
        for row in manifest["just_in_time"]:
            self.assertNotIn(row["text"], manifest["rendered"])
        self.assertEqual([s["order"] for s in manifest["just_in_time"]],
                         list(range(1, len(manifest["just_in_time"]) + 1)))

    def test_the_manifest_names_the_placeholder_task_a_taskless_spawn_hands_over(self):
        """`_first_task`'s two placeholders are lifecycle text an agent really receives,
        and which of the two it gets is one of the few things a preview CAN resolve: a top
        is told to wait for a person, a delegated child for a message, and a spawn carrying
        a task is told neither."""
        def fired(**kw):
            return [s["prompt"] for s in
                    self.b.effective_instructions(**kw)["just_in_time"]
                    if s["kind"] == "lifecycle" and s["included"]]
        self.assertEqual(fired(role="worker"), ["spawn.delegate_task"])
        self.assertEqual(fired(role="worker", task="do the thing"), [])
        self.assertEqual(fired(role=MAIN, parent=HUMAN), ["spawn.start_task"])

    def test_lifecycle_doorbells_are_listed_with_their_placeholders_unfilled(self):
        """An inspection tool that invented a granter and a capability to make
        `notify.granted` render would be reporting a message nobody will ever send. The
        template is shown as it stands, and the row says it is turn-conditional."""
        rows = self.rules(role="worker", kind="lifecycle", key="prompt")
        granted = rows["notify.granted"]
        self.assertIn("{cap}", granted["text"])
        self.assertFalse(granted["included"])
        self.assertIn("prompts.toml", granted["source"])
        self.assertEqual(granted["ownership"], "switchboard-owned")

    # -- what a spawn is told exists ---------------------------------------

    def test_every_spawn_is_told_what_roles_exist(self):
        """DESIGN-TRUTH: "The role list is live vocabulary, not a hardcoded prompt list" — knowing
        there are roles, and which."""
        self.b.delegate("t", topic="t", role="worker", me="orch")
        joined = " ".join(self.h.started[0]["prompts"])
        listed = joined.split("The roles that exist are: ")[1].split(".")[0]
        self.assertEqual({"worker", "researcher", "reviewer"}, set(listed.split(", ")))

    def test_the_role_list_is_generated_from_the_roles_and_not_written_down(self):
        """The whole of the requirement, and the only test that can tell the two apart:
        a role this repo invented appears in the spawn prompt with no code or prompt text
        edited. A hardcoded list passes every other check and fails this one."""
        d = self.repo / ".switchboard" / "roles"
        d.mkdir(parents=True)
        (d / "archaeologist.md").write_text("You dig.\n")
        self.restart_sb()                     # roles are read once, at Broker construction
        self.b.delegate("t", topic="t", role="worker", me="orch")
        self.assertIn("archaeologist", " ".join(self.h.started[0]["prompts"]))

    # -- the directly-spawned researcher's nudge, and nobody else's --------

    def _direct(self, manifest) -> dict:
        return next(s for s in manifest["segments"]
                    if s["kind"] == "researcher-direct")

    def test_a_researcher_spawned_by_the_top_is_nudged_to_report_in_chat(self):
        """A researcher the top dispatcher spawns was spawned on the person's own
        instruction and is read directly, so it is nudged to summarise in its own chat and
        `sb block` rather than `sb done` back up the tree. The condition is the SPAWNER's
        top-ness, read from its stamp — not the researcher's own role alone."""
        store.create_agent(self.db, name="disp", role="dispatcher", is_top=True,
                           cwd=str(self.repo))
        manifest = self.b.effective_instructions(
            role="researcher", name="r-t", parent="disp")
        seg = self._direct(manifest)
        self.assertTrue(seg["included"])
        self.assertIn("in your own chat", seg["text"])
        self.assertIn("sb ask human", seg["text"])
        # It renders AFTER the role prompt: researcher.md tells every researcher to write a
        # notes file, so the nudge that relaxes that has to be the last word, not a silent
        # contradiction from above (PR #258 review).
        role_order = next(s["order"] for s in manifest["segments"]
                          if s["kind"] == "role-prompt")
        self.assertGreater(seg["order"], role_order)
        # And it is really in the prompt the live spawn hands over, not just the preview.
        self.b.delegate("t", topic="t", role="researcher", me="disp")
        self.assertIn(seg["text"], " ".join(self.h.started[-1]["prompts"]))

    def test_a_researcher_spawned_by_a_non_top_gets_no_direct_nudge(self):
        """A researcher a lead or worker spawns is an ordinary sub-research: it reports to
        the parent that owns the larger task, so the direct-comm nudge must not appear."""
        store.create_agent(self.db, name="orch", role="lead", cwd=str(self.repo),
                           workspace="ws", branch="ws")
        seg = self._direct(self.b.effective_instructions(
            role="researcher", name="r-t", parent="orch"))
        self.assertFalse(seg["included"])
        self.assertEqual(seg["text"], "")

    def test_a_non_researcher_spawned_by_the_top_gets_no_direct_nudge(self):
        """The nudge is the researcher's alone. A worker or lead the top spawns owns its
        work and reports done in the ordinary way, so top-ness of the spawner is not on its
        own enough to fire it."""
        store.create_agent(self.db, name="disp", role="dispatcher", is_top=True,
                           cwd=str(self.repo))
        seg = self._direct(self.b.effective_instructions(
            role="worker", name="w-t", parent="disp"))
        self.assertFalse(seg["included"])

    # -- the operator menu: the dispatcher's, and nobody else's ------------

    def _started_prompts(self) -> str:
        return " ".join(self.h.started[-1]["prompts"])

    def _start_top(self) -> str:
        self.h.focus = lambda n: None
        self.h.list_agents = lambda: []
        return self.b.start()

    def test_the_dispatcher_is_told_what_operator_procedures_this_repo_offers(self):
        """The menu exists so a person standing in front of a waiting dispatcher can be
        told what it can run, without the list being written into anyone's prose. The
        readable name leads and the command follows: the human picks by meaning, so what
        they can be shown has to be the plain words, not `sb presets sb-setup`."""
        self._start_top()
        joined = self._started_prompts()
        self.assertIn("sb presets sb-setup", joined)
        self.assertLess(joined.index("set up this repo's switchboard config"),
                        joined.index("sb presets sb-setup"))

    def test_the_menu_is_ordered_into_the_dispatchers_first_message(self):
        """The list existing in the prompt is not the requirement: dispatchers read the
        older factual phrasing and sat on the menu forever. It has to be an order about
        the very first message, an invitation the person can answer, and one that does
        not demand the list again after that."""
        self._start_top()
        joined = self._started_prompts()
        self.assertIn("very first message", joined)
        self.assertIn("Would you like to run any of these?", joined)
        self.assertIn("bulleted line", joined)
        self.assertIn("only if someone asks", joined)
        self.assertIn("repeating it unprompted is noise", joined)

    def test_a_worker_is_not_told_any_of_it(self):
        """Gated on the role, not merely on the registry being non-empty: the menu is one
        line of every spawn prompt, and only the dispatcher is ever asked to run one."""
        self.b.delegate("t", topic="t", role="worker", me="orch")
        self.assertNotIn("sb presets sb-setup", self._started_prompts())

    def test_a_repo_that_resets_the_registry_to_nothing_gets_no_fragment_at_all(self):
        """Empty means absent, the way `spawn.workspace` is absent for an agent with no
        workspace — not a dispatcher told it offers "these procedures: "."""
        d = self.repo / ".switchboard"
        d.mkdir(parents=True, exist_ok=True)
        (d / "operator_skills.toml").write_text('skill = ["!reset"]\n')
        self._start_top()
        joined = self._started_prompts()
        self.assertNotIn("sb presets sb-setup", joined)
        self.assertNotIn("Would you like to run any of these?", joined)

    def test_a_wrapped_description_does_not_kill_every_dispatcher_spawn(self):
        """`config.prompt` flattens the TEMPLATE and interpolates after, so a description
        that wraps in someone's `operator_skills.toml` would reach `Herdr.start_agent`
        with a newline still in it — and that is refused, turning a cosmetic line break
        into a dead `sb start` for every dispatcher. Each field is flattened on the way in.
        """
        d = self.repo / ".switchboard"
        d.mkdir(parents=True, exist_ok=True)
        (d / "operator_skills.toml").write_text(
            'skill = ["!reset", {command = "sb presets deploy", '
            'description = """ship it\nwhen the tests are green"""}]\n')
        self._start_top()
        prompts = self.h.started[-1]["prompts"]
        for p in prompts:                      # the rule Herdr.start_agent enforces
            # The BODY: one newline per fragment is now put there on purpose, by the
            # section label, and `section_body` is the exemption the rule itself names.
            self.assertNotIn("\n", section_body(p))
        joined = " ".join(prompts)
        self.assertIn("ship it", joined)
        self.assertIn("when the tests are green", joined)

    # -- the spawn race: a claim is not a dead agent -----------------------

    def _collect_during_spawn(self):
        """Make the board refresh in the middle of `agent start`.

        Not contrived: `delegate` claims the row before herdr is called, `agent start`
        retries a flaky first attempt over a couple of seconds, and the board refreshes
        every 2 s — as does every `sb` invocation. herdr does not know the name yet
        (`states_by_name` is empty), so this is exactly the look that used to reap it.
        """
        real = self.h.start_agent
        seen = []

        def racing(*a, **kw):
            seen.append(status.collect(self.db, self.h))
            return real(*a, **kw)

        self.h.start_agent = racing
        return seen

    def test_a_claim_survives_a_status_collect_mid_spawn(self):
        self._collect_during_spawn()
        name = self.b.delegate("t", topic="t", role="worker", me="orch")
        a = store.get_agent(self.db, name)
        self.assertEqual(a["state"], "working")
        self.assertIsNone(a["ended_at"])
        # And nothing was invented about it: no `gone` event was ever logged.
        self.assertNotIn("gone", [e["kind"] for e in store.recent_events(self.db, agent=name)])

    def test_a_spawn_slower_than_the_grace_is_repaired_when_it_lands(self):
        """The second guard. If the spawn outruns the grace the reaper does close the
        row — and only the successful spawn can undo that, because `update_agent` cannot
        write `state` or `ended_at` and so the false `failed` used to stick forever."""
        self._collect_during_spawn()
        with mock.patch.object(status, "SPAWN_GRACE", 0):
            name = self.b.delegate("t", topic="t", role="worker", me="orch")
        a = store.get_agent(self.db, name)
        self.assertEqual(a["state"], "working")
        self.assertIsNone(a["ended_at"])

    def _spawn_fails(self):
        def boom(*a, **kw):
            raise HerdrError("spawn_failed", "after 3 attempts: pane not ready")
        self.h.start_agent = boom

    def test_a_spawn_that_exhausts_its_retries_leaves_a_recorded_failure(self):
        """The claim used to be DELETED on the way out, which threw away the only
        evidence the attempt ever happened: real herdr effort, spent and failed loudly,
        and afterwards nothing on the board for a caller who backgrounded the spawn."""
        self._spawn_fails()
        with self.assertRaises(HerdrError):
            self.b.delegate("t", role="worker", name="w9", me="orch")
        a = store.get_agent(self.db, "w9")
        self.assertEqual(a["state"], status.GONE_STATE)
        self.assertTrue(a["ended_at"])
        self.assertIsNone(a["pane_id"])          # a husk: no pane, no session
        self.assertIsNone(a["session_id"])
        self.assertIn("spawn_failed",
                      [e["kind"] for e in store.recent_events(self.db, agent="w9")])

    def test_the_name_of_a_failed_spawn_can_be_used_again(self):
        """The carve-out the husk needs. `claim_agent` is an `INSERT OR IGNORE` and
        cannot tell evidence from an owner, so without this a retry under the same name
        — every `sb start --name X`, every workspace lead — is refused forever."""
        self._spawn_fails()
        with self.assertRaises(HerdrError):
            self.b.delegate("t", role="worker", name="w9", me="orch")
        self.h = FakeHerdrAPI()
        self.assertEqual(self.restart_sb().delegate("t", role="worker", name="w9",
                                                    me="orch"), "w9")
        a = store.get_agent(self.db, "w9")
        self.assertEqual(a["state"], "working")
        self.assertEqual(a["session_id"], "sess-w9")

    def test_a_husk_never_takes_a_name_off_a_live_agent(self):
        """Only the husk shape is replaceable. A `failed` row that still holds a pane or
        a session is an agent `status` reaped — its pane may be open and `sb restore` can
        still bring it back — so the name stays taken."""
        store.create_agent(self.db, name="w9", role="worker", parent="orch",
                           pane_id="w1:p1", session_id="s-w9")
        store.set_state(self.db, "w9", status.GONE_STATE)
        from switchboard.broker import AgentNameTaken
        with self.assertRaises(AgentNameTaken):
            self.b.delegate("t", role="worker", name="w9", me="orch")

    # -- messaging -------------------------------------------------------

    def test_short_tell_delivers_the_tagged_payload_without_an_inbox_turn(self):
        store.create_agent(self.db, name="a", role="lead")
        store.create_agent(self.db, name="b", role="worker", parent="a")
        self.b.tell(["b"], "the actual secret payload", me="a")
        self.assertEqual(len(self.h.prompts), 1)
        self.assertEqual(self.h.prompts[0][1],
                         "[sb: from a] the actual secret payload")
        self.assertEqual(self.message_bodies("b"), ["the actual secret payload"])

    def test_the_flag_is_spelled_needs_reply_on_sb_tell(self):
        """The one thing an agent types. `sb tell w "..." --needs-reply` is the spelling
        DESIGN-TRUTH: "There is `tell` only. No agent ever waits" names, and it defaults
        off."""
        from switchboard.cli import build_parser
        self.assertTrue(
            build_parser().parse_args(["tell", "w", "hi", "--needs-reply"]).needs_reply)
        self.assertFalse(build_parser().parse_args(["tell", "w", "hi"]).needs_reply)

    def test_no_reply_is_a_distinct_tell_flag(self):
        from switchboard.cli import build_parser
        parser = build_parser()
        self.assertTrue(parser.parse_args(["tell", "w", "hi", "--no-reply"]).no_reply)
        self.assertFalse(parser.parse_args(["tell", "w", "hi"]).no_reply)

    def test_no_reply_is_delivered_and_stored_without_changing_the_body(self):
        store.create_agent(self.db, name="a", role="lead")
        store.create_agent(self.db, name="b", role="worker", parent="a")
        (mid,) = self.b.tell(["b"], "finished", me="a", no_reply=True)
        row = store.get_message(self.db, mid)
        self.assertEqual(row["body"], "finished")
        self.assertEqual(row["no_reply"], 1)
        self.assertIn("no reply expected", self.h.prompts[0][1])

    def test_a_handoff_tell_is_labelled_for_the_receiver_and_logged_as_a_handoff(self):
        """#330: a handoff is a structured message, logged with sender and receiver."""
        from switchboard.cli import build_parser
        self.assertTrue(build_parser().parse_args(["tell", "w", "hi", "--handoff"]).handoff)
        store.create_agent(self.db, name="a", role="lead")
        store.create_agent(self.db, name="b", role="worker", parent="a")
        (mid,) = self.b.tell(["b"], "you own the PR now; tests pass", me="a", handoff=True)
        self.assertEqual(store.get_message(self.db, mid)["body"],
                         "HANDOFF: you own the PR now; tests pass")
        (ev,) = store.history(self.db, kinds=["handoff"])
        self.assertEqual(ev["agent"], "a")
        self.assertEqual(json.loads(ev["payload"])["to"], "b")
        self.b.tell(["b"], "plain note", me="a")
        self.assertEqual(len(store.history(self.db, kinds=["handoff"])), 1)

    def test_waiting_parses_plain_any_and_all_without_an_extra_mode(self):
        from switchboard.cli import build_parser
        parser = build_parser()
        self.assertEqual(parser.parse_args(["waiting"]).wait_mode, "background")
        any_wait = parser.parse_args(["waiting", "--any", "one", "two"])
        self.assertEqual((any_wait.wait_mode, any_wait.agents),
                         ("any", ["one", "two"]))
        self.assertEqual(parser.parse_args(["waiting", "--all"]).wait_mode, "all")

    def test_needs_reply_is_recorded_and_still_nobody_waits(self):
        """The flag is a claim on the RECIPIENT, and on nothing else.
        DESIGN-TRUTH: "No agent ever waits on another agent." So `--needs-reply` must leave
        the sender's path identical to a plain `tell`: one doorbell, no payload, no poll."""
        store.create_agent(self.db, name="a", role="lead")
        store.create_agent(self.db, name="b", role="worker", parent="a")
        (mid,) = self.b.tell(["b"], "what did you find?", me="a", needs_reply=True)
        self.assertEqual(store.get_message(self.db, mid)["needs_reply"], 1)
        self.assertEqual(len(self.h.prompts), 1)          # rung once, like any tell
        self.assertIn("what did you find?", self.h.prompts[0][1])
        self.assertIn("[reply needed]", self.h.prompts[0][1])

    def test_multiline_mail_travels_inline_with_its_lines(self):
        store.create_agent(self.db, name="a", role="lead")
        store.create_agent(self.db, name="b", role="worker", parent="a")
        (mid,) = self.b.tell(["b"], "first\nsecond", me="a")
        self.assertEqual(self.h.prompts[0][1], "[sb: from a] first\nsecond")
        self.assertIsNone(store.get_message(self.db, mid)["read_at"])

    def test_waiting_all_wakes_once_for_the_declared_live_cohort(self):
        store.create_agent(self.db, name="lead", role="lead", pane_id="w1:p0")
        for name in ("one", "two"):
            store.create_agent(self.db, name=name, role="worker", parent="lead",
                               pane_id=f"w1:{name}")
        self.b.waiting(mode="all", me="lead")
        self.b.done("first", me="one")
        self.assertEqual(self.h.prompts, [])
        self.b.done("second", me="two")
        self.assertEqual(len(self.h.prompts), 1)
        self.assertIn("[done] first", self.h.prompts[0][1])
        self.assertIn("[done] second", self.h.prompts[0][1])
        self.assertIsNone(store.wait_for(self.db, "lead"))

    def test_waiting_any_wakes_on_the_first_declared_result(self):
        store.create_agent(self.db, name="lead", role="lead", pane_id="w1:p0")
        for name in ("one", "two"):
            store.create_agent(self.db, name=name, role="worker", parent="lead")
        self.b.waiting(mode="any", me="lead")
        self.b.done("first", me="one")
        self.assertEqual(len(self.h.prompts), 1)
        self.assertIn("[done] first", self.h.prompts[0][1])
        self.assertIsNone(store.wait_for(self.db, "lead"))

    def test_unrelated_completion_does_not_satisfy_a_declared_wait(self):
        store.create_agent(self.db, name="lead", role="lead", pane_id="w1:p0")
        store.create_agent(self.db, name="wanted", role="worker", parent="lead")
        store.create_agent(self.db, name="other", role="worker", parent="lead")
        self.b.waiting(mode="all", cohort=["wanted"], me="lead")
        self.b.done("other", me="other")
        self.assertEqual(self.h.prompts, [])
        self.assertEqual(store.wait_for(self.db, "lead")["cohort"], ["wanted"])
        self.b.done("wanted", me="wanted")
        self.assertEqual(len(self.h.prompts), 1)

    def test_a_completion_that_predates_the_wait_cannot_wake_it(self):
        store.create_agent(self.db, name="lead", role="lead", pane_id="w1:p0")
        store.create_agent(self.db, name="kid", role="worker", parent="lead")
        store.put_message(self.db, from_agent="kid", to_agent="lead", kind="done",
                          body="[done] old run")
        self.b.waiting(mode="any", me="lead")
        self.assertEqual(self.b.flush_pending(), [])
        self.assertEqual(self.h.prompts, [])
        self.b.done("new run", me="kid")
        self.assertEqual(len(self.h.prompts), 1)
        self.assertIn("new run", self.h.prompts[0][1])

    # -- self-close (`sb close`) ----------------------------------------

    def test_self_close_with_a_summary_reports_and_closes(self):
        """A summary makes it an `sb done` that also closes its own pane: the parent's
        mailbox gets the report, a cohort wait on it resolves, and the pane goes."""
        store.create_agent(self.db, name="lead", role="lead", pane_id="w1:p0")
        store.create_agent(self.db, name="kid", role="worker", parent="lead",
                           pane_id="w1:p9")
        self.b.waiting(mode="all", cohort=["kid"], me="lead")
        r = self.b.self_close("shipped it", me="kid")
        self.b.close_own_pane(r["target"], me="kid")
        self.assertTrue(r["reported"])
        self.assertIn("[done] shipped it", self.message_bodies("lead"))
        self.assertIsNone(store.wait_for(self.db, "lead"))   # the cohort wait resolved
        a = store.get_agent(self.db, "kid")
        self.assertEqual(a["state"], "done")
        self.assertIsNone(a["pane_id"])
        self.assertIn("w1:p9", self.h.closed)

    def test_self_close_without_a_summary_is_silent_and_works_when_blocked(self):
        """No summary, from a BLOCKED agent — Andrew's kill-switch shape. The pane closes
        whatever the state, and NOTHING is reported up: no mail, no doorbell."""
        store.create_agent(self.db, name="lead", role="lead", pane_id="w1:p0")
        store.create_agent(self.db, name="kid", role="worker", parent="lead",
                           pane_id="w1:p9")
        store.set_state(self.db, "kid", "blocked")
        r = self.b.self_close(me="kid")
        self.b.close_own_pane(r["target"], me="kid")
        self.assertFalse(r["reported"])
        self.assertEqual(self.message_bodies("lead"), [])     # nothing mailed up
        self.assertEqual(self.h.prompts, [])                  # nothing rung
        a = store.get_agent(self.db, "kid")
        self.assertEqual(a["state"], "done")
        self.assertIsNone(a["pane_id"])
        self.assertIn("w1:p9", self.h.closed)

    def test_self_close_clears_its_open_questions_both_ways(self):
        """A self-close (`done --close`) removes the pane exactly as `cleanup` does, so it
        clears the closing agent's questions the same way: one it asked ends `withdrawn`,
        and one asked OF it ends `resolved` with the waiting asker woken — otherwise an
        agent that self-closed left anyone waiting on it stranded."""
        store.create_agent(self.db, name="lead", role="lead", pane_id="w1:p0")
        store.create_agent(self.db, name="kid", role="worker", parent="lead",
                           pane_id="w1:p9")
        store.create_agent(self.db, name="asker", role="worker", parent="lead",
                           pane_id="w1:p8")
        asked = self.b.ask(HUMAN, "which branch?", parts=HUMAN_PARTS, me="kid")["id"]     # kid -> human
        of_kid = self.b.ask("kid", "which branch?", me="asker")["id"]  # asker -> kid
        store.unread_for(self.db, "asker", mark=True)                  # drain spawn mail
        r = self.b.self_close("shipped it", me="kid")
        self.b.close_own_pane(r["target"], me="kid")
        self.assertEqual(store.get_question(self.db, asked)["state"], store.Q_WITHDRAWN)
        self.assertEqual(store.get_question(self.db, of_kid)["state"], store.Q_RESOLVED)
        [m] = store.unread_for(self.db, "asker", mark=False)
        self.assertIn("kid", m["body"])                               # asker learns it went

    def test_self_close_refused_while_a_descendant_is_live(self):
        """Closing this pane over a working child would leave a dead parent above live
        work — the `live_descendants` invariant. Refused, and nothing is closed."""
        store.create_agent(self.db, name="lead", role="lead", pane_id="w1:p0")
        store.create_agent(self.db, name="kid", role="worker", parent="lead",
                           pane_id="w1:p9")
        with self.assertRaises(ValueError) as e:
            self.b.self_close("done here", me="lead")
        self.assertIn("kid", str(e.exception))
        self.assertEqual(store.get_agent(self.db, "lead")["state"], "working")
        self.assertEqual(self.h.closed, [])

    def test_self_close_after_done_does_not_double_mail_but_still_closes(self):
        """A summary that repeats an already-reported `done` must NOT be mailed up a second
        time (it would overwrite the board's last-done and re-ring the parent) — but the
        pane still closes. `done`'s repeat guard, run by self-close too."""
        store.create_agent(self.db, name="lead", role="lead", pane_id="w1:p0")
        store.create_agent(self.db, name="kid", role="worker", parent="lead",
                           pane_id="w1:p9")
        self.b.done("shipped it", me="kid")
        self.assertEqual(self.message_bodies("lead"), ["[done] shipped it"])
        r = self.b.self_close("shipped it", me="kid")
        self.b.close_own_pane(r["target"], me="kid")
        self.assertFalse(r["reported"])                              # not re-delivered
        self.assertEqual(self.message_bodies("lead"), ["[done] shipped it"])  # still one
        a = store.get_agent(self.db, "kid")
        self.assertEqual(a["state"], "done")
        self.assertIsNone(a["pane_id"])
        self.assertIn("w1:p9", self.h.closed)                       # but the pane closed

    def test_self_close_refused_when_the_pane_is_not_provably_its_own(self):
        """`_close_target`'s wrong-result must short-circuit the WHOLE close before any
        write. Otherwise the row is marked done and the parent mailed while the caller's own
        pane and process keep running — an orphan the store can no longer reach."""
        from switchboard.herdr import Agent as _A

        class StrangerInThePane(FakeHerdrAPI):
            def list_agents(self):
                return [_A(name="stranger", pane_id="w9:p1", state="working",
                           bound=True, terminal_id="term_stranger")]

        self.b = Broker(self.db, StrangerInThePane(), repo=self.repo)
        store.create_agent(self.db, name="lead", role="lead", pane_id="w1:p0")
        store.create_agent(self.db, name="kid", role="worker", parent="lead",
                           pane_id="w9:p1")            # no terminal_id: ownership unprovable
        with self.assertRaises(ValueError) as e:
            self.b.self_close("shipped it", me="kid")
        self.assertIn("cannot close this pane safely", str(e.exception))
        a = store.get_agent(self.db, "kid")            # nothing torn down
        self.assertEqual(a["state"], "working")
        self.assertEqual(a["pane_id"], "w9:p1")
        self.assertEqual(self.message_bodies("lead"), [])

    def _resumed_child(self, parent: str, name: str, summary: str = "first pass") -> None:
        """A child that reported `done`, was told something, and is taking a turn again.

        The exact shape both bug reports were filed about, driven rather than hand-stamped
        so it carries the fault the real one does: `done` writes the terminal row, the
        `Stop` hook closes that turn, the `tell` pokes it, and `UserPromptSubmit` starts the
        next. Nothing rewrites `state` or `ended_at` until the child itself runs an `sb`
        command (`_revive`), so the row still reads `done` with an `ended_at` on it while the
        agent works — which is the whole of the bug.
        """
        from switchboard import hooks
        p = {"session_id": f"sess-{name}"}
        hooks.mark_turn(p, self.db, store.TURN_WORKING)
        self.b.done(summary, me=name)
        hooks.mark_turn(p, self.db, store.TURN_IDLE)
        self.b.tell([name], "one more thing", me=parent)
        hooks.mark_turn(p, self.db, store.TURN_WORKING)
        self.h.prompts.clear()

    def test_a_child_working_again_after_a_tell_is_waitable(self):
        """The bug: `sb status` drew the child `working` and `sb waiting --all` refused it
        as "needs at least one live child" in the same second, so the parent that had just
        revived it had no legal way to end its turn on it."""
        store.create_agent(self.db, name="lead", role="lead", pane_id="w1:p0")
        store.create_agent(self.db, name="kid", role="worker", parent="lead",
                           pane_id="w1:p1", session_id="sess-kid")
        self.h.states_by_name = {"lead": "idle", "kid": "working"}
        self._resumed_child("lead", "kid")

        self.assertEqual(store.get_agent(self.db, "kid")["state"], "done")   # still stale
        self.assertEqual(self.b.waiting(mode="all", me="lead")["cohort"], ["kid"])

        self.b.done("second pass", me="kid")
        self.assertEqual(len(self.h.prompts), 1)          # and the wait wakes on it
        self.assertIn("[done] second pass", self.message_bodies("lead"))
        self.assertIsNone(store.wait_for(self.db, "lead"))

    def test_a_child_that_finished_and_stayed_finished_is_still_refused(self):
        """The guard the fix must not spend. A terminal row whose turn really ended is a
        child nothing is coming from, and naming it is still a wait on nothing."""
        store.create_agent(self.db, name="lead", role="lead", pane_id="w1:p0")
        store.create_agent(self.db, name="kid", role="worker", parent="lead",
                           pane_id="w1:p1", session_id="sess-kid")
        self.h.states_by_name = {"lead": "idle", "kid": "idle"}
        self._resumed_child("lead", "kid")
        from switchboard import hooks
        hooks.mark_turn({"session_id": "sess-kid"}, self.db, store.TURN_IDLE)

        with self.assertRaises(ValueError) as e:
            self.b.waiting(mode="any", cohort=["kid"], me="lead")
        self.assertIn("already finished", str(e.exception))

    def test_all_holds_while_a_resumed_member_is_still_working(self):
        """The other half, and the one a cohort of one cannot show: with the stale row read
        as terminal, the sibling's result alone satisfied `--all` and woke the parent over a
        child that was still going."""
        store.create_agent(self.db, name="lead", role="lead", pane_id="w1:p0")
        for name in ("resumed", "live"):
            store.create_agent(self.db, name=name, role="worker", parent="lead",
                               pane_id=f"w1:{name}", session_id=f"sess-{name}")
        self.h.states_by_name = {"lead": "idle", "resumed": "working", "live": "working"}
        self._resumed_child("lead", "resumed")

        self.assertEqual(sorted(self.b.waiting(mode="all", me="lead")["cohort"]),
                         ["live", "resumed"])
        self.b.done("sibling first", me="live")
        self.assertEqual(self.h.prompts, [])              # `resumed` has not reported
        self.b.done("and me", me="resumed")
        self.assertEqual(len(self.h.prompts), 1)
        self.assertIn("[done] and me", self.h.prompts[0][1])

    def test_the_wait_snapshot_refuses_a_resumed_member_whose_turn_has_since_ended(self):
        """`set_wait`'s recheck, on the one signal it can trust while holding the write
        lock. The broker validated against herdr a moment earlier; a resumed child whose
        `Stop` has landed since has already written its result under the watermark, and a
        wait declared on it would never wake."""
        store.create_agent(self.db, name="lead", role="lead", pane_id="w1:p0")
        store.create_agent(self.db, name="kid", role="worker", parent="lead",
                           pane_id="w1:p1", session_id="sess-kid")
        self.h.states_by_name = {"lead": "idle", "kid": "working"}
        self._resumed_child("lead", "kid")
        store.set_turn(self.db, "kid", store.TURN_IDLE)     # the race the recheck closes

        with self.assertRaises(ValueError) as e:
            store.set_wait(self.db, "lead", "all", ["kid"], resumed=["kid"])
        self.assertIn("no longer a live direct child", str(e.exception))
        self.assertIsNone(store.wait_for(self.db, "lead"))

    def test_an_ordinary_instruction_supersedes_a_cohort_wait(self):
        store.create_agent(self.db, name="lead", role="lead")
        store.create_agent(self.db, name="kid", role="worker", parent="lead")
        self.b.waiting(mode="all", me="lead")
        self.b.tell(["lead"], "change course", me=HUMAN)
        self.assertIsNone(store.wait_for(self.db, "lead"))
        self.assertIn("change course", self.h.prompts[-1][1])

    def test_an_instruction_wakes_a_target_waiting_on_background_work(self):
        store.create_agent(self.db, name="lead", role="lead", session_id="s1")
        store.set_wait(self.db, "lead", "background")
        self.h.states_by_name = {"lead": "working"}
        self.b.tell(["lead"], "next task", me=HUMAN)
        self.assertIsNone(store.wait_for(self.db, "lead"))
        self.assertEqual([n for n, _ in self.h.prompts], ["lead"])

    def test_the_reply_prompt_lands_inline_only_on_the_message_that_needs_it(self):
        store.create_agent(self.db, name="orch", role="lead")
        store.create_agent(self.db, name="kid", role="worker", parent="orch",
                           pane_id="w1:p1")
        self.b.tell(["kid"], "which branch?", me="orch", needs_reply=True)
        self.b.tell(["kid"], "fyi, no answer wanted", me="orch")
        first, second = [text for _, text in self.h.prompts]
        self.assertIn("The sender, orch, is waiting for a reply", first)
        self.assertIn("sb tell orch", first)
        self.assertNotIn("waiting for a reply", second)

    def test_parent_resolves(self):
        store.create_agent(self.db, name="kid", role="worker", parent="mum")
        store.create_agent(self.db, name="mum", role="lead")
        self.b.tell(["parent"], "hi", me="kid")
        self.assertEqual(self.message_bodies("mum"), ["hi"])
        self.assertIn("[sb: from kid] hi", self.h.prompts[-1][1])

    def test_done_notifies_the_parent_so_it_need_not_poll(self):
        store.create_agent(self.db, name="orch", role="lead")
        store.create_agent(self.db, name="kid", role="worker", parent="orch", pane_id="w1:p1")
        self.b.done("computed 144", me="kid")
        self.assertEqual(store.get_agent(self.db, "kid")["state"], "done")
        self.assertIn("[done] computed 144", self.h.prompts[-1][1])
        self.assertEqual(self.message_bodies("orch"), ["[done] computed 144"])
        self.assertTrue(any(n == "orch" for n, _ in self.h.prompts))

    def test_a_root_agents_summary_is_recorded_without_being_mailed(self):
        """Nobody is above a root agent, and the human has no mailbox.

        The summary still has to reach a person, so it does — through the readouts, which
        take it from the event log: the done row on `sb status`, and `sb inspect` in full.
        """
        store.create_agent(self.db, name="root", role="lead", pane_id="w1:p1")
        self.b.done("shipped the parser", me="root")
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) c FROM messages").fetchone()["c"], 0)
        self.assertEqual(store.get_agent(self.db, "root")["state"], "done")
        [a] = status.collect(self.db, self.h).agents
        self.assertEqual(a.summary, "shipped the parser")
        self.assertIn("shipped the parser",
                      status.render_detail(status.inspect(self.db, None, "root", lines=0)))

    def test_a_root_done_keeps_an_uncapped_word_count_for_guidance(self):
        """The visible event summary remains clipped, while guidance gets the full count."""
        store.create_agent(self.db, name="root", role="worker", pane_id="w1:p1")
        self.b.done("word " * 250, me="root")
        facts = guidance.Facts(self.db, store.get_agent(self.db, "root"), command="done")
        self.assertEqual(facts.get("last_report_words"), 250)
        event = self.db.execute(
            "SELECT payload FROM events WHERE agent='root' AND kind='done'"
        ).fetchone()
        self.assertEqual(json.loads(event["payload"])["summary_words"], 250)

    def test_a_childs_summary_still_reaches_its_parent_as_mail(self):
        """Only the human lost a mailbox. Agent-to-agent handoff is untouched."""
        store.create_agent(self.db, name="orch", role="lead", pane_id="w1:p0")
        store.create_agent(self.db, name="kid", role="worker", parent="orch", pane_id="w1:p1")
        self.b.done("counted 144", me="kid")
        self.assertEqual(self.message_bodies("orch"), ["[done] counted 144"])
        self.assertIn("[done] counted 144", self.h.prompts[-1][1])

    def test_a_finished_agent_can_still_be_reached_on_an_evicting_herdr(self):
        """The follow-up question, against a herdr that behaves the way the real one does.

        `done` used to report `idle`, and a `pane report-agent` costs the agent its name
        for good (`EvictingHerdr` charges that price; `Herdr.report_state` carries the
        measurement). So the ordinary next move after a report — asking the agent that
        still holds the whole context one more thing — was impossible, and the only move
        left was spawning a fresh agent and re-teaching it everything. Nothing is reported
        now, so the name survives the report and the doorbell still rings.
        """
        self.h = EvictingHerdr()
        self.b = Broker(self.db, self.h, repo=self.repo)
        store.create_agent(self.db, name="w", role="worker", pane_id="w1:p1")
        self.h.states_by_name = {"w": "idle"}
        self.b.done("shipped the parser", me="w")

        self.assertEqual(self.h.states, [])                       # nothing was reported
        self.b.tell(["w"], "one more thing", me=HUMAN)
        self.assertEqual([n for n, _ in self.h.prompts], ["w"])   # the doorbell rang
        self.assertEqual(store.undelivered(self.db), [])          # and it landed
        self.assertIsNone(self.b.unreachable("w"))

    def test_a_root_agents_done_is_announced_because_nothing_else_will(self):
        """A root has no parent to poke and the human has no mailbox, so the notification
        is the delivery rather than a copy of one — and the end of the top of the tree is
        the end of the run. A child's done is not announced: its parent gets rung."""
        store.create_agent(self.db, name="root", role="lead", pane_id="w1:p1")
        store.create_agent(self.db, name="kid", role="worker", parent="root", pane_id="w1:p2")
        self.b.done("counted 144", me="kid")
        self.assertEqual(self.h.notifications, [])
        self.b.done("shipped the parser", me="root")
        self.assertEqual(len(self.h.notifications), 1)
        self.assertIn("shipped the parser", self.h.notifications[0])

    def test_a_repeat_done_is_recorded_and_neither_mails_nor_rings_the_parent_again(self):
        """One piece of work, one report. The wild case: a child called `sb done` twice
        and its parent got two notifications and two `[done]` messages, while the board
        showed only the SECOND — a content-free rewrite silently replacing the real
        summary. The repeat is kept in the log, under its own kind, and goes nowhere else.

        Both calls go through `whoami` the way production does, on a session with NO hooks
        — the shape that a guard reading `state` rather than the log gets wrong. There,
        `_revive` fails open and puts the row back to `working` before `done` ever runs, so
        a state-based guard sees a working agent and mails the parent a second time. That
        is not a hypothetical: it is how this test's first version passed while the bug it
        names was still live, because it passed `me=` and never resolved anybody.
        """
        store.create_agent(self.db, name="orch", role="lead", pane_id="w1:p0")
        store.create_agent(self.db, name="kid", role="worker", parent="orch",
                           pane_id="w1:p1")
        env = {"HERDR_PANE_ID": "w1:p1"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.restart_sb().done("counted 144, the parser is fine")
        self.h.prompts.clear()

        with mock.patch.dict(os.environ, env, clear=True):
            self.restart_sb().done("as I said")

        self.assertTrue(self.b.done_repeat)
        # the report stands: the row says done even though `_revive` revived it on the way
        self.assertEqual(store.get_agent(self.db, "kid")["state"], "done")
        self.assertEqual(self.message_bodies("orch"),
                         ["[done] counted 144, the parser is fine"])
        self.assertEqual(self.h.prompts, [])              # the parent is not rung twice
        kinds = [e["kind"] for e in store.recent_events(self.db, agent="kid")]
        self.assertEqual(kinds.count("done"), 1)
        self.assertIn("done_repeated", kinds)             # kept, not dropped
        # and the board still shows the first summary, which is the harm being fixed
        [kid] = [a for a in status.collect(self.db, self.h).agents if a.name == "kid"]
        self.assertEqual(kid.summary, "counted 144, the parser is fine")

    def test_a_genuine_second_done_after_a_real_turn_still_reaches_the_parent(self):
        """The other half of the guard, and the one it must not break: a follow-up task,
        done, is a second piece of work and gets its own report. The boundary is what says
        so — the `Stop` that ended the first report's turn, and the prompt that began the
        next.
        """
        from switchboard import hooks
        store.create_agent(self.db, name="orch", role="lead", pane_id="w1:p0")
        store.create_agent(self.db, name="kid", role="worker", parent="orch",
                           pane_id="w1:p1", session_id="sess-kid")
        p = {"session_id": "sess-kid"}
        hooks.mark_turn(p, self.db, store.TURN_WORKING)
        self.b.done("counted 144", me="kid")
        hooks.mark_turn(p, self.db, store.TURN_IDLE)         # its turn really ended
        hooks.mark_turn(p, self.db, store.TURN_WORKING)      # a follow-up arrived

        self.restart_sb().done("and the second thing is done too", me="kid")

        self.assertFalse(self.b.done_repeat)
        self.assertEqual(self.message_bodies("orch"),
                         ["[done] counted 144",
                          "[done] and the second thing is done too"])

    def test_the_old_summary_replayed_on_the_first_turn_back_from_a_restore_is_held(self):
        """#148. Restore, hand over new work, and the resumed agent acts out the report
        its context ends with before it has read the mail. Every signal the repeat guard
        reads says this is new work — a turn ended, another began — so that guard passes
        it, and the parent holds a `[done]` that landed one second after it delegated.

        The full sequence is driven, `restore` included: it is the event the second guard
        turns on, and stubbing it would test the query rather than the path.
        """
        from switchboard import hooks
        store.create_agent(self.db, name="orch", role="lead", pane_id="w1:p0")
        store.create_agent(self.db, name="kid", role="worker", parent="orch",
                           pane_id="w1:p1", session_id="sess-kid", cwd=str(self.repo))
        p = {"session_id": "sess-kid"}
        hooks.mark_turn(p, self.db, store.TURN_WORKING)
        self.b.done("counted 144, the parser is fine", me="kid")
        hooks.mark_turn(p, self.db, store.TURN_IDLE)      # that turn really ended
        self.b.restore("kid")                             # closed, then brought back
        store.put_message(self.db, from_agent="orch", to_agent="kid", kind="tell",
                          body="now count the other one")
        self.h.prompts.clear()
        hooks.mark_turn(p, self.db, store.TURN_WORKING)   # the poke: its first turn back

        with mock.patch.dict(os.environ, {"SB_AGENT": "kid"}):
            os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
            self.restart_sb().done("counted 144, the parser is fine")

        self.assertTrue(self.b.done_replay)
        self.assertFalse(self.b.done_repeat)              # not the same agent saying it twice
        self.assertEqual(self.message_bodies("orch"),
                         ["[done] counted 144, the parser is fine"])
        self.assertEqual(self.h.prompts, [])              # and the parent is not rung again
        kinds = [e["kind"] for e in store.recent_events(self.db, agent="kid")]
        self.assertEqual(kinds.count("done"), 1)
        self.assertIn("done_replayed", kinds)             # kept, not dropped
        # The row still says working, which a repeat's does not: this agent was handed new
        # work and has not done it, and a `done` on the board would be the same lie.
        self.assertEqual(store.get_agent(self.db, "kid")["state"], "working")

    def test_a_restored_agents_report_on_the_new_work_reaches_its_parent(self):
        """The half the guard must not break, and the common one: the restored agent reads
        its mail, does the work, and reports it in its own words. Different words, so
        nothing here applies — one restore does not make an agent's next report suspect.
        """
        from switchboard import hooks
        store.create_agent(self.db, name="orch", role="lead", pane_id="w1:p0")
        store.create_agent(self.db, name="kid", role="worker", parent="orch",
                           pane_id="w1:p1", session_id="sess-kid", cwd=str(self.repo))
        p = {"session_id": "sess-kid"}
        hooks.mark_turn(p, self.db, store.TURN_WORKING)
        self.b.done("counted 144, the parser is fine", me="kid")
        hooks.mark_turn(p, self.db, store.TURN_IDLE)
        self.b.restore("kid")
        hooks.mark_turn(p, self.db, store.TURN_WORKING)

        self.restart_sb().done("counted the other one too: 89", me="kid")

        self.assertFalse(self.b.done_replay)
        self.assertEqual(self.message_bodies("orch"),
                         ["[done] counted 144, the parser is fine",
                          "[done] counted the other one too: 89"])
        self.assertEqual(store.get_agent(self.db, "kid")["state"], "done")

    def test_matching_words_after_a_full_turn_back_from_a_restore_still_reach_the_parent(self):
        """The third condition, and the one that keeps the guard to the single turn a
        replay can happen on. An agent that has already worked a whole turn since coming
        back is not acting out its old context any more — if it reports the same sentence
        then, it means it, and the report goes through.
        """
        from switchboard import hooks
        store.create_agent(self.db, name="orch", role="lead", pane_id="w1:p0")
        store.create_agent(self.db, name="kid", role="worker", parent="orch",
                           pane_id="w1:p1", session_id="sess-kid", cwd=str(self.repo))
        p = {"session_id": "sess-kid"}
        hooks.mark_turn(p, self.db, store.TURN_WORKING)
        self.b.done("counted 144, the parser is fine", me="kid")
        hooks.mark_turn(p, self.db, store.TURN_IDLE)
        self.b.restore("kid")
        hooks.mark_turn(p, self.db, store.TURN_WORKING)   # a whole turn back...
        hooks.mark_turn(p, self.db, store.TURN_IDLE)      # ...that ended
        hooks.mark_turn(p, self.db, store.TURN_WORKING)

        self.restart_sb().done("counted 144, the parser is fine", me="kid")

        self.assertFalse(self.b.done_replay)
        self.assertEqual(self.message_bodies("orch"),
                         ["[done] counted 144, the parser is fine",
                          "[done] counted 144, the parser is fine"])

    def test_asking_a_person_reports_no_state_to_herdr_at_all(self):
        """The one thing that makes a question answerable.

        ANY `pane report-agent` evicts the pane's named agent for good — `idle` as surely
        as anything else (`Herdr.report_state` records the measurement). The old `sb block`
        used to push `idle` to stay "reachable"; it was the call, not the value, that made
        blocking a one-way door. So the assertion is that no state is pushed at all, and
        that the agent's own row is untouched: asking is not a state.
        """
        store.create_agent(self.db, name="w", role="worker", pane_id="w1:p1")
        self.b.ask(HUMAN, "need a decision", parts=HUMAN_PARTS, me="w")
        self.assertEqual(store.get_agent(self.db, "w")["state"], "working")
        self.assertEqual(self.h.states, [])                                  # still named
        self.assertTrue(self.h.notifications)                                # you hear it

    def test_the_answer_reaches_the_asker_on_an_evicting_herdr(self):
        """The whole round trip, against a herdr that behaves the way the real one does.

        `EvictingHerdr` models the one fact this turns on: a `pane report-agent` on a pane
        costs the agent its name, for good. The old block lost its own answer twice over —
        it evicted the name on the way in, and the unblock evicted it again one line before
        the doorbell — and the observed result was the row clearing while the answer sat
        undelivered. Nothing reports a state now, so the round trip completes.
        """
        self.h = EvictingHerdr()
        self.b = Broker(self.db, self.h, repo=self.repo)
        store.create_agent(self.db, name="w", role="worker", pane_id="w1:p1")
        self.h.states_by_name = {"w": "idle"}
        q = self.b.ask(HUMAN, "which branch?", parts=HUMAN_PARTS, me="w")

        self.b.answer(q["id"], "use main", me=HUMAN)

        self.assertEqual([n for n, _ in self.h.prompts], ["w"])   # the doorbell rang
        self.assertEqual(store.undelivered(self.db), [])          # the answer arrived
        self.assertIsNone(self.b.unreachable("w"))                # and it never went lost

    def test_a_question_to_a_person_goes_to_the_human_not_the_parent(self):
        store.create_agent(self.db, name="orch", role="lead")
        store.create_agent(self.db, name="kid", role="worker", parent="orch", pane_id="w1:p1")
        self.b.ask(HUMAN, "need a decision", parts=HUMAN_PARTS, me="kid")
        self.assertTrue(self.h.notifications)
        self.assertEqual(store.unread_for(self.db, "orch"), [])   # parent context untouched

    def test_two_agents_may_each_hold_a_question_for_the_same_person(self):
        """The single-waiter gate is gone, and this is why it could go.

        It refused a second block while a descendant was already blocked, because `state`
        could only ever hold one of them and answering the parent left the child waiting.
        A Question has an id, so two of them are two rows a person answers separately —
        which is the thing the state column could not represent.
        """
        store.create_agent(self.db, name="orch", role="lead", pane_id="w1:p0")
        store.create_agent(self.db, name="kid", role="worker", parent="orch", pane_id="w1:p1")
        a = self.b.ask(HUMAN, "which branch?", parts=HUMAN_PARTS, me="kid")
        b = self.b.ask(HUMAN, "and a different question", parts=HUMAN_PARTS, me="orch",
                       stage="Building")
        self.assertNotEqual(a["id"], b["id"])
        waiting = {x.name: x.blocked_why
                   for x in status.collect(self.db, self.h, needs_me=True).agents}
        self.assertEqual(waiting, {"kid": "which branch?",
                                   "orch": "and a different question"})
        self.assertFalse(hasattr(self.b, "block"))
        self.assertFalse(hasattr(self.b, "blocked_descendants"))

    def test_a_question_writes_no_mail_to_the_human_but_keeps_a_durable_record(self):
        """The human has no mailbox, and the record must survive anyway.

        A desktop notification is gone the moment it is dismissed. The Question row is the
        record now — durable, with an id — and it is what `sb status --needs-me` reads.
        """
        store.create_agent(self.db, name="kid", role="worker", pane_id="w1:p1")
        q = self.b.ask(HUMAN, "which branch?", parts=HUMAN_PARTS, me="kid")
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) c FROM messages WHERE to_agent=?",
                            (HUMAN,)).fetchone()["c"], 0)
        row = store.get_question(self.db, q["id"])
        self.assertEqual((row["asker"], row["target"], row["state"], row["body"]),
                         ("kid", HUMAN, store.Q_OPEN, "which branch?"))
        [needs] = status.collect(self.db, self.h, needs_me=True).agents
        self.assertEqual((needs.name, needs.blocked_why), ("kid", "which branch?"))

    def test_answer_resolves_and_rings_and_a_bare_tell_does_neither(self):
        """THE lifecycle, and the rule that separates it from the verb it replaced.

        `sb block` was answered by any `sb tell` from the human, so an ordinary message
        could clear it by accident and nothing recorded what the answer had been. Only
        `answer` and `resolve` close a Question now — a `tell`, the human's included,
        reaches the agent and leaves the question exactly where it was.
        """
        store.create_agent(self.db, name="kid", role="worker", pane_id="w1:p1")
        q = self.b.ask(HUMAN, "which branch?", parts=HUMAN_PARTS, me="kid")["id"]

        self.b.tell(["kid"], "unrelated news", me=HUMAN)
        self.assertEqual(store.get_question(self.db, q)["state"], store.Q_OPEN)

        self.h.prompts.clear()
        self.b.answer(q, "use main", me=HUMAN)
        row = store.get_question(self.db, q)
        self.assertEqual((row["state"], row["answer"], row["resolved_by"]),
                         (store.Q_RESOLVED, "use main", HUMAN))
        self.assertEqual([n for n, _ in self.h.prompts], ["kid"])      # woken for it
        self.assertIn("use main", store.unread_for(self.db, "kid", mark=False)[-1]["body"])
        self.assertIsNone(status.collect(self.db, self.h).agents[0].blocked_why)

    def test_each_delivered_answer_names_the_question_it_resolves(self):
        """#356: with two questions open, a bare answer text could belong to either."""
        store.create_agent(self.db, name="kid", role="worker", pane_id="w1:p1")
        a = self.b.ask(HUMAN, "which branch?", parts=HUMAN_PARTS, me="kid")["id"]
        b = self.b.ask(HUMAN, "which port?", parts=HUMAN_PARTS, me="kid",
                       stage="Building")["id"]
        self.b.answer(b, "8080", me=HUMAN)
        self.b.answer(a, "main", me=HUMAN)
        self.assertEqual(
            [m["body"] for m in store.unread_for(self.db, "kid", mark=False)],
            [f'answer to question {b} ("which port?"): 8080',
             f'answer to question {a} ("which branch?"): main'])

    def test_a_question_records_the_pull_request_it_landed_on(self):
        """The pull request's own page finds its questions by this."""
        tid = tasks.create(self.db, title="t", by="human")
        store.create_agent(self.db, name="kid", role="worker", pane_id="w1:p1", task_id=tid)
        url = "https://github.com/o/r/pull/1"
        self.db.execute("INSERT INTO task_prs (url, task_id, number, linked_by, linked_at, state, "
                        "ours) VALUES (?,?,1,'kid',?,'open',1)", (url, tid, store.now()))
        self.db.commit()
        self.b.ask(HUMAN, "merge it?", me="kid", stage="Merge ready",
                   parts={**HUMAN_PARTS, "links": [{"title": None, "target": url, "kind": "url"}]})
        [e] = self.db.execute("SELECT payload FROM events WHERE kind='question_asked'")
        said = json.loads(e["payload"])
        self.assertEqual((said["prs"], said["merge"]), ([url], True))

    def test_the_question_in_a_delivered_answer_is_one_clipped_line(self):
        """The body may travel inline in a herdr prompt, which refuses newlines."""
        store.create_agent(self.db, name="kid", role="worker", pane_id="w1:p1")
        store.create_agent(self.db, name="orch", role="lead", pane_id="w1:p0")
        q = self.b.ask("orch", "first line\nsecond line " + "x" * 500, me="kid")["id"]
        self.b.answer(q, "yes", me="orch")
        [m] = store.unread_for(self.db, "kid", mark=False)
        self.assertNotIn("\n", m["body"])
        self.assertTrue(m["body"].startswith(
            f'answer to question {q} ("first line second line x'))
        self.assertTrue(m["body"].endswith('"): yes'))
        self.assertLess(len(m["body"]), 300)

    def test_resolve_and_withdraw_are_the_two_other_ends(self):
        """`resolved` says somebody dealt with it; `withdrawn` says the asker took it back.
        A readout that could not tell them apart would be counting answers nobody gave."""
        store.create_agent(self.db, name="kid", role="worker", pane_id="w1:p1")
        a = self.b.ask(HUMAN, "which branch?", parts=HUMAN_PARTS, me="kid")["id"]
        self.b.resolve_question(a, me=HUMAN)
        row = store.get_question(self.db, a)
        self.assertEqual((row["state"], row["answer"]), (store.Q_RESOLVED, None))

        b = self.b.ask(HUMAN, "and another", parts=HUMAN_PARTS, me="kid",
                       stage="Building")["id"]
        self.b.withdraw(b, me="kid")
        self.assertEqual(store.get_question(self.db, b)["state"], store.Q_WITHDRAWN)
        with self.assertRaises(ValueError):
            self.b.withdraw(b, me="kid")            # already closed; nothing to retract

    def test_a_question_to_an_agent_is_delivered_and_escalates_to_the_human(self):
        """Point-to-point stays point-to-point: an agent-targeted question is ordinary mail
        plus a durable row. `escalate` is the whole of escalation — the row keeps its id,
        its asker and its text, and now targets the human."""
        store.create_agent(self.db, name="orch", role="lead", pane_id="w1:p0")
        store.create_agent(self.db, name="kid", role="worker", parent="orch",
                           pane_id="w1:p1")
        q = self.b.ask("parent", "which branch?", me="kid")
        self.assertEqual(q["target"], "orch")
        [m] = store.unread_for(self.db, "orch", mark=False)
        self.assertIn("which branch?", m["body"])
        self.assertIn(str(q["id"]), m["body"])       # it can be answered without a lookup
        # NOT `needs_reply`: that line tells the reader to answer with `sb tell`, which is
        # the one thing that does not close a Question.
        self.assertEqual(m["needs_reply"], 0)
        # Nothing is on the human's board while an agent still owes the answer.
        self.assertEqual([a.name for a in status.collect(self.db, self.h,
                                                         needs_me=True).agents
                          if a.blocked], [])

        self.b.escalate(q["id"], me="kid")
        row = store.get_question(self.db, q["id"])
        self.assertEqual((row["target"], row["asker"], row["body"]),
                         (HUMAN, "kid", "which branch?"))
        self.assertIsNotNone(row["escalated_at"])
        self.assertEqual([a.name for a in status.collect(self.db, self.h,
                                                         needs_me=True).agents
                          if a.blocked], ["kid"])

    def test_a_root_agents_parent_question_obeys_the_human_cap(self):
        """C6 again, by the back door. `parent` from a ROOT agent resolves to the human, so a
        question typed at `parent` that would flatten a whole report onto a board row must be
        refused exactly as a literal `human` one is. The cap follows the RESOLVED target, not
        the typed word — `cli._validate` can only see the word, so `broker.ask` enforces it
        once resolution has run. A non-root agent's `parent` reaches a real agent and keeps
        the ordinary long message cap."""
        store.create_agent(self.db, name="root", role="lead", pane_id="w1:p0")
        store.create_agent(self.db, name="kid", role="worker", parent="root", pane_id="w1:p1")
        long = "x" * 3000
        with self.assertRaises(broker_mod.validate.Invalid):
            self.b.ask("parent", long, me="root")          # root's parent IS the human
        self.assertEqual(store.open_questions(self.db, asker="root"), [])   # nothing written
        q = self.b.ask("parent", long, me="kid")           # a real agent above — allowed
        self.assertEqual(q["target"], "root")

    def test_a_root_agents_parent_question_needs_the_human_parts(self):
        """The page reads about, blocked, catch-up and the options off the row, so a question
        that RESOLVES to the human is refused without them, whatever word was typed. A
        question to an agent stores whatever parts it was given and needs none."""
        store.create_agent(self.db, name="root", role="lead", pane_id="w1:p0")
        store.create_agent(self.db, name="kid", role="worker", parent="root", pane_id="w1:p1")
        with self.assertRaises(broker_mod.validate.Invalid):
            self.b.ask("parent", "which branch?", me="root")
        self.assertEqual(store.open_questions(self.db, asker="root"), [])
        q = self.b.ask("parent", "which branch?", parts=HUMAN_PARTS, me="root")["id"]
        self.assertEqual(json.loads(store.get_question(self.db, q)["parts"]), HUMAN_PARTS)
        q = self.b.ask("parent", "which branch?", me="kid")["id"]
        self.assertIsNone(store.get_question(self.db, q)["parts"])

    def test_a_question_whose_asker_is_gone_is_dropped(self):
        """#325 in as many words: "if its asker is gone, it's dropped". No timer and no
        auto-clear — the row stays open and simply stops summoning anybody."""
        store.create_agent(self.db, name="kid", role="worker", pane_id="w1:p1")
        q = self.b.ask(HUMAN, "which branch?", parts=HUMAN_PARTS, me="kid")["id"]
        store.set_state(self.db, "kid", "done")   # it reported; its row has ended
        self.assertEqual(store.get_question(self.db, q)["state"], store.Q_OPEN)
        self.assertEqual([a.name for a in status.collect(self.db, self.h).agents
                          if a.blocked], [])

    def test_an_interrupt_is_recorded_as_well_as_delivered(self):
        """It travels inline rather than as a doorbell, so without the row the instruction
        would exist only in a pane — and the store is the only memory (C7)."""
        store.create_agent(self.db, name="w", role="worker", pane_id="w1:p1")
        self.b.tell(["w"], "stop and do this instead", mode=INTERRUPT)
        [m] = self.db.execute(
            "SELECT * FROM messages WHERE to_agent='w'").fetchall()
        self.assertIn("stop and do this instead", m["body"])
        self.assertIsNotNone(m["read_at"])          # it already arrived, inline
        self.assertIsNotNone(m["delivered_at"])     # so nothing re-rings for it

    def test_every_line_sb_puts_in_a_pane_names_who_sent_it(self):
        """Item 3.3. Before tags an agent could not tell whether its parent redirected it,
        a sibling said hello, or Andrew typed into the pane. One tag covers ordinary mail,
        the inline interrupt body and the child-done delivery."""
        store.create_agent(self.db, name="lead", role="lead", pane_id="w1:p1")
        store.create_agent(self.db, name="kid", role="worker", parent="lead",
                           pane_id="w1:p2")
        self.b.tell(["kid"], "have a look at this", me="lead")
        self.assertIn("[sb: from lead]", self.h.prompts[-1][1])
        self.b.tell(["kid"], "stop, do this instead", me=HUMAN, mode=INTERRUPT)
        self.assertIn("[sb: from human]", self.h.prompts[-1][1])   # inline body
        self.b.done("shipped it", me="kid")
        self.assertIn("[sb: from kid]", self.h.prompts[-1][1])     # the parent's poke

    def test_the_inbox_spells_the_tag_the_same_way_the_doorbell_does(self):
        """They are one claim about one message and they used to disagree — `[3] from w1:`
        in the inbox, no sender at all in the pane. A reader cannot correlate two shapes."""
        import argparse
        store.create_agent(self.db, name="orch", role="lead")
        store.create_agent(self.db, name="w", role="worker", parent="orch",
                           pane_id="w1:p1")
        self.b.tell(["w"], "the branch is ready\nwith details", me="orch")
        doorbell = self.h.prompts[-1][1]
        args = argparse.Namespace(cmd="inbox", json=False, peek=False)
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"HERDR_PANE_ID": "w1:p1"}, clear=True), \
                contextlib.redirect_stdout(buf):
            from switchboard import cli
            self.assertEqual(cli._dispatch(args, self.b, self.db, self.h), 0)
        self.assertIn("[sb: from orch]", doorbell)
        self.assertIn("[sb: from orch]", buf.getvalue())

    def test_cli_inbox_prints_the_whole_message(self):
        """Reading marks mail read, so whatever the inbox leaves out is lost."""
        import argparse
        from switchboard import cli
        store.create_agent(self.db, name="orch", role="lead")
        store.create_agent(self.db, name="w", role="worker", parent="orch")
        body = "first line\nsecond line\n" + ("x" * 500) + " the end"

        def run(as_json):
            store.put_message(self.db, from_agent="orch", to_agent="w", kind="tell",
                              body=body, no_reply=True)
            args = argparse.Namespace(cmd="inbox", json=as_json, peek=False, full=False)
            buf = io.StringIO()
            with mock.patch.object(self.b, "whoami", return_value="w"), \
                    contextlib.redirect_stdout(buf):
                self.assertEqual(cli._dispatch(args, self.b, self.db, self.h), 0)
            return buf.getvalue()

        text = run(False)
        self.assertIn(body, text)
        self.assertIn("[no reply expected]", text)
        self.assertEqual(json.loads(run(True))["messages"][0]["body"], body)

    def test_cli_delegate_full_adds_agent_details_to_the_compact_receipt(self):
        """The default is a one-line receipt; --full exposes the spawned row."""
        import argparse
        from switchboard import cli
        calls = []

        def fake_delegate(*args, **kwargs):
            calls.append(kwargs)
            name = "worker-levels" if len(calls) == 1 else "worker-levels-full"
            store.create_agent(self.db, name=name, role="worker",
                               parent="orch", task="do the thing", workspace="orch",
                               branch="orch", cwd=str(self.repo))
            self.b.delivery_note = None
            return name

        def run(full):
            args = argparse.Namespace(
                cmd="delegate", task="do the thing", role="worker", as_prompt=None,
                with_=[], name="levels", workspace=None, isolation="shared", model=None,
                handoff=None, about=None, join_task=None, json=False, full=full,
                stage=None)
            buf = io.StringIO()
            with mock.patch.object(self.b, "whoami", return_value="orch"), \
                    mock.patch.object(self.b, "delegate", side_effect=fake_delegate), \
                    contextlib.redirect_stdout(buf):
                self.assertEqual(cli._dispatch(args, self.b, self.db, self.h), 0)
            return buf.getvalue()

        compact = run(False)
        full = run(True)
        self.assertIn("delegated to worker-levels", compact)
        self.assertNotIn("role", compact)
        self.assertIn("role      worker", full)
        self.assertIn("task      do the thing", full)
        self.assertEqual(len(calls), 2)

    def test_the_default_mode_rings_a_busy_agent_and_cancels_nothing(self):
        """Item 3.1's pass line. `agent prompt` queues — the text lands at the target's
        next tool-call boundary and the call in flight finishes (measured live), so the
        default no longer waits out a whole
        turn to say "you have mail". No `esc`: that is what separates this from interrupt,
        and a test that only checked the prompt would pass on a stealth interrupt."""
        store.create_agent(self.db, name="w", role="worker", pane_id="w1:p1")
        self.h.states_by_name = {"w": "working"}
        self.b.tell(["w"], "when you get a moment", me=HUMAN)
        self.assertEqual([n for n, _ in self.h.prompts], ["w"])     # rung, mid-turn
        self.assertEqual(self.h.keys, [])                           # nothing cancelled
        self.assertEqual(store.undelivered(self.db), [])            # nothing left waiting

    def test_hold_until_free_runs_on_our_own_signal_not_the_screen(self):
        """NORMAL does not consult the old hold-until-free path."""
        store.create_agent(self.db, name="w", role="worker", pane_id="w1:p1")
        self.h.states_by_name = {"w": "idle"}              # herdr's broken reading
        store.set_turn(self.db, "w", store.TURN_WORKING)   # what the hooks recorded
        self.b.tell(["w"], "not urgent", me=HUMAN)
        self.assertEqual([n for n, _ in self.h.prompts], ["w"])
        self.assertEqual(store.undelivered(self.db), [])

    def test_reviving_a_hookless_agent_does_not_manufacture_a_turn_it_cannot_close(self):
        """The wedge that held this repo's own top orchestrator's mail for a day.

        An agent whose session predates the activity signal has neither hook, so nothing
        can ever write its turn-END edge. `_revive` used to stamp `working` on it anyway
        for running an `sb` command — true about the moment, unclosable forever after —
        and `_busy` then deferred every held message to it for good. The column
        must stay NULL for that row: no signal, ask herdr, exactly as before the signal
        existed.
        """
        store.create_agent(self.db, name="top", role="lead", pane_id="w1:p1")
        store.set_state(self.db, "top", "done")
        with mock.patch.dict(os.environ, {"HERDR_PANE_ID": "w1:p1"}, clear=True):
            self.assertEqual(self.b.whoami(), "top")       # it ran an `sb` command
        a = store.get_agent(self.db, "top")
        self.assertEqual(a["state"], "working")            # revived, as before
        self.assertIsNone(a["turn"])                       # but no edge invented

        self.h.states_by_name = {"top": "idle"}
        self.restart_sb()
        self.b.tell(["top"], "your child reported", me=HUMAN)
        self.assertEqual([n for n, _ in self.h.prompts], ["top"])
        self.assertEqual(store.undelivered(self.db), [])

    def test_a_parent_that_was_mid_turn_is_woken_at_the_next_boundary(self):
        """NORMAL delivery queues a child's report for the parent's next boundary."""
        store.create_agent(self.db, name="lead", role="lead", pane_id="w1:p1")
        store.create_agent(self.db, name="kid", role="worker", parent="lead",
                           pane_id="w1:p2")
        self.h.states_by_name = {"lead": "working", "kid": "working"}
        self.b.done("shipped it", me="kid")
        self.assertEqual([n for n, _ in self.h.prompts], ["lead"])
        self.assertIn("[done] shipped it", self.h.prompts[-1][1])

    def _fanout(self, kids=("k1", "k2", "k3")):
        """An idle lead with `kids` children all still working."""
        store.create_agent(self.db, name="lead", role="lead", pane_id="w1:p1")
        for i, k in enumerate(kids):
            store.create_agent(self.db, name=k, role="worker", parent="lead",
                               pane_id=f"w1:p{i + 2}")
        self.h.states_by_name = {"lead": "idle", **{k: "working" for k in kids}}
        self.b._alive_cache = None
        return list(kids)

    @staticmethod
    def _later(seconds):
        """The clock the store stamps and reads with, moved on. Nothing else is faked:
        the holdback is decided by `store.now()` against rows the real code wrote."""
        return mock.patch.object(store, "now", lambda: int(time.time()) + seconds)

    def test_a_burst_of_sibling_dones_rings_the_parent_once(self):
        """#168. Three children finishing inside a second rang an idle parent three
        times, so the parent burned a turn on each instead of receiving one cohort result.

        The ring is held on the IDLE path and owed to `flush_pending`, which was already
        the one place that rings once for a whole backlog and names every sender in it.
        No timer and no process: the drain at the top of every `sb` command fires it.
        """
        kids = self._fanout()
        for k in kids:
            self.b.done(f"{k} shipped", me=k)
        self.assertEqual(self.h.prompts, [])            # not one ring during the burst
        self.assertEqual(self.b.flush_pending(), [])    # nor from the drain, mid-burst

        with self._later(broker_mod.RING_HOLDBACK + 1):  # the burst goes quiet
            self.assertEqual(self.b.flush_pending(), ["lead"])
        [(who, text)] = self.h.prompts
        self.assertEqual(who, "lead")
        for k in kids:                                   # ONE doorbell, naming all three
            self.assertIn(k, text)
        # Nothing was collapsed: every summary travelled in the one prompt and remains
        # in the durable message log, without an inbox-fetch turn.
        self.assertEqual(self.message_bodies("lead"),
                         [f"[done] {k} shipped" for k in kids])

    def test_the_holdback_never_touches_a_question_or_an_interrupt(self):
        """The two absolute carve-outs, checked while a holdback is open on the target.

        Neither is exempted by name: a human-targeted Question writes no message row and
        reaches a person through `_surface`, and an interrupt is `mode=INTERRUPT`, which
        never reaches the when-idle branch the holdback lives on.
        """
        kids = self._fanout(("k1", "k2"))
        self.b.done("k1 shipped", me=kids[0])
        self.assertEqual(self.h.prompts, [])                       # a hold is open on lead
        self.assertTrue(self.b._holdback_open("lead"))

        self.b.tell(["lead"], "stop, do this instead", me=HUMAN, mode=INTERRUPT)
        self.assertEqual([n for n, _ in self.h.prompts], ["lead"])  # straight through

        self.b.done("k2 shipped", me=kids[1])                      # hold still open
        self.b.ask(HUMAN, "which branch?", parts=HUMAN_PARTS, me="lead")
        self.assertTrue(any("which branch?" in n for n in self.h.notifications))

    def test_one_child_reporting_to_an_idle_parent_still_rings_at_once(self):
        """No regression for the common shape. A parent with no other live child cannot
        have a burst, so there is nothing to coalesce with and nothing is held — the
        doorbell rings from `done` itself, exactly as before #168."""
        store.create_agent(self.db, name="lead", role="lead", pane_id="w1:p1")
        store.create_agent(self.db, name="kid", role="worker", parent="lead",
                           pane_id="w1:p2")
        self.h.states_by_name = {"lead": "idle", "kid": "working"}
        self.b.done("shipped it", me="kid")
        self.assertEqual([n for n, _ in self.h.prompts], ["lead"])
        self.assertFalse(self.b._holdback_open("lead"))
        self.assertEqual(store.undelivered(self.db), [])

    def test_a_dead_childs_ping_waits_for_a_busy_parent(self):
        """A failure travels the same rails as a `done`, so it inherits the hold without a
        line of its own: `status._record_gone` writes the message, `flush_pending` rings
        it, and `_ring`'s when-idle guards decide when. Mid-turn is held.
        """
        store.create_agent(self.db, name="lead", role="lead", pane_id="w1:p1",
                           session_id="s1")
        store.create_agent(self.db, name="kid", role="worker", parent="lead",
                           pane_id="w1:p2", session_id="s2", task="rewrite the parser")
        self.h.states_by_name = {"lead": "working"}                # kid's pane is gone
        no_checkout(self.db, "kid")                                # and so is its checkout
        later = store.now() + int(status.GONE_CONFIRM_GRACE) + 1
        status.collect(self.db, self.h)
        status.collect(self.db, self.h, now=later)                 # the death is recorded
        self.assertEqual(store.get_agent(self.db, "kid")["state"], status.GONE_STATE)

        self.b._alive_cache = None
        self.assertEqual(self.b.flush_pending(), [])               # held: lead is mid-turn
        self.assertEqual(self.h.prompts, [])

        self.h.states_by_name = {"lead": "idle"}                   # its turn ends
        self.b._alive_cache = None
        self.assertEqual(self.b.flush_pending(), ["lead"])
        delivered = self.h.prompts[-1][1]
        self.assertIn("rewrite the parser", delivered)
        self.assertIn("[failed] kid ", delivered)

    def test_the_doorbell_does_not_ring_for_mail_the_agent_already_read(self):
        """A ring says "you have mail" — to an agent that has already got it, that is a
        whole turn spent discovering an empty inbox (C0).

        The agent is mid-turn, so the ring is held back; it runs `sb inbox` of its own
        accord and reads the message anyway. Those rows stay un-announced for good, and
        ringing on un-announced alone would chase them every `sb` command from now on.
        """
        store.create_agent(self.db, name="w", role="worker", pane_id="w1:p1")
        self.h.states_by_name = {"w": "working"}
        self.b.tell(["w"], "review the PR", me=HUMAN)
        self.assertEqual([n for n, _ in self.h.prompts], ["w"])
        self.assertEqual([m["body"] for m in self.b.inbox(me="w")], ["review the PR"])
        self.h.states_by_name = {"w": "idle"}
        self.b._alive_cache = None
        self.assertEqual(self.b.flush_pending(), [])               # nothing to announce
        self.assertEqual([n for n, _ in self.h.prompts], ["w"])
        self.assertEqual(len(store.undelivered(self.db)), 0)
        self.assertEqual(store.unseen(self.db), [])                # but the agent knows

    def test_flush_costs_nothing_when_there_is_no_pending_mail(self):
        self.assertEqual(self.b.flush_pending(), [])
        self.assertIsNone(self.b._alive_cache)                     # herdr never consulted

    def test_an_interrupt_always_lands_now(self):
        """Deferring an interrupt would defeat its entire purpose."""
        store.create_agent(self.db, name="w", role="worker", pane_id="w1:p1")
        self.h.states_by_name = {"w": "working"}
        self.b.tell(["w"], "stop", mode=INTERRUPT)
        self.assertTrue(any(n == "w" for n, _ in self.h.prompts))

    def test_an_unrung_doorbell_never_falls_back_to_the_pane_shell(self):
        """`pane run` types into the pane's SHELL, so the fallback executed the text.

        It was not a recovery path either: herdr drops the name binding when the agent
        leaves the foreground, and an agent whose TUI is gone cannot read typed-in text
        any more than it can read a prompt. So the ring just fails, and the message stays
        queued for the next `flush_pending`.
        """
        store.create_agent(self.db, name="w", role="worker", pane_id="w1:p1")
        self.h.unreachable.add("w")
        self.b.tell(["w"], "you have mail", me=HUMAN)
        self.assertEqual(self.h.pane_prompts, [])
        self.assertEqual(self.h.prompts, [])
        # Still undelivered, so the next `sb` command rings it again.
        self.assertEqual([m["to_agent"] for m in store.undelivered(self.db)], ["w"])

    def test_a_lost_name_binding_is_recorded_as_its_own_failure(self):
        """herdr answering `agent_not_found` for an agent it is STILL listing as alive is
        the signature of a lost name binding (`2026-08-09-004626`) — not a dead agent.

        Nothing can fix it from here: the binding lives in herdr. What matters is that it
        stops being indistinguishable from an ordinary hiccup, because the mail queued
        behind it will never be announced by anything.
        """
        store.create_agent(self.db, name="w", role="worker", pane_id="w1:p1")
        self.h.states_by_name = {"w": "idle"}        # herdr still lists it, and idle
        self.h.unreachable.add("w")                  # ...but will not answer to the name

        self.b.tell(["w"], "you have mail", me=HUMAN)

        [ev] = [r for r in store.recent_events(self.db, agent="w")
                if r["kind"] == "ring_failed"]
        self.assertIn("name_binding_lost", ev["payload"])
        self.assertIn("agent_not_found", self.b.unreachable("w"))
        self.assertEqual([m["to_agent"] for m in store.undelivered(self.db)], ["w"])

    def test_the_agents_own_messages_do_not_hide_a_lost_binding(self):
        """Every message is in the one event log under its sender. An agent that sends a
        lot after its binding was lost must still read as unreachable."""
        store.create_agent(self.db, name="w", role="worker", pane_id="w1:p1")
        store.create_agent(self.db, name="lead", role="lead")
        self.h.states_by_name = {"w": "idle"}
        self.h.unreachable.add("w")
        self.b.tell(["w"], "you have mail", me=HUMAN)
        for i in range(broker_mod.EVENT_SCAN + 50):
            store.put_message(self.db, from_agent="w", to_agent="lead", kind="tell",
                              body=f"note {i}")
        self.assertIn("agent_not_found", self.b.unreachable("w"))

    def test_an_agent_herdr_has_dropped_is_not_called_a_lost_binding(self):
        """It is the pair that means something: refused BY NAME while still listed. An
        agent herdr no longer lists is simply gone, and saying "go look at its pane" about
        a pane that closed under it would send a person to an empty screen."""
        store.create_agent(self.db, name="w", role="worker", pane_id="w1:p1")
        self.h.states_by_name = {}                   # herdr has dropped it entirely
        self.h.unreachable.add("w")

        self.b.tell(["w"], "you have mail", me=HUMAN)

        [ev] = [r for r in store.recent_events(self.db, agent="w")
                if r["kind"] == "ring_failed"]
        self.assertNotIn("name_binding_lost", ev["payload"])
        self.assertIsNone(self.b.unreachable("w"))

    def test_a_ring_that_lands_later_clears_the_unreachable_reading(self):
        """It is an observation, not a state: the next ring that works disproves it."""
        store.create_agent(self.db, name="w", role="worker", pane_id="w1:p1")
        self.h.states_by_name = {"w": "idle"}
        self.h.unreachable.add("w")
        self.b.tell(["w"], "first", me=HUMAN)
        self.assertIsNotNone(self.b.unreachable("w"))

        self.h.unreachable.discard("w")              # herdr found the name again
        self.b.tell(["w"], "second", me=HUMAN)
        self.assertIsNone(self.b.unreachable("w"))

    def test_a_deferred_doorbell_is_not_an_unreachable_agent(self):
        """Mid-turn is the ordinary case and it rings itself out; promising delivery there
        is honest, which is exactly what makes the unreachable warning worth reading."""
        store.create_agent(self.db, name="w", role="worker", pane_id="w1:p1")
        self.h.states_by_name = {"w": "working"}
        self.b.tell(["w"], "later", me=HUMAN)
        self.assertIsNone(self.b.unreachable("w"))

    def test_an_undeliverable_interrupt_fails_loudly_instead_of_being_marked_read(self):
        """`mark_collected` used to fire before delivery was attempted, so an interrupt
        that never arrived was recorded as one the agent had already read."""
        store.create_agent(self.db, name="w", role="worker", pane_id="w1:p1")
        self.h.unreachable.add("w")
        with self.assertRaises(Undeliverable) as cm:
            self.b.tell(["w"], "stop what you are doing", mode=INTERRUPT)
        self.assertEqual(cm.exception.who, "w")
        self.assertIn("agent_not_found", cm.exception.message)   # what herdr actually said
        self.assertIn("sb inbox", cm.exception.message)          # and what to do about it
        self.assertEqual(self.h.pane_prompts, [])                # no shell fallback
        [m] = store.undelivered(self.db)                         # queued, not read
        self.assertIsNone(m["read_at"])

    def test_an_interrupt_is_delivered_confirmed_and_a_doorbell_is_not(self):
        """The interrupt is the one ring whose TEXT is the message, so it is the one ring
        a bare `agent prompt` cannot be trusted with: a first-run dialog eats the text and
        moves the agent's state anyway, and the send reports success over a wedged agent.
        Ordinary mail may carry a bounded inline payload, but it stays durable and falls
        back to an inbox notice if proof fails; only interrupt must prove delivery before
        returning — this asserts the split, not just the interrupt half."""
        store.create_agent(self.db, name="w", role="worker", pane_id="w1:p1",
                           cwd=str(self.repo))
        self.b.tell(["w"], "you have mail", me=HUMAN)
        self.assertEqual(self.h.proofs, [])                # doorbell: fire and forget
        self.b.tell(["w"], "stop and do this instead", me=HUMAN, mode=INTERRUPT)
        self.assertEqual([n for n, _ in self.h.proofs], ["w"])
        self.assertIn("stop and do this instead", self.h.prompts[-1][1])

    def test_the_interrupts_proof_is_the_targets_own_transcript(self):
        """Which agent's record answers "did it land" is the one thing only the broker
        can get right, so the proof is run here rather than assumed: it must say no to a
        pane that swallowed the text and yes once the words are in that agent's own
        transcript. Anything read off herdr's terminal state would say yes to both."""
        home = Path(self.tmp.name) / "home"
        cwd = str(self.repo / "ws")
        store.create_agent(self.db, name="w", role="worker", pane_id="w1:p1", cwd=cwd)
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            self.b.tell(["w"], "stop and do this instead", me=HUMAN, mode=INTERRUPT)
            [(_, proof)] = self.h.proofs
            since = time.time() - 1
            self.assertFalse(proof(since))             # nothing in its record yet
            body = self.h.prompts[-1][1]
            d = home / ".claude" / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", cwd)
            d.mkdir(parents=True, exist_ok=True)
            (d / "sess.jsonl").write_text(json.dumps({
                "type": "user",
                "message": {"role": "user", "content": body},
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }) + "\n")
            self.assertTrue(proof(since))              # the agent itself now holds it

    def test_an_interrupt_no_send_could_confirm_stays_queued_and_unread(self):
        """The failure this fix is for: herdr's `agent prompt` returned fine and the agent
        never got the text. Now that the send must be PROVED, that is an undeliverable
        interrupt — loud, and left in the inbox for the agent to find — rather than a
        message recorded as read by an agent that never saw it."""
        store.create_agent(self.db, name="w", role="worker", pane_id="w1:p1",
                           cwd=str(self.repo))
        self.h.undeliverable.add("w")          # prompt "works", nothing ever confirms it
        with self.assertRaises(Undeliverable) as cm:
            self.b.tell(["w"], "stop and do this instead", me=HUMAN, mode=INTERRUPT)
        self.assertEqual(cm.exception.who, "w")
        self.assertIn("not_delivered", cm.exception.message)
        self.assertEqual(self.h.prompts, [])                     # never sent, unconfirmed
        [m] = store.undelivered(self.db)
        self.assertIsNone(m["read_at"])
        self.assertIn("stop and do this instead", m["body"])

    # -- the doorbell whose Enter was dropped (7.x) ------------------------

    def _target(self) -> None:
        """An ordinary live agent with a transcript on disk, under a fake HOME."""
        self.home = Path(self.tmp.name) / "home"
        self.cwd = str(self.repo / "ws")
        store.create_agent(self.db, name="w", role="worker", pane_id="w1:p1",
                           cwd=self.cwd, session_id="sess-w")
        self.bucket = (self.home / ".claude" / "projects"
                       / re.sub(r"[^a-zA-Z0-9]", "-", self.cwd))
        self.bucket.mkdir(parents=True)
        (self.bucket / "sess-w.jsonl").write_text("")

    def _age_rings(self, seconds: int = 60) -> None:
        """Put the ring bookkeeping into the past.

        Backdated rather than slept through. Nothing is judged inside `RING_SETTLE` — not
        the send, and not a repair either — so a test that did not age these would only
        ever see the confirmer decline to look.
        """
        self.db.execute("UPDATE events SET created_at=created_at-? WHERE kind LIKE 'ring%'",
                        (seconds,))
        self.db.execute("UPDATE messages SET created_at=created_at-?", (seconds,))
        self.db.commit()

    def _ring_and_age(self) -> str:
        """Ring w's doorbell, age it, and return the text that went out."""
        self.b.tell(["w"], "x" * broker_mod.INLINE_MAIL_MAX, me=HUMAN)
        self._age_rings()
        return self.h.prompts[-1][1]

    def _confirm(self) -> list[str]:
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            self.b.flush_pending()
        return [r["kind"] for r in store.recent_events(self.db, agent="w")]

    def test_a_doorbell_the_busy_target_queued_is_confirmed_not_sent_again(self):
        """The false positive matters as much as the true one. A busy Claude Code records
        a prompt it takes as a `queue-operation`/`enqueue` and writes nothing user-side
        until the turn ends — 3 min 09 s later, measured — so a confirmer that cannot read
        that record re-sends every correct delivery to every working agent in the fleet."""
        self._target()
        text = self._ring_and_age()
        (self.bucket / "sess-w.jsonl").write_text(json.dumps({
            "type": "queue-operation", "operation": "enqueue", "content": text,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }) + "\n")
        self.assertIn("ring_confirmed", self._confirm())
        self.assertEqual(len(self.h.prompts), 1)          # rung once, and left alone

    def test_a_doorbell_nothing_recorded_is_re_sent_and_then_given_up_on(self):
        """The bug: `agent prompt` pasted the text and the Enter was dropped, so `sb tell`
        reported success over a message that will never be seen. The agent's own transcript
        says nothing, so the doorbell is SENT AGAIN — never Enter pressed on a box nobody
        has read, which could submit a human's half-typed line or answer a modal — and the
        repairs are capped, so an agent that cannot be reached at all is logged rather than
        rung for ever."""
        self._target()
        text = self._ring_and_age()
        self._confirm()
        self.assertEqual(len(self.h.prompts), 2)      # nothing recorded it: sent again
        self._confirm()
        self.assertEqual(len(self.h.prompts), 2)      # and the repair gets its own window

        # Measured live before that window existed: every `sb` command any agent runs comes
        # through `flush_pending`, so the second repair went out inside the same second as
        # the first, before the first could possibly have been taken.
        for _ in range(3):
            self._age_rings()
            kinds = self._confirm()
        self.assertEqual([t for _, t in self.h.prompts], [text, text, text])
        self.assertEqual(kinds.count("ring_repaired"), 2)
        self.assertIn("ring_unconfirmed", kinds)
        [m] = store.unread_for(self.db, "w", mark=False)   # still there to be read
        self.assertEqual(m["body"], "x" * broker_mod.INLINE_MAIL_MAX)

    def test_confirmed_inline_mail_is_only_then_marked_read(self):
        self._target()
        (mid,) = self.b.tell(["w"], "short instruction", me=HUMAN)
        text = self.h.prompts[-1][1]
        self.assertIsNone(store.get_message(self.db, mid)["read_at"])
        self._age_rings()
        (self.bucket / "sess-w.jsonl").write_text(json.dumps({
            "type": "queue-operation", "operation": "enqueue", "content": text,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }) + "\n")
        self.assertIn("ring_confirmed", self._confirm())
        self.assertIsNotNone(store.get_message(self.db, mid)["read_at"])

    def test_oversized_mail_stays_durable_and_sends_only_the_inbox_notice(self):
        """The stored-message cap is deliberately generous; the inline cap is the smaller
        context-budget decision. A legal long message must not be forced into the next
        turn, and falling back must not lose or mark its durable body as read."""
        self._target()
        body = "x" * broker_mod.INLINE_MAIL_MAX
        (mid,) = self.b.tell(["w"], body, me=HUMAN)
        sent = self.h.prompts[-1][1]
        self.assertIn("Run: sb inbox", sent)
        self.assertNotIn(body, sent)
        saved = store.get_message(self.db, mid)
        self.assertEqual(saved["body"], body)
        self.assertIsNone(saved["read_at"])

    def test_unconfirmed_inline_mail_falls_back_to_a_repairable_inbox_notice(self):
        self._target()
        (mid,) = self.b.tell(["w"], "short instruction", me=HUMAN)
        payload = self.h.prompts[-1][1]
        self._age_rings()
        kinds = self._confirm()
        self.assertIn("ring_fallback_claimed", kinds)
        self.assertEqual(len(self.h.prompts), 2)
        self.assertNotEqual(self.h.prompts[-1][1], payload)
        self.assertIn("Run: sb inbox", self.h.prompts[-1][1])
        self.assertIsNone(store.get_message(self.db, mid)["read_at"])

    def _land(self, text: str) -> None:
        with (self.bucket / "sess-w.jsonl").open("a") as fh:
            fh.write(json.dumps({
                "type": "queue-operation", "operation": "enqueue", "content": text,
                "timestamp": datetime.now(timezone.utc).isoformat()}) + "\n")

    def test_a_second_message_goes_inline_and_each_is_judged_on_its_own(self):
        self._target()
        (first,) = self.b.tell(["w"], "first\ninstruction", me=HUMAN)
        (second,) = self.b.tell(["w"], "second instruction", me=HUMAN)
        sent = [t for _, t in self.h.prompts]
        self.assertIn("first\ninstruction", sent[0])
        self.assertIn("second instruction", sent[1])
        self.assertEqual(self.message_bodies("w"),
                         ["first\ninstruction", "second instruction"])
        self._age_rings()
        self._land(sent[1])
        self._confirm()
        self.assertIsNone(store.get_message(self.db, first)["read_at"])
        self.assertIsNotNone(store.get_message(self.db, second)["read_at"])
        self.assertEqual(len(self.h.prompts), 3)
        self.assertIn("Run: sb inbox", self.h.prompts[-1][1])

    def test_an_unread_inbox_notice_is_not_followed_by_another(self):
        self._target()
        big = "x" * broker_mod.INLINE_MAIL_MAX
        self.b.tell(["w"], big, me=HUMAN)
        self.b.tell(["w"], big, me=HUMAN)
        self.assertEqual(len(self.h.prompts), 1)
        self.assertEqual(len(self.b.inbox(me="w")), 2)
        self.b.tell(["w"], big, me=HUMAN)
        self.assertEqual(len(self.h.prompts), 2)

    def test_an_arrived_notice_does_not_swallow_the_backlog_of_a_restored_agent(self):
        self._target()
        self.b.tell(["w"], "x" * broker_mod.INLINE_MAIL_MAX, me=HUMAN)
        self._age_rings()
        self._land(self.h.prompts[-1][1])
        self._confirm()
        store.reannounce_for(self.db, "w")
        self.b.flush_pending()
        self.assertEqual(len(self.h.prompts), 2)

    def test_a_failed_notice_gives_back_the_mail_it_was_covering(self):
        self._target()
        other, big = self.restart_sb(), "x" * broker_mod.INLINE_MAIL_MAX

        def prompt(name, text):
            other.tell(["w"], big, me=HUMAN)
            raise HerdrError("agent_blocked", "dialog")

        with mock.patch.object(self.h, "prompt", prompt):
            self.b.tell(["w"], big, me=HUMAN)
        self.assertEqual(len(store.unseen_for(self.db, "w")), 2)

    def test_inbox_does_not_hand_back_mail_that_already_landed(self):
        self._target()
        self.b.tell(["w"], "already seen", me=HUMAN)
        self._land(self.h.prompts[-1][1])
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            self.assertEqual(self.b.inbox(me="w"), [])
        self.assertEqual(store.unread_for(self.db, "w", mark=False), [])

    def test_a_drain_running_during_the_send_does_not_paste_the_message_again(self):
        self._target()
        other = self.restart_sb()
        real = self.h.prompt

        def prompt(name, text):
            real(name, text)
            if len(self.h.prompts) == 1:
                other.flush_pending()

        with mock.patch.object(self.h, "prompt", prompt):
            self.b.tell(["w"], "once only", me=HUMAN)
        self.assertEqual(len(self.h.prompts), 1)

    def test_a_failed_prompt_gives_the_message_back_to_the_next_drain(self):
        self._target()
        with mock.patch.object(self.h, "prompt",
                               side_effect=HerdrError("agent_blocked", "dialog")):
            (mid,) = self.b.tell(["w"], "try again", me=HUMAN)
        self.assertIsNone(store.get_message(self.db, mid)["delivered_at"])
        self.b.flush_pending()
        self.assertEqual(len(self.h.prompts), 1)

    def test_inline_fallback_has_one_claim_against_stale_confirmers(self):
        self._target()
        self.b.tell(["w"], "short instruction", me=HUMAN)
        ring = self.b._rings("w")[-1]
        self.assertTrue(ring["inline_ids"])
        claims = [self.b._claim_inline_fallback(
            "w", ring, reason="test", text="fallback") for _ in range(3)]
        self.assertEqual(claims, [True, False, False])
        fallback = self.b._rings("w")[-1]
        self.assertEqual(fallback["text"], "fallback")
        self.assertTrue(fallback["notice_ids"])

    def test_the_repair_cap_holds_against_a_stale_read(self):
        """What `RING_REPAIRS` counts is the claim, not the count that decided to try.

        `flush_pending` runs at the head of every `sb` command, so several processes reach
        `_confirm_rings` for the same stalled ring inside one race window — reproduced with
        four, all reading `tries=0`, all believing they were repair number one, all sending.
        Handing `_claim_repair` that same stale ring over and over is that race made
        deterministic: the third call must find no slot left, whatever the read said.
        """
        self._target()
        self._ring_and_age()
        ring = self.b._rings("w")[-1]
        self.assertEqual(ring["tries"], 0)
        seen = [self.b._claim_repair("w", ring, store.now()) for _ in range(3)]
        self.assertEqual(seen, [1, 2, None])

    # -- applying a preset to your own session (6.4) -----------------------

    def _preset(self, name: str, text: str) -> None:
        d = self.repo / ".switchboard" / "presets"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{name}.md").write_text(text)

    def test_applying_a_preset_pastes_it_into_the_callers_own_session(self):
        """"sb pastes it in, the same path as any other message" — so the text is on the
        wire, not merely printed by the command the agent ran."""
        self._preset("ritual", "# ritual\nCount to three before answering.")
        store.create_agent(self.db, name="w", role="worker", pane_id="w1:p1")
        self.b.apply_preset("ritual", me="w")
        [(who, text)] = self.h.prompts
        self.assertEqual(who, "w")
        self.assertIn("Count to three", text)
        self.assertIn("[sb: from w]", text)      # tagged, like every other sb line
        self.assertNotIn("\n", text)             # herdr refuses a multi-line argument

    def test_the_applied_preset_is_a_message_the_agent_sent_to_itself(self):
        """The one shape no other verb produces. It has to be durable — `sb inspect` shows
        what an agent was told, and a procedure it adopted mid-run belongs in that record."""
        self._preset("ritual", "Count to three.")
        store.create_agent(self.db, name="w", role="worker", pane_id="w1:p1")
        mid = self.b.apply_preset("ritual", me="w")
        m = store.get_message(self.db, mid)
        self.assertEqual((m["from_agent"], m["to_agent"]), ("w", "w"))
        self.assertIsNotNone(m["delivered_at"])
        # ...and NOT waiting in its own inbox: it travelled inline, so a second copy would
        # be the agent reading the same procedure twice and `cleanup` calling it unread mail.
        self.assertEqual(store.unread_for(self.db, "w", mark=False), [])

    def test_a_preset_that_does_not_exist_is_refused_before_anything_is_sent(self):
        store.create_agent(self.db, name="w", role="worker", pane_id="w1:p1")
        with self.assertRaises(KeyError):
            self.b.apply_preset("no-such-thing", me="w")
        self.assertEqual(self.h.prompts, [])

    def test_a_human_has_no_session_to_apply_a_preset_to(self):
        self._preset("ritual", "Count to three.")
        with self.assertRaises(ValueError) as cm:
            self.b.apply_preset("ritual", me=HUMAN)
        self.assertIn("sb presets ritual", str(cm.exception))   # what to type instead

    # -- mail to an agent that has finished -------------------------------

    def test_no_doorbell_is_rung_for_an_agent_that_has_finished(self):
        """A real agent stops answering to its name the moment its turn ends, so the ring
        can only fail — and `flush_pending` re-attempted it on every `sb` command anyone
        ran, forever. The message is still written: this skips the announcement, not the
        mail."""
        store.create_agent(self.db, name="w", role="worker", parent="orch", pane_id="w1:p1")
        store.set_state(self.db, "w", "done")
        self.b.tell(["w"], "one more thing", me=HUMAN)
        self.assertEqual(self.h.prompts, [])
        self.assertEqual([m["body"] for m in store.unread_for(self.db, "w", mark=False)],
                         ["one more thing"])
        self.assertIn("ring_skipped",
                      [e["kind"] for e in store.recent_events(self.db, agent="w")])

    def test_a_finished_agent_that_herdr_still_knows_is_rung_normally(self):
        """The guard needs a positive answer, not a missing one. A done agent whose pane
        is still there can still be given a turn — and a done PARENT collecting its
        children's summaries is exactly that shape."""
        store.create_agent(self.db, name="w", role="worker", pane_id="w1:p1")
        store.set_state(self.db, "w", "done")
        self.h.states_by_name = {"w": "idle"}
        self.b.tell(["w"], "one more thing", me=HUMAN)
        self.assertEqual([n for n, _ in self.h.prompts], ["w"])

    def test_a_herdr_that_cannot_be_asked_never_silences_the_doorbell(self):
        """Unknown is not gone. Reading an outage as death would hold back the doorbell
        for a whole live fleet."""
        store.create_agent(self.db, name="w", role="worker", pane_id="w1:p1")
        store.set_state(self.db, "w", "done")
        self.h.list_error = HerdrError("connection_refused", "herdr is down")
        self.b.tell(["w"], "one more thing", me=HUMAN)
        self.assertEqual([n for n, _ in self.h.prompts], ["w"])

    def test_the_flush_stops_chasing_mail_for_an_agent_that_is_gone(self):
        """The backlog half. The guard stops NEW rings; messages already on disk for an
        agent whose pane has gone would otherwise stay in `unseen` forever, re-derived by
        every flush and reported as outstanding by every readout."""
        store.create_agent(self.db, name="w", role="worker")      # closed: no pane
        store.set_state(self.db, "w", "done")
        store.put_message(self.db, from_agent=HUMAN, to_agent="w", kind="tell", body="hi")
        self.assertEqual(self.b.flush_pending(), [])
        self.assertEqual(store.unseen(self.db), [])
        self.assertEqual(self.h.prompts, [])
        # Cleared, not discarded — the body is still there to be read in the log.
        [e] = [e for e in store.recent_events(self.db, agent="w") if e["kind"] == "mail_cleared"]
        self.assertIn("hi", e["payload"])

    def test_the_flush_keeps_mail_for_a_finished_agent_whose_pane_is_still_there(self):
        """A person can put a turn back into that pane, so its inbox is not written off —
        it only loses the doorbell.

        herdr has to SAY the pane is still there, and that is why `states_by_name` is set
        here: the `pane_id` on a finished row outlives the pane itself, so the column alone
        was never evidence of an inbox anybody could open (see `_clear_unreadable_mail`).
        """
        store.create_agent(self.db, name="w", role="worker", pane_id="w1:p1")
        store.set_state(self.db, "w", "done")
        self.h.states_by_name = {"w": "idle"}
        self.h.evicted.add("w")               # listed, but no longer rung by name
        self.h.unreachable.add("w")
        store.put_message(self.db, from_agent=HUMAN, to_agent="w", kind="tell", body="hi")
        self.assertEqual(self.b.flush_pending(), [])
        self.assertEqual([m["body"] for m in store.unread_for(self.db, "w", mark=False)], ["hi"])
        # Un-announceable, not written off: it is still owed to a mailbox that exists.
        [m] = self.db.execute("SELECT * FROM messages").fetchall()
        self.assertIsNone(m["undeliverable_at"])

    def test_mail_to_an_agent_whose_pane_died_stops_asking_the_human_for_anything(self):
        """The queue that is always full is the same as no queue (`2026-08-09-233230`).

        The row keeps its `pane_id` when an agent dies — only `cleanup` clears it — so the
        old rule read "there is still a mailbox someone could open" off a pane that no
        longer existed, stamped the mail un-announceable and left it unread forever. Unread
        is what `needs_human` counts, so the dead agent stayed on the human's list with
        nothing in the fleet able to move it.

        Since wave 4 the row does not leave that list altogether, and the difference is
        what it is on the list FOR. The mail claim is gone — that is this test's subject
        and is unchanged — and what remains is the one per-agent item §9 asks for ("Agent
        <x> is not restorable — <n> messages held"), which reports the backlog as a
        count on one line instead of as a queue entry per message. One line per dead agent
        that goes away when the row is closed is not the queue the incident was about.
        """
        # A session id, so its absence from herdr is a death rather than a spawn still in
        # flight (`status.collect`'s SPAWN_GRACE).
        store.create_agent(self.db, name="w", role="worker", pane_id="w1:p1",
                           session_id="sess-w")
        store.put_message(self.db, from_agent="orch", to_agent="w", kind="tell",
                          body="please review the auth change")
        self.h.states_by_name = {}                  # its pane went with it
        reap_gone(self.db, self.h, "w")             # and its checkout: a real end
        self.assertEqual(store.get_agent(self.db, "w")["state"], "failed")

        self.restart_sb()
        self.assertEqual(self.b.flush_pending(), [])
        [a] = status.collect(self.db, self.h, needs_me=True).agents
        self.assertFalse(a.waiting_to_be_rung)      # no claim on a person for the MAIL
        self.assertTrue(a.not_restorable)           # on the list as the §9 item instead
        # ONE held, asserted as a number. `unread` is 0 by now — `_clear_unreadable_mail`
        # has written the backlog off, which is the whole point of the branch above — and
        # interpolating it here is how this line passed while the item told a human that an
        # agent who cannot come back was holding nothing. The item counts `held`.
        self.assertEqual(a.unread, 0)
        self.assertEqual(a.held, 1)
        self.assertIn("is not restorable — 1 messages held",
                      "\n".join(status._attention(
                          status.collect(self.db, self.h))))

        # Nothing is discarded, and nothing is pretended to have been read: the message is
        # still in that agent's inbox, body and all, for `sb inspect` and for a restore.
        [m] = store.unread_for(self.db, "w", mark=False)
        self.assertEqual(m["body"], "please review the auth change")
        self.assertIsNotNone(m["undeliverable_at"])

    def test_closing_an_agent_clears_the_backlog_the_open_pane_left_behind(self):
        """The half no sweep could reach.

        Mail held gently while the pane was open is stamped `delivered_at`, which takes it
        out of `unseen()` — the only work list `flush_pending` has. So once the pane went,
        nothing looked at those rows again: unread forever, the agent in NEEDS YOU forever,
        and `sb cleanup` itself the one event that could have known.
        """
        self._evicted()                                   # done, pane open, name evicted
        self.b.tell(["w"], "are you there?", me=HUMAN)
        self.assertIsNone(self.db.execute(
            "SELECT undeliverable_at u FROM messages").fetchone()["u"])
        self.assertEqual(status.collect(self.db, self.h, needs_me=True).agents[0].name, "w")

        self.restart_sb()
        self.assertEqual(list(self.b.cleanup(["w"], me=HUMAN)), ["w"])
        self.assertEqual(status.collect(self.db, self.h, needs_me=True).agents, [])
        [m] = store.unread_for(self.db, "w", mark=False)   # still there, still unread
        self.assertIsNotNone(m["undeliverable_at"])

    # -- the endless ring loop: a done agent herdr still LISTS but no longer answers to --

    def _evicted(self, name="w"):
        """The ordinary state of a done agent: pane open, turn ended, name binding gone.

        herdr lists the pane as `{"agent": "<name>"}` with no `name` field, which is how it
        stays visible to `agent list` while `agent get` answers agent_not_found.
        """
        store.create_agent(self.db, name=name, role="worker", pane_id="w1:p1")
        store.set_state(self.db, name, "done")
        self.h.states_by_name = {name: "idle"}
        self.h.evicted.add(name)
        self.h.unreachable.add(name)          # and the ring would fail if it were tried

    def test_a_listed_pane_is_not_a_name_herdr_answers_to(self):
        """The defect itself, in one assertion. `Agent.from_json` fills a missing `name`
        from `agent`, so the evicted row still yields the agent's own name — and the guard
        that asked `agent list` for membership read that fallback as proof of the very
        binding it exists to detect the loss of."""
        self._evicted()
        self.assertIn("w", self.b._agent_states())        # still listed...
        self.assertFalse(self.b._name_bound("w"))         # ...and still unreachable
        self.assertTrue(self.b._finished_and_unreachable("w"))

    def test_mail_to_a_done_agent_is_not_retried_every_ten_seconds(self):
        """Measured at 21 failed rings in 71 seconds and rising, one doorbell tick each,
        for a message that can never land. It stops
        being un-announced, so neither `flush_pending` nor the collector's doorbell — both
        of which chase exactly `unseen` — has anything left to chase."""
        self._evicted()
        self.b.tell(["w"], "are you there?", me=HUMAN)
        self.assertEqual(self.h.prompts, [])
        self.assertEqual(store.unseen(self.db), [])

        for _ in range(3):                                 # three more `sb` commands
            self.restart_sb()
            self.assertEqual(self.b.flush_pending(), [])
        self.assertEqual(self.h.prompts, [])
        self.assertEqual([e["kind"] for e in store.recent_events(self.db, agent="w")
                          if e["kind"] == "ring_failed"], [])

    def test_but_the_message_is_still_there_to_be_read(self):
        """The pane is open, so a person can put a turn back into it and that agent's own
        `sb inbox` finds the mail waiting. Only the announcement is written off."""
        self._evicted()
        self.b.tell(["w"], "are you there?", me=HUMAN)
        self.assertEqual([m["body"] for m in store.unread_for(self.db, "w", mark=False)],
                         ["are you there?"])
        [e] = [e for e in store.recent_events(self.db, agent="w")
               if e["kind"] == "mail_unannounced"]
        self.assertIn("are you there?", e["payload"])

    def test_that_mail_no_longer_pins_the_row_open(self):
        """`cleanup` refused the row with "unread mail it could still read" on every sweep
        — for mail nobody could ever read — and it took `--force` to close it."""
        self._evicted()
        self.b.tell(["w"], "are you there?", me=HUMAN)
        self.restart_sb()
        r = self.b.cleanup(me=HUMAN)
        self.assertEqual(list(r), ["w"])
        self.assertEqual(r.refused, [])
        self.assertIn("w1:p1", self.h.closed)

    def test_the_sender_is_told_it_will_never_be_announced(self):
        """"will be rung when free" is the promise this replaces: the agent is neither
        mid-turn nor coming back, and nothing will ever ring it."""
        self._evicted()
        self.b.tell(["w"], "are you there?", me=HUMAN)
        self.assertIn("no longer answers to its name", self.b.unreachable("w"))

    def test_and_sb_tell_says_so_on_the_spot(self):
        """The note is read off every target and not off the un-announced ones, because
        these rows are stamped as they are written — so reading it the old way printed the
        same bare "sent to w" a real delivery gets."""
        import argparse, contextlib, io
        from switchboard import cli
        self._evicted()
        args = argparse.Namespace(cmd="tell", who=["w"], message="are you there?",
                                  reply_to=None, needs_reply=False, json=False,
                                  mode=NEXT_TURN)
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True), \
                contextlib.redirect_stdout(buf):
            self.assertEqual(cli._dispatch(args, self.b, self.db, self.h), 0)
        self.assertIn("UNREACHABLE", buf.getvalue())
        self.assertNotIn("will be rung when free", buf.getvalue())

    def test_a_done_agent_whose_name_still_binds_keeps_its_mail_and_its_doorbell(self):
        """The other side of the same fact, and the reason this is a name question and not
        a state one: `done` does not always cost the binding, and a done parent still
        collecting its children's summaries must stay reachable."""
        store.create_agent(self.db, name="w", role="worker", pane_id="w1:p1")
        store.set_state(self.db, "w", "done")
        self.h.states_by_name = {"w": "idle"}              # bound, not evicted
        self.b.tell(["w"], "one more thing", me=HUMAN)
        self.assertEqual([n for n, _ in self.h.prompts], ["w"])
        self.assertIsNone(self.b.unreachable("w"))

    def test_interrupting_an_agent_that_has_finished_is_refused_plainly(self):
        """There is no turn to change course. Saying so beats dressing it up as a herdr
        failure, and nothing is written — a refused interrupt leaves no half-sent row."""
        store.create_agent(self.db, name="w", role="worker", pane_id="w1:p1")
        store.set_state(self.db, "w", "done")
        with self.assertRaises(ValueError) as cm:
            self.b.tell(["w"], "stop what you are doing", mode=INTERRUPT)
        self.assertIn("already finished", str(cm.exception))
        self.assertEqual(self.h.keys, [])                         # no `esc` either
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM messages WHERE to_agent='w'").fetchone()[0], 0)

    def test_restore_brings_the_agent_back_to_life(self):
        """whoami() matches on `ended_at IS NULL`; leaving it set makes a restored agent
        resolve to HUMAN, so everything it sends is attributed to a person."""
        store.create_agent(self.db, name="w", role="worker", session_id="s",
                           cwd=str(self.repo), pane_id="w1:p1")
        store.set_state(self.db, "w", "done")
        self.assertIsNotNone(store.get_agent(self.db, "w")["ended_at"])
        self.b.restore("w")
        a = store.get_agent(self.db, "w")
        self.assertIsNone(a["ended_at"])
        self.assertEqual(a["state"], "working")

    def test_an_agent_that_reported_done_comes_back_finished(self):
        store.create_agent(self.db, name="w", role="worker", session_id="s",
                           cwd=str(self.repo), pane_id="w1:p1")
        self.b.done("all of it", me="w")
        self.b.restore("w")
        self.assertEqual(store.get_agent(self.db, "w")["state"], "done")

    def test_two_restores_at_once_bring_an_agent_back_once(self):
        store.create_agent(self.db, name="w", role="worker", session_id="s",
                           cwd=str(self.repo), pane_id="w1:p1")
        start = self.h.start_agent

        def slow(name, *a, **kw):
            time.sleep(0.2)
            got = start(name, *a, **kw)
            self.h.states_by_name[name] = "idle"
            return got

        self.h.start_agent = slow

        def restore(_):
            db = store.connect(path=self.repo / "state.db")
            try:
                return Broker(db, self.h, repo=self.repo).restore("w")
            except ValueError as e:
                return str(e)
            finally:
                db.close()

        with ThreadPoolExecutor(2) as pool:
            said = sorted(pool.map(restore, range(2)))
        self.assertEqual(len(self.h.started), 1)
        self.assertEqual(said[0], "w")
        self.assertIn("already running", said[1])

    def test_interrupt_cancels_the_current_turn_first(self):
        """`agent prompt` alone only queues — the in-flight work would still finish."""
        store.create_agent(self.db, name="w", role="worker", pane_id="w1:p1")
        self.b.tell(["w"], "stop, do this instead", mode=INTERRUPT)
        self.assertEqual(self.h.keys[0], ("w", ("esc",)))
        self.assertIn("INTERRUPT", self.h.prompts[-1][1])

    # -- cleanup / restore -----------------------------------------------

    def test_cleanup_closes_finished_children(self):
        store.create_agent(self.db, name="orch", role="lead")
        store.create_agent(self.db, name="kid", role="worker", parent="orch",
                           pane_id="w1:p1")
        store.set_state(self.db, "kid", "done")
        self.assertEqual(self.b.cleanup(me="orch"), ["kid"])
        self.assertIn("w1:p1", self.h.closed)

    def test_cleanup_reaches_an_agent_that_died_without_reporting(self):
        """What reconciling drift buys. Every sweep gates on the row being finished, and
        a crashed agent's row never gets there on its own — so until `sb status` writes
        the death back, the one agent that most needs sweeping is the one nothing can."""
        store.create_agent(self.db, name="orch", role="lead")
        # `session_id` marks it as past its spawn — status holds off on reaping a
        # session-less row this young, since that is a claim mid-spawn.
        store.create_agent(self.db, name="kid", role="worker", parent="orch",
                           pane_id="w1:p1", session_id="s-kid")
        self.h.states_by_name = {}                     # herdr has never heard of it
        self.assertEqual(self.b.cleanup(me="orch"), [])          # still reads 'working'
        reap_gone(self.db, self.h, "kid")              # and its checkout: a real end
        self.assertEqual(self.b.cleanup(me="orch"), ["kid"])

    def test_cleanup_closes_a_finished_agent_herdr_still_has(self):
        """The normal sweep, and the reason the liveness gate is scoped to `failed`: an
        agent that called `sb done` keeps a live idle pane, and herdr lists it. Gating
        every close on herdr's silence would leave nothing for `sb cleanup` to do."""
        store.create_agent(self.db, name="orch", role="lead")
        store.create_agent(self.db, name="kid", role="worker", parent="orch",
                           pane_id="w1:p1", session_id="s-kid")
        store.set_state(self.db, "kid", "done")
        self.h.states_by_name = {"kid": "idle"}
        self.assertEqual(self.b.cleanup(me="orch"), ["kid"])

    def test_cleanup_never_closes_a_reaped_agent_herdr_still_has(self):
        """The one that already destroyed two live agents. `failed` is not a report — it
        is `status._record_gone`'s inference from herdr's silence, and a spawn slow enough
        to outlast the confirmation grace has it written about an agent that is very much
        alive. herdr still listing the name refutes the row, so a bare sweep must leave it
        alone."""
        store.create_agent(self.db, name="orch", role="lead")
        store.create_agent(self.db, name="kid", role="worker", parent="orch",
                           pane_id="w1:p1", session_id="s-kid")
        self.h.states_by_name = {}                     # a readout mid-spawn sees nothing
        reap_gone(self.db, self.h, "kid")              # and its checkout: a real end
        self.assertEqual(store.get_agent(self.db, "kid")["state"], status.GONE_STATE)

        self.h.states_by_name = {"kid": "working"}     # the spawn landed after all
        self.assertEqual(self.restart_sb().cleanup(me="orch"), [])
        self.assertEqual(self.h.closed, [])

    def test_cleanup_will_not_close_a_reaped_agent_when_herdr_cannot_be_asked(self):
        """Fail CLOSED, alone in this file. Everywhere else "cannot tell" means carry on,
        because the cost is a doorbell or a duplicate root. Here it is a live pane, and
        for a row that never got a session id there is no `sb restore` to undo it — so
        an unreachable herdr must stop the sweep, not wave it through."""
        store.create_agent(self.db, name="orch", role="lead")
        store.create_agent(self.db, name="kid", role="worker", parent="orch",
                           pane_id="w1:p1", session_id="s-kid")
        self.h.states_by_name = {}
        reap_gone(self.db, self.h, "kid")              # reaped while herdr was answering

        self.h.list_error = HerdrError("down", "no server")
        self.assertEqual(self.restart_sb().cleanup(me="orch"), [])
        self.assertEqual(self.h.closed, [])
        # And it is a skip, not a state change: the row is untouched for the next sweep.
        self.assertEqual(store.get_agent(self.db, "kid")["state"], status.GONE_STATE)

    def test_cleanup_dry_run_does_not_offer_a_reaped_agent_herdr_still_has(self):
        """`--dry-run` is what a human reads before sweeping; listing a live agent there
        is how they learn to trust the sweep that kills it."""
        store.create_agent(self.db, name="orch", role="lead")
        store.create_agent(self.db, name="kid", role="worker", parent="orch",
                           pane_id="w1:p1", session_id="s-kid")
        self.h.states_by_name = {}
        status.collect(self.db, self.h)
        self.h.states_by_name = {"kid": "working"}
        self.assertEqual(self.restart_sb().cleanup(me="orch", dry_run=True), [])

    def test_cleanup_force_still_closes_a_named_agent_herdr_has(self):
        """The escape hatch has to survive the new gate, or an agent herdr has genuinely
        lost track of — listed but dead — becomes unreachable by any command."""
        store.create_agent(self.db, name="orch", role="lead")
        store.create_agent(self.db, name="kid", role="worker", parent="orch",
                           pane_id="w1:p1", session_id="s-kid")
        self.h.states_by_name = {}
        status.collect(self.db, self.h)
        self.h.states_by_name = {"kid": "working"}
        self.assertEqual(self.restart_sb().cleanup(["kid"], me="orch", force=True), ["kid"])

    # -- whose pane is it (the ghost-name problem's close half) -----------

    def test_force_will_not_close_a_pane_a_stranger_now_holds(self):
        """The near-miss this exists for. Pane ids are recycled, herdr is machine-global,
        and two clones name their workers the same way — so a dead row's `pane_id` can
        come to mean somebody else's live agent, under the very same name. `--force`
        overrides intent, not identity: the terminal ids disagree, so nothing is closed.

        It matters most here because `--force` takes live descendants with the row, so a
        wrong close is a stranger's whole subtree and none of it comes back."""
        store.create_agent(self.db, name="orch", role="lead")
        store.create_agent(self.db, name="worker-1", role="worker", parent="orch",
                           pane_id="w9:p1", session_id="s-ours", terminal_id="term-ours")
        store.set_state(self.db, "worker-1", "done")
        self.h.list_agents = lambda: [
            Agent(name="worker-1", pane_id="w9:p1", terminal_id="term-theirs",
                  state="working")]                    # the other clone's, same name
        got = self.restart_sb().cleanup(["worker-1"], me="orch", force=True)
        self.assertEqual(got, [])
        self.assertNotIn("w9:p1", self.h.closed)

    def test_the_close_follows_the_terminal_id_when_the_pane_has_moved(self):
        """Resolved, not trusted. A pane that moved changes id — herdr says so itself —
        and the recorded one is then either nothing or somebody else. The terminal id
        still names one agent, so the close goes where that agent actually is."""
        store.create_agent(self.db, name="orch", role="lead")
        store.create_agent(self.db, name="kid", role="worker", parent="orch",
                           pane_id="w9:p1", session_id="s-kid", terminal_id="term-ours")
        store.set_state(self.db, "kid", "done")
        self.h.list_agents = lambda: [
            Agent(name="kid", pane_id="w9:p7", terminal_id="term-ours", state="idle")]
        self.assertEqual(self.restart_sb().cleanup(me="orch"), ["kid"])
        self.assertIn("w9:p7", self.h.closed)
        self.assertNotIn("w9:p1", self.h.closed)

    def test_a_row_with_no_terminal_id_will_not_take_an_occupied_pane(self):
        """Identity unavailable is a refusal, not a guess. Rows written before the column
        existed, and rows still mid-spawn, have nothing to prove ownership with — so they
        may close an empty pane and never one somebody is sitting in."""
        store.create_agent(self.db, name="orch", role="lead")
        store.create_agent(self.db, name="kid", role="worker", parent="orch",
                           pane_id="w9:p1", session_id="s-kid")     # no terminal id
        store.set_state(self.db, "kid", "done")
        self.h.list_agents = lambda: [
            Agent(name="stranger", pane_id="w9:p1", terminal_id="term-theirs",
                  state="working")]
        self.assertEqual(self.restart_sb().cleanup(me="orch"), [])
        self.assertNotIn("w9:p1", self.h.closed)

    def test_cleanup_never_closes_a_blocked_agent(self):
        store.create_agent(self.db, name="orch", role="lead")
        store.create_agent(self.db, name="kid", role="worker", parent="orch", pane_id="w1:p1")
        store.set_state(self.db, "kid", "blocked")
        self.assertEqual(self.b.cleanup(me="orch"), [])

    def test_force_close_withdraws_a_question_it_asked(self):
        """Andrew's case: closing an agent that holds an open `ask human` needs no
        separate `sb withdraw` first. `--force` reaches the row the `asking` gate holds a
        bare sweep off, and the question ends `withdrawn` — never dealt with, which a
        close is not — with the pane."""
        store.create_agent(self.db, name="orch", role="lead")
        store.create_agent(self.db, name="kid", role="worker", parent="orch",
                           pane_id="w1:p1", session_id="s-kid")
        q = self.b.ask(HUMAN, "which branch?", parts=HUMAN_PARTS, me="kid")["id"]
        self.assertEqual(self.b.cleanup(["kid"], me="orch", force=True), ["kid"])
        self.assertEqual(store.get_question(self.db, q)["state"], store.Q_WITHDRAWN)

    def test_force_close_resolves_and_wakes_the_asker_of_a_question(self):
        """The other direction: closing the agent another was WAITING ON must not simply
        strand that asker on a gone target. The question ends `resolved` — the asker
        reads its own row, and `withdrawn` there would read as it retracting something it
        did not — and the asker is woken with a note that the agent it asked is gone."""
        store.create_agent(self.db, name="orch", role="lead")
        store.create_agent(self.db, name="asker", role="worker", parent="orch",
                           pane_id="w1:p1")
        store.create_agent(self.db, name="target", role="worker", parent="orch",
                           pane_id="w1:p2", session_id="s-target")
        q = self.b.ask("target", "which branch?", me="asker")["id"]
        store.unread_for(self.db, "asker", mark=True)     # drain the ordinary spawn mail
        self.assertEqual(self.b.cleanup(["target"], me="orch", force=True), ["target"])
        self.assertEqual(store.get_question(self.db, q)["state"], store.Q_RESOLVED)
        [m] = store.unread_for(self.db, "asker", mark=False)
        self.assertIn("target", m["body"])                # it learns which agent went

    def test_a_finished_agent_holding_its_own_question_is_not_cleaned_up(self):
        """#331: a finished agent with an unresolved Question it asked is held by the sweep
        and by name; only `--force` closes it, and the question goes with the pane."""
        store.create_agent(self.db, name="orch", role="lead")
        store.create_agent(self.db, name="kid", role="worker", parent="orch",
                           pane_id="w1:p1", session_id="s-kid")
        q = self.b.ask(HUMAN, "which branch?", parts=HUMAN_PARTS, me="kid")["id"]
        store.set_state(self.db, "kid", "done")
        self.h.states_by_name = {"kid": "idle"}
        self.assertEqual(self.b.cleanup(me="orch"), [])
        self.assertEqual(self.b.cleanup(["kid"], me="orch"), [])
        self.assertEqual(self.b.cleanup(["kid"], me="orch", force=True), ["kid"])
        self.assertEqual(store.get_question(self.db, q)["state"], store.Q_WITHDRAWN)

    def test_cleanup_never_closes_an_agent_with_unread_mail(self):
        store.create_agent(self.db, name="orch", role="lead")
        store.create_agent(self.db, name="kid", role="worker", parent="orch", pane_id="w1:p1")
        store.set_state(self.db, "kid", "done")
        # herdr still knows the name, so the doorbell can still ring and the mail is still
        # readable — which is what the gate is protecting.
        self.h.states_by_name = {"kid": "idle"}
        store.put_message(self.db, from_agent="orch", to_agent="kid", kind="tell", body="wait")
        self.assertEqual(self.b.cleanup(me="orch"), [])

    def test_mail_nobody_can_ever_read_does_not_jam_the_row_forever(self):
        """The observed jam: `done`, a live pane id, one message, stuck for good.

        The agent reported done, so herdr no longer answers to its name — the doorbell
        cannot ring and the inbox will never be opened. The unread gate refused to close
        it anyway, so the row was closable by neither a sweep nor anything but `--force`,
        for mail nobody could ever read.
        """
        store.create_agent(self.db, name="orch", role="lead")
        store.create_agent(self.db, name="kid", role="worker", parent="orch",
                           pane_id="w1:p1")
        store.set_state(self.db, "kid", "done")
        store.put_message(self.db, from_agent="orch", to_agent="kid", kind="tell", body="wait")
        self.assertEqual(self.b.cleanup(me="orch"), ["kid"])
        self.assertIn("w1:p1", self.h.closed)
        # Nothing was discarded to get there: the message is still in the store, and
        # `sb restore` brings back an inbox that still holds it.
        self.assertEqual([m["body"] for m in store.unread_for(self.db, "kid", mark=False)],
                         ["wait"])

    def test_a_pane_that_has_already_gone_counts_as_closed(self):
        """A human closes the tmux pane by hand. `close_pane` then answers
        `pane_not_found`, which was logged as a failure — so `pane_id` stayed set and
        every later sweep repeated the same doomed call, forever. It is the close having
        happened, so it is recorded as one.
        """
        store.create_agent(self.db, name="orch", role="lead")
        store.create_agent(self.db, name="kid", role="worker", parent="orch",
                           pane_id="w1:p1")
        store.set_state(self.db, "kid", "done")

        def gone(pane):
            raise HerdrError("pane_not_found", f"pane {pane} not found")
        self.h.close_pane = gone

        self.assertEqual(self.b.cleanup(me="orch"), ["kid"])
        a = store.get_agent(self.db, "kid")
        self.assertIsNone(a["pane_id"])                   # nothing left to retry against
        self.assertEqual(a["state"], "done")
        kinds = [e["kind"] for e in store.recent_events(self.db, agent="kid")]
        self.assertIn("cleanup_pane_gone", kinds)
        self.assertNotIn("cleanup_failed", kinds)
        self.assertEqual(self.b.cleanup(me="orch"), [])   # and the sweep does not loop

    def test_a_close_that_fails_for_any_other_reason_still_holds_the_row(self):
        """Only "the pane is gone" is a close. A herdr blip is not, and the row must stay
        closeable rather than be marked done on a failure."""
        store.create_agent(self.db, name="orch", role="lead")
        store.create_agent(self.db, name="kid", role="worker", parent="orch",
                           pane_id="w1:p1")
        store.set_state(self.db, "kid", "done")

        def blip(pane):
            raise HerdrError("connection_refused", "herdr is down")
        self.h.close_pane = blip

        self.assertEqual(self.b.cleanup(me="orch"), [])
        self.assertEqual(store.get_agent(self.db, "kid")["pane_id"], "w1:p1")
        self.assertIn("cleanup_failed",
                      [e["kind"] for e in store.recent_events(self.db, agent="kid")])

    def test_cleanup_never_escapes_the_callers_subtree(self):
        """A sweeping agent must not close a sibling's agents."""
        store.create_agent(self.db, name="mine", role="lead")
        store.create_agent(self.db, name="my-kid", role="worker", parent="mine",
                           pane_id="w1:p1")
        store.create_agent(self.db, name="theirs", role="lead")
        store.create_agent(self.db, name="their-kid", role="worker", parent="theirs",
                           pane_id="w1:p2")
        for n in ("my-kid", "their-kid"):
            store.set_state(self.db, n, "done")
        self.assertEqual(self.b.cleanup(me="mine"), ["my-kid"])
        self.assertNotIn("w1:p2", self.h.closed)

    # -- cleanup: the invariant ------------------------------------------
    #
    # INVARIANT: an agent whose pane is closed has no descendant whose pane is still
    # working. Every test here asserts the HARM — the parent's pane being closed, or the
    # summary that then cannot be delivered — and not what `cleanup` returned.

    def _family(self, *, child_state: str = "working"):
        """orch → lead (done, pane w1:p1) → worker (still going, pane w1:p2)."""
        store.create_agent(self.db, name="orch", role="lead")
        store.create_agent(self.db, name="lead", role="lead", parent="orch",
                           pane_id="w1:p1")
        store.create_agent(self.db, name="worker", role="worker", parent="lead",
                           pane_id="w1:p2")
        store.set_state(self.db, "lead", "done")
        if child_state != "working":
            store.set_state(self.db, "worker", child_state)

    def test_a_sweep_leaves_a_done_parent_whose_child_is_still_working(self):
        """The four old gates all pass for `lead`: finished, its own report, no mail, role
        says close. Nothing asked whether anything was still running underneath it."""
        self._family()
        self.b.cleanup(me="orch")
        self.assertNotIn("w1:p1", self.h.closed)
        self.assertEqual(store.get_agent(self.db, "lead")["pane_id"], "w1:p1")
        # and the log can answer "why is that one still here"
        held = [e for e in store.recent_events(self.db, agent="lead")
                if e["kind"] == "cleanup_held"]
        self.assertEqual(len(held), 1)

    def test_a_blocked_child_holds_its_parent_open_too(self):
        """A blocked child is the sharp case: it is waiting on a person, and closing the
        pane above it is how the answer stops being able to reach anyone."""
        self._family(child_state="blocked")
        self.b.cleanup(me="orch")
        self.assertNotIn("w1:p1", self.h.closed)

    def test_naming_a_parent_with_a_live_child_closes_nothing(self):
        self._family()
        with self.assertRaises(ValueError) as e:
            self.b.cleanup(["lead"], me="orch")
        self.assertIn("worker", str(e.exception))       # says which agent is holding it
        self.assertEqual(self.h.closed, [])
        self.assertEqual(store.get_agent(self.db, "lead")["pane_id"], "w1:p1")

    def test_force_takes_the_live_child_with_the_parent_leaves_first(self):
        """Issue #53's decision, reversing the one this test used to pin.

        `--force` used to stop dead at a live child, on the argument that a flag about the
        parent must not decide the fate of an agent nobody named. What that left was a row
        the board draws, refused by name and refused under force, with no command that
        could clear it. So force now does the leaves-up walk itself — and the INVARIANT is
        never broken on the way, because the child's pane is closed before the parent's.
        """
        self._family()
        r = self.b.cleanup(["lead"], me="orch", force=True)
        self.assertEqual(list(r), ["worker", "lead"])   # leaves first, in that order
        self.assertEqual(self.h.closed, ["w1:p2", "w1:p1"])
        # and the log says these came down because somebody forced their parent
        sub = [e for e in store.recent_events(self.db, agent="lead")
               if e["kind"] == "cleanup_forced_subtree"]
        self.assertEqual(len(sub), 1)
        self.assertEqual(json.loads(sub[0]["payload"])["descendants"], "worker")

    def test_one_held_parent_stops_the_whole_named_cleanup(self):
        """Refused before anything is closed. Half of `sb cleanup a b` is worse than none:
        the caller reads one error and cannot tell what already happened."""
        self._family()
        store.create_agent(self.db, name="sib", role="worker", parent="orch",
                           pane_id="w1:p3")
        store.set_state(self.db, "sib", "done")
        with self.assertRaises(ValueError):
            self.b.cleanup(["sib", "lead"], me="orch")
        self.assertEqual(self.h.closed, [])

    def test_a_dry_run_does_not_offer_a_parent_with_a_live_child(self):
        """`--dry-run` is what a human reads before sweeping, and it writes nothing."""
        self._family()
        self.assertEqual(self.b.cleanup(me="orch", dry_run=True), [])
        self.assertEqual([e["kind"] for e in store.recent_events(self.db, agent="lead")
                          if e["kind"] == "cleanup_held"], [])

    def test_closing_the_subtree_from_the_leaves_up_always_works(self):
        """The way out that keeps the invariant rather than breaking it — and the reason
        the gate needs no lifting to stay usable."""
        self._family()
        self.b.cleanup(["worker"], me="orch", force=True)
        self.b.cleanup(["lead"], me="orch")
        self.assertIn("w1:p1", self.h.closed)

    def test_only_force_closes_over_a_live_child_and_a_sweep_never_can(self):
        """What survived issue #53's decision. `--leave-children` was the one way through
        this gate and it is gone (DESIGN-TRUTH.md's "`--include-kept`,
        `--leave-children`"); `--force` is now the other, and it is illegal on a sweep. So
        nothing ever closes an unnamed subtree on its own judgement, which was the part of
        the old argument that was actually about safety."""
        self._family()
        with self.assertRaises(ValueError):
            self.b.cleanup(["lead"], me="orch")         # named, no force: still refused
        with self.assertRaises(ValueError):
            self.b.cleanup(me="orch", force=True)       # and force is not a sweep
        self.assertNotIn("w1:p1", self.h.closed)        # the parent's pane stays up
        self.assertNotIn("w1:p2", self.h.closed)        # and so does the child's
        self.assertEqual(self.b.cleanup(me="orch"), [])  # a plain sweep takes neither

    def test_naming_an_agent_closes_it_and_its_finished_children_or_none_of_them(self):
        self._family(child_state="done")
        store.set_state(self.db, "lead", "working")
        for dry_run in (True, False):
            r = self.b.cleanup(["lead"], me="orch", dry_run=dry_run)
            self.assertEqual(list(r), [])
            self.assertIn("not finished", dict(r.refused)["lead"])
        self.assertEqual(self.h.closed, [])
        store.set_state(self.db, "lead", "done")
        self.assertEqual(list(self.b.cleanup(["lead"], me="orch")), ["worker", "lead"])
        self.assertEqual(self.h.closed, ["w1:p2", "w1:p1"])

    def test_a_child_that_must_stay_open_is_skipped_and_the_rest_close(self):
        self._family(child_state="done")
        store.create_agent(self.db, name="asker", role="worker", parent="lead",
                           pane_id="w1:p3")
        self.b.ask(HUMAN, "which branch?", parts=HUMAN_PARTS, me="asker")
        store.set_state(self.db, "asker", "done")
        for dry_run in (True, False):
            r = self.b.cleanup(["lead"], me="orch", dry_run=dry_run)
            self.assertEqual(list(r), ["worker", "lead"])
            self.assertEqual([n for n, _ in r.refused], ["asker"])
        self.assertEqual(self.h.closed, ["w1:p2", "w1:p1"])

    def test_force_clears_an_already_closed_row_the_board_still_draws(self):
        """Issue #53 end to end, in the shape it was actually filed in.

        The parent was closed; a descendant still held a pane, so the board kept drawing
        the parent; and every `sb cleanup <parent>` — with or without `--force` — answered
        `already closed` about a row `sb status` plainly listed. Net effect as filed: the
        agent could not be cleared from the board by name at all. Now it can, by the one
        command the operator already reached for, and the `already closed` refusal is gone
        with it: it would be a gate reported against a command that did the job.
        """
        store.create_agent(self.db, name="orch", role="lead", pane_id="w1:orch")
        store.set_state(self.db, "orch", "done")
        self.assertEqual(list(self.b.cleanup(["orch"], me=HUMAN)), ["orch"])
        store.create_agent(self.db, name="kid", role="worker", parent="orch",
                           pane_id="w1:kid", session_id="s-kid")
        store.set_state(self.db, "kid", "done")     # reported an end, pane still open
        self.h.closed.clear()

        r = self.b.cleanup(["orch"], me=HUMAN, force=True)
        self.assertEqual(list(r), ["kid"])              # the row itself was already gone
        self.assertEqual(r.refused, [])                 # and is not refused for being so
        self.assertEqual(self.h.closed, ["w1:kid"])
        self.assertIsNone(store.get_agent(self.db, "kid")["pane_id"])

    def test_force_walks_a_deep_subtree_from_the_deepest_row_up(self):
        """The invariant is kept by ORDER, so the order is the thing to pin: a row is only
        ever closed once everything beneath it already is. Three levels, because two
        cannot tell depth-ordering from parent-last."""
        store.create_agent(self.db, name="orch", role="lead")
        store.create_agent(self.db, name="a", role="lead", parent="orch", pane_id="p-a")
        store.create_agent(self.db, name="b", role="lead", parent="a", pane_id="p-b")
        store.create_agent(self.db, name="c", role="worker", parent="b", pane_id="p-c")
        store.set_state(self.db, "a", "done")           # b and c are still born-working
        self.assertEqual(list(self.b.cleanup(["a"], me="orch", force=True)),
                         ["c", "b", "a"])
        self.assertEqual(self.h.closed, ["p-c", "p-b", "p-a"])

    def test_a_fully_finished_subtree_still_sweeps(self):
        """The gate must not cost the normal sweep. A finished child is not live work."""
        self._family(child_state="done")
        self.b.cleanup(me="orch")
        self.assertIn("w1:p1", self.h.closed)
        self.assertIn("w1:p2", self.h.closed)

    def test_a_child_of_a_pane_less_parent_cannot_deliver_its_summary(self):
        """WHY the gate exists, spelled out end to end.

        The child reports `sb done`; the summary is written to the parent and the doorbell
        rung. The parent has no pane and herdr has lost the binding that went with it, so
        the ring fails and the summary sits in the store with nobody able to read it — the
        failure class where the board looks fine and something is silently not happening.

        `cleanup` can no longer produce this state at all — `--leave-children` was the
        only route through the live-descendants gate and it is gone — so the parent's
        pane is taken away here directly. The harm is still worth pinning: it is what the
        gate exists to prevent, and any future way of losing a parent's pane meets it.
        """
        self._family()
        store.set_state(self.db, "lead", "done")
        self.db.execute("UPDATE agents SET pane_id=NULL WHERE name='lead'")
        self.db.commit()
        self.h.unreachable.add("lead")                  # the binding went with the pane

        self.b.done("my part is finished", me="worker")
        stranded = self.db.execute(
            "SELECT * FROM messages WHERE to_agent='lead' AND kind='done'").fetchall()
        self.assertEqual([m["body"] for m in stranded], ["[done] my part is finished"])
        # Recorded as skipped rather than failed: the ring is not attempted at all for a
        # finished agent with no pane. The summary is stranded either way — that is the
        # harm this test names — but nothing re-attempts it, and it does not sit in the
        # undelivered set that `flush_pending` and the collector's doorbell both chase.
        kinds = [e["kind"] for e in store.recent_events(self.db, agent="lead")]
        self.assertIn("ring_skipped", kinds)
        self.assertIn("mail_cleared", kinds)
        self.assertEqual(store.undelivered(self.db), [])

    def test_a_refused_close_keeps_the_childs_summary_deliverable(self):
        """The same story with the gate doing its job: the pane is still there, so the
        summary lands and the doorbell rings."""
        self._family()
        self.h.states_by_name = {"lead": "idle", "worker": "working"}
        with self.assertRaises(ValueError):
            self.b.cleanup(["lead"], me="orch")

        self.b.done("my part is finished", me="worker")
        self.assertEqual(store.undelivered(self.db), [])
        self.assertIn("lead", [p[0] for p in self.h.prompts])

    def test_done_with_children_still_working_stays_legal_and_is_recorded(self):
        """Deliberately NOT a protocol change: a parent that delegated and then reached
        its own end must have a legal move, and the one it would reach for otherwise is
        closing its children. The harm was never `done` — it was the close that follows,
        and that is what is gated. So this reports, records, and stays closeable-proof.
        """
        self._family(child_state="working")
        store.set_state(self.db, "lead", "working")      # about to report done itself
        self.b.done("handing off", me="lead")

        self.assertEqual(store.get_agent(self.db, "lead")["state"], "done")
        self.assertIn("done_with_live_children",
                      [e["kind"] for e in store.recent_events(self.db, agent="lead")])
        # and the summary still reached its own parent, unchanged
        self.assertEqual(self.message_bodies("orch"),
                         ["[done] handing off"])
        # the pane survives the sweep that follows
        self.b.cleanup(me="orch")
        self.assertNotIn("w1:p1", self.h.closed)

    def test_a_human_running_inbox_is_told_where_to_look_instead(self):
        """`(no new messages)` would read as "nothing needs you", which is a lie."""
        import argparse, contextlib, io
        from switchboard import cli
        store.create_agent(self.db, name="kid", role="worker", pane_id="w1:p1")
        self.b.ask(HUMAN, "which branch?", parts=HUMAN_PARTS, me="kid")
        args = argparse.Namespace(cmd="inbox", json=False, peek=False)
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True), \
                contextlib.redirect_stdout(buf):
            self.assertEqual(cli._dispatch(args, self.b, self.db, self.h), 0)
        # `sb board`, not `sb status --needs-me`: the board is the human's surface
        # (DESIGN-TRUTH.md), and pointing them at status is what this used to do.
        self.assertIn("sb board", buf.getvalue())
        self.assertNotIn("sb status", buf.getvalue())
        self.assertNotIn("no new messages", buf.getvalue())

    def test_telling_the_human_is_refused_rather_than_written_and_lost(self):
        store.create_agent(self.db, name="kid", role="worker", pane_id="w1:p1")
        with self.assertRaises(ValueError):
            self.b.tell([HUMAN], "fyi", me="kid")
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) c FROM messages").fetchone()["c"], 0)

    def test_telling_a_name_nothing_knows_is_refused_before_the_doorbell(self):
        """A typo used to be delivered TO NOBODY, at the cost of a herdr call.

        `_resolve` passes an unknown name straight through and `same_tree` deliberately
        declines to refuse it, so `tell` wrote a durable row addressed to a name that has
        never existed and then rang `agent prompt` for it. On a machine without herdr that
        subprocess raised `FileNotFoundError` — not a `HerdrError` — straight out of `sb`
        as a traceback, which is how it turned up: red CI on every platform.
        """
        store.create_agent(self.db, name="kid", role="worker", pane_id="w1:p1")
        with self.assertRaises(KeyError) as cm:
            self.b.tell(["nobdy"], "hi", me="kid")
        self.assertIn("no such agent: nobdy", str(cm.exception))
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) c FROM messages").fetchone()["c"], 0)
        self.assertEqual(self.h.prompts, [])

    def test_a_root_agents_tell_to_parent_is_refused_too(self):
        """`parent` resolves to the human for a root agent, and the human has no mailbox."""
        store.create_agent(self.db, name="root", role="lead", pane_id="w1:p1")
        with self.assertRaises(ValueError):
            self.b.tell(["parent"], "progress", me="root")

    def test_cleanup_can_be_forced_on_one_named_stuck_agent(self):
        """The escape hatch. An agent whose state never advanced, or that holds mail it
        can never read, is unreachable by every sweep — and there was no other way out."""
        store.create_agent(self.db, name="orch", role="lead")
        store.create_agent(self.db, name="stuck", role="worker", parent="orch",
                           pane_id="w1:p1")
        self._legacy_keep("stuck")
        store.put_message(self.db, from_agent="orch", to_agent="stuck",
                          kind="tell", body="unreadable")
        self.assertEqual(self.b.cleanup(me="orch"), [])                    # every gate holds
        self.assertEqual(self.b.cleanup(["stuck"], me="orch", force=True), ["stuck"])
        self.assertIn("w1:p1", self.h.closed)

    # -- cleanup explains itself (1.4) -----------------------------------

    def test_cleanup_says_which_gate_refused_a_named_agent(self):
        """`closed: (nothing)` is an outcome, never a reason. Naming an agent and getting
        a blank line back left `--force` — which lifts all five gates at once — as the
        only move, with no way to learn which one had fired."""
        store.create_agent(self.db, name="orch", role="lead")
        store.create_agent(self.db, name="kid", role="worker", parent="orch",
                           pane_id="w1:p1")
        self.b.ask(HUMAN, "which branch?", parts=HUMAN_PARTS, me="kid")
        r = self.b.cleanup(["kid"], me="orch")
        self.assertEqual(r, [])
        self.assertEqual([n for n, _ in r.refused], ["kid"])
        self.assertIn("waiting on an answer from a person", r.refused[0][1])

    def test_cleanup_names_the_unread_mail_that_holds_a_row(self):
        store.create_agent(self.db, name="orch", role="lead")
        store.create_agent(self.db, name="kid", role="worker", parent="orch",
                           pane_id="w1:p1", session_id="s-kid")
        store.set_state(self.db, "kid", "done")
        self.h.states_by_name = {"kid": "idle"}      # still reachable, so the mail holds
        store.put_message(self.db, from_agent="orch", to_agent="kid",
                          kind="tell", body="one more thing")
        r = self.b.cleanup(["kid"], me="orch")
        self.assertEqual(r, [])
        self.assertIn("unread mail", r.refused[0][1])

    # -- cleanup reaches a row whose turn edge we gave up on ---------------

    def _quiet_kid(self, *, turn: Optional[str] = None, idle_for: int = 0,
                   session: Optional[str] = "s-kid") -> None:
        """A `working` row under `orch` that is not doing anything visible.

        `session_id` puts it past the spawn grace, herdr answering `idle` is the pane
        signal, and `created_at` is the idle clock — nothing has ever logged an event for
        this row, so `status._last_activity` has nothing and `idle` is its age.
        """
        store.create_agent(self.db, name="orch", role="lead")
        store.create_agent(self.db, name="kid", role="worker", parent="orch",
                           pane_id="w1:p1", session_id=session)
        if turn is not None:
            store.set_turn(self.db, "kid", turn)
        if idle_for:
            self.db.execute("UPDATE agents SET created_at=? WHERE name=?",
                            (store.now() - idle_for, "kid"))
            self.db.commit()
        self.h.states_by_name = {"kid": "idle"}

    def _forget_kid_turn(self) -> None:
        """Drive the real repair until `_forget_turn` throws the stuck edge away.

        Two readings a `turn_doubt_grace` apart, through `status.collect` itself rather
        than by writing the outcome — the point of the gate is that it acts on THAT
        verdict, so a test that stamped the event by hand would pin nothing about how the
        verdict is reached. Same shape as `reap_gone` above, for the sibling debounce.
        """
        status.collect(self.db, self.h)
        status.collect(self.db, self.h,
                       now=store.now() + int(status.TURN_DOUBT_GRACE) + 1)
        self.assertIsNone(store.get_agent(self.db, "kid")["turn"])

    def test_a_sweep_closes_the_row_whose_turn_edge_we_gave_up_on(self):
        """The six-and-a-half-hour row, and the only one this lifts the gate for. Its
        session died mid-turn, so the `working` edge was never closed and nothing ever
        wrote `done`; `_forget_turn` threw the edge away after the full doubt window and
        the sweep used to go on refusing the row anyway, on the strength of a `state`
        column only the agent itself could advance."""
        self._quiet_kid(turn=store.TURN_WORKING,
                        idle_for=int(status.TURN_STALE_GRACE) + 60)
        self._forget_kid_turn()

        # The live re-check first: a verdict up to a doubt window old does not outrank
        # herdr saying the pane is busy right now.
        self.h.states_by_name = {"kid": "working"}
        self.assertEqual(self.restart_sb().cleanup(me="orch"), [])
        self.assertEqual(self.h.closed, [])

        self.h.states_by_name = {"kid": "idle"}
        self.assertEqual(self.restart_sb().cleanup(me="orch"), ["kid"])
        self.assertIn("w1:p1", self.h.closed)
        self.assertEqual(store.get_agent(self.db, "kid")["state"], "done")

    def test_a_child_that_ended_its_turn_to_wait_is_not_swept(self):
        """The cost of getting this bar wrong, and the reason it is not `status.stalled`.

        `stalled` has no idle floor in it at all: the `Stop` hook writing `turn='idle'` is
        the ORDINARY end of a turn, so a child that ran `sb tell --needs-reply` and
        stopped to wait for the answer is `stalled` at zero seconds — and leads are told
        to sweep constantly. Neither a sweep nor naming it may take that row; `--force`
        is what a person who means it types.
        """
        self._quiet_kid(turn=store.TURN_IDLE)
        self.assertEqual(self.b.cleanup(me="orch"), [])
        r = self.restart_sb().cleanup(["kid"], me="orch")
        self.assertEqual(r, [])
        self.assertIn("--force", r.refused[0][1])
        self.assertEqual(self.h.closed, [])
        self.assertEqual(self.restart_sb().cleanup(["kid"], me="orch", force=True),
                         ["kid"])

    def test_a_doubted_turn_is_not_enough_to_close_a_row_named_or_swept(self):
        """One herdr reading must never cost a pane. `turn_doubted` is a single reading
        past 30 minutes of quiet, and a live agent goes 139 minutes without an `sb` call
        at p99.9 while herdr reads a mid-tool-call pane as idle — which is why
        `turn_doubt_grace` exists and why only its verdict opens this gate.

        The NAMED call goes first, and the order is what makes this test pin anything: a
        sweep's refusal used to reset the row's idle clock, which put `turn_doubted` back
        to False on its own — so sweeping first left the named call nothing to be wrong
        about, and the test passed against the bar it was written to rule out.
        """
        self._quiet_kid(turn=store.TURN_WORKING,
                        idle_for=int(status.TURN_STALE_GRACE) + 60)
        snap = status.collect(self.db, self.h, reap=False)
        self.assertTrue(next(a for a in snap.agents if a.name == "kid").turn_doubted)
        self.assertEqual(self.b.cleanup(["kid"], me="orch"), [])
        self.assertEqual(self.restart_sb().cleanup(me="orch"), [])

    def test_refusing_a_row_does_not_reset_the_clock_that_would_free_it(self):
        """The sweep must not be able to starve its own gate.

        A refusal is `cleanup` acting ON a row, not the row acting, but it is logged with
        `agent=<name>` — so `status._last_activity` counted it and every refusal reset the
        idle clock of the row it had just declined to touch (observed live going 45s back
        to 1s). `turn_doubted` needs that clock to climb past `turn_stale_grace` before
        anything doubts the edge, `_forget_turn` needs the doubt sustained after that, and
        the gate above needs `_forget_turn` to have fired — so a lead sweeping constantly,
        which the protocol tells leads to do, could keep the rows it kept refusing from
        ever becoming sweepable at all. Fixed in `status.DONE_TO_THE_AGENT`.
        """
        self._quiet_kid(turn=store.TURN_WORKING,
                        idle_for=int(status.TURN_STALE_GRACE) + 60)
        self.assertEqual(self.b.cleanup(me="orch"), [])            # refused, and logged
        self.assertEqual(self.restart_sb().cleanup(["kid"], me="orch"), [])
        kid = next(a for a in status.collect(self.db, self.h, reap=False).agents
                   if a.name == "kid")
        self.assertGreaterEqual(kid.idle, status.TURN_STALE_GRACE)
        self.assertTrue(kid.turn_doubted)   # still on its way to the repair

    def test_a_newcomer_with_no_session_id_is_never_swept(self):
        """The one close that is NOT free. `restore` refuses a row with no session id, so
        an agent still reading its way into its first task — no `sb` call yet, so no
        session id and no turn edge of ours — is the row where a wrong sweep cannot be
        undone. No turn edge was ever recorded, so there is none to have given up on."""
        self._quiet_kid(session=None, idle_for=int(status.STALL_GRACE) + 60)
        self.assertEqual(self.b.cleanup(me="orch"), [])
        self.assertEqual(self.restart_sb().cleanup(["kid"], me="orch"), [])
        self.assertEqual(self.h.closed, [])

    def test_a_forgotten_row_restore_cannot_reach_is_refused_and_says_why(self):
        """The verdict is not enough on its own: the close has to stay free.

        A turn edge is written by the hooks, which resolve their caller by pane id when
        the store has no session id yet — so an agent that never ran a single `sb` command
        still gets one, and switchboard can give up on it. Swept, that row is gone for
        good: `restore` refuses a row with no session id. Verified live before this gate
        existed. The refusal names the session id rather than the state, because the state
        is not what holds it, and `--force` still closes it.
        """
        self._quiet_kid(session=None, turn=store.TURN_WORKING,
                        idle_for=int(status.TURN_STALE_GRACE) + 60)
        self._forget_kid_turn()
        r = self.restart_sb().cleanup(me="orch")
        self.assertEqual(r, [])
        self.assertEqual(self.h.closed, [])
        self.assertIn("session id", r.refused[0][1])
        self.assertEqual(r.notable, r.refused)      # a sweep must not swallow this one
        r = self.restart_sb().cleanup(["kid"], me="orch")
        self.assertEqual(r, [])
        self.assertIn("--force", r.refused[0][1])
        self.assertEqual(self.restart_sb().cleanup(["kid"], me="orch", force=True),
                         ["kid"])

    def test_sweeping_a_forgotten_row_does_not_unwind_the_parent_above_it(self):
        """A parent is swept on its OWN verdict and on nothing else. Its excuse for being
        idle is that it has live children, and closing the last of them takes that excuse
        away — under a bar built on `stalled` that made every sweep walk a live branch
        upward one level at a time."""
        self._quiet_kid(turn=store.TURN_WORKING,
                        idle_for=int(status.TURN_STALE_GRACE) + 60)
        self._forget_kid_turn()
        self.assertEqual(self.restart_sb().cleanup(me="orch"), ["kid"])
        self.assertEqual(self.restart_sb().cleanup(me=HUMAN), [])   # orch stays
        self.assertEqual(store.get_agent(self.db, "orch")["state"], "working")

    def test_a_forgotten_row_holding_mail_is_still_refused_and_says_so(self):
        """The mail gate stands on its own. Mail is cleared by the close and by nothing
        else, so letting the row through the finished gate must not read as the stall
        having been missed — the refusal names the gate that actually holds it."""
        self._quiet_kid(turn=store.TURN_WORKING,
                        idle_for=int(status.TURN_STALE_GRACE) + 60)
        self._forget_kid_turn()
        store.put_message(self.db, from_agent="orch", to_agent="kid",
                          kind="tell", body="one more thing")
        r = self.restart_sb().cleanup(["kid"], me="orch")
        self.assertEqual(r, [])
        self.assertIn("unread mail", r.refused[0][1])
        self.assertIn("giving up on its turn", r.refused[0][1])
        self.assertEqual(self.h.closed, [])

    def _legacy_keep(self, name: str) -> None:
        """A row as it was written before `--keep` was removed. Nothing writes this any
        more (see `store._INSERT_AGENT`), so a test that wants one writes the column."""
        self.db.execute("UPDATE agents SET cleanup='keep' WHERE name=?", (name,))
        self.db.commit()

    def test_a_row_written_before_keep_was_removed_is_still_held_by_a_sweep(self):
        """The one thing the removal must not break: an agent spawned `--keep` before the
        flag went keeps behaving exactly as it did — held by a sweep, closed when named.
        """
        store.create_agent(self.db, name="orch", role="lead")
        store.create_agent(self.db, name="kid", role="lead", parent="orch",
                           pane_id="w1:p1")
        self._legacy_keep("kid")
        store.set_state(self.db, "kid", "done")
        r = self.b.cleanup(me="orch")
        self.assertEqual(r, [])
        self.assertIn("spawned to be kept", r.refused[0][1])
        self.assertEqual(self.b.cleanup(["kid"], me="orch"), ["kid"])   # naming it closes it

    def test_nothing_spawned_now_is_ever_written_kept(self):
        """The write path is what went, not the column."""
        name = self.b.delegate("t", topic="t", role="lead", me="orch")
        self.assertEqual(store.get_agent(self.db, name)["cleanup"], "close")

    def test_cleanup_prints_the_refusals_it_collected(self):
        """The reason has to reach the person who typed the command, not just the log."""
        import argparse, contextlib, io
        from switchboard import cli
        store.create_agent(self.db, name="kid", role="worker", pane_id="w1:p1")
        self.b.ask(HUMAN, "which branch?", parts=HUMAN_PARTS, me="kid")
        args = argparse.Namespace(cmd="cleanup", name=["kid"], force=False,
                                  dry_run=False, json=False)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(cli._dispatch(args, self.b, self.db, self.h), 0)
        out = buf.getvalue()
        self.assertIn("closed: (nothing)", out)
        self.assertIn("refused kid", out)
        self.assertIn("waiting on an answer from a person", out)

    def test_a_sweep_that_closes_something_still_accounts_for_what_it_kept(self):
        """The silence item 1.4 was written about, wearing a different hat.

        `closed: five names` reads as "all done", and acceptance run 4 twice watched a
        sweep leave behind exactly the row a human needed with no word of it. A row that
        was already closed, and an agent that is merely still working, are the sweep doing
        its job and stay out of the readout; an agent with a question open to a person is
        precisely what that person must not walk away from.
        """
        store.create_agent(self.db, name="orch", role="lead")
        for n in ("done1", "blocked1", "busy1", "gone1"):
            store.create_agent(self.db, name=n, role="worker", parent="orch",
                               pane_id=f"w1:{n}", session_id=f"s-{n}")
        store.set_state(self.db, "done1", "done")
        self.b.ask(HUMAN, "which branch?", parts=HUMAN_PARTS, me="blocked1")
        store.set_state(self.db, "gone1", "done")          # closed before this sweep ran
        store.update_agent(self.db, "gone1", pane_id=None)
        self.h.states_by_name = {"done1": "idle", "blocked1": "idle", "busy1": "working"}

        r = self.b.cleanup(me="orch")
        self.assertEqual(list(r), ["done1"])
        self.assertEqual(sorted(n for n, _ in r.refused), ["blocked1", "busy1", "gone1"])
        # Only the one a human might have meant survives the cut.
        self.assertEqual([n for n, _ in r.notable], ["blocked1"])
        self.assertIn("waiting on an answer from a person", r.notable[0][1])
        self.assertEqual(r.expected, {"busy1", "gone1"})

    def test_already_closed_names_the_descendant_still_holding_a_pane(self):
        """Issue #53: the store said closed while the board drew it, and nothing said why.

        A child that reported `done` and still holds its pane is dead to
        `live_descendants` and alive to the board, so the "still working underneath"
        error never fires and the operator gets a bare `already closed` about a row
        `sb status` plainly lists. The way out — close the child — has to be in the
        refusal, because it is the only thing the operator is shown.
        """
        store.create_agent(self.db, name="orch", role="lead", pane_id="w1:orch")
        store.set_state(self.db, "orch", "done")
        self.assertEqual(list(self.b.cleanup(["orch"], me=HUMAN)), ["orch"])
        store.create_agent(self.db, name="kid", role="worker", parent="orch",
                           pane_id="w1:kid", session_id="s-kid")
        self.b.ask(HUMAN, "which branch?", parts=HUMAN_PARTS, me="kid")
        store.set_state(self.db, "kid", "done")     # ended, but the pane is still open

        r = self.b.cleanup(["orch"], me=HUMAN)      # the operator's second try
        self.assertEqual(list(r), [])
        name, why = r.refused[-1]
        self.assertEqual(name, "orch")
        self.assertIn("already closed", why)
        self.assertIn("kid", why)
        self.assertIn("leaves up", why)
        # And closing the child is what actually clears the board, as the issue found.
        self.assertEqual(list(self.b.cleanup(["kid"], me=HUMAN, force=True)), ["kid"])
        self.assertEqual(self.b.cleanup(["orch"], me=HUMAN).refused,
                         [("orch", "already closed")])

    def test_closing_over_a_pane_holding_child_is_logged_and_said_out_loud(self):
        """The same fact as the refusal above, said when it is created, not days later.

        `live_descendants` is state-only, so a `done`-but-uncleaned child does not hold
        the gate and the parent closes over it — from that moment the board draws a dead
        parent with children herdr still lists. That was only ever reconstructable by
        archaeology afterwards; now the close names it and logs it. It still CLOSES: this
        is not a gate, and turning it into one would jam a parent behind a stale pane.
        """
        store.create_agent(self.db, name="orch", role="lead", pane_id="w1:orch")
        store.create_agent(self.db, name="kid", role="worker", parent="orch",
                           pane_id="w1:kid", session_id="s-kid")
        store.set_state(self.db, "kid", "done")     # ended, but the pane is still open
        store.set_state(self.db, "orch", "done")

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(list(self.b.cleanup(me=HUMAN)), ["orch", "kid"])
        self.assertIn("kid", err.getvalue())
        self.assertIn("still hold a pane", err.getvalue())
        drawn = [e for e in store.recent_events(self.db, agent="orch")
                 if e["kind"] == "cleanup_still_drawn"]
        self.assertEqual(len(drawn), 1)
        self.assertEqual(json.loads(drawn[0]["payload"])["descendants"], "kid")

    def test_no_such_event_when_the_subtree_went_first(self):
        """The leaves-up order is the whole point: closed that way, nothing is left drawn.

        Covers both halves — a child cleaned up before its parent, and `--force`, which
        does that same walk itself, so the set is empty by the time the parent is reached.
        """
        self._family(child_state="done")            # orch → lead → worker, all paned
        store.create_agent(self.db, name="lead2", role="lead", parent="orch",
                           pane_id="w1:p3")
        store.create_agent(self.db, name="worker2", role="worker", parent="lead2",
                           pane_id="w1:p4")
        store.set_state(self.db, "lead2", "done")

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            # by hand, leaves up
            self.assertEqual(list(self.b.cleanup(["worker", "lead"], me="orch")),
                             ["worker", "lead"])
            # and --force, which does that same walk itself
            self.assertEqual(list(self.b.cleanup(["lead2"], me="orch", force=True)),
                             ["worker2", "lead2"])
        self.assertEqual(err.getvalue(), "")
        self.assertEqual([e for e in store.recent_events(self.db)
                          if e["kind"] == "cleanup_still_drawn"], [])

    def test_already_closed_stays_bare_when_nothing_below_holds_a_pane(self):
        """The sentence is an explanation of a disagreement, not decoration."""
        store.create_agent(self.db, name="solo", role="worker", pane_id="w1:solo")
        store.set_state(self.db, "solo", "done")
        self.assertEqual(list(self.b.cleanup(["solo"], me=HUMAN)), ["solo"])
        self.assertEqual(self.b.cleanup(["solo"], me=HUMAN).refused,
                         [("solo", "already closed")])

    def test_a_sweep_prints_the_row_it_left_behind(self):
        """The cut is only worth anything if it reaches the person who typed the command.
        `--json` is unchanged and still carries every refusal of either kind."""
        import argparse
        from switchboard import cli
        store.create_agent(self.db, name="orch", role="lead")
        for n in ("done1", "blocked1", "busy1"):
            store.create_agent(self.db, name=n, role="worker", parent="orch",
                               pane_id=f"w1:{n}", session_id=f"s-{n}")
        store.set_state(self.db, "done1", "done")
        self.b.ask(HUMAN, "which branch?", parts=HUMAN_PARTS, me="blocked1")
        self.h.states_by_name = {"done1": "idle", "blocked1": "idle", "busy1": "working"}

        def run(as_json):
            args = argparse.Namespace(cmd="cleanup", name=[], force=False,
                                      dry_run=False, json=as_json)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(cli._dispatch(args, self.b, self.db, self.h), 0)
            return buf.getvalue()

        out = run(False)
        self.assertIn("closed: done1", out)
        self.assertIn("refused blocked1", out)
        self.assertIn("waiting on an answer from a person", out)
        # A working agent is not news in itself. It still appears where it IS news —
        # as one of the live children holding its parent's row open.
        self.assertNotIn("refused busy1", out)
        self.assertIn("refused orch: still working underneath", out)
        d = json.loads(run(True))                   # the second sweep closes nothing new
        self.assertEqual(sorted(x["name"] for x in d["refused"]),
                         ["blocked1", "busy1", "done1", "orch"])
        self.assertEqual(sorted(d["expected"]), ["busy1", "done1"])

    def test_a_long_sweep_of_refusals_ends_in_a_line_and_not_a_listing(self):
        """Past a handful the lines stop being a report and start being a listing."""
        store.create_agent(self.db, name="orch", role="lead")
        store.create_agent(self.db, name="done1", role="worker", parent="orch",
                           pane_id="w1:done1", session_id="s-done1")
        store.set_state(self.db, "done1", "done")
        for i in range(8):
            store.create_agent(self.db, name=f"b{i}", role="worker", parent="orch",
                               pane_id=f"w1:b{i}", session_id=f"s-b{i}")
            self.b.ask(HUMAN, "which branch?", parts=HUMAN_PARTS, me=f"b{i}")
        from switchboard import cli
        r = self.b.cleanup(me="orch")
        text = cli._sweep_refusals(r.notable)
        self.assertEqual(len(text.splitlines()), cli._SWEEP_REFUSALS_SHOWN + 1)
        self.assertIn("and 3 more refused", text)

    def test_forcing_a_live_agent_says_so(self):
        """`--force` skips the finished gate, so an agent mid-turn is closed exactly like
        a wedged one and the only trace was `cleanup(forced=True)`, which cannot tell the
        two apart. Nothing is refused and nothing is sent first — the event is the fix."""
        store.create_agent(self.db, name="orch", role="lead")
        store.create_agent(self.db, name="busy", role="worker", parent="orch",
                           pane_id="w1:p1")                      # born working
        self.assertEqual(self.b.cleanup(["busy"], me="orch", force=True), ["busy"])
        self.assertIn("cleanup_forced_live",
                      [e["kind"] for e in store.recent_events(self.db, agent="busy")])

    def test_a_forced_close_that_failed_still_ends_done_and_says_so(self):
        """The trade, kept and made honest. `--force` is documented as the override that
        always ends done, so the bookkeeping is committed even when the close itself
        failed — but committing it silently is the row asserting a pane is gone that
        nobody confirmed is gone, and the id it discards is the last handle on it."""
        store.create_agent(self.db, name="orch", role="lead")
        store.create_agent(self.db, name="kid", role="worker", parent="orch",
                           pane_id="w1:p1")
        store.set_state(self.db, "kid", "done")

        def refuses(pane):
            raise HerdrError("cli_failure", "herdr is not answering")
        self.h.close_pane = refuses

        self.assertEqual(self.b.cleanup(["kid"], me="orch", force=True), ["kid"])
        a = store.get_agent(self.db, "kid")
        self.assertEqual(a["state"], "done")                  # the contract holds
        self.assertIsNone(a["pane_id"])
        kinds = [e["kind"] for e in store.recent_events(self.db, agent="kid")]
        self.assertIn("cleanup_forced_unconfirmed", kinds)
        # The pane id goes into the event, because the row no longer has it and a pane
        # that is still open is otherwise unreachable through the store forever.
        unconfirmed = next(e for e in store.recent_events(self.db, agent="kid")
                           if e["kind"] == "cleanup_forced_unconfirmed")
        self.assertIn("w1:p1", unconfirmed["payload"])

    def test_force_refuses_to_be_a_sweep(self):
        store.create_agent(self.db, name="orch", role="lead")
        with self.assertRaises(ValueError):
            self.b.cleanup(me="orch", force=True)

    def test_cleanup_never_reaches_outside_the_callers_subtree_by_name_either(self):
        store.create_agent(self.db, name="mine", role="lead")
        store.create_agent(self.db, name="theirs", role="worker", pane_id="w1:p9")
        store.set_state(self.db, "theirs", "done")
        with self.assertRaises(KeyError):
            self.b.cleanup(["theirs"], me="mine", force=True)
        self.assertEqual(self.h.closed, [])

    def test_cleanup_clears_the_pane_it_closed(self):
        """A row still claiming a closed pane defeats the 'already gone' guard, so every
        later sweep retries release/close against a dead pane and logs a failure."""
        store.create_agent(self.db, name="orch", role="lead")
        store.create_agent(self.db, name="kid", role="worker", parent="orch",
                           pane_id="w1:p1")
        store.set_state(self.db, "kid", "done")
        self.assertEqual(self.b.cleanup(me="orch"), ["kid"])
        self.assertFalse(store.get_agent(self.db, "kid")["pane_id"])
        self.h.closed.clear()
        self.assertEqual(self.b.cleanup(me="orch"), [])                   # nothing retried
        self.assertEqual(self.h.closed, [])

    # -- answers do not ring ----------------------------------------------

    def test_restore_refuses_a_live_agent_before_making_a_tab(self):
        """`agent start` fails all three attempts under a name herdr already runs, and the
        tab created ahead of it was left behind — one orphan pane per attempt."""
        store.create_agent(self.db, name="w", role="worker", session_id="s",
                           cwd=str(self.repo), pane_id="w1:p1")
        self.h.states_by_name = {"w": "idle"}
        with self.assertRaises(ValueError):
            self.b.restore("w")
        self.assertEqual(self.h.tabs, [])

    def test_restore_is_not_a_way_back_from_a_lost_name_binding(self):
        """Written down because it is the obvious hope and it is false.

        An agent whose name herdr has stopped answering to is still IN `agent list` — that
        pairing is the whole signature `_binding_lost` reads — so `_alive` says it is
        running and `restore` refuses, pointing at `sb tell`, which is the one thing that
        cannot reach it. Nothing else recovers it either: herdr's own `pane release-agent`
        deletes the record rather than handing detection back, and `agent start` on the
        live pane refuses agent_pane_busy (both measured against 0.8.0). Prevention is the
        only fix there is, which is why `block` reports no state at all.
        """
        store.create_agent(self.db, name="w", role="worker", session_id="s",
                           cwd=str(self.repo), pane_id="w1:p1")
        self.h.states_by_name = {"w": "idle"}   # herdr still lists the pane...
        self.h.unreachable.add("w")             # ...and refuses to prompt the name
        with self.assertRaises(ValueError) as e:
            self.b.restore("w")
        self.assertIn("already running", str(e.exception))

    def test_a_failed_restore_takes_its_tab_back_out(self):
        store.create_agent(self.db, name="w", role="worker", session_id="s",
                           cwd=str(self.repo), pane_id="w1:p1")

        def boom(*a, **kw):
            raise HerdrError("spawn_failed", "after 3 attempts")

        self.h.start_agent = boom
        with self.assertRaises(HerdrError):
            self.b.restore("w")
        self.assertEqual(len(self.h.closed), 1)

    def test_restore_resumes_the_stored_session(self):
        store.create_agent(self.db, name="kid", role="worker", session_id="sess-kid",
                           cwd=str(self.repo), pane_id="w1:p1")
        self.b.restore("kid")
        self.assertEqual(self.h.started[-1]["resume"], "sess-kid")

    def test_restore_comes_back_on_the_roles_tier(self):
        """Restoring must not quietly demote an agent to the CLI's default model."""
        store.create_agent(self.db, name="kid", role="researcher", session_id="sess-kid",
                           cwd=str(self.repo), pane_id="w1:p1")
        self.b.restore("kid")
        self.assertEqual(self.h.started[-1]["model_args"],
                         ["--model", "claude-sonnet-5-5", "--effort", "medium"])

    def test_restore_comes_back_on_the_tier_it_was_spawned_with(self):
        """Restore brings back the SAME agent, not a fresh one of its role. `--model`
        pinned the tier for the first life only until the row started recording it."""
        name = self.b.delegate("t", topic="t", role="researcher", model="strong", me="orch")
        store.set_state(self.db, name, "done")
        self.h.started.clear()
        self.b.restore(name)
        self.assertEqual(self.h.started[-1]["model_args"],
                         ["--model", "claude-opus-5-5", "--effort", "medium"])   # not researcher's

    def test_restore_accepts_a_legacy_stored_raw_model_id(self):
        store.create_agent(self.db, name="kid", role="worker", session_id="sess-kid",
                           tier="claude-fable-5", cwd=str(self.repo), pane_id="w1:p1")
        self.b.restore("kid")
        self.assertEqual(self.h.started[-1]["model_args"],
                         ["--model", "claude-fable-5"])

    def test_a_legacy_stored_raw_model_does_not_break_child_delegation(self):
        store.create_agent(self.db, name="old", role="lead", tier="claude-fable-5",
                           cwd=str(self.repo), workspace="ws", branch="ws")
        self.b.delegate("t", topic="t", role="worker", me="old")
        # The child comes up on worker's own tier, not the parent's stale raw id.
        self.assertEqual(self.h.started[-1]["model_args"],
                         ["--model", "claude-opus-5-5", "--effort", "medium"])

    def test_a_row_with_no_recorded_tier_restores_on_its_roles_tier(self):
        """NULL means no override was given — which is what every row written before the
        column says, so old agents come back exactly as they did."""
        store.create_agent(self.db, name="kid", role="researcher", session_id="sess-kid",
                           cwd=str(self.repo), pane_id="w1:p1")
        self.assertIsNone(store.get_agent(self.db, "kid")["tier"])
        self.b.restore("kid")
        self.assertEqual(self.h.started[-1]["model_args"],
                         ["--model", "claude-sonnet-5-5", "--effort", "medium"])

    # -- v2 wave 4 (#322/#323): a restart is not a result, and held mail survives ------

    def test_a_restorable_child_does_not_satisfy_an_explicit_wait(self):
        """migration_sb_v2.md §9: `waiting on child` "requires a child that is still `live`
        or `restorable`" — so a machine restart must not look like the whole cohort
        reporting in. The mechanism is that nothing is WRITTEN about a restorable absence:
        `status._record_gone` no longer fires for it, so there is no `failed` message for
        `_wait_ready` to count and the row still reads `working` for `_still_going`.

        The other child's real `done` is here to prove the wait is otherwise healthy —
        this is a cohort that is one result short, not a wait that stopped working.
        """
        store.create_agent(self.db, name="lead", role="lead", pane_id="w1:p0",
                           session_id="s-lead")
        for name in ("one", "two"):
            store.create_agent(self.db, name=name, role="worker", parent="lead",
                               pane_id=f"w1:{name}", session_id=f"s-{name}",
                               cwd=str(self.repo))
        self.h.states_by_name = {"lead": "idle", "one": "idle", "two": "idle"}
        self.b.waiting(mode="all", me="lead")
        self.b.done("first", me="one")
        self.h.prompts.clear()

        del self.h.states_by_name["two"]               # its pane goes; its checkout stays
        reap_gone(self.db, self.h)

        self.assertEqual(store.get_agent(self.db, "two")["state"], "working")
        self.assertEqual(self.restart_sb().flush_pending(), [])
        self.assertEqual(self.h.prompts, [])           # the lead is still waiting on it
        self.assertIsNotNone(store.wait_for(self.db, "lead"))

    def test_one_short_agent_list_does_not_silence_a_live_agents_doorbell(self):
        """The doorbell's absence test is the DEBOUNCED one, not a single reading.

        One `agent list` that comes back short is a hiccup — a herdr restart mid-answer, a
        machine under load — and this store's history has agents marked failed over exactly
        that (`status.GONE_CONFIRM_GRACE`). Acting on one reading here is worse than a false
        death: it stamps a LIVE agent's pending mail `delivered_at`, which takes it out of
        `store.unseen()` for good, so the doorbell never rings for that backlog again and
        the agent is never told what it was sent.

        So a working agent missing from ONE listing keeps its ring owed, and gets it the
        moment herdr lists it again.
        """
        store.create_agent(self.db, name="kid", role="worker", session_id="sess-kid",
                           cwd=str(self.repo), pane_id="w1:p1")
        # Past SPAWN_GRACE with `absent_since` still NULL: this is the negative half of the
        # gate — a long-lived row seen absent in ONE reading, not yet a confirmed absence.
        # Without the backdate the row is 0s old and any spawn-window guard would excuse it
        # before the single-reading path could stamp the mail, so the test would pass even
        # against code that acts on one reading — pinning nothing.
        self.db.execute("UPDATE agents SET created_at=? WHERE name=?",
                        (store.now() - int(status.SPAWN_GRACE) - 1, "kid"))
        self.db.commit()
        store.put_message(self.db, from_agent="lead", to_agent="kid", kind="tell",
                          body="stop, the fixture moved")
        self.h.states_by_name = {}                     # the short reading
        # And the ring it prompts does not land either, which is what a listing that came
        # back short looks like from the other end. The message must survive BOTH.
        self.h.unreachable.add("kid")

        self.restart_sb().flush_pending()
        [m] = self.db.execute("SELECT * FROM messages").fetchall()
        self.assertIsNone(m["delivered_at"])           # NOT stamped off one reading
        self.assertEqual(len(store.unseen(self.db)), 1)
        self.assertEqual(self.h.prompts, [])

        self.h.states_by_name = {"kid": "idle"}        # herdr was there all along
        self.h.unreachable.clear()
        self.assertEqual(self.restart_sb().flush_pending(), ["kid"])
        self.assertEqual([n for n, _ in self.h.prompts], ["kid"])

    def test_a_confirmed_absence_still_holds_the_mail_it_cannot_ring(self):
        """The other side of the same gate: once the absence is CONFIRMED — `absent_since`
        set and older than the grace, the bar `status._confirmed_gone` clears before it will
        believe an absence — there really is no pane, and chasing a ring that cannot happen
        is the retry loop `_clear_unreadable_mail` documents. Held, not written off."""
        store.create_agent(self.db, name="kid", role="worker", session_id="sess-kid",
                           cwd=str(self.repo), pane_id="w1:p1")
        store.put_message(self.db, from_agent="lead", to_agent="kid", kind="tell",
                          body="the fixture moved")
        self.h.states_by_name = {}
        # What the reap path leaves behind for a restorable row: the stamp, kept.
        self.db.execute("UPDATE agents SET absent_since=? WHERE name=?",
                        (store.now() - int(status.GONE_CONFIRM_GRACE) - 1, "kid"))
        self.db.commit()

        self.assertEqual(self.restart_sb().flush_pending(), [])
        [m] = self.db.execute("SELECT * FROM messages").fetchall()
        self.assertIsNotNone(m["delivered_at"])        # held: nothing to ring
        self.assertIsNone(m["undeliverable_at"])       # but not written off
        self.assertEqual(store.unseen(self.db), [])

    def test_held_mail_is_announced_again_when_the_agent_is_restored(self):
        """§9: "Messages and answers held for a non-live agent are delivered on restore."

        Two halves. The mail itself was always durable and keyed by recipient rather than
        by liveness, so `sb inbox` hands it over whenever the agent runs again — that half
        needed nothing. What did not work was the ANNOUNCING: mail for an agent with no
        pane is stamped `delivered_at` so the doorbell stops chasing a ring that cannot
        happen, and nothing ever un-stamped it, so a restored agent had to think of running
        `sb inbox` for itself. `restore` un-stamps it (`store.reannounce_for`), and the
        held message is news again the moment there is a pane to announce it into.

        Held, not written off: `undeliverable_at` says nobody will ever read this, and this
        agent is about to.
        """
        store.create_agent(self.db, name="kid", role="worker", session_id="sess-kid",
                           cwd=str(self.repo), pane_id="w1:p1")
        store.put_message(self.db, from_agent="lead", to_agent="kid", kind="tell",
                          body="the fixture moved")
        self.h.states_by_name = {}                     # its pane went away under it
        # CONFIRMED gone, not absent on one reading — the bar the doorbell holds mail on
        # (`_awaiting_restore`), and the stamp the reap path leaves on a restorable row.
        self.db.execute("UPDATE agents SET absent_since=? WHERE name=?",
                        (store.now() - int(status.GONE_CONFIRM_GRACE) - 1, "kid"))
        self.db.commit()

        self.assertEqual(self.restart_sb().flush_pending(), [])
        [m] = self.db.execute("SELECT * FROM messages").fetchall()
        self.assertIsNotNone(m["delivered_at"])        # held: nothing to ring
        self.assertIsNone(m["undeliverable_at"])       # but not written off
        self.assertEqual(store.unseen(self.db), [])    # the retry loop stops

        self.h.states_by_name = {}
        self.b.restore("kid")

        [m] = self.db.execute("SELECT * FROM messages").fetchall()
        self.assertIsNone(m["delivered_at"])           # news again, now there is a pane
        self.assertEqual([x["body"] for x in self.b.inbox(me="kid")],
                         ["the fixture moved"])

    def test_restore_without_a_session_is_an_error(self):
        store.create_agent(self.db, name="kid", role="worker")
        with self.assertRaises(ValueError):
            self.b.restore("kid")

    def test_restore_refuses_when_the_checkout_is_gone(self):
        """herdr substitutes `$HOME` for a `--cwd` that does not exist, so this used to
        print `restored kid` and leave a live agent in Andrew's home directory with none
        of its context. DESIGN-TRUTH: restore is gone once the worktree is."""
        store.create_agent(self.db, name="kid", role="worker", session_id="sess-kid",
                           cwd=str(self.repo / "deleted-worktree"), branch="feature-x")
        store.set_state(self.db, "kid", "done")        # closed, as a restore candidate is
        with self.assertRaises(ValueError) as e:
            self.b.restore("kid")
        self.assertIn("feature-x", str(e.exception))   # where the work still is
        self.assertEqual(self.h.tabs, [])              # and no pane was made anywhere
        self.assertEqual(store.get_agent(self.db, "kid")["state"], "done")

    # -- start (the one command) ------------------------------------------

    def test_start_inside_a_worktree_is_refused_and_names_the_main_checkout(self):
        """A top's space is laid over the checkout `sb start` was run in, so run inside a
        worktree it puts a new orchestrator — and everything it delegates that cannot fork
        — over an agent's working copy and its branch. DESIGN-TRUTH refuses it."""
        main = self.repo / "checkout"
        with mock.patch.object(store, "main_checkout", lambda cwd=None: main):
            with self.assertRaises(ValueError) as cm:
                self.b.start()
        self.assertIn(str(main), str(cm.exception))       # where to run it instead
        self.assertIn(str(self.repo), str(cm.exception))  # and where they actually are
        self.assertEqual(self.h.started, [])

    def test_an_unanswerable_main_checkout_does_not_refuse(self):
        """A repo `sb init` never pinned, whose layout defeats the inference, is a reason
        not to answer — not a reason to refuse the one command worth remembering."""
        def unknowable(cwd=None):
            raise RuntimeError("not inside a git repo")

        self.h.list_agents = lambda: []
        self.h.focus = lambda n: None
        with mock.patch.object(store, "main_checkout", unknowable):
            self.assertEqual(self.b.start(), MAIN_NAME)

    def test_start_creates_the_top_orchestrator_as_a_root(self):
        self.h.list_agents = lambda: []
        self.h.focus = lambda n: None
        name = self.b.start()
        a = store.get_agent(self.db, name)
        self.assertEqual(name, MAIN_NAME)
        self.assertIsNone(a["parent"])          # root: parent NULL, not "human"

    def test_start_always_starts_another_one(self):
        """The contract: unnamed, `sb start` is only ever the start of something.

        It used to mean "take me back" — reusing the last orchestrator, or restoring it.
        Reuse now has to be asked for by name, so a bare second run must SPAWN.
        """
        from switchboard.herdr import Agent as HAgent
        self.h.focus = lambda n: None
        self.h.list_agents = lambda: []
        first = self.b.start()
        self.h.list_agents = lambda: [HAgent(name=first, pane_id="w1:p1")]
        before = len(self.h.started)
        second = self.b.start()
        self.assertEqual((first, second), (MAIN_NAME, "main-2"))
        self.assertEqual(len(self.h.started), before + 1)
        self.assertIsNone(store.get_agent(self.db, second)["parent"])   # a root, not a kid

    def test_a_bare_start_never_restores(self):
        """A closed orchestrator with a session id is the tempting case: `--resume` would
        work, and that is exactly what the old default did. Its context is reachable by
        name; an unnamed start must not reach for it."""
        self.h.focus = lambda n: None
        self.h.list_agents = lambda: []
        self.b.start()
        store.update_agent(self.db, MAIN_NAME, session_id="sess-main")
        self.assertEqual(self.restart_sb().start(), "main-2")
        self.assertIsNone(self.h.started[-1]["resume"])

    def test_a_bare_start_leaves_a_running_orchestrator_alone(self):
        """No prompt, no interruption, and above all no task delivered to somebody
        else's orchestrator — the new one is where the work goes."""
        from switchboard.herdr import Agent as HAgent
        self.h.focus = lambda n: None
        self.h.list_agents = lambda: []
        self.b.start()
        self.h.list_agents = lambda: [HAgent(name=MAIN_NAME, pane_id="w1:p1")]
        second = self.restart_sb().start(task="merge PR 41")
        self.assertEqual(store.unread_for(self.db, MAIN_NAME), [])
        self.assertEqual(store.get_agent(self.db, second)["task"], "merge PR 41")

    # -- "nobody has asked this one for anything yet" ---------------------
    #
    # A bare `sb start` mints an orchestrator whose only instruction is to wait, and every
    # bare start does it. The row says so, so the readouts can stop calling it STALLED.

    def test_a_bare_start_records_that_nothing_has_been_asked_of_it(self):
        self.h.focus = lambda n: None
        self.h.list_agents = lambda: []
        name = self.b.start()
        self.assertEqual(store.get_agent(self.db, name)["awaiting_task"], 1)

    def test_a_start_with_a_task_records_nothing_of_the_kind(self):
        self.h.focus = lambda n: None
        self.h.list_agents = lambda: []
        name = self.b.start(task="merge PR 41")
        self.assertEqual(store.get_agent(self.db, name)["awaiting_task"], 0)

    def test_the_first_message_clears_it(self):
        """The human types the real instruction into a waiting orchestrator: from that
        moment it is an ordinary agent, and going quiet is drift again."""
        self.h.focus = lambda n: None
        self.h.list_agents = lambda: []
        name = self.b.start()
        self.b.tell([name], "merge PR 41", me=HUMAN)
        self.assertEqual(store.get_agent(self.db, name)["awaiting_task"], 0)

    def test_a_delegated_worker_given_a_task_is_never_marked_as_waiting(self):
        """A `delegate` that carries real work must produce the ordinary row — a stuck
        worker nobody is warned about is what this flag must not be able to cause. The
        taskless spawn below is the one exception, and it is asked for explicitly."""
        self.b.delegate("fix the parser", role="worker", name="w9", me="orch")
        self.assertEqual(store.get_agent(self.db, "w9")["awaiting_task"], 0)

    # -- the taskless delegate (#145) -------------------------------------
    #
    # A parent whose real context is still coming — "spawn it, I will tell it what to do"
    # — used to have a required task argument and only a topic to put in it, so it passed
    # the topic and the child executed a bare topic label as its instruction.

    def test_a_delegate_with_no_task_spawns_a_child_that_waits(self):
        name = self.b.delegate(role="lead", name="l9", me="orch")
        row = store.get_agent(self.db, name)
        self.assertEqual(row["awaiting_task"], 1)
        self.assertIn("Await further instructions", row["task"])
        # And the placeholder is what was actually delivered to the pane, not just what
        # the row says: a child told nothing at all would sit on an empty prompt.
        self.assertIn("Await further instructions", self.h.prompts[-1][1])

    def test_a_blank_task_is_the_same_as_no_task(self):
        """Whitespace is what an agent produces when it means "nothing yet" and is trying
        to satisfy a required argument. It must not become the child's instruction."""
        name = self.b.delegate("   ", role="worker", name="w8", me="orch")
        self.assertEqual(store.get_agent(self.db, name)["awaiting_task"], 1)

    def test_rewording_the_delegate_placeholder_does_not_strand_the_flag(self):
        """Same rule as the orchestrator's placeholder above: the flag comes from whether
        a task was passed, never from comparing the text back, so a repo may reword it."""
        (self.repo / ".switchboard").mkdir(exist_ok=True)
        (self.repo / ".switchboard" / "prompts.toml").write_text(
            '[spawn]\ndelegate_task = "Sit tight."\n')
        b = Broker(self.db, self.h, repo=self.repo)
        b.focus = lambda *a, **k: None
        name = b.delegate(role="worker", name="w7", me="orch")
        row = store.get_agent(self.db, name)
        self.assertEqual(row["task"], "Sit tight.")
        self.assertEqual(row["awaiting_task"], 1)

    def test_the_cli_accepts_a_delegate_with_no_task_at_all(self):
        """The argument is optional at the parser too, and the validator lets None past —
        without both, the mechanism above is unreachable from the command an agent types.
        """
        from switchboard.cli import build_parser, _validate
        args = build_parser().parse_args(["delegate", "--role", "lead", "--name", "x", "--about", "a job"])
        self.assertIsNone(args.task)
        _validate(args)
        self.assertIsNone(args.task)

    def test_rewording_the_placeholder_prompt_does_not_strand_the_flag(self):
        """Nothing compares the placeholder's TEXT — the flag comes from whether a task
        was passed at all. A copy of the string, or a comparison against it, would go
        stale the moment a repo reworded the prompt, and go stale silently: the
        orchestrator would read STALLED for the rest of its life and nothing would say why.
        """
        (self.repo / ".switchboard").mkdir(exist_ok=True)
        (self.repo / ".switchboard" / "prompts.toml").write_text(
            '[spawn]\nstart_task = "Hold on, I am still typing."\n')
        b = Broker(self.db, self.h, repo=self.repo)
        b.focus = lambda *a, **k: None
        self.h.focus = lambda n: None
        self.h.list_agents = lambda: []
        name = b.start()
        row = store.get_agent(self.db, name)
        self.assertEqual(row["task"], "Hold on, I am still typing.")   # the repo's words
        self.assertEqual(row["awaiting_task"], 1)                      # and the flag holds

    def test_a_waiting_orchestrator_is_not_stalled_but_a_told_one_is(self):
        """End to end, through the readout that was getting it wrong."""
        from switchboard import status
        self.h.focus = lambda n: None
        self.h.list_agents = lambda: []
        name = self.b.start()
        idle = FakeHerdrAPI()
        idle.states_by_name = {name: "idle"}
        # Read a moment on, past `status.STALLED_FLOOR`: the flag being tested here is the
        # placeholder task, and a row read in the second it was written is excused by the
        # floor whatever the placeholder says.
        by_name = lambda: {a.name: a for a in status.collect(
            self.db, idle, now=store.now() + int(status.STALLED_FLOOR) + 1).agents}
        self.assertFalse(by_name()[name].stalled)
        self.b.tell([name], "merge PR 41", me=HUMAN)
        self.assertTrue(by_name()[name].stalled)

    def test_explicit_name_creates_a_distinct_orchestrator(self):
        self.h.focus = lambda n: None
        self.h.list_agents = lambda: []
        self.b.start()
        self.assertEqual(self.b.start(name="triage"), "triage")

    # -- start --name: a name is a place, not a session --------------------

    def test_naming_a_closed_orchestrator_opens_a_fresh_one(self):
        """A top-level name is somewhere a human comes back to, and the session that
        stood there has ended — so typing it opens a new one, not the old one again.

        `sb restore <name>` is the way back, and it is now the only one."""
        self.h.focus = lambda n: None
        self.h.list_agents = lambda: []
        self.b.start()
        store.update_agent(self.db, MAIN_NAME, session_id="sess-old")
        self.assertEqual(self.restart_sb().start(name=MAIN_NAME), MAIN_NAME)
        self.assertIsNone(self.h.started[-1]["resume"])          # a session, not a resume
        # The row under the name is the new agent's, not the one that ended.
        self.assertNotEqual(store.get_agent(self.db, MAIN_NAME)["session_id"], "sess-old")

    def test_reopening_a_name_does_not_hand_over_the_dead_agent_mail(self):
        """`unread_for` keys on the name alone, so a fresh session would otherwise open
        its first inbox onto instructions addressed to the agent it replaced."""
        self.h.focus = lambda n: None
        self.h.list_agents = lambda: []
        self.b.start()
        store.update_agent(self.db, MAIN_NAME, session_id="sess-old")
        store.put_message(self.db, from_agent="child", to_agent=MAIN_NAME,
                          kind="tell", body="the old summary")
        self.restart_sb().start(name=MAIN_NAME)
        self.assertEqual(store.unread_for(self.db, MAIN_NAME), [])

    def test_naming_a_running_orchestrator_hands_it_the_task(self):
        from switchboard.herdr import Agent as HAgent
        self.h.focus = lambda n: None
        self.h.list_agents = lambda: []
        self.b.start()
        self.h.list_agents = lambda: [HAgent(name=MAIN_NAME, pane_id="w1:p1")]
        before = len(self.h.started)
        self.restart_sb().start(name=MAIN_NAME, task="merge PR 41")
        self.assertEqual(len(self.h.started), before)          # joined, not spawned over
        self.assertEqual(self.message_bodies(MAIN_NAME)[-1], "merge PR 41")

    # -- what "already running" is allowed to mean --------------------------
    #
    # Nothing branches on this any more; it is what `sb start` tells the human so they
    # can get back to the orchestrators it is no longer reusing for them. A wrong answer
    # costs them the way back, which is why it still has these tests.

    def _dead_top(self, name, state="done"):
        """A top that ended and said so.

        `is_top=True` is what `_top` stamps and what `running_tops` now reads, so a
        fixture that set only the role was modelling a top by the one property of it that
        a rename can change — which is how a role rename made two live tops invisible.
        MAIN is a ROLE and MAIN_NAME is only the default NAME of the top-level one; the
        stamp is neither.
        """
        store.create_agent(self.db, name=name, role=MAIN, pane_id=f"w1:{name}",
                           is_top=True)
        store.set_state(self.db, name, state)

    def test_finished_orchestrators_are_not_already_running(self):
        """The bug: five ended orchestrators announced as live, with only one up.

        The store keeps every root ever created, so the unfiltered query is a history.
        """
        from switchboard.herdr import Agent as HAgent
        self.h.focus = lambda n: None
        for i, name in enumerate([MAIN_NAME, "main-2", "main-3", "main-4"]):
            self._dead_top(name, "failed" if i == 2 else "done")
        store.create_agent(self.db, name="main-5", role=MAIN, pane_id="w1:p5",
                           is_top=True)
        self.h.list_agents = lambda: [HAgent(name="main-5", pane_id="w1:p5")]

        self.assertEqual(self.b.running_tops(), ["main-5"])

    def test_an_orchestrator_herdr_has_never_heard_of_is_not_running(self):
        """Nothing writes a row back on an abnormal death — a crash, a pane closed from
        the outside, a herdr restart — so `working` alone proves nothing."""
        self.h.focus = lambda n: None
        store.create_agent(self.db, name=MAIN_NAME, role=MAIN, pane_id="w1:p1",
                           is_top=True)
        self.h.list_agents = lambda: []
        self.assertEqual(self.b.running_tops(), [])

    def test_an_unreachable_herdr_leaves_the_list_alone(self):
        """Fails OPEN: herdr being down proves nothing about who is working."""
        self.h.focus = lambda n: None
        store.create_agent(self.db, name=MAIN_NAME, role=MAIN, pane_id="w1:p1",
                           is_top=True)

        def down():
            raise HerdrError("no_server", "connection refused")
        self.h.list_agents = down
        self.assertEqual(self.b.running_tops(), [MAIN_NAME])

    def test_the_name_slots_of_dead_orchestrators_stay_taken(self):
        """Free means never used, not merely not-running: two agents with two unrelated
        histories must never be filed under one name."""
        self.h.focus = lambda n: None
        self.h.list_agents = lambda: []
        for name in (MAIN_NAME, "main-2"):
            self._dead_top(name)
        self.assertEqual(self.b.start(), "main-3")

    # -- a spawning agent is not a husk -------------------------------------
    #
    # All of these are `_top` reached BY NAME, which is the only way an existing row is
    # reached at all now. The shapes it has to tell apart are unchanged.

    def _sessionless_top(self, name=MAIN_NAME, pane="w1:p1"):
        """A live orchestrator that has not run an `sb` command of its own yet.

        The normal shape, not an exotic one: herdr's `agent list` carries no session id,
        so `_claim_session` is the only writer of the column and it needs the agent
        itself to call `sb`. Backdated well past SPAWN_GRACE, because this is the steady
        state until that happens and not a spawn-window race.
        """
        store.create_agent(self.db, name=name, role=MAIN, pane_id=pane)
        self.db.execute("UPDATE agents SET created_at=? WHERE name=?",
                        (store.now() - int(status.SPAWN_GRACE) - 100, name))
        self.db.commit()
        return store.get_agent(self.db, name)

    def test_start_does_not_delete_an_agent_herdr_has_not_listed_yet(self):
        """The harm is the DELETE, so assert the row, not the return value.

        No herdr error is needed to get here: herdr answers normally and simply does not
        list the name for the whole of `start_agent`'s 282 s retry window. `sb start`
        read a pane with no session as a husk and dropped the row — session id, pane and
        parentage with it, so `restore` had nothing left and `whoami` called the still
        running agent HUMAN.
        """
        self.h.focus = lambda n: None
        before = self._sessionless_top()
        self.h.list_agents = lambda: []          # herdr is up; this name just is not in it
        self.restart_sb().start(name=MAIN_NAME)

        after = store.get_agent(self.db, MAIN_NAME)
        self.assertIsNotNone(after)
        self.assertEqual(after["pane_id"], before["pane_id"])
        self.assertEqual(after["created_at"], before["created_at"])   # the row, not a new one
        self.assertEqual(self.h.started, [])     # and nothing was spawned over the top of it

    def test_start_hands_its_task_to_the_agent_it_cannot_see(self):
        """Same name means the same agent: join it and give it the work.

        `_spawn_lead` already treats this shape as "a claim somebody made moments ago and
        is still spawning into"; `_top` cited that rule and did the opposite.
        """
        self.h.focus = lambda n: None
        self._sessionless_top()
        self.h.list_agents = lambda: []
        self.assertEqual(self.restart_sb().start(name=MAIN_NAME, task="merge PR 41"),
                         MAIN_NAME)
        self.assertIsNotNone(store.get_agent(self.db, MAIN_NAME))
        self.assertEqual(self.message_bodies(MAIN_NAME)[-1], "merge PR 41")

    def test_an_unreachable_herdr_does_not_resume_a_live_orchestrator(self):
        """Doubt about a named orchestrator resolves the reversible way.

        `sb start --name` asks `_alive_or_unknown`, which fails OPEN. `_alive` fails
        CLOSED, and `_top` asking it instead resumed a live agent on nothing more than an
        unreachable herdr — a second pane on a live session, which nothing undoes.
        """
        self.h.focus = lambda n: None
        store.create_agent(self.db, name=MAIN_NAME, role=MAIN, pane_id="w1:p1",
                           session_id="sess-main")
        self.h.list_error = HerdrError("no_server", "connection refused")
        self.assertEqual(self.restart_sb().start(name=MAIN_NAME), MAIN_NAME)
        self.assertEqual(self.h.started, [])
        self.assertIsNotNone(store.get_agent(self.db, MAIN_NAME))

    def test_start_still_replaces_a_row_that_never_reached_a_pane(self):
        """The husk branch survives the narrowing: no pane AND no session is still one."""
        self.h.focus = lambda n: None
        store.create_agent(self.db, name=MAIN_NAME, role=MAIN)
        self.h.list_agents = lambda: []
        self.assertEqual(self.restart_sb().start(name=MAIN_NAME), MAIN_NAME)
        self.assertEqual(self.h.started[-1]["name"], MAIN_NAME)

    # -- init ------------------------------------------------------------

    def test_init_writes_no_claude_md_anywhere(self):
        """Ordinary Claude sessions must never see the protocol.

        A global ~/.claude/CLAUDE.md leaks into every session everywhere; a repo
        CLAUDE.md leaks into every session in that repo and is usually tracked.
        """
        main, _ = self._repo_with_worktree()
        (main / "CLAUDE.md").unlink()
        Broker(self.db, self.h, repo=main).init()
        self.assertFalse((main / "CLAUDE.md").exists())

    def test_init_pins_and_excludes_only(self):
        main, _ = self._repo_with_worktree()
        Broker(self.db, self.h, repo=main).init()
        self.assertEqual(store.read_config(main)["main_checkout"], str(main))
        self.assertIn(".switchboard", (main / ".git" / "info" / "exclude").read_text())

    # -- protocol travels as a system prompt -----------------------------

    def test_every_agent_gets_the_protocol_at_spawn(self):
        from switchboard.broker import PROTOCOL_LINE
        self.b.delegate("t", topic="t", role="worker", me="orch")
        self.assertIn(PROTOCOL_LINE, bodies(self.h.started[0]["prompts"]))

    def test_protocol_is_single_line(self):
        """herdr rejects newlines in agent args outright — length is fine."""
        from switchboard.broker import PROTOCOL_LINE
        self.assertNotIn("\n", PROTOCOL_LINE)
        self.assertIn("sb done", PROTOCOL_LINE)
        self.assertIn("sb ask human", PROTOCOL_LINE)
        self.assertNotIn("sb block", PROTOCOL_LINE)       # there is only one way

    def test_protocol_cannot_go_stale(self):
        """Generated at every spawn, so there is no copy to fall out of date."""
        from switchboard import broker as bmod
        with mock.patch.object(bmod, "PROTOCOL_LINE", "NEW PROTOCOL v2"):
            self.b.delegate("t", topic="t", role="worker", me="orch")
        self.assertIn("NEW PROTOCOL v2", bodies(self.h.started[-1]["prompts"]))

    def test_a_repo_can_replace_the_protocol_and_it_reaches_the_spawn(self):
        """The config layer, end to end: a file in this repo, a flag on this spawn.

        Wholesale, not merged — see config.protocol. A protocol assembled from a shipped
        half and a repo half is a protocol nobody can read.
        """
        from switchboard.broker import PROTOCOL_LINE
        (self.repo / ".switchboard").mkdir(exist_ok=True)
        (self.repo / ".switchboard" / "protocol.md").write_text("# ours\n\nSAY LESS.\n")
        Broker(self.db, self.h, repo=self.repo).delegate(
            "t", topic="t", role="worker", me="orch")
        prompts = bodies(self.h.started[-1]["prompts"])
        self.assertIn("SAY LESS.", prompts)
        self.assertNotIn(PROTOCOL_LINE, prompts)

    def test_a_repo_can_reword_a_spawn_prompt_without_touching_python(self):
        (self.repo / ".switchboard").mkdir(exist_ok=True)
        (self.repo / ".switchboard" / "prompts.toml").write_text(
            '[spawn]\nidentity = "You are {name}. {parent} sent you."\n')
        Broker(self.db, self.h, repo=self.repo).delegate(
            "t", role="worker", name="w9", me="orch")
        self.assertIn("You are w9. orch sent you.",
                      bodies(self.h.started[-1]["prompts"]))

    def test_a_repo_role_prompt_reaches_the_spawn(self):
        """A markdown file in `.switchboard/roles/`, straight onto the agent's system
        prompt — the whole point of a role's prompt being prose in a file."""
        d = self.repo / ".switchboard" / "roles"
        d.mkdir(parents=True, exist_ok=True)
        (d / "worker.md").write_text("+++\n+++\n\nMeasure twice.\n")
        Broker(self.db, self.h, repo=self.repo).delegate(
            "t", topic="t", role="worker", me="orch")
        self.assertIn("Measure twice.", bodies(self.h.started[-1]["prompts"]))

    # -- worktree config links -------------------------------------------

    def _repo_with_worktree(self):
        import subprocess
        main = self.repo / "main"; main.mkdir()
        run = lambda *a, **k: subprocess.run(a, cwd=k.get("cwd", main), capture_output=True)
        run("git", "init", "-q", "-b", "main")
        run("git", "-c", "user.email=t@t", "-c", "user.name=t",
            "commit", "-q", "--allow-empty", "-m", "x")
        wt = self.repo / "wt"
        run("git", "worktree", "add", "-q", str(wt), "-b", "side")
        (main / "CLAUDE.md").write_text("# switchboard protocol\n")
        (main / ".switchboard").mkdir()
        return main, wt

    def test_worktree_gets_symlinks_not_copies(self):
        """Config is never committed; a worktree points at the main checkout's copy."""
        main, wt = self._repo_with_worktree()
        b = Broker(self.db, self.h, repo=wt)
        self.assertEqual(sorted(b.link_config()), [".switchboard", "CLAUDE.md"])
        self.assertTrue((wt / "CLAUDE.md").is_symlink())
        self.assertEqual((wt / "CLAUDE.md").resolve(), (main / "CLAUDE.md").resolve())

    def test_linking_is_idempotent_and_never_clobbers(self):
        main, wt = self._repo_with_worktree()
        b = Broker(self.db, self.h, repo=wt)
        b.link_config()
        self.assertEqual(b.link_config(), [])          # second run does nothing
        (wt / "own.md").write_text("mine")
        real = wt / "CLAUDE.md"
        real.unlink(); real.write_text("a real local file")
        self.assertEqual(b.link_config(), [])          # refuses to replace a real file
        self.assertEqual(real.read_text(), "a real local file")

    def test_links_are_git_ignored_locally(self):
        main, wt = self._repo_with_worktree()
        Broker(self.db, self.h, repo=wt).link_config()
        exclude = (main / ".git" / "info" / "exclude").read_text()
        self.assertIn("CLAUDE.md", exclude)             # keeps `git status` clean
        self.assertIn(".switchboard", exclude)

    def test_init_pins_the_main_checkout_for_worktrees_to_find(self):
        main, wt = self._repo_with_worktree()
        Broker(self.db, self.h, repo=main).init()
        self.assertEqual(store.read_config(main)["main_checkout"], str(main))
        # a worktree resolves the same directory without inferring from .git
        self.assertEqual(store.main_checkout(wt).resolve(), main.resolve())

    def test_worktree_links_follow_the_pinned_main(self):
        main, wt = self._repo_with_worktree()
        Broker(self.db, self.h, repo=main).init()
        Broker(self.db, self.h, repo=wt).link_config()
        self.assertEqual((wt / "CLAUDE.md").resolve(), (main / "CLAUDE.md").resolve())

    def test_main_checkout_falls_back_to_inference_when_uninited(self):
        main, wt = self._repo_with_worktree()
        self.assertEqual(store.main_checkout(wt).resolve(), main.resolve())  # works pre-init

    def test_main_checkout_links_nothing(self):
        main, _ = self._repo_with_worktree()
        self.assertEqual(Broker(self.db, self.h, repo=main).link_config(), [])

    def _relocate(self, wt, *, retire):
        """Re-pin the main checkout to a different tree, as a relocation would.

        `retire` says whether the old tree is torn down with it. Both orders happen for
        real: a copy-then-delete leaves the links dangling, a copy-then-keep leaves them
        resolving at a tree nobody writes to any more.

        The new tree is another worktree of the same repo rather than a bare directory,
        because `_exclude` reaches `store.repo_root(main)` and a plain `mkdir` is not
        inside a git repo. What is under test is which tree the links NAME, and one
        checkout of this repo is as good as another for that.
        """
        import subprocess
        main = self.repo / "main"
        moved = self.repo / "moved"
        subprocess.run(["git", "worktree", "add", "-q", str(moved), "-b", "moved"],
                       cwd=main, capture_output=True)
        (moved / "CLAUDE.md").write_text("# moved protocol\n")
        (moved / ".switchboard").mkdir()
        if retire:
            (main / "CLAUDE.md").unlink()
            (main / ".switchboard").rmdir()
        store.write_config({"main_checkout": str(moved)}, wt)
        return moved

    def test_a_dangling_link_is_repaired_not_read_as_finished(self):
        """The state a relocated checkout leaves behind. A dangling symlink is False to
        `exists()` and True to `is_symlink()`, so the guard that tested both used to skip
        it forever and the worktree quietly read no repo-local config at all."""
        main, wt = self._repo_with_worktree()
        Broker(self.db, self.h, repo=main).init()
        b = Broker(self.db, self.h, repo=wt)
        b.link_config()
        moved = self._relocate(wt, retire=True)
        self.assertFalse((wt / "CLAUDE.md").exists())     # dangling, before the repair
        self.assertTrue((wt / "CLAUDE.md").is_symlink())

        self.assertEqual(sorted(b.link_config()), [".switchboard", "CLAUDE.md"])
        self.assertEqual((wt / "CLAUDE.md").read_text(), "# moved protocol\n")
        self.assertEqual((wt / ".switchboard").resolve(), (moved / ".switchboard").resolve())

    def test_a_link_to_a_surviving_old_checkout_is_stale_too(self):
        """Staleness is disagreement with the pinned main, not a broken target. The old
        tree is normally still sitting there mid-migration: the link resolves perfectly
        and still points at config nobody is writing to."""
        main, wt = self._repo_with_worktree()
        Broker(self.db, self.h, repo=main).init()
        b = Broker(self.db, self.h, repo=wt)
        b.link_config()
        self._relocate(wt, retire=False)
        self.assertTrue((wt / "CLAUDE.md").exists())      # resolves, and is still wrong

        self.assertIn("CLAUDE.md", b.link_config())
        self.assertEqual((wt / "CLAUDE.md").read_text(), "# moved protocol\n")

    def test_a_repair_is_recorded_as_its_own_event(self):
        """`link_config` is the routine case and `link_repaired` the one worth finding in
        `sb log` — a worktree that had been reading the wrong tree is a fact about how
        long it was doing it, not just about the fix."""
        main, wt = self._repo_with_worktree()
        Broker(self.db, self.h, repo=main).init()
        b = Broker(self.db, self.h, repo=wt)
        b.link_config()
        self._relocate(wt, retire=True)
        b.link_config()
        kinds = [r["kind"] for r in store.recent_events(self.db, limit=50)]
        self.assertIn("link_repaired", kinds)

    def test_a_relative_link_naming_the_pinned_main_is_left_alone(self):
        """`_points_at` compares what the link SAYS, resolved against its own directory.
        A link spelled relatively already names the right file, and relinking it every
        spawn would be churn dressed up as a repair."""
        main, wt = self._repo_with_worktree()
        Broker(self.db, self.h, repo=main).init()
        (wt / "CLAUDE.md").symlink_to(os.path.relpath(main / "CLAUDE.md", wt))

        self.assertEqual(Broker(self.db, self.h, repo=wt).link_config(), [".switchboard"])
        self.assertEqual(os.readlink(wt / "CLAUDE.md"), os.path.join("..", "main", "CLAUDE.md"))

    def test_a_real_directory_is_never_adopted_over_a_link(self):
        """The half of the old guard that stays. Whatever an orphaned `.switchboard`
        holds — notes, briefs — replacing it with a symlink would discard it silently."""
        main, wt = self._repo_with_worktree()
        (wt / ".switchboard").mkdir()
        (wt / ".switchboard" / "notes").mkdir()

        self.assertEqual(Broker(self.db, self.h, repo=wt).link_config(), ["CLAUDE.md"])
        self.assertFalse((wt / ".switchboard").is_symlink())
        self.assertTrue((wt / ".switchboard" / "notes").is_dir())

    # -- init ------------------------------------------------------------

    # -- protocol sync ---------------------------------------------------


class WorkspacePlacementTest(unittest.TestCase):
    """Which herdr workspace a child's tab is created in.

    There are five possible answers and they disagree in practice. Resolving a workspace
    NAME goes via its checkout path, and one checkout can be open in several herdr
    workspaces at once — so the name lookup is one-to-many with nothing to validate the
    answer. Observed: `main`, living in w7 over the main checkout, delegated a child and
    the child landed in w1, the OTHER workspace over that same checkout.

    Every tier here except the last is a statement of fact about where the parent IS.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        self.db = store.connect(path=self.repo / "state.db")
        self.h = FakeHerdrAPI()
        self.b = Broker(self.db, self.h, repo=self.repo)
        self.derived: list = []                  # every name the path derivation was asked
        self.b._workspace_id = self._derive

    def tearDown(self):
        self.db.close(); self.tmp.cleanup()

    def _derive(self, name):
        self.derived.append(name)
        return "w-derived"

    def _parent(self, **kw):
        # With a worktree of its own (`branch`), so the fork rule leaves the child in the
        # parent's space and placement — this class's whole subject — is what decides
        # where it lands. A parent without one forks, and a fork that cannot happen now
        # refuses the spawn outright (`ForkFailed`), which is `test_workspace`'s subject.
        kw.setdefault("branch", "main")
        store.create_agent(self.db, name="parent", role="lead", workspace="main",
                           cwd=str(self.repo), pane_id="p-parent", **kw)

    def _live(self, wsid):
        """What `agent list` says about the parent's pane right now."""
        self.h.get_agent = lambda n: Agent(name=n, pane_id="p-parent", workspace_id=wsid)

    def _spawn(self, *, env="w-env", **kw):
        with mock.patch.dict(os.environ, {}, clear=False):
            if env:
                os.environ["HERDR_WORKSPACE_ID"] = env
            else:
                os.environ.pop("HERDR_WORKSPACE_ID", None)
            kw.setdefault("role", "worker")
            name = self.b.delegate("t", topic="t", me="parent", **kw)
        return self.h.tabs[-1], name

    # -- the order -------------------------------------------------------

    def test_explicit_argument_wins(self):
        self._parent(workspace_id="w-store")
        self._live("w-live")
        self.assertEqual(self._spawn(workspace_id="w-arg")[0], "w-arg")
        self.assertEqual(self.derived, [])

    def test_the_parents_recorded_id_beats_everything_below_it(self):
        self._parent(workspace_id="w-store")
        self._live("w-live")
        self.assertEqual(self._spawn()[0], "w-store")
        self.assertEqual(self.derived, [])

    def test_the_live_pane_answers_when_nothing_was_recorded(self):
        self._parent()                            # pre-existing row, workspace_id NULL
        self._live("w-live")
        self.assertEqual(self._spawn()[0], "w-live")
        self.assertEqual(self.derived, [])

    def test_the_injected_env_answers_when_herdr_has_forgotten_the_agent(self):
        self._parent()
        self.h.get_agent = lambda n: None         # herdr loses name bindings; it happens
        self.assertEqual(self._spawn()[0], "w-env")
        self.assertEqual(self.derived, [])

    def test_the_path_derivation_is_the_last_resort(self):
        self._parent()
        self.h.get_agent = lambda n: None
        self.assertEqual(self._spawn(env=None)[0], "w-derived")
        self.assertEqual(self.derived, ["main"])  # only now is the name resolved

    def test_a_herdr_adapter_without_get_agent_still_spawns(self):
        """The adapter is replaceable by design; a missing method must not cost a spawn."""
        self._parent()
        self.assertEqual(self._spawn()[0], "w-env")

    # -- the bug ---------------------------------------------------------

    def test_a_child_lands_where_its_parent_is_not_where_the_name_resolves(self):
        """The regression. `main` is in wA; the name 'main' resolves to wB."""
        self._parent(workspace_id="wA")
        self.b._workspace_id = lambda name: "wB"
        tab, _ = self._spawn(env="wB")
        self.assertEqual(tab, "wA")

    # -- persistence -----------------------------------------------------

    def test_the_resolved_id_is_recorded_not_re_derived(self):
        """The right answer used to be computed once and thrown away, forcing every later
        spawn to guess again."""
        self._parent(workspace_id="wA")
        _, child = self._spawn()
        self.assertEqual(store.get_agent(self.db, child)["workspace_id"], "wA")

    def test_a_grandchild_inherits_it_through_the_store(self):
        self._parent(workspace_id="wA")
        _, child = self._spawn(role="lead")
        self.derived.clear()
        self.b.delegate("t", topic="t", role="worker", me=child)
        self.assertEqual(self.h.tabs[-1], "wA")
        self.assertEqual(self.derived, [])

    def test_restore_brings_an_agent_back_to_its_recorded_workspace(self):
        """Same ambiguity, same answer: the name lookup would put it somewhere else."""
        self._parent(workspace_id="wA", session_id="sess-parent")
        self.b._workspace_id = lambda name: "wB"
        self.b.restore("parent")
        self.assertEqual(self.h.tabs[-1], "wA")

    # -- ids do not survive a herdr restart -------------------------------

    def _workspace_gone(self):
        """herdr's answer for a recorded id whose workspace no longer exists."""
        real = self.h.create_tab

        def create_tab(*, workspace=None, **kw):
            if workspace == "wA":
                raise HerdrError("workspace_not_found", f"workspace {workspace} not found")
            return real(workspace=workspace, **kw)

        self.h.create_tab = create_tab

    def test_a_vanished_workspace_costs_the_placement_not_the_spawn(self):
        """Ids are per herdr RUN. After a restart the store still names wG, and
        `tab create --workspace wG` fails — which used to kill `sb start` entirely."""
        self._parent(workspace_id="wA")
        self._workspace_gone()
        tab, child = self._spawn()
        self.assertIsNone(tab)                                  # a plain tab, wherever
        self.assertIsNotNone(store.get_agent(self.db, child))   # but it did spawn

    def test_a_dead_id_is_forgotten_by_every_row_holding_it(self):
        """One failed call, not one per spawn forever after."""
        self._parent(workspace_id="wA")
        store.create_agent(self.db, name="sibling", role="worker", workspace="main",
                           cwd=str(self.repo), pane_id="p-sib", workspace_id="wA")
        self._workspace_gone()
        self._spawn()
        self.assertIsNone(store.get_agent(self.db, "parent")["workspace_id"])
        self.assertIsNone(store.get_agent(self.db, "sibling")["workspace_id"])

    def test_any_other_herdr_failure_still_raises(self):
        """Only a missing workspace is survivable; a dead herdr is not something to
        paper over with a tab that will not be created either."""
        self._parent(workspace_id="wA")

        def create_tab(*, workspace=None, **kw):
            raise HerdrError("connection_refused", "no herdr")

        self.h.create_tab = create_tab
        with self.assertRaises(HerdrError):
            self._spawn()

    def test_restore_survives_a_vanished_workspace_too(self):
        """The path `sb start` actually took: restore a top-level orchestrator whose
        recorded workspace died with the previous herdr.

        It still costs the placement rather than the restore — and the placement is no
        longer simply lost: see the test below, which is why the tab here is the
        name-resolved one and not None.
        """
        self._parent(workspace_id="wA", session_id="sess-parent")
        self._workspace_gone()
        self.b.restore("parent")
        self.assertEqual(store.get_agent(self.db, "parent")["state"], "working")

    def test_restore_after_a_dead_workspace_id_lands_back_in_the_named_space(self):
        """The gap this closes. herdr hands ids out per RUN, so after a restart every
        recorded `workspace_id` 404s — and restore used to fall all the way through to a
        bare tab wherever herdr had focus, even though the space's NAME was on the row the
        whole time. "Restored into the space it came from" was not true of any agent
        restored after a restart.
        """
        self._parent(workspace_id="wA", session_id="sess-parent")
        self._workspace_gone()                 # wA is dead; the name still resolves
        self.b.restore("parent")
        self.assertEqual(self.h.tabs[-1], "w-derived")
        self.assertEqual(self.derived, ["main"])   # resolved by NAME, once

    def test_a_restore_that_re_resolves_leaves_no_empty_pane_behind(self):
        """The first attempt opens a bare tab before herdr disowns the id. It is ours, so
        it is closed rather than left as one empty shell per dead workspace."""
        self._parent(workspace_id="wA", session_id="sess-parent")
        self._workspace_gone()
        self.b.restore("parent")
        self.assertEqual(len(self.h.closed), 1)

    def test_a_space_that_is_genuinely_gone_still_degrades_to_a_bare_tab(self):
        """Re-resolving is a second guess, not a new condition of the restore: a name that
        resolves to nothing keeps today's behaviour rather than refusing."""
        self._parent(workspace_id="wA", session_id="sess-parent")
        self._workspace_gone()
        self.b._workspace_id = lambda name: ""
        self.b.restore("parent")
        self.assertIsNone(self.h.tabs[-1])
        self.assertEqual(store.get_agent(self.db, "parent")["state"], "working")

    # -- and the spawn that detected it does not re-plant it ---------------
    #
    # The clear above is store-wide, and both spawn paths used to write the id they were
    # holding BEFORE the call straight back onto the new row. So the one spawn that proved
    # the id dead was also the one that resurrected it, and every child inherited it from
    # there via tier 1 — the poisoning `restore` never had, because it rewrites the pane
    # and not the workspace.

    def test_the_spawn_that_purges_a_dead_id_does_not_record_it(self):
        self._parent(workspace_id="wA")
        self._workspace_gone()
        _, child = self._spawn(env=None)
        self.assertIsNone(store.get_agent(self.db, child)["workspace_id"])

    def test_the_dead_id_is_dropped_from_this_processs_cache_too(self):
        """The store is cleared but `_ws_ids` was not, so a second lookup of the same name
        within one invocation handed the dead id straight back out."""
        self.b._workspace_id = Broker._workspace_id.__get__(self.b)   # the real one
        self.b._ws_ids["main"] = "wA"
        self._parent(workspace_id="wA")
        self._workspace_gone()
        self._spawn(env=None)
        self.assertNotIn("main", self.b._ws_ids)

    # -- a guess is not a fact --------------------------------------------

    def test_a_name_derived_guess_places_the_tab_but_is_never_recorded(self):
        """Tier 4 asks herdr which workspace holds a checkout — a one-to-many lookup with
        nothing to validate the answer. Written down, it becomes indistinguishable from
        the three tiers above it, and every later child inherits it as fact."""
        self._parent()
        self.h.get_agent = lambda n: None
        tab, child = self._spawn(env=None)
        self.assertEqual(tab, "w-derived")                        # still aims the tab
        self.assertIsNone(store.get_agent(self.db, child)["workspace_id"])

class SbPinTest(unittest.TestCase):
    """A spawned agent must run the `sb` in its OWN checkout.

    `sb` on PATH is one symlink per machine into the main checkout, and `bin/sb` decides
    what to import from its own real path — so before this, every agent in every worktree
    ran the main checkout's code whatever branch it had out. A whole phase of merged fixes
    was acceptance-tested against a build that did not contain them, and nothing said so,
    because the wrong build still answers every command.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name) / "checkout"
        self.repo.mkdir()
        # Resolved, because that is what the pin names: `worktree_root` asks git, which
        # answers with the real path (`/private/var/...` on macOS, not `/var/...`).
        self.repo = self.repo.resolve()
        for argv in (["init", "-q"], ["config", "user.email", "t@t"],
                     ["config", "user.name", "t"]):
            subprocess.run(["git", *argv], cwd=self.repo, check=True,
                           capture_output=True)
        self.bin = self.repo / "bin"
        self.bin.mkdir()
        sb = self.bin / "sb"
        sb.write_text("#!/bin/sh\n")
        sb.chmod(0o755)
        self.db = store.connect(path=self.repo / "state.db")
        self.h = PinningHerdr()
        self.b = Broker(self.db, self.h, repo=self.repo)

    def tearDown(self):
        self.db.close(); self.tmp.cleanup()

    def _spawn(self, **kw):
        # The board pane is opened with the same `pane run` the pin uses, and it opens
        # for every spawn now, so this class reads the FIRST of those calls — the pin,
        # which happens before the agent is started at all.
        return self.b.delegate("t", topic="t", role="worker", me=HUMAN, cwd=str(self.repo),
                               workspace="ws", **kw)

    # -- the pin ---------------------------------------------------------

    def test_the_pane_gets_its_own_checkouts_bin_at_the_front_of_path(self):
        self._spawn()
        pane, text = self.h.pane_prompts[0]
        self.assertIn(f'export PATH={self.bin}:"$PATH"', text)

    def test_it_is_pinned_before_the_agent_starts(self):
        """`agent start` runs the provider CLI in that same shell, so the export has to be
        in it already — afterwards is a shell the agent never sees."""
        self._spawn()
        self.assertEqual(self.h.order[:2], ["pin", "start"])

    def test_the_pin_is_confirmed_not_assumed(self):
        """`pane run` is accepted whether or not a shell was there to take it, and the
        failure it hides is exactly the silent wrong-build one."""
        self._spawn()
        pane, marker, _ = self.h.waits[0]
        self.assertEqual(marker, f"sb={self.bin}/sb")

    def test_the_marker_cannot_be_matched_off_the_echoed_command(self):
        """The typed line is echoed into the same pane, so a marker that appears in it
        would confirm itself. It names the resolved binary; the command does not."""
        self._spawn()
        _, text = self.h.pane_prompts[0]
        self.assertNotIn(f"sb={self.bin}/sb", text)

    # -- refusing --------------------------------------------------------

    def test_a_pane_that_never_confirms_costs_the_spawn(self):
        """Starting anyway is what the whole fix exists to stop: the agent comes up, works
        perfectly, and is running somebody else's code."""
        self.h.confirms = False
        with self.assertRaises(SbUnpinned):
            self._spawn()
        self.assertEqual(self.h.started, [])

    def test_a_refusal_leaves_no_row_and_no_held_name(self):
        """Pinned before the claim, so a refusal costs nothing a later attempt has to
        step over — and the wait stays outside the window SPAWN_GRACE covers."""
        self.h.confirms = False
        with self.assertRaises(SbUnpinned):
            self._spawn()
        self.assertIsNone(store.get_agent(self.db, "worker-1"))

    def test_it_is_retried_before_it_is_refused(self):
        """The one failure worth retrying is a shell that had not reached its prompt."""
        self.h.confirms_after = 1
        with mock.patch("switchboard.broker.time.sleep"):
            name = self._spawn()
        self.assertEqual(len(self.h.waits), 2)
        self.assertEqual(self.h.started[0]["name"], name)

    # -- leaving everything else alone -----------------------------------

    def test_a_checkout_without_its_own_sb_is_left_on_the_installed_build(self):
        """An agent sent into some other project has only one `sb` it could mean, and
        touching PATH there would be a claim about a repo we know nothing about.

        The pane is still made to answer first — that half is not about `sb` at all (see
        the next test) — but nothing is exported into it."""
        (self.bin / "sb").unlink()
        self._spawn()
        _, text = self.h.pane_prompts[0]
        self.assertNotIn("PATH", text)

    def test_a_pane_in_any_other_repo_still_has_to_answer_before_the_spawn(self):
        """The 12KB command line `agent start` types is only safe once the shell is
        reading in raw mode; before that the tty keeps 1024 bytes and drops the rest,
        which cuts the system prompt mid-quote and leaves the shell in a parse error.
        So a pane that will not answer costs the spawn here too, exactly as an unpinnable
        one does — and the marker cannot be satisfied by the echo of the command."""
        (self.bin / "sb").unlink()
        self.h.confirms = False
        with self.assertRaises(PaneNotReady):
            self._spawn()
        self.assertEqual(self.h.started, [])
        _, typed = self.h.pane_prompts[0]
        _, marker, _ = self.h.waits[0]
        self.assertNotIn(marker, typed)

    def test_a_path_with_a_space_survives(self):
        space = (Path(self.tmp.name) / "two words")
        (space / "bin").mkdir(parents=True)
        space = space.resolve()
        subprocess.run(["git", "init", "-q"], cwd=space, check=True, capture_output=True)
        (space / "bin" / "sb").write_text("#!/bin/sh\n")
        (space / "bin" / "sb").chmod(0o755)
        self.b.delegate("t", topic="t", role="worker", me=HUMAN,
                        cwd=str(space), workspace="ws")
        _, text = self.h.pane_prompts[0]
        self.assertIn(shlex.quote(str(space / "bin")), text)

    # -- restore ---------------------------------------------------------

    def test_a_restored_agent_is_pinned_too(self):
        """It comes back into the same checkout, so it would otherwise come back on the
        installed build — a restore is a spawn for every purpose this cares about."""
        store.create_agent(self.db, name="w", role="worker", cwd=str(self.repo),
                           session_id="sess-w", pane_id="old")
        store.set_state(self.db, "w", "done")
        self.b.restore("w")
        self.assertEqual(self.h.order, ["pin", "start"])

    def test_a_restore_that_cannot_be_pinned_closes_its_own_tab(self):
        store.create_agent(self.db, name="w", role="worker", cwd=str(self.repo),
                           session_id="sess-w", pane_id="old")
        store.set_state(self.db, "w", "done")
        self.h.confirms = False
        with self.assertRaises(SbUnpinned):
            self.b.restore("w")
        self.assertEqual(len(self.h.closed), 1)          # no empty shell left behind


class ForkBaseTest(unittest.TestCase):
    """What a delegated child is forked FROM.

    It used to be `origin/main`, always, whatever branch the parent was working on — so
    an orchestrator on a branch spawned children that had never seen that branch. The
    consequence was not cosmetic: no branch could be acceptance-tested by the agents its
    own orchestrator spawned, because every one of them ran the code from main.

    A real git repo, because the answer is read out of the checkout: a fake would only
    prove that whatever `_here` returns is passed along.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = (Path(self.tmp.name) / "checkout")
        self.repo.mkdir()
        self.repo = self.repo.resolve()
        self._git("init", "-q", "-b", "main")
        self._git("config", "user.email", "t@t")
        self._git("config", "user.name", "t")
        (self.repo / "f.txt").write_text("one\n")
        self._git("add", "f.txt")
        self._git("commit", "-qm", "one")
        # A real `origin`, so the `main` case exercises the fetch rather than
        # `_fork_base`'s no-remote fallback. Bare and local: no network, still a remote.
        origin = Path(self.tmp.name) / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)],
                       check=True, capture_output=True)
        self._git("remote", "add", "origin", str(origin))
        self._git("push", "-q", "origin", "main")
        self.db = store.connect(path=self.repo / "state.db")
        self.h = FakeHerdrAPI()
        self.b = Broker(self.db, self.h, repo=self.repo)

    def tearDown(self):
        self.db.close(); self.tmp.cleanup()

    def _git(self, *argv):
        subprocess.run(["git", *argv], cwd=self.repo, check=True, capture_output=True)

    def _fork(self):
        """Delegate as a parent with no worktree — the one case that forks."""
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            name = self.b.delegate("t", topic="t", role="worker", me="orch")
        return name, err.getvalue()

    def test_a_child_forks_from_the_branch_its_parent_is_working_on(self):
        """The whole point: work in flight is testable by the fleet doing it."""
        self._git("checkout", "-q", "-b", "fix-thing")
        self._fork()
        self.assertEqual(self.h.bases[-1][1], "fix-thing")

    def test_a_parent_on_main_still_forks_from_origin_main(self):
        """A top orchestrator starting fresh work is a checkout standing on `main`, and
        inheriting `main` means the REMOTE one, fetched — not however stale this
        checkout's local copy is. DESIGN-TRUTH: a workspace forks from `origin/main` by
        default, and that is this case."""
        self._fork()
        self.assertEqual(self.h.bases[-1][1], "origin/main")

    def test_a_detached_head_has_no_branch_to_inherit(self):
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.repo,
                              capture_output=True, text=True).stdout.strip()
        self._git("checkout", "-q", head)
        self._fork()
        self.assertEqual(self.h.bases[-1][1], "origin/main")

    def test_a_branch_with_a_slash_in_it_is_not_read_as_a_remote(self):
        """`fix/thing` is one branch, not `thing` in a remote called `fix`. Splitting on
        the slash forked from the wrong ref — or from nothing — and said nothing."""
        self._git("checkout", "-q", "-b", "fix/thing")
        self._fork()
        self.assertEqual(self.h.bases[-1][1], "fix/thing")

    def test_uncommitted_work_does_not_travel_and_the_parent_is_told(self):
        """Inheriting a branch is not inheriting a working tree: a fork starts at a
        commit. The spawn still happens — a dirty checkout is the normal state of one —
        but a parent that believes its child can see those edits is a parent debugging
        the wrong thing."""
        self._git("checkout", "-q", "-b", "fix-thing")
        (self.repo / "f.txt").write_text("two\n")
        name, err = self._fork()
        self.assertIn("did NOT go with it", err)
        self.assertIsNotNone(store.get_agent(self.db, name))       # spawned anyway
        row = self.db.execute(
            "SELECT payload FROM events WHERE kind='fork' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(json.loads(row["payload"])["dirty"], 1)

    def test_a_clean_checkout_says_nothing_about_uncommitted_work(self):
        self._git("checkout", "-q", "-b", "fix-thing")
        _, err = self._fork()
        self.assertIn("forked from 'fix-thing'", err)     # the inheritance is still said
        self.assertNotIn("did NOT go with it", err)

    def test_forking_from_main_is_quiet(self):
        """Nothing changed for it, so there is nothing to report — and a note on every
        spawn is a note nobody reads."""
        (self.repo / "f.txt").write_text("two\n")            # dirty, and still quiet
        _, err = self._fork()
        self.assertEqual(err, "")

    def test_nothing_overrides_the_inherited_base_any_more(self):
        """`--base` went with `sb workspace new`. What an agent's fork starts from is the
        caller's own branch, or `origin/main` when that branch IS main."""
        from switchboard.cli import build_parser
        with self.assertRaises(SystemExit):
            build_parser().parse_args(["delegate", "t", "--base", "x"])
        self._git("checkout", "-q", "-b", "fix-thing")
        self._git("branch", "release")
        self._fork()
        self.assertEqual(self.h.bases[-1][1], "fix-thing")


class PinningHerdr(FakeHerdrAPI):
    """A herdr that can be asked what a pane printed, and records the order it was used
    in — which is the half of the pin that matters."""

    def __init__(self):
        super().__init__()
        self.waits: list[tuple] = []
        self.order: list[str] = []
        self.confirms = True
        self.confirms_after = 0        # misses this many times first

    def prompt_pane(self, pane, text):
        self.order.append("pin")
        super().prompt_pane(pane, text)

    def wait_output(self, pane_id, match, *, timeout_ms):
        self.waits.append((pane_id, match, timeout_ms))
        if not self.confirms:
            return False
        return len(self.waits) > self.confirms_after

    def start_agent(self, *a, **kw):
        self.order.append("start")
        return super().start_agent(*a, **kw)


class RestoreSweepTest(unittest.TestCase):
    """`sb restore --sweep` — one command for the minutes after a herdr restart.

    A restart takes out whatever panes existed at that moment, across every tree the human
    had running, and leaves the rows behind. What the sweep has to get right is the scope
    (whose agents it may touch), the selection (which rows count as "just went down"), the
    order (parents first), and the report (nothing dropped in silence).
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        self.db = store.connect(path=self.repo / "state.db")
        self.h = FakeHerdrAPI()
        self.b = Broker(self.db, self.h, repo=self.repo)

    def tearDown(self):
        self.db.close(); self.tmp.cleanup()

    def _agent(self, name, *, parent=None, is_top=False, session=True, branch="main"):
        store.create_agent(self.db, name=name, role="lead" if is_top else "worker",
                           parent=parent, workspace="main", cwd=str(self.repo),
                           branch=branch, pane_id=f"p-{name}", is_top=is_top,
                           session_id=f"sess-{name}" if session else None)

    def _crashed(self, *names):
        """What `status._record_gone` leaves behind once the absence is confirmed."""
        for n in names:
            store.set_state(self.db, n, status.GONE_STATE)

    def _fresh_broker(self) -> Broker:
        """A second `sb` invocation. Each one is its own short-lived process, and the
        herdr probe is cached per process on purpose — so a second sweep is a second
        Broker, not a second call on this one."""
        return Broker(self.db, self.h, repo=self.repo)

    def test_restore_sweep_run_by_the_human_crosses_every_tree(self):
        """The incident's own shape: a crash cohort spans whatever trees existed, because
        a herdr restart does not respect tree boundaries. Parents come back before their
        children, so a restored child's mail has a live pane to land in — and the row
        nothing can restore is NAMED rather than left out of the list."""
        self._agent("alpha", is_top=True)
        self._agent("alpha-kid", parent="alpha")
        self._agent("bravo", is_top=True)
        self._agent("no-session", parent="bravo", session=False, branch="feature-x")
        self._crashed("alpha", "alpha-kid", "bravo", "no-session")

        r = self.b.restore_sweep(me=HUMAN)

        self.assertEqual(sorted(r), ["alpha", "alpha-kid", "bravo"])
        order = [s["name"] for s in self.h.started]
        self.assertLess(order.index("alpha"), order.index("alpha-kid"))
        self.assertEqual([n for n, _ in r.unrestorable], ["no-session"])
        self.assertIn("feature-x", r.unrestorable[0][1])

    def test_restore_sweep_run_by_an_agent_only_reaches_its_own_tree(self):
        """Deliberately under-scoped, and neither of the two ways it could regress: not a
        silent skip of the other tree, and not a `require_same_tree` exception that kills
        the whole sweep on the first foreign row."""
        self._agent("alpha", is_top=True)
        self._agent("alpha-kid", parent="alpha")
        self._agent("bravo", is_top=True)
        self._crashed("alpha-kid", "bravo")

        r = self.b.restore_sweep(me="alpha")

        self.assertEqual(list(r), ["alpha-kid"])
        self.assertEqual(r.failed, [])
        self.assertEqual(store.get_agent(self.db, "bravo")["state"], status.GONE_STATE)
        self.assertNotIn("bravo", [s["name"] for s in self.h.started])

    def test_restore_sweep_is_a_noop_on_a_second_run(self):
        """Twice is once, and it is once at the SELECTION, not only at the spawn: a
        restored row is `working` with no `ended_at` and no `absent_since`, so the second
        pass does not find it at all. Nothing is spawned a second time."""
        self._agent("alpha", is_top=True)
        self._agent("alpha-kid", parent="alpha")
        self._crashed("alpha", "alpha-kid")
        first = self.b.restore_sweep(me=HUMAN)
        self.assertEqual(sorted(first), ["alpha", "alpha-kid"])
        # herdr lists what it has started.
        self.h.states_by_name = {"alpha": "idle", "alpha-kid": "idle"}

        again = self._fresh_broker().restore_sweep(me=HUMAN)

        self.assertEqual(list(again), [])
        self.assertEqual(again.considered, 0)
        self.assertEqual(len(self.h.started), 2)          # nothing spawned twice

    def test_a_row_herdr_still_has_a_pane_for_is_skipped_not_spawned_twice(self):
        """The other half of idempotency, and the one that survives a rewritten row: a
        `failed` state is `status._record_gone`'s INFERENCE from one `agent list`, and
        that call can be taken against a herdr that hiccupped. If the pane is really still
        there, the sweep says so and leaves it alone — resuming a live agent's session in
        a second pane is the one outcome here that no command undoes."""
        self._agent("alpha", is_top=True)
        self._crashed("alpha")
        self.h.states_by_name = {"alpha": "idle"}         # herdr disagrees with the row

        r = self.b.restore_sweep(me=HUMAN)

        self.assertEqual(list(r), [])
        self.assertEqual(r.skipped, [("alpha", "already running")])
        self.assertEqual(self.h.started, [])

    def test_a_herdr_that_cannot_be_asked_refuses_the_whole_sweep(self):
        """"We cannot tell" is never reported as "nothing to restore" — that reads as
        reassurance in the one moment it is false."""
        self._agent("alpha", is_top=True)
        self._crashed("alpha")
        self.h.list_error = HerdrError("connection_refused", "no herdr")

        with self.assertRaises(ValueError) as e:
            self.b.restore_sweep(me=HUMAN)
        self.assertIn("herdr cannot be reached", str(e.exception))
        self.assertEqual(self.h.started, [])

    def test_the_cohort_has_no_recency_window_an_old_crash_restores_like_a_fresh_one(self):
        """migration_sb_v2.md §9: "Restore operates from durable Task/Agent state, not
        heuristics such as how recently an agent was used: an agent belonging to an open
        Task is eligible however old it is."

        This REPLACES the ten-minute `SWEEP_RECENT` window, which silently dropped exactly
        the long-lived session a person most wants back — the improvement §9 names ("making
        restoration complete and deterministic for all agents of active Tasks, including
        older long-lived sessions"). A row still inside its absence debounce counts too;
        which half a row is in depends only on when the collector last ticked, and neither
        half is now bounded by a clock."""
        self._agent("ancient", is_top=True)
        self._agent("mid-debounce", is_top=True)
        self._crashed("ancient")
        self.db.execute("UPDATE agents SET ended_at=?, created_at=? WHERE name=?",
                        (store.now() - 30 * 86400, store.now() - 30 * 86400, "ancient"))
        self.db.execute("UPDATE agents SET absent_since=? WHERE name=?",
                        (store.now(), "mid-debounce"))
        self.db.commit()

        r = self.b.restore_sweep(me=HUMAN, dry_run=True)

        self.assertEqual(sorted(r), ["ancient", "mid-debounce"])

    # --- The automatic half only: a confirmed death is not yet a restart -----------------

    def test_the_automatic_sweep_keeps_the_recency_window_the_typed_one_dropped(self):
        """The one place a window still applies, and the reason it does. §9 removes recency
        from RESTORE; the collector's unattended sweep is the narrower thing §9 separately
        calls "explicit environment recovery after a crash or restart", and the cluster test
        is a test ON the cohort rather than a filter OF it — two old deaths that happened to
        fall together would otherwise read as a restart and take every ancient row up with
        them. So `auto` sees a recent cohort only; the same rows are still a typed sweep's
        to bring back."""
        self._agent("ancient-a", is_top=True)
        self._agent("ancient-b", is_top=True)
        self._crashed("ancient-a", "ancient-b")
        old = store.now() - broker_mod.AUTO_RESTORE_RECENT - 600
        self.db.execute("UPDATE agents SET ended_at=?, created_at=?", (old, old))
        self.db.commit()

        self.assertEqual(list(self.b.restore_sweep(me=HUMAN, auto=True)), [])
        self.assertEqual(self.h.started, [])
        self.assertEqual(sorted(self._fresh_broker().restore_sweep(me=HUMAN)),
                         ["ancient-a", "ancient-b"])

    def test_the_automatic_sweep_declines_a_lone_death(self):
        """The whole point of narrowing the trigger: a pane closed by hand, a single kill,
        or one dropped binding is one confirmed death and looks exactly like a restart
        casualty to the cohort query. The automatic sweep restores NOTHING unless the
        cohort is restart-shaped, and says so in the log rather than in silence."""
        self._agent("solo", is_top=True)
        self._crashed("solo")

        r = self.b.restore_sweep(me=HUMAN, auto=True)

        self.assertEqual(list(r), [])
        self.assertEqual(self.h.started, [])
        self.assertEqual(store.get_agent(self.db, "solo")["state"], status.GONE_STATE)
        ev = next(json.loads(e["payload"]) for e in store.recent_events(self.db, limit=50)
                  if e["kind"] == "restore_sweep")
        self.assertEqual(ev["declined"], "not a fleet-wide restart")
        self.assertEqual(ev["cohort"], ["solo"])

    def test_a_human_sweep_still_restores_a_lone_death(self):
        """`auto` is the whole gate. A person typing `sb restore --sweep` is trusted to
        mean it, so the same lone death the automatic half declines still comes back."""
        self._agent("solo", is_top=True)
        self._crashed("solo")

        r = self.b.restore_sweep(me=HUMAN)

        self.assertEqual(list(r), ["solo"])
        self.assertIn("solo", [s["name"] for s in self.h.started])

    # --- The whole-machine crash: the collector died before it marked anything ------------

    def test_a_typed_sweep_restores_a_live_row_herdr_no_longer_lists(self):
        """The incident's real shape: a whole-machine crash kills the collector too, so the
        agents alive at the crash never get `absent_since` or a `failed` state — they sit
        `working`. Both collector-written halves of the cohort are empty, and the fleet is
        still dead. A human's typed sweep reads herdr directly: a REAPABLE row herdr no
        longer lists is a crash casualty, brought back parents first."""
        self._agent("sbmain", is_top=True)
        self._agent("worker", parent="sbmain")
        # No _crashed(): nothing marked them. herdr lists nobody (states_by_name empty).

        r = self.b.restore_sweep(me=HUMAN)

        self.assertEqual(sorted(r), ["sbmain", "worker"])
        started = [s["name"] for s in self.h.started]
        self.assertLess(started.index("sbmain"), started.index("worker"))

    def test_the_automatic_sweep_does_not_act_on_the_live_reading(self):
        """`auto` must keep the confirmed-death debounce: a single herdr reading that came
        back short is exactly what it must never resume on. The same unmarked `working`
        rows the human's typed sweep brings back are invisible to the automatic half — it
        has no confirmed death to act on, so it restores nothing and leaves the rows be."""
        self._agent("sbmain", is_top=True)
        self._agent("worker", parent="sbmain")

        r = self.b.restore_sweep(me=HUMAN, auto=True)

        self.assertEqual(list(r), [])
        self.assertEqual(self.h.started, [])
        self.assertEqual(store.get_agent(self.db, "sbmain")["state"], "working")

    def test_a_typed_sweep_leaves_a_live_row_herdr_still_lists_alone(self):
        """The survivor, and the one outcome no command undoes: an agent herdr still has a
        pane for is alive. The new live reading is the guard — a `working` row present in
        herdr's list is excluded from the cohort, never resumed into a second pane."""
        self._agent("alive", is_top=True)
        self._agent("dead", is_top=True)
        self.h.states_by_name = {"alive": "idle"}      # herdr lists 'alive', not 'dead'

        r = self.b.restore_sweep(me=HUMAN)

        self.assertEqual(list(r), ["dead"])
        self.assertNotIn("alive", [s["name"] for s in self.h.started])

    def test_the_automatic_sweep_restores_a_simultaneous_cohort(self):
        """Several agents down together inside one window IS a restart, and is the case the
        automatic half exists for — parents first, exactly as a human's sweep."""
        self._agent("alpha", is_top=True)
        self._agent("alpha-kid", parent="alpha")
        self._crashed("alpha", "alpha-kid")           # set_state stamps ended_at ≈ now

        r = self.b.restore_sweep(me=HUMAN, auto=True)

        self.assertEqual(sorted(r), ["alpha", "alpha-kid"])
        order = [s["name"] for s in self.h.started]
        self.assertLess(order.index("alpha"), order.index("alpha-kid"))

    def test_the_automatic_sweep_declines_two_deaths_spread_past_the_window(self):
        """Two unrelated deaths minutes apart inside the same ten-minute `SWEEP_RECENT`
        window are a coincidence, not one event — `_crash_time` places them far enough
        apart that the cluster test rejects them."""
        self._agent("early", is_top=True)
        self._agent("late", is_top=True)
        self._crashed("early", "late")
        self.db.execute("UPDATE agents SET ended_at=? WHERE name=?",
                        (store.now() - broker_mod.RESTART_WINDOW - 30, "early"))
        self.db.commit()

        r = self.b.restore_sweep(me=HUMAN, auto=True)

        self.assertEqual(list(r), [])
        self.assertEqual(self.h.started, [])

    def test_the_automatic_sweep_clusters_mid_debounce_and_confirmed_together(self):
        """The two halves of a real restart cohort ride different clocks — `absent_since`
        for a row still debouncing, `ended_at` (about a grace later) for one confirmed.
        `_crash_time` puts both back on the crash instant, so a fleet caught half-confirmed
        still reads as the one event it was."""
        self._agent("confirmed", is_top=True)
        self._agent("debouncing", is_top=True)
        self._crashed("confirmed")                    # ended_at ≈ now (confirmed just now)
        # The other went absent at the same instant but is not confirmed yet: absent_since
        # is the crash moment, ~a grace BEFORE this confirmation landed.
        self.db.execute("UPDATE agents SET absent_since=? WHERE name=?",
                        (store.now() - status.GONE_CONFIRM_GRACE, "debouncing"))
        self.db.commit()

        r = self.b.restore_sweep(me=HUMAN, auto=True)

        self.assertEqual(sorted(r), ["confirmed", "debouncing"])

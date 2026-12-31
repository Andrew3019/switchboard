"""M1 — the store.

The single source of truth. Every other module is a view over this; modules never call
each other, they meet here (C7).

Four tables, all *operational* state. The only durable data (learnings) lives in JSON
files, so this database is disposable by construction — see `connect()` for what that
buys us.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
import urllib.parse
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence

from . import config

# How long sqlite waits on a busy database, and how long any git call gets before it is
# treated as hung. Many short-lived `sb` processes write to one file, so contention is the
# normal case and waiting is the right response to it. `[timeouts]` in settings.toml.
_DB_TIMEOUT = config.setting("timeouts.database")
_SUBPROCESS_TIMEOUT = config.setting("timeouts.subprocess")

# ---------------------------------------------------------------------------
# Location
# ---------------------------------------------------------------------------

# `.git` is already shared across every worktree of a repo, so a store placed here is
# automatically visible from all workspaces. That is required, not a convenience: the
# top-level orchestrator lives on `main` while its children live in worktrees, and they
# must share a store for parent links to survive.
#
# Resolved by the tool, never by an agent (P0).

SIDE_CHAT_ENV = "SB_SIDE_CHAT"
_STORE_DIRNAME = config.setting("paths.store_dirname")


def repo_root(cwd: Optional[Path] = None) -> Path:
    """The shared `.git` directory for this repo, valid from any worktree."""
    out = subprocess.run(
        ["git", "rev-parse", "--git-common-dir"],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
    )
    if out.returncode != 0:
        raise RuntimeError(f"not inside a git repo: {out.stderr.strip()}")
    # git returns this RELATIVE to the directory it ran in (often just ".git").
    # Path.resolve() would anchor it to the *process* cwd instead, silently handing back
    # a different repo's store — so anchor it explicitly.
    base = Path(cwd) if cwd else Path.cwd()
    common = Path(out.stdout.strip())
    return (common if common.is_absolute() else base / common).resolve()


def worktree_root(cwd: Optional[Path] = None) -> Path:
    """The working tree we are actually standing in.

    Distinct from `repo_root()`: that returns the shared `.git`, so every worktree finds
    the SAME store. This returns THIS worktree. Agents and roles must use this one, or
    work done in a worktree would land in the main checkout.
    """
    out = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=str(cwd) if cwd else None, capture_output=True, text=True,
    )
    if out.returncode != 0:
        raise RuntimeError(f"not inside a git repo: {out.stderr.strip()}")
    return Path(out.stdout.strip()).resolve()


def store_dir(cwd: Optional[Path] = None) -> Path:
    """The shared directory under this repo's `.git` — the store's, and its neighbours'.

    Everything keyed on repo identity lands here: `state.db`, `config.json`, and each
    enabled plugin's state directory. Named once, rather than assembled from
    `_STORE_DIRNAME` at three call sites.
    """
    return repo_root(cwd) / _STORE_DIRNAME


def db_path(cwd: Optional[Path] = None) -> Path:
    return store_dir(cwd) / "state.db"


def config_path(cwd: Optional[Path] = None) -> Path:
    """Local config beside the store — shared by every worktree, never committed.

    Deliberately NOT in the store's `meta` table: the database is disposable by design
    and gets dropped on a schema change, whereas this must survive that.
    """
    return store_dir(cwd) / "config.json"


def read_config(cwd: Optional[Path] = None) -> dict:
    p = config_path(cwd)
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text())
    except json.JSONDecodeError:
        return {}


def write_config(values: dict, cwd: Optional[Path] = None) -> Path:
    p = config_path(cwd)
    p.parent.mkdir(parents=True, exist_ok=True)
    cfg = read_config(cwd)
    cfg.update(values)
    p.write_text(json.dumps(cfg, indent=2) + "\n")
    return p


def switchboard_root(cwd: Optional[Path] = None) -> Optional[Path]:
    """The resolved `.switchboard` tree for `cwd`, or None outside a worktree.

    RESOLVED, always. In a forked worktree that name is a SYMLINK to the primary
    checkout's directory, and both providers' permission systems compare the real path —
    so a write to `.switchboard/briefs/<topic>/brief.md` lands outside the worktree even
    though the path an agent types is inside it. Computed from the worktree TOP rather
    than `cwd`, which may be a subdirectory; in the primary checkout the same computation
    finds the real directory it already is.
    """
    try:
        return (worktree_root(cwd) / ".switchboard").resolve()
    except Exception:                    # noqa: BLE001 — no worktree to grant
        return None


def agent_roots(cwd: Optional[Path] = None) -> list[str]:
    """The directories OUTSIDE its own worktree an agent must be allowed to write to.

    Four, and no more than four. Narrow on purpose, and the test of a root is the
    INJECTED PROTOCOL: each of these is somewhere that text tells every agent to write.
    Both providers gate this and neither gates it the same way, so the LIST lives here
    and each adapter delivers it in its own dialect — `codex.py` as the sandbox's
    `writable_roots`, `hooks.py` as Claude Code's `permissions.additionalDirectories`.
    Every entry below was found by a real agent being denied, not by reading docs.

    * The shared `.git` — the whole of it, not just the `agentflow` store beneath it.
      Two things live there and an agent needs both. The STORE (`<shared .git>/agentflow`)
      holds the database, the prompt files and the hook settings, and an agent in a
      worktree is not standing anywhere near it. And GIT ITSELF: a forked worktree's own
      `.git` is a FILE pointing at `<shared .git>/worktrees/<name>/`, and objects and refs
      are written under `<shared .git>` too — so with only the store writable, `git
      commit` fails with exit 128 on `index.lock`, and so do `git push` and `gh pr
      create`. Codex needs the worktree's own folder named as well, which
      `codex._worktree_git_dir` does. The protocol's closing instruction is *commit your
      work, then `sb done`*; without this the one thing every worker must do is the one
      thing it cannot.
    * The herdr SOCKET's directory. Every `sb` verb that reaches another agent or the
      board goes through the herdr binary, which talks to that socket; a denied write
      there is an agent that can do its work and tell nobody. Read from the environment
      where herdr itself put it, falling back to the documented default.
    * The REAL `.switchboard` tree, resolved — see `switchboard_root`. That is where
      notes and briefs live, and the protocol tells children to write both. Found live
      twice: codex `apply_patch` on a note denied (2026-08-23), and a Claude agent asked
      to write a child's brief met Claude Code's *always allow access to …* dialog and
      stalled on it (2026-09-23).
    * The switchboard USER-STATE root — `~/.local/state/switchboard` by default. Every
      user-scope plugin keeps its data under it, `report-bug` included, and the protocol
      tells every agent to file a bug when switchboard itself breaks. Found live:
      `sb plugin report-bug file` died with `[Errno 1] Operation not permitted`, which is
      an agent that cannot report the very thing stopping it.

    Best-effort per entry: a root that cannot be computed is dropped rather than raising.
    A grant that fails costs the agent one capability; an exception here costs it the
    spawn.
    """
    roots: list[str] = []
    try:
        roots.append(str(repo_root(cwd)))
    except Exception:                    # noqa: BLE001 — not in a repo; the CLI will say so
        pass
    # `codex.herdr_config_dir` by name because that is who needed it first. It is a fact
    # about the herdr binary, not about codex, and both providers now read it; the key
    # keeps its spelling so nobody's override stops working.
    sock = os.environ.get("HERDR_SOCKET_PATH")
    roots.append(str(Path(sock).expanduser().parent if sock
                     else Path(config.setting("codex.herdr_config_dir")).expanduser()))
    root = switchboard_root(cwd)
    if root is not None:
        roots.append(str(root))
    try:
        roots.append(str(Path(config.setting("paths.user_state", repo=cwd))
                         .expanduser().resolve()))
    except Exception:                    # noqa: BLE001 — no config to read is not a spawn
        pass                             # failure; the agent loses report-bug, not its job
    # De-duplicated, order kept: the primary checkout can make two of these the same path,
    # and a repeated root is noise in a file a human sometimes reads.
    return list(dict.fromkeys(roots))


def main_checkout(cwd: Optional[Path] = None) -> Path:
    """Where the true config files live.

    Recorded by `sb init` rather than inferred: `.git`'s parent is only the main checkout
    for an ordinary layout, and is wrong under --separate-git-dir or a relocated .git.
    Falls back to the inference so an un-inited repo still works.
    """
    recorded = read_config(cwd).get("main_checkout")
    if recorded and Path(recorded).exists():
        return Path(recorded)
    return repo_root(cwd).parent


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE agents (
    name          TEXT PRIMARY KEY,   -- how everything addresses an agent (never an opaque id)
    parent        TEXT,               -- NULL = root. Tree, not graph (C1). No edges table.
    role          TEXT NOT NULL,
    tier          TEXT,               -- the TIER NAME a caller pinned this agent to
                                      -- (`sb delegate --model strong`), never a model id
                                      -- and never the resolved flags: the tier table is
                                      -- allowed to change under a stored row, and the tier
                                      -- name is the thing that keeps meaning something
                                      -- when it does. NULL means NO OVERRIDE WAS GIVEN —
                                      -- fall through to the role's own tier, which is what
                                      -- restore did for everyone before this column
                                      -- existed and is therefore also the right reading
                                      -- for rows that predate it. That is why there is no
                                      -- backfill here: NULL is already the truth about
                                      -- those rows, and any value invented for them would
                                      -- be a pin nobody asked for. Read by `restore`,
                                      -- which without it re-resolved the tier from `role`
                                      -- alone and silently dropped the override.
    task          TEXT,
    state         TEXT NOT NULL,      -- working | blocked | done | failed
    session_id    TEXT,               -- the agent's OWN session id; how `sb` knows who is calling
    cwd           TEXT,               -- needed to resolve the on-disk transcript
    workspace     TEXT,               -- the workspace NAME. A label, nothing more: it is
                                      -- not evidence of a checkout, and must never be
                                      -- read as one (see `branch`).
    branch        TEXT,               -- the git branch of the worktree this workspace
                                      -- sits on. NULL means BARE: a place to work with no
                                      -- checkout of its own. This is the fact "does this
                                      -- agent have a worktree?" — asked of the store, not
                                      -- inferred from the name, which is a branch for a
                                      -- worktree space and an agent-ish label for a bare
                                      -- one, with nothing to tell the two apart.
    is_top        INTEGER NOT NULL DEFAULT 0,
                                      -- 1 = created by `sb start`, the ONLY path that makes
                                      -- a top-level agent. This is a STAMP, not an
                                      -- inference: `sb delegate` branches on it (a top's
                                      -- spawn gets a new space and worktree, anyone else's
                                      -- gets a tab in the caller's space), and every fact
                                      -- it could otherwise be read off — `parent IS NULL`,
                                      -- `branch IS NULL` — only correlates with top-ness by
                                      -- accident. `branch IS NULL` in particular is
                                      -- "deliberately bare", which a read-only agent deep in
                                      -- a tree is too; keying the fork rule on that is the
                                      -- bug this column exists to end. Rows that predate it
                                      -- are backfilled once, from `parent IS NULL AND branch
                                      -- IS NULL` (see `_backfill_is_top`).
                                      -- Declared AFTER `branch` deliberately: `_reconcile`
                                      -- ALTERs and backfills columns in the order this
                                      -- schema declares them, and this column's backfill
                                      -- READS `branch`. Ahead of it, a store old enough to
                                      -- lack both would run this fill against a column that
                                      -- does not exist yet.
    workspace_id  TEXT,               -- herdr's id for that workspace. Authoritative:
                                      -- resolving a name to an id is one-to-many, so a
                                      -- child spawned from a re-derived id lands in the
                                      -- wrong workspace. May be NULL for older rows.
    terminal_id   TEXT,               -- STABLE herdr handle
    pane_id       TEXT,               -- NOT stable across pane move; debugging only
    seq           INTEGER NOT NULL DEFAULT 0,  -- our monotonic --seq for herdr writes
    cleanup       TEXT NOT NULL DEFAULT 'close',
                                      -- Legacy. Nothing writes it any more (the `--keep`
                                      -- and `--ephemeral` flags that did are gone), and
                                      -- every row written since takes the default. It is
                                      -- kept, not dropped, so a row that already says
                                      -- 'keep' still reads as one: `Broker.cleanup` holds
                                      -- those back from a sweep exactly as it always did.
    awaiting_task INTEGER NOT NULL DEFAULT 0,   -- 1 = spawned with a placeholder task and
                                      -- given nothing since. Such an agent is idle because
                                      -- nobody has asked it for anything, which is not the
                                      -- same fact as STALLED, so the join in `status` does
                                      -- not compute that flag for it. Cleared by the first
                                      -- message it receives (`put_message`). The default is
                                      -- 0, which is also what rows predating the column
                                      -- read as: an ordinary agent, stalled-eligible.
    wait_mode     TEXT,               -- NULL | background | any | all. An explicit
                                      -- `sb waiting`, distinct from a human block and
                                      -- from the implicit live-child idle excuse.
    wait_cohort   TEXT,               -- JSON snapshot of live direct children for an
                                      -- any/all wait. NULL for a background wait.
    wait_started_at INTEGER,          -- when this wait intent replaced the previous one.
    wait_after_id INTEGER,            -- highest message id already present when the wait
                                      -- was declared; only later mail can satisfy it.
    usage_limit_reset_at INTEGER,     -- Claude's pending five-hour reset, as epoch seconds.
                                      -- NULL unless a StopFailure hook recorded one.
    absent_since  INTEGER,            -- epoch of the FIRST reading that found herdr no
                                      -- longer listing this agent, cleared the moment it
                                      -- is listed again. One absent reading is a hiccup;
                                      -- staying absent is a death, and this is the only
                                      -- place that memory can live between two short-lived
                                      -- `sb` processes (see `status._record_gone`). NULL
                                      -- means "present, as far as anyone has looked",
                                      -- which is also what rows predating the column read
                                      -- as — their absence simply starts being counted the
                                      -- first time a reaping command looks at them.
    turn          TEXT,               -- switchboard's OWN activity signal: 'working' from
                                      -- the moment a turn starts, 'idle' from the moment
                                      -- one ends. Written by the two hooks in `hooks.py`
                                      -- and by nothing else on the happy path, so it is a
                                      -- fact Claude Code's own runtime handed us rather
                                      -- than an inference from what a terminal looks
                                      -- like. It is not `state`, and the overlap in the
                                      -- word `working` is worth being careful about:
                                      -- `state` is the agent's self-report about its TASK
                                      -- ("still open", or the word it finished on), and
                                      -- this is an observation about its TURN. A blocked
                                      -- agent has ended its turn, so it is `blocked` here
                                      -- and 'idle' there, and both are true.
                                      -- NULL means we have never seen an edge for this
                                      -- row — a row predating the column, an agent
                                      -- nobody spawned with our settings file, or one
                                      -- freshly restored. Readers fall back to herdr's
                                      -- reading there and behave exactly as they did
                                      -- before this column existed (`status.collect`,
                                      -- `Broker._busy`).
    turn_doubt_since INTEGER,         -- epoch of the FIRST reading that found the `turn`
                                      -- above saying 'working' with nothing behind it —
                                      -- no event for TURN_STALE_GRACE and herdr reporting
                                      -- no turn in that pane. Cleared the moment either
                                      -- half stops holding. An edge that fails to be
                                      -- written leaves 'working' there for good, and that
                                      -- row is unpingable, unsweepable and holds its mail
                                      -- forever; a doubt that survives TURN_DOUBT_GRACE is
                                      -- what lets `status._forget_turn` drop the edge back
                                      -- to NULL. Same shape and same reason as
                                      -- `absent_since`: two readings minutes apart are two
                                      -- short-lived `sb` processes, and a column is the
                                      -- only thing they share. NULL means "no doubt as far
                                      -- as anyone has looked", which is what rows predating
                                      -- the column read as too.
    seed_capabilities TEXT,           -- the capability set this agent was SEEDED with at
                                      -- spawn, as a space-separated sorted list. Written
                                      -- once, by `seed_capabilities`, and never mutated
                                      -- afterwards: it is the record of what the role
                                      -- said on the day this agent was made, which is a
                                      -- different fact from what the agent holds NOW
                                      -- (that is the `capabilities` table, which grants
                                      -- will add to later). NULL means the row predates
                                      -- the substrate — either an older store or a row
                                      -- written straight to the table by something that
                                      -- does not know about roles — and readers fall back
                                      -- to deriving the set from `role` and `is_top`
                                      -- exactly as the two hardcoded gates did before
                                      -- this column existed. That fallback is what makes
                                      -- adding the substrate a no-op for every row that
                                      -- already exists, so it is load-bearing and not
                                      -- tidiness. "" is NOT NULL: it is an agent seeded
                                      -- with nothing, which is what a worker gets.
    about         TEXT,               -- `--about` on spawn: one line naming the job, the
                                      -- card title on `sb web`. NULL for internal spawns
                                      -- and for rows that predate the column.
    task_id       TEXT,               -- the `tasks` row this agent works in. NULL for a
                                      -- dispatcher, which is in none. `task` above is the
                                      -- brief, a different thing.
    heard_human   INTEGER NOT NULL DEFAULT 0,  -- 1 = the last prompt this agent was
                                      -- given came from Andrew: typed in its pane, sent
                                      -- as `human`, or its first task when he started
                                      -- it. Written by the UserPromptSubmit hook.
    your_turn     TEXT,               -- the start of the reply it ended its turn on, when
                                      -- that turn answered Andrew and left nothing running.
                                      -- NULL = not waiting on him. Set by the Stop hook,
                                      -- cleared by its next prompt.
    wakes         TEXT,               -- JSON list of the prompts this agent's scheduled
                                      -- wakes will send, from its last Stop hook, so the
                                      -- hook does not mistake one for Andrew typing.
    your_turn_dismissed INTEGER NOT NULL DEFAULT 0,  -- 1 = Andrew dismissed that item:
                                      -- still waiting on him, but not listed. Cleared by
                                      -- the next prompt.
    background    TEXT,               -- JSON list of what ran in the background at its last
                                      -- Stop hook. NULL = no Stop hook has said yet.
    context_window INTEGER,           -- tokens its model can hold, from the Stop hook.
    compact_at    INTEGER,            -- tokens it was started to compact at. NULL = it was
                                      -- started without that setting.
    mode          TEXT,               -- 'discussion' or 'hands-free', one of `MODES`. NULL
                                      -- reads as hands-free. Read it with `mode_of`.
    request_id    TEXT,               -- the `sb new` request that started this agent, and
    request_job   INTEGER,            -- which of its jobs. Written with the row, so that a
                                      -- repeated request finds the agent it already made.
    created_at    INTEGER NOT NULL,
    ended_at      INTEGER
);
CREATE INDEX idx_agents_session ON agents(session_id);
CREATE INDEX idx_agents_parent  ON agents(parent);

CREATE TABLE messages (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    from_agent    TEXT NOT NULL,
    to_agent      TEXT NOT NULL,
    kind          TEXT NOT NULL,      -- ask | tell | done | failed (see `put_message`;
                                      -- `failed` is written ABOUT an agent, not by one)
    body          TEXT NOT NULL,
    reply_to      INTEGER REFERENCES messages(id),
    needs_reply   INTEGER NOT NULL DEFAULT 0,  -- 1 = the sender said it is waiting for a
                                      -- reply, so the recipient is told to answer at some
                                      -- point (`sb tell --needs-reply`). It is a claim on
                                      -- the recipient's attention and NOTHING ELSE: no
                                      -- agent ever waits on another agent, so the sender
                                      -- returns immediately either way. Stored rather
                                      -- than glued onto `body` because the body must stay
                                      -- what the sender typed — `sb inspect` and `sb log`
                                      -- show it — and because it has to be queryable by
                                      -- whoever later looks for one still unanswered. 0
                                      -- for rows predating the column, which is what they
                                      -- have always meant: an ordinary tell.
    no_reply      INTEGER NOT NULL DEFAULT 0,  -- 1 = the sender does not expect a reply;
                                      -- the recipient should reply only if something is
                                      -- wrong or blocking (`sb tell --no-reply`). Stored
                                      -- separately so the message body remains exactly
                                      -- what the sender typed and the line survives a
                                      -- deferred or inbox delivery.
    created_at    INTEGER NOT NULL,
    read_at       INTEGER,
    delivered_at  INTEGER,
    undeliverable_at INTEGER          -- epoch at which we gave up on this ever being
                                      -- announced OR read: the recipient's turn ended and
                                      -- its pane is gone, so there is no inbox left to
                                      -- open. NOT a form of read — the body, the sender
                                      -- and the row are all untouched, `sb inspect` still
                                      -- lists it and a restored agent's `sb inbox` still
                                      -- hands it over. What it stops is the CLAIM on a
                                      -- person: mail nobody can deliver stops counting as
                                      -- an open item (`status._unread_counts`), which is
                                      -- the whole of it. NULL for rows predating the
                                      -- column, which is what they have always meant.
);
CREATE INDEX idx_msgs_inbox ON messages(to_agent, read_at);
CREATE INDEX idx_msgs_undelivered ON messages(to_agent, delivered_at);
CREATE INDEX idx_msgs_reply ON messages(reply_to);

-- THE QUESTION (v2 §Questions). An agent that needs an answer it cannot get for itself
-- records one here and ends its turn. Durable, because the whole fault of `sb block` — the
-- verb this replaces — was that "waiting on a person" lived in the agent's `state` column
-- and in the event log, where it could only ever be one thing at a time and could not say
-- WHO was being asked. A Question names its asker and its target, survives the turn that
-- made it, and is what `waiting on human` is derived from (`status._derived_row`).
--
-- NO SECOND CHAT SURFACE. An agent-targeted Question is delivered to that agent as an
-- ordinary message and shows against both rows in the readouts; messaging stays
-- point-to-point (§Questions, "no shared Task chat by default").
CREATE TABLE questions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    asker         TEXT NOT NULL,      -- the agent that asked. Never the human: a person
                                      -- asks an agent by telling it, and has no row here
                                      -- to be woken on.
    target        TEXT NOT NULL,      -- RESOLVED at creation: 'human', or an agent name.
                                      -- `parent` is resolved here and not stored as the
                                      -- literal, because the answer has to reach whoever
                                      -- was being asked on the day it was asked: moving
                                      -- an agent under a new parent must not silently
                                      -- repoint an open question at somebody who never
                                      -- saw it.
    target_literal TEXT,              -- what the asker actually typed ('parent', 'human',
                                      -- a name), kept so the readback can say which of
                                      -- the two it was. Never read as an address.
    body          TEXT NOT NULL,      -- the question, verbatim.
    state         TEXT NOT NULL,      -- open | resolved | withdrawn
    answer        TEXT,               -- the text `sb answer` recorded, if any. NULL on a
                                      -- bare `sb resolve` and on a withdrawal: resolved
                                      -- without an answer is a real outcome, not a gap.
    created_at    INTEGER NOT NULL,
    resolved_at   INTEGER,
    resolved_by   TEXT,               -- who ended it — the answerer, or the asker itself
                                      -- on a withdrawal.
    escalated_at  INTEGER,            -- when `sb escalate` repointed this at the human.
                                      -- NULL is every question nobody escalated, which is
                                      -- what rows predating the column read as too.
    parts         TEXT,               -- JSON: about, context, catch_up, blocked, options, links
                                      -- (`validate.question_parts`), read by `sb web`.
                                      -- NULL when the asker passed none of those flags.
    task_id       TEXT                -- the task the question is about: the asker's own, or
                                      -- the one a dispatcher named with `--task`.
);
CREATE INDEX idx_questions_target ON questions(target, state);
CREATE INDEX idx_questions_asker ON questions(asker, state);

-- THE ONE EVENT LOG (v2 §13). Switchboard keeps mutable current state in the other tables
-- and this single append-only history beside them. Task and Agent history are
-- filtered views of it (`history`), never logs of their own. Transcripts are not copied:
-- an agent's `session_id` and `cwd` are what locate them. Retained indefinitely — `_reset`
-- carries these rows across a rebuild.
CREATE TABLE events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    agent         TEXT,
    kind          TEXT NOT NULL,
    payload       TEXT,               -- JSON
    created_at    INTEGER NOT NULL,
    task_id       TEXT                -- the Task this event is about, if any. NULL for
                                      -- every row predating the column, which is what
                                      -- they always meant: about no Task in particular.
);
CREATE INDEX idx_events_agent ON events(agent, id);
-- The Task history view. Added to an EXISTING table, so `_reconcile` ensures it the same
-- way as the two indexes below.
CREATE INDEX idx_events_task ON events(task_id, id);
-- The board's per-agent aggregates over ALL history. `idx_events_agent` orders a group-by
-- but still fetches every row (its key is `agent` alone), so on a large events table the
-- collector's tick paid three full scans — the block-reason scan (since replaced by the
-- `questions` table) and `_last_summaries` reading
-- 28 MB of payload to find one `blocked`/`done` per agent, `_last_activity` reading every
-- row for a `MAX(created_at)`. Measured at ~8.5 s a tick on a 94 k-row store on a DrvFs
-- mount, which is why the board updated once every ~14 s instead of every 0.5 s.
--   idx_events_kind_agent_id  — seek straight to one `kind`, then MAX(id) per agent, for
--                               `_last_summaries` (kind='done'): a handful of rows instead
--                               of the whole table.
--   idx_events_agent_created  — COVERS `_last_activity`: MAX(created_at) per agent with the
--                               `kind NOT IN (...)` filter satisfied from the index itself,
--                               so no row (and no payload) is fetched at all.
-- Added to an EXISTING table, so `_reconcile` ensures them on a store that predates the
-- declaration — `_deficit` reports missing tables and columns but never a missing index.
CREATE INDEX idx_events_kind_agent_id ON events(kind, agent, id);
CREATE INDEX idx_events_agent_created ON events(agent, created_at, kind);

-- A TASK is something a person asked for. Agents, questions, pull requests and links point
-- at one; whether it is finished is worked out on read (`tasks.load`), never stored.
CREATE TABLE tasks (
    id            TEXT PRIMARY KEY,   -- `t1`, `t2`, ...
    title         TEXT,               -- NULL means untitled
    created_by    TEXT,               -- 'human', a dispatcher, or 'sb' for a tree that was
                                      -- already running when it was given a task
    created_at    INTEGER,
    closed_at     INTEGER,            -- a close somebody asked for; new work clears it
    closed_by     TEXT,
    moved_to      TEXT                -- the task everything in this one was moved into
);

CREATE TABLE task_prs (
    url           TEXT COLLATE NOCASE PRIMARY KEY,  -- one row per pull request, so one task
    task_id       TEXT,               -- NULL on an ignored pull request
    number        INTEGER,
    branch        TEXT,
    title         TEXT,               -- as GitHub last said it
    linked_by     TEXT,
    linked_how    TEXT,               -- command | branch
    linked_at     INTEGER,
    state         TEXT,               -- open | merged | closed
    ended_at      INTEGER,            -- when GitHub says it was merged or closed
    checked_at    INTEGER,            -- when GitHub last answered about it
    ignored       INTEGER DEFAULT 0,
    ours          INTEGER,            -- 1 opened by this GitHub account, 0 by somebody else,
                                      -- NULL until GitHub has said. Only a 1 is commented on
    stage         TEXT,               -- `stages.STAGES`. NULL on somebody else's
    stage_at      INTEGER,
    stage_assumed INTEGER DEFAULT 0,  -- 1 until an agent sets the stage
    comment_id    INTEGER,            -- the one comment `pr_comment` keeps on it
    summary       TEXT,               -- the agent's part of that comment, as GitHub last had
                                      -- it from us. '' when the agent finished without one
    summary_next  TEXT,               -- one GitHub has not been given yet
    posted        INTEGER DEFAULT 0   -- the last `events` id the comment's timeline covers
);
CREATE INDEX idx_task_prs_task ON task_prs(task_id);

CREATE TABLE task_links (
    task_id       TEXT,
    kind          TEXT,               -- issue | file
    target        TEXT,               -- the issue URL, or the file's resolved path
    title         TEXT,
    linked_by     TEXT,
    linked_at     INTEGER
);
CREATE UNIQUE INDEX idx_task_links_target ON task_links(task_id, kind, target);

CREATE TABLE workspaces (
    name          TEXT PRIMARY KEY,   -- the workspace NAME, and identity is nothing else.
                                      -- Not `workspace_id`: one id spans two checkouts on
                                      -- this machine and a live workspace can have none.
                                      -- Not the checkout path: every bare workspace over
                                      -- one clone shares it, so four live orchestrators
                                      -- would be one row and retiring any of them would
                                      -- retire the rest.
    checkout      TEXT,               -- where this workspace's own checkout is, or NULL.
                                      -- NULL is not "unknown": it is exactly how a BARE
                                      -- workspace — one with no checkout of its own — is
                                      -- represented, the same fact `agents.branch` says
                                      -- by being NULL. A recorded path is never trusted
                                      -- as a live one; see `checkout_verdict`.
    branch        TEXT,               -- the git branch this workspace's worktree sits on,
                                      -- NULL for a bare one. THE OWNER OF THIS FACT (§2.2).
                                      -- It lived on `agents.branch`, where nothing could
                                      -- enforce one branch per workspace and every reader
                                      -- re-derived it by grouping agent rows
                                      -- (`workspace_branch`) — a workspace with no rows
                                      -- (retired, or a worktree nobody worked in) could
                                      -- not state it at all. `agents.branch` is KEPT as a
                                      -- back-compat derived read through Phase 2: still
                                      -- written at spawn, still there for every raw
                                      -- reader, and answered from HERE whenever this
                                      -- column has an answer. Rows that predate it are
                                      -- filled once from exactly the selector that
                                      -- derivation used (`_backfill_workspace_branch`),
                                      -- which is what makes moving the ownership a no-op
                                      -- for every store that already exists.
    base_ref      TEXT,               -- what this workspace's worktree was forked FROM,
                                      -- recorded at the moment of the fork by the only
                                      -- code that knows it (`_fork_base` resolves it, and
                                      -- a fallback resolves to something else again).
                                      -- NULL means unrecorded and is never re-derived:
                                      -- git can say where the branch is now, which is not
                                      -- the ref somebody forked at, and an inferred base
                                      -- would read exactly like a recorded one.
    created_by    TEXT,               -- the agent that minted this workspace, verbatim.
                                      -- Provenance, the same fact `capabilities.granted_by`
                                      -- carries for a grant: a workspace outlives the
                                      -- spawn that made it and the parent link that
                                      -- explained it. NULL for rows that predate the
                                      -- column — there is no evidence to fill it from, and
                                      -- a guessed name here would be indistinguishable
                                      -- from a recorded one.
    retired_at    INTEGER,            -- epoch the workspace was retired. Not a tombstone
                                      -- on the name: reopening one clears this.
    retiring      TEXT,               -- who holds the retiring mark — an agent name, not a
                                      -- boolean. Claimed by conditional write (see
                                      -- `claim_retiring`), so a losing invocation cannot
                                      -- release a mark it never held. Not a lock, and no
                                      -- lock primitive enters the tree for it.
    retiring_at   INTEGER,            -- epoch the mark was claimed, so a refusal can say
                                      -- how long a crashed one has been sitting there.
    created_at    INTEGER
);

CREATE TABLE capabilities (
    agent         TEXT,               -- the agent that holds it. Not a foreign key: the
                                      -- rest of this schema does not use them either, and
                                      -- a capability row outliving its agent costs a row,
                                      -- not a wrong answer (every read is by agent name).
    cap           TEXT,               -- the capability STRING — `spawn`, `fork`. A new
                                      -- gated action is a new string here, never a new
                                      -- refusal function: that is the whole point of the
                                      -- table. There is deliberately no `start` string
                                      -- and there never will be — `sb start` is a
                                      -- hardcoded, fail-closed, human-only gate in the
                                      -- CLI, and making it grantable is how a top would
                                      -- come to mint another top.
    delegable     INTEGER NOT NULL DEFAULT 0,
                                      -- may the holder pass this capability DOWN to an
                                      -- agent it spawns? Present from the start and
                                      -- unused until grants ship: the column belongs to
                                      -- the row's shape, and adding it later would mean
                                      -- an ALTER against a table full of live grants.
    held          INTEGER NOT NULL DEFAULT 1,
                                      -- may the holder DO the thing itself? The other
                                      -- half of `delegable`, and a SEPARATE BIT rather
                                      -- than its opposite: the spec's two sets are "held
                                      -- = rows where delegable is false" and "passable =
                                      -- held ∪ delegable", which reads as one flag right
                                      -- up until a cap is BOTH (granted twice, or
                                      -- `--delegable` over a cap already held — §2.1
                                      -- says outright these are independent bits). One
                                      -- row per (agent, cap) is enforced by the unique
                                      -- index below, so "both" has nowhere to live
                                      -- except a second column. DEFAULT 1 is what makes
                                      -- every row written before this column existed —
                                      -- seeds, all of them — read as held, which is what
                                      -- they were.
    granted_at    INTEGER,             -- epoch the row was written. Seeded rows carry the
                                      -- spawn time; the column exists so a later grant is
                                      -- distinguishable from the seed by more than
                                      -- inference.
    granted_by    TEXT,                -- WHO decided this, for a grant. NULL on a seeded
                                      -- row: nobody decided it, the role template did (a
                                      -- spawn seeds the full template, §2.1), and writing
                                      -- the spawner's name here would make every spawn look
                                      -- like a grant in the audit.
    reason        TEXT                 -- the granter's `--reason`, verbatim and optional.
                                      -- Provenance is the whole audit story for a right
                                      -- that has no revoke and no expiry: `granted_by`
                                      -- says who, this says why.
);
CREATE UNIQUE INDEX idx_caps_agent_cap ON capabilities(agent, cap);

CREATE TABLE refreshes (
    agent         TEXT PRIMARY KEY,   -- one refresh of its context per agent, the last one
    state         TEXT,               -- see `REFRESH_OPEN` for the ones still going
    record        TEXT,               -- JSON: the handoff's lines and what was picked
    updated_at    INTEGER
);

CREATE TABLE laters (
    id            TEXT PRIMARY KEY,   -- also its folder in the store and its git ref
    state         TEXT,               -- see `later.LISTED` for the ones on the page
    created_at    INTEGER,
    record        TEXT                -- JSON: the note, its brief, where it is from, what was done
);

CREATE TABLE past_sessions (
    session_id    TEXT PRIMARY KEY,   -- a conversation its agent has left
    agent         TEXT,
    created_at    INTEGER,            -- the agent's `created_at`: names are used again
    cwd           TEXT,
    ended_at      INTEGER
);

CREATE TABLE guidance (
    agent         TEXT,               -- who was told. Keyed by NAME, like `capabilities`
                                      -- and for the same reason: every read is by name,
                                      -- and a row outliving its agent costs a row rather
                                      -- than a wrong answer.
    rule_id       TEXT,               -- which ledger rule (`guidance.toml`'s `id`). The
                                      -- pair (agent, rule_id) IS the repeat-policy cursor
                                      -- the spec asks for — the generalization of
                                      -- `hooks._already_nudged`, which is this same fact
                                      -- for exactly one hardcoded rule, read off the
                                      -- event log because it had nowhere else to live.
    delivered_at  INTEGER,            -- epoch of the most recent delivery. Not a turn
                                      -- number: switchboard counts no turns, and a clock
                                      -- reading is the observable this store already has.
    deliveries    INTEGER NOT NULL DEFAULT 1,
                                      -- how many times this rule has reached this agent.
                                      -- Nothing decides on it — `once` turns on the row
                                      -- existing and `once-until-clear` on its
                                      -- `cleared_at` — so it is here to make nag-fatigue (spec §5)
                                      -- countable rather than anecdotal.
    cleared_at    INTEGER             -- epoch this cursor was last CLEARED — the turn a
                                      -- `once-until-clear` rule's condition stopped
                                      -- holding. NULL means the cursor is still standing,
                                      -- which is what suppresses a repeat. The row is
                                      -- updated rather than deleted, so `deliveries` and
                                      -- the delivery history survive a clear: "told once"
                                      -- and "told again because the state came back" are
                                      -- different facts and the board should be able to
                                      -- tell them apart.
);
CREATE UNIQUE INDEX idx_guidance_agent_rule ON guidance(agent, rule_id);

"""

# A cache key, NOT a version. It covers the SCHEMA string verbatim, so editing a comment
# in it changes the hash — which is fine, and was not always: while this gated the store,
# a comment edit was enough to trigger a wipe-or-refuse. It now means only "the store was
# last stamped by different source text, go and look at its actual shape" (`_reconcile`).
# Compatibility is decided by `_deficit`, which asks whether the store CONTAINS what this
# code needs. That is the question that survives two checkouts sharing one store.
_SCHEMA_HASH = hashlib.sha256(SCHEMA.encode()).hexdigest()[:16]

LIVE_STATES = tuple(config.setting("states.live"))

# The two words `agents.turn` can hold, from `[states]` in settings.toml — where every
# other spelling of a store state already lives, so the writer here and the readouts in
# `status.py` cannot come to disagree about them. `working` is shared with `state` on
# purpose (an agent mid-turn is working in both senses); `idle` is deliberately NOT a
# state and never becomes one — see the schema note and `status.AgentStatus.display_state`.
TURN_WORKING = config.setting("states.turn_working")
TURN_IDLE = config.setting("states.turn_idle")
DISCUSSION = "discussion"
HANDS_FREE = "hands-free"
MODES = (DISCUSSION, HANDS_FREE)
USAGE_RESUME_MESSAGE = "Your 5-hour usage limit has reset — continue where you left off."


class LiveAgentsError(RuntimeError):
    """A rebuild was asked for while agents are still running, and refused.

    Only ever surfaces to a caller who asked for a rebuild by name (`sb doctor
    --reset-store`). `_reconcile` catches it and keeps serving the old store instead,
    because a refusal that reaches `connect()` reaches every command there is.
    """


# ---------------------------------------------------------------------------
# Connection
# ---------------------------------------------------------------------------


def connect(
    cwd: Optional[Path] = None,
    *,
    path: Optional[Path] = None,
    readonly: bool = False,
) -> sqlite3.Connection:
    """Open the store, reconciling the schema as needed. NEVER raises over a schema change.

    Compatibility is judged structurally, not by version equality: a store is usable if it
    *contains* what this code needs. Extra columns are fine, missing ones are added where
    SQLite allows it, and a genuinely destructive difference defers a rebuild rather than
    forcing one — see `_reconcile`. `connect()` is what every `sb` command calls, including
    the `sb done` an agent needs to stop being live, so nothing decided here may be able to
    stop a fleet from draining itself.

    `readonly=True` is a different connection entirely — see `_connect_readonly`. Reconciling
    a schema is a WRITER's job, and this default path is where it happens.
    """
    if readonly:
        return _connect_readonly(path or db_path(cwd))
    p = path or db_path(cwd)
    p.parent.mkdir(parents=True, exist_ok=True)

    db = sqlite3.connect(str(p), timeout=_DB_TIMEOUT)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")       # many short-lived `sb` processes writing
    db.execute(f"PRAGMA busy_timeout={int(_DB_TIMEOUT * 1000)}")
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")

    row = db.execute("SELECT value FROM meta WHERE key='schema_hash'").fetchone()
    if row is None:
        _create(db)
    elif row["value"] != _SCHEMA_HASH:
        # The hash is a cache key, not a gate: an unequal one only means "look properly",
        # and `_reconcile` decides on the actual shape of the store. A comment edit, or a
        # column another checkout added, therefore costs one PRAGMA sweep and nothing else.
        # `cwd` goes along for the backfills, which need to know which checkout is asking.
        _reconcile(db, cwd)
    _repair_unhooked_turn(db)
    return db


def _connect_readonly(p: Path) -> sqlite3.Connection:
    """A connection that CANNOT change the store, and never reconciles its schema.

    `connect()` is not a reader. It stamps `meta`, it CREATEs and ALTERs tables and
    backfills every agent row, and — when something missing can be given to no existing row
    — it rebuilds the store (`_reconcile` -> `_reset`). All three are correct for a
    short-lived `sb` running current code, and all three are wrong for something that merely
    wants to look: a process that connects every two seconds for hours is the likeliest
    migrator in the tree, running whatever `SCHEMA` string it happened to import at startup.
    Two checkouts on different branches sharing one store is the normal case here, and the
    SCHEMA text differing between them — a comment edit is enough — is what arms all of it.

    So a reader gets `mode=ro`, where sqlite itself is the guarantee rather than our
    discipline: every write, DDL included, raises `sqlite3.OperationalError: attempt to
    write a readonly database`. Loudly, not silently — a reader that quietly no-ops its
    way past a migration would be a worse bug than the one this fixes.

    A store this code is genuinely too old or too new for therefore surfaces as an
    OperationalError out of the query, which is the right answer for a viewer: say "I
    cannot read this" on screen and let a writer running current code fix the schema.

    Two things `mode=ro` does NOT mean, both deliberate:

    - sqlite may still create the `-shm`/`-wal` sidecars, because that is how a WAL reader
      coordinates with writers. It needs the *directory* to be writable, not the database.
      Nothing in the store's content can change.
    - it will not create a missing database, and we do not either — see below.
    """
    # `mode=ro` on a path that does not exist fails with a bare "unable to open database
    # file", which tells a reader nothing about which of the several possible reasons it
    # was. Answer the question the reader actually has. Creating it is not on the table:
    # an empty store created by a viewer would be indistinguishable from a real one and
    # would make the NEXT writer think the schema was current. Nothing has run here yet is
    # a true and useful thing to display, and a writer creates the store on its first `sb`.
    if not p.exists():
        raise FileNotFoundError(
            f"no store yet at {p} — nothing has been recorded in this repo. "
            f"A store is created by the first `sb` command that runs here, never by a reader."
        )
    # Percent-encoded: a URI filename is parsed, so a '?' or '#' anywhere in the path would
    # otherwise be read as the start of the query part and silently open the wrong file.
    uri = f"file:{urllib.parse.quote(str(p))}?mode=ro"
    db = sqlite3.connect(uri, uri=True, timeout=_DB_TIMEOUT)
    db.row_factory = sqlite3.Row
    db.execute(f"PRAGMA busy_timeout={int(_DB_TIMEOUT * 1000)}")
    # No `journal_mode`, no `CREATE TABLE IF NOT EXISTS meta`, no hash check and no
    # `_reconcile`. The absence of those four lines is the whole fix.
    return db


def _reconcile(db: sqlite3.Connection, cwd: Optional[Path] = None) -> None:
    """Bring the store up to what this code needs — or defer, never deadlock.

    Three outcomes, in order of how much they cost:

    - nothing missing (only cosmetic drift, or columns a newer `sb` added): stamp and go;
    - everything missing can be ALTERed in: add the columns, stamp, and go;
    - something missing cannot be added to existing rows: the store has to be rebuilt, and
      a rebuild under a live fleet is exactly the deadlock this module exists to avoid. So
      it happens only when nothing is live, and otherwise the OLD store is left open and
      unstamped — degraded, still serving every command that fits inside it, and rebuilt
      by whichever `sb` runs first after the last agent finishes.

    Deliberately not stamped in the degraded case: the unstamped hash is what makes the
    next process retry, which is how the fleet's own draining clears this without anyone
    noticing it happened.

    A column that means something for the rows that predate it gets its `_BACKFILLS` entry
    run right after its own ALTER — inside the same "nothing is blocking" branch, so a
    deferred rebuild never half-fills anything. A whole missing table is the same shape one
    level up: create it, then run its `_TABLE_BACKFILLS` entry.

    Two processes that both computed the deficit before either acted is the ordinary state
    of this machine, so every statement here is idempotent and the loser's "already exists"
    is caught rather than let out of `connect()`.

    The stamp is last, and it is last for a reason rather than for tidiness: every table
    backfill has been *recorded* by the time it is written. `CREATE TABLE` autocommits, so
    a second process sees the new table the instant it exists and none of the backfilled
    rows until commit; stamping on the shape alone would let that process declare the store
    current over an empty table, and the one-time backfill would then never run again for
    anyone. There is no conditional here doing that work — `_fill_table` runs for every
    declared table and either performs the fill and records it or finds it already
    recorded, so reaching the stamp at all IS every backfill being accounted for. Which is
    what makes moving the stamp earlier a bug the tests would have to catch rather than one
    a reader can see.
    """
    tables, columns, blocking = _deficit(db)
    if not blocking:
        for table in tables:
            _create_table(db, table)
        # Every declared table, not only the ones we just created: finding the table
        # already there says nothing about whether anybody finished filling it.
        for table in _TABLE_BACKFILLS:
            _fill_table(db, table, cwd)
        for table, name, decl in columns:
            try:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
            except sqlite3.OperationalError as e:
                if "duplicate column" not in str(e).lower():
                    raise
                # Another process added it between our deficit and our ALTER. Its backfill
                # still runs: ours may be the one that gets there first, and they are
                # written to be safe to run twice.
            fill = _BACKFILLS.get((table, name))
            if fill:
                fill(db, cwd)
        # Indexes on tables that already existed, which the table/column deficit above never
        # sees. Idempotent and cheap once the index is there; the one-time build on a large
        # table is paid here, by the first writer to connect after the index was declared —
        # the same connect that stamps the new hash, so it runs once and not every tick. See
        # `_index_ddl`.
        for stmt in _index_ddl():
            db.execute(stmt)
        db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('schema_hash', ?)",
                   (_SCHEMA_HASH,))
        db.commit()
        return
    try:
        _reset(db)
    except LiveAgentsError:
        pass                                   # degraded; see `schema_deficit`


def schema_deficit(db: sqlite3.Connection) -> list[str]:
    """What this code needs and this store cannot give it. Empty when all is well.

    Non-empty means `connect()` chose to keep a live fleet alive on an older store rather
    than rebuild underneath it. Callers use this to refuse the few commands that would
    write into what is missing — NOT to refuse everything, which is the whole bug.

    Every `sb` invocation asks this, so the stamp is the fast path: it is written only
    where the store has just been brought up to date, and the degraded case deliberately
    leaves it alone — so a matching stamp already means there is nothing to report.
    """
    row = db.execute("SELECT value FROM meta WHERE key='schema_hash'").fetchone()
    if row is not None and row["value"] == _SCHEMA_HASH:
        return []
    return _deficit(db)[2]


def _value(row, name: str):
    """One column off a row that may not carry it. None when it does not.

    A degraded store (`schema_deficit`) is one whose rows are genuinely narrower than this
    code's schema — that is the whole point of serving it rather than rebuilding under a
    live fleet — and asking a `sqlite3.Row` for a column it lacks raises `IndexError`. The
    reads that resolve through a NEW column go through here so that a store which has not
    taken it yet falls back instead of raising. `broker._column` is the same guard for the
    same reason; this one keeps `None` distinct from `""`, because a NULL branch is a fact.
    """
    try:
        return row[name]
    except (IndexError, KeyError, TypeError):
        return None


def _columns(db: sqlite3.Connection, table: str) -> set:
    return {r[1] for r in db.execute(f"PRAGMA table_info({table})")}


def _wanted() -> dict:
    out = {}
    for m in re.finditer(r"CREATE TABLE (\w+) \((.*?)\n\);", SCHEMA, re.S):
        cols = {}
        for line in m.group(2).splitlines():
            # strip the comment BEFORE the trailing comma, or the comma survives into
            # the column declaration and ALTER TABLE fails on it
            line = line.split("--")[0].strip().rstrip(",").strip()
            if not line:
                continue
            parts = line.split()
            if parts:
                cols[parts[0]] = " ".join(parts[1:])
        out[m.group(1)] = cols
    return out


def _backfill_branch(db: sqlite3.Connection, cwd: Optional[Path]) -> None:
    """Give the rows that predate `agents.branch` the branch they have always been on.

    A row recorded a workspace name and the cwd it ran in, and that pair is enough: a
    worktree space runs in its OWN checkout, while the one bare space in the model — the
    root orchestrator's, over the main checkout — runs in the primary one. So every row in
    a named workspace outside the primary checkout was in a worktree, and its workspace
    name is its branch (the name is used verbatim as the branch when one is forked).

    Wrong in one direction only, and deliberately: an old row for a workspace that
    attached to the primary checkout rather than forking reads back as bare. A child of
    it then forks its own worktree instead of writing into the main checkout — the safe
    way to be wrong, and what the model wants anyway.

    Best effort. If we cannot say where the primary checkout is, leave every branch NULL:
    "no worktree" costs a fork, "a worktree that isn't there" costs somebody's main
    checkout.
    """
    try:
        primary = main_checkout(cwd).resolve()
    except Exception:                              # noqa: BLE001 — not a repo, no answer
        return
    rows = db.execute(
        "SELECT name, cwd, workspace FROM agents "
        "WHERE workspace IS NOT NULL AND cwd IS NOT NULL"
    ).fetchall()
    # Resolved, not string-compared: a recorded cwd and the main checkout routinely differ
    # by a symlink (`/var` vs `/private/var` on macOS) while naming one directory, and
    # that difference would read as "a worktree of its own".
    for r in rows:
        if Path(r["cwd"]).resolve() != primary:
            db.execute("UPDATE agents SET branch=? WHERE name=?",
                       (r["workspace"], r["name"]))


def _backfill_is_top(db: sqlite3.Connection, cwd: Optional[Path]) -> None:
    """Give the rows that predate `agents.is_top` the top-ness they have always had.

    `parent IS NULL AND branch IS NULL` is exactly the shape only `sb start` has ever
    produced: `_top` is the one path that writes a row with no parent, and it always
    writes a bare space. The deleted `workspace new` always attached a worktree, so the
    rows it left carry a branch; `delegate` never writes a NULL parent for anything but
    the human's own children, which fork and so carry a branch too.

    NOT the rule the code may go on using — that is the whole point of the column. It is
    the rule for rows written before anybody was stamping, applied once, and the reason it
    is safe here and not safe at read time is that the store is a finite set of rows we can
    check rather than an open-ended future. Verified against the reference store the day
    this shipped: all 7 roots match it, no non-root does.

    An unstamped row must not read as an ordinary agent — that would silently demote every
    real top into something whose spawns become tabs in the human's own checkout — which is
    why this is a backfill and not a default.
    """
    db.execute("UPDATE agents SET is_top=1 WHERE parent IS NULL AND branch IS NULL")


def _backfill_workspace_branch(db: sqlite3.Connection, cwd: Optional[Path]) -> None:
    """Move `branch`'s ownership onto the workspaces that predate the column.

    The fact does not change hands by being declared: a store written before this column
    holds every branch on `agents.branch` and nowhere else, and a workspace row that says
    NULL there would read as BARE — the one wrong answer this whole area exists to prevent
    (`_WORKSPACE_CHECKOUT`'s note: bare is decided by the PRESENCE of a branch).

    So it is filled from exactly the selector every reader used to run at read time — the
    first agent row under that name that recorded a branch — which makes the move a no-op:
    the same query, asked once and written down, instead of asked at every call.

    Idempotent and safe against a concurrent one: `WHERE branch IS NULL` means a row
    somebody already answered for is left alone, and a workspace with no branch-carrying
    row stays NULL, which is what bare means.
    """
    db.execute(
        "UPDATE workspaces SET branch = ("
        "  SELECT branch FROM agents WHERE agents.workspace = workspaces.name"
        "   AND agents.branch IS NOT NULL ORDER BY agents.created_at LIMIT 1)"
        " WHERE branch IS NULL"
    )


# `base_ref` and `created_by` get no fill on purpose. Neither is derivable from anything
# the store holds — the base a worktree was forked at is not what git can say about that
# branch today, and the agent that minted a workspace is not the agent whose name it shares
# — and a filled-in guess is indistinguishable from a recorded fact for every reader after
# it. NULL says "nobody wrote this down", which is the truth about every row that predates
# them.

# Columns that mean something for rows written before they existed. Keyed by
# (table, column), run once, right after the ALTER that added them — see `_reconcile`.
def _backfill_stages(db: sqlite3.Connection, cwd: Optional[Path]) -> None:
    from . import stages                           # `stages` imports this module
    stages.first_day(db)


_BACKFILLS = {("agents", "branch"): _backfill_branch,
              ("agents", "is_top"): _backfill_is_top,
              ("workspaces", "branch"): _backfill_workspace_branch,
              # The last of the columns that came together, so all of them exist by then.
              ("task_prs", "posted"): _backfill_stages}

# The bare-versus-worktree selector, written down once. A row means a worktree workspace
# and that `cwd` is its checkout; no row means bare and the path is NULL — the rule reads
# the PRESENCE of a branch rather than the absence of one, and the difference is not
# academic. Two names on the reference machine have rows that disagree about `branch`
# (fourteen with and three without; eleven and one), which is the shape `delegate` writes
# when `branch is None` and the workspace was named rather than inherited. Read as "any
# NULL-branch row means bare", both are permanently recorded as having no checkout — which
# destroys nothing today and routes them to the bare teardown path forever: no gate, no
# live observation, worktree and branch left standing with nothing that can ever remove
# them. The fill runs once, so the wrong answer is the permanent one.
_WORKSPACE_CHECKOUT = """SELECT cwd FROM agents
 WHERE workspace = ? AND cwd IS NOT NULL AND branch IS NOT NULL
 ORDER BY created_at LIMIT 1"""

# The same rule for the other half of the pair, and deliberately the same shape: the
# workspace's BRANCH is whatever the first agent row that recorded one says, because every
# agent in a worktree space shares that space's checkout. This is the query
# `workspace_branch` used to BE — it is now the migration that moves the fact onto the
# workspace row, and the fallback that still answers for a store mid-migration.
_WORKSPACE_BRANCH = """SELECT branch FROM agents
 WHERE workspace = ? AND branch IS NOT NULL
 ORDER BY created_at LIMIT 1"""


def _backfill_workspaces(db: sqlite3.Connection, cwd: Optional[Path]) -> None:
    """Give the workspaces that predate the table the rows they have always deserved.

    One row per workspace NAME, so the four bare orchestrators over the primary clone
    become four rows rather than one — which is the whole reason the key is the name.
    The checkout comes from the agent rows under that name, by the selector above, and
    NULL is a real answer rather than a missing one.

    This is deliberately the same lookup this design forbids for deciding *membership*:
    asking at every call which rows belong to a workspace by matching a name is an
    invitation to the failure mode `agents.branch` exists to end, whereas populating a
    column once, at a known moment, from the only evidence there is, is an ordinary
    migration. What makes it safe is the other half of the rule: a filled-in path is never
    trusted as a live fact — `checkout_verdict` re-validates it at every use.

    Safe to run twice and against a table somebody else created, as every table fill must
    be: it adds the rows that are missing and touches no row that is already there.
    """
    for r in db.execute(
        "SELECT workspace, MIN(created_at) AS first_seen FROM agents "
        "WHERE workspace IS NOT NULL GROUP BY workspace"
    ).fetchall():
        name = r["workspace"]
        found = db.execute(_WORKSPACE_CHECKOUT, (name,)).fetchone()
        # The branch comes with the checkout, from the same rows and by the same rule: a
        # table created new already HAS the column, so no per-column fill will ever run for
        # it and this is the only place a store predating the whole table gets its branches.
        on = db.execute(_WORKSPACE_BRANCH, (name,)).fetchone()
        db.execute(
            "INSERT OR IGNORE INTO workspaces(name, checkout, branch, created_at) "
            "VALUES(?,?,?,?)",
            (name, found["cwd"] if found else None, on["branch"] if on else None,
             r["first_seen"]),
        )


# The same thing for a whole table that arrives after the store did: keyed by table name,
# handed the store the moment the table exists. The capability is what `_reconcile` needs
# in order to add a table at all, and a table whose rows are derived from the ones already
# here is the reason it exists — `workspaces` is exactly that table.
#
# These are held to a stricter rule than the column fills above, because a table's create
# and its fill are two transactions (see `_fill_table`): they must be safe to run twice,
# and they must be safe to run against a table somebody else created.
_TABLE_BACKFILLS: dict = {"workspaces": _backfill_workspaces}


def _backfill_recorded(db: sqlite3.Connection, table: str) -> bool:
    """Has this table's one-time fill been recorded as done? A fact, never an inference.

    The tempting inference — "the schema hash is current, so everything ran" — is exactly
    the bug. `CREATE TABLE` autocommits, so the table exists for every other connection
    before a single backfilled row does; a process that read the shape and stamped the hash
    would suppress the fill permanently for the whole machine.
    """
    key = f"backfill:{table}"
    return db.execute("SELECT 1 FROM meta WHERE key=?", (key,)).fetchone() is not None


def _record_backfill(db: sqlite3.Connection, table: str) -> None:
    db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
               (f"backfill:{table}", str(now())))


def _fill_table(db: sqlite3.Connection, table: str, cwd: Optional[Path]) -> None:
    """Run a table's one-time fill, unless it is already recorded as done.

    The rows and the record of having written them commit together, so the only two states
    anybody else can observe are "not done, run it" and "done". A process killed mid-fill
    rolls both back and the next `sb` picks it up, which is the failure this shape exists
    for: the alternative loses the fill silently and forever.
    """
    fill = _TABLE_BACKFILLS.get(table)
    if fill is None or _backfill_recorded(db, table):
        return
    fill(db, cwd)
    _record_backfill(db, table)
    db.commit()


_TURN_REPAIR_KEY = "repair-unhooked-turn"


def _repair_unhooked_turn(db: sqlite3.Connection) -> None:
    """Drop every `agents.turn` no hook of ours ever wrote. Once, for the rows that predate
    the rule that only the hooks may write it.

    THE INVARIANT THIS RESTORES, and it is the whole reason the column is trustworthy:
    `agents.turn` is written by `set_turn` and by nothing else, and `set_turn` has exactly
    two callers on the happy path, both in `hooks.py`, both firing from a per-spawn settings
    file. So a non-NULL `turn` means "a hook belonging to this session recorded an edge",
    and NULL means "we have no signal here, ask herdr" — the reading every consumer already
    has (`status.collect`'s `turn_over`, `display_state`, `Broker._busy`).

    `Broker._revive` used to break that invariant. It stamped `working` on any agent that
    ran an `sb` command after reporting done, which is true — an agent running a command is
    inside a turn — but unclosable for the one session it was written for: a session that
    started before the settings file carried `UserPromptSubmit` has no `Stop` hook either,
    so nothing in the fleet could ever write the matching `idle`. The row then said
    `working` for good, `_busy` believed it, and every message held for an idle agent to that agent
    was deferred forever. That is what happened to this repo's own top orchestrator
    — one `revived` event, and 24 hours of held mail after it.

    The writer is gone, so nothing can put a row back into that state; what is left is the
    rows it already wrote, and they cannot be told apart by their value — a wedged
    `working` and a live one are the same string. They are told apart by their HISTORY:
    `hooks.mark_turn` logs a `turn_start`/`turn_end` event beside every write it makes, so
    a row with a `turn` and no turn edge in the log is a row no hook has ever written.

    NULL and never `idle`, for `status._forget_turn`'s reason: NULL is the value a row with
    no signal has always held, so the worst case of being wrong about a live agent is that
    one row behaves for one turn exactly as the whole fleet did before the signal existed,
    and its next hook edge writes the column again. Nothing is lost and no end is invented.

    Recorded in `meta` the way a backfill is, and for the same reason: this must not run on
    every command for the life of the store, and "the schema hash is current" is not a
    record of anything having run. Failing soft is deliberate — a store too old to have the
    column has nothing to repair, and `connect()` may never raise over one.
    """
    if _backfill_recorded(db, _TURN_REPAIR_KEY):
        return
    try:
        hooked = set()
        for r in db.execute(
            "SELECT payload FROM events WHERE kind IN ('turn_start', 'turn_end')"
        ):
            try:
                target = (json.loads(r["payload"] or "{}") or {}).get("target")
            except (json.JSONDecodeError, TypeError):
                continue
            if target:
                hooked.add(target)
        stale = [r["name"] for r in db.execute(
            "SELECT name FROM agents WHERE turn IS NOT NULL"
        ) if r["name"] not in hooked]
        if stale:
            db.executemany(
                "UPDATE agents SET turn=NULL, turn_doubt_since=NULL WHERE name=?",
                [(n,) for n in stale])
        _record_backfill(db, _TURN_REPAIR_KEY)
        db.commit()
    except sqlite3.OperationalError:
        db.rollback()


def _table_ddl(table: str) -> list[str]:
    """Every statement SCHEMA declares for one table — its CREATE TABLE and its indexes.

    Taken from the SCHEMA text verbatim rather than rebuilt from `_wanted`'s parse, so the
    table a migration creates is the same one `_create` would have. `IF NOT EXISTS` is
    added on the way past: the loser of a concurrent create must find nothing to do, not a
    reason to raise inside `connect()`.
    """
    out = []
    m = re.search(rf"CREATE TABLE {table} \(.*?\n\);", SCHEMA, re.S)
    if m:
        out.append(m.group(0).replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))
    # `UNIQUE` is optional in the pattern and not in the output: an index declared UNIQUE
    # is created UNIQUE on a store that predates it too, or the constraint the writing code
    # relies on would exist only in stores built from scratch.
    for i in re.finditer(rf"CREATE (?:UNIQUE )?INDEX \w+\s+ON {table}\(.*?\);", SCHEMA):
        out.append(re.sub(r"^CREATE (UNIQUE )?INDEX ",
                          lambda m: f"CREATE {m.group(1) or ''}INDEX IF NOT EXISTS ",
                          i.group(0), count=1))
    return out


def _index_ddl() -> list[str]:
    """Every index SCHEMA declares, as `CREATE INDEX IF NOT EXISTS`, across all tables.

    Separate from `_table_ddl` because indexes are ensured on tables that ALREADY exist.
    `_deficit` reports a missing table or a missing column and nothing else — a new index
    on an existing table is neither — so an index ADDED to an established table's
    declaration would otherwise reach only stores built from scratch (`_create` runs the
    whole SCHEMA; `_create_table` runs only for a whole missing table). `_reconcile` runs
    these so it reaches a store that predates the index too. `IF NOT EXISTS` for
    `_table_ddl`'s reason: the loser of a concurrent create finds nothing to do.
    """
    return [
        re.sub(r"^CREATE (UNIQUE )?INDEX ",
               lambda m: f"CREATE {m.group(1) or ''}INDEX IF NOT EXISTS ",
               i.group(0), count=1)
        for i in re.finditer(r"CREATE (?:UNIQUE )?INDEX \w+\s+ON \w+\(.*?\);", SCHEMA)
    ]


def _create_table(db: sqlite3.Connection, table: str) -> None:
    """Add one table to a store that predates it. Never destructive, never fatal."""
    for stmt in _table_ddl(table):
        try:
            db.execute(stmt)
        except sqlite3.OperationalError as e:
            if "already exists" not in str(e).lower():
                raise


def _addable_column(decl: str) -> bool:
    """Can this column be given to rows that already exist? NOT NULL with no default cannot."""
    return not ("NOT NULL" in decl.upper() and "DEFAULT" not in decl.upper())


def _deficit(db: sqlite3.Connection) -> tuple[list, list, list]:
    """What this code needs that the store lacks: `(tables, columns, blocking)`.

    `tables` names whole tables to create; `columns` is a plan of `(table, column, decl)`
    triples that ALTER TABLE can apply in place. `blocking` is a list of human-readable gaps
    that neither can cover, and only a non-empty `blocking` can ever cost anyone their
    store.

    A missing table is addable when every column it declares is addable — the same test,
    applied one level up, for the same reason. A table this code would create with a NOT
    NULL column is a table whose existing-world rows it cannot invent, and inventing them is
    precisely what adding a table to a store full of history means. Two rules would be two
    chances to get it wrong; there is one rule, and `_addable_column` is it.

    Nothing here compares the store to the schema for *equality*. It asks the narrower and
    much safer question — is everything this code reads and writes present? — because the
    store is shared by every worktree of the repo, so it is routinely met by code both
    older and newer than whatever last wrote it.
    """
    wanted = _wanted()
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    missing, plan, blocking = [], [], []
    for table, cols in wanted.items():
        if table not in tables:
            if all(_addable_column(d) for d in cols.values()):
                missing.append(table)
            else:
                blocking.append(f"table {table} is missing")
            continue                           # its columns are the table's problem
        have = _columns(db, table)
        # Columns in the store that this code does not know about are LEFT ALONE. They are
        # not evidence of a removal — far more often they are a newer `sb`, run from another
        # checkout against the same store, that added one. Two checkouts share one store, so
        # migrations have to survive being met by older code; treating an unknown column as
        # destructive is what wedged the whole machine once already (see `connect`). Nothing
        # here reads by position — every INSERT names its columns and rows are read by name
        # — so an extra column costs us nothing. A genuine removal is the newer code's to
        # handle, on the side that knows the column is gone.
        for name, decl in cols.items():
            if name in have:
                continue
            if not _addable_column(decl):
                blocking.append(f"{table}.{name} cannot be added to existing rows")
            else:
                plan.append((table, name, decl))
    return missing, plan, blocking


def _create(db: sqlite3.Connection) -> None:
    db.executescript(SCHEMA)
    # A store built from scratch has no history for a one-time fill to derive anything
    # from, so its fills are done by definition. Recording that keeps the rule simple —
    # unrecorded means run it — rather than leaving a fresh store looking half-migrated.
    for table in _TABLE_BACKFILLS:
        _record_backfill(db, table)
    db.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_hash', ?)", (_SCHEMA_HASH,)
    )
    db.commit()


def reset(db: sqlite3.Connection, *, force: bool = False) -> None:
    """Drop and recreate the schema, on purpose. `sb doctor --reset-store`.

    The public face of `_reset`, which `_reconcile` also reaches for. Named in the
    LiveAgentsError that refusal raises, because a way out that nothing offers is not a
    way out.
    """
    _reset(db, force=force)


def _reset(db: sqlite3.Connection, *, force: bool = False) -> None:
    """Recreate the schema.

    The live-agent guard exists so a schema change cannot pull the floor out from under a
    running workflow. Refusing is safe HERE and nowhere else: `_reconcile` catches the
    refusal and keeps serving the old store, so the only caller that ever surfaces it to a
    human is the one that asked for a reset by name. It used to escape into `connect()`,
    which every `sb` command calls — including the `sb done` an agent needs in order to
    stop being 'live' — and wedged a whole fleet.

    Three things keep the guard honest:
      - liveness is checked against **herdr**, not the store, because store state drifts
        (an agent that finished without reporting still reads as 'working' forever);
      - a store with no `agents` table has nothing to protect, so it never blocks;
      - `force` exists, and the error says so.
    """
    try:
        live = [r["name"] for r in db.execute(
            f"SELECT name FROM agents WHERE state IN {LIVE_STATES} AND ended_at IS NULL"
        ).fetchall()]
    except sqlite3.OperationalError:
        live = []                              # no agents table: nothing is running
    unknown = False
    if live and not force:
        known = _herdr_alive()
        if known is None:
            # Could not ask. The store's own list is then the only evidence there is, and
            # it stays — narrowing it here would be narrowing it on a guess, in the one
            # branch where guessing wrong is unrecoverable.
            unknown = True
        else:
            live = [n for n in live if n in known]
    if live and not force:
        raise LiveAgentsError(
            "the store's schema changed under a running fleet: "
            + ", ".join(live)
            + ("\n(herdr could not be reached, so this is what the store says is live"
               "\nrather than what is confirmed running — refusing on that.)" if unknown else "")
            + "\nThey keep working on the old store, which is rebuilt automatically once"
              "\nthe last one finishes. To rebuild NOW and lose their state:"
              "\n  sb doctor --reset-store --force"
        )
    # Derived from SCHEMA, never a hardcoded list. `_create` re-runs the WHOLE schema, so a
    # table this misses is a table `CREATE TABLE` then trips over — and where that lands is
    # decided by declaration order: a table declared after `agents` leaves the three
    # recreated and empty with the error escaping `connect()`, one declared before it leaves
    # the store holding nothing but that table and every later `sb` failing identically.
    # Nobody adding a table should have to notice which half of that they are in.
    #
    # EXCEPT THE HISTORY AND THE TASKS. `events` is the one event log (v2 §13), retained
    # indefinitely: a rebuild resets current state, never what happened. Its rows are
    # carried across, every column both shapes share, ids included so nothing that cites one
    # moves. The task tables are carried the same way: nothing else could recreate them.
    kept = {t: _kept_rows(db, t) for t in _KEPT_TABLES}
    for t in _wanted():
        db.execute(f"DROP TABLE IF EXISTS {t}")
    _create(db)
    for table, found in kept.items():
        if found:
            cols, rows = found
            db.executemany(f"INSERT INTO {table} ({', '.join(cols)}) "
                           f"VALUES ({', '.join('?' * len(cols))})", rows)
    db.commit()


# What a rebuild keeps, each with the columns a row is no use without.
_KEPT_TABLES = {"events": ("kind", "created_at"), "tasks": ("id",),
                "task_prs": ("url",), "task_links": ("task_id", "target"),
                "past_sessions": ("session_id",), "laters": ("id", "record")}


def _kept_rows(db: sqlite3.Connection, table: str) -> Optional[tuple[list, list]]:
    """Every row of `table`, over the columns the rebuilt one will also have.

    None when there is nothing to keep: no such table, or one whose shape lacks a column in
    `_KEPT_TABLES`.
    """
    have = _columns(db, table)
    cols = [c for c in _wanted()[table] if c in have]
    if not set(_KEPT_TABLES[table]) <= set(cols):
        return None
    rows = [tuple(r) for r in db.execute(f"SELECT {', '.join(cols)} FROM {table}")]
    return (cols, rows) if rows else None


def _herdr_alive() -> Optional[set]:
    """Agent names herdr currently knows about, or **None** when we could not tell.

    None is not an empty set, and that distinction is the whole function. Its only caller
    is the guard on dropping `agents`, `messages` and `events` (`_reset`), where an empty
    set reads as "nobody is running, safe to wipe". So every failure here used to fail
    toward the wipe: herdr installed anywhere other than `~/.local/bin`, a non-zero exit,
    a slow answer that timed out, output that did not parse — any of them was enough to
    turn a schema mismatch into an unrecoverable, unlogged loss under a live fleet.

    Wrong direction for an irreversible branch. Unknown now means unknown, and the guard
    refuses; the cost of refusing is a store that stays degraded a while longer, which is
    the same cost `_reconcile` already pays deliberately everywhere else.

    Resolved the way the adapter resolves it (`herdr.Herdr.__init__`) rather than by a
    hardcoded path — but not by importing it: `store` is the bottom of the stack and
    `herdr` is a view over it, so the two-line duplication is the price of the layering.
    """
    binary = shutil.which("herdr") or str(Path.home() / ".local/bin/herdr")
    try:
        p = subprocess.run(
            [binary, "agent", "list"],
            capture_output=True, text=True, timeout=_SUBPROCESS_TIMEOUT,
        )
    except Exception:                          # noqa: BLE001 — missing, unrunnable, hung
        return None
    if p.returncode != 0:
        return None
    try:
        agents = json.loads(p.stdout)["result"]["agents"]
        return {a.get("name") for a in agents if a.get("name")}
    except Exception:                          # noqa: BLE001 — not the answer we asked for
        return None


def now() -> int:
    return int(time.time())


@contextlib.contextmanager
def mutation(db: sqlite3.Connection):
    """One state mutation and every signal it owes, committed together or not at all (§2.1).

    A mutation that committed without its signal is precisely the silent divergence the
    signal exists to prevent — an agent whose rights, workspace or parent changed and that
    was never told. So the grant row, its event and the recipient's message are ONE
    transaction: the writers inside take `commit=False` and this commits once at the end,
    or rolls the lot back on any exception.

    `BEGIN IMMEDIATE`, following `Broker._claim_ring_repair`: the write lock is taken up
    front rather than upgraded mid-way, so a concurrent `sb` cannot land between the
    mutation and its signal. Nothing slow happens inside — no herdr call, no file read.

    **THE TRANSACTION COVERS THE ROWS, NOT THE DOORBELL.** The ring is `Broker._ring` ->
    `Herdr.prompt`, a SUBPROCESS, and it is deliberately outside this block: a subprocess
    cannot join a sqlite transaction, and holding `BEGIN IMMEDIATE` across one would
    serialize the whole store behind a herdr round-trip. What is guaranteed is that the
    MESSAGE is never lost relative to the mutation; the ring may lag, or be missed
    entirely if the process dies between commit and prompt — and `sb inbox` still has the
    message, which is the same honest limit `flush_pending` already states for every other
    doorbell.

    A transaction already open on this connection raises ("cannot start a transaction
    within a transaction") rather than quietly joining one: loudly wrong beats a mutation
    swept into somebody else's half-written work.
    """
    db.execute("BEGIN IMMEDIATE")
    try:
        yield db
    except BaseException:
        db.rollback()
        raise
    db.commit()


# ---------------------------------------------------------------------------
# Agents
# ---------------------------------------------------------------------------


# No `cleanup`: nothing writes that column any more, so every new row takes its `close`
# default (see `Broker.cleanup`; the `--keep`, `--ephemeral`,
# `--include-kept` and `--leave-children` flags are gone). The column itself stays, and rows written before
# the removal keep the value they were given.
_INSERT_AGENT = """INSERT {or_ignore} INTO agents
       (name, parent, role, tier, task, state, session_id, cwd, workspace, branch,
        workspace_id, terminal_id, pane_id, awaiting_task, is_top, about, task_id, created_at,
        request_id, request_job, mode)
       VALUES (?,?,?,?,?,'working',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"""


def _agent_values(
    name: str, role: str, parent, task, session_id, cwd, workspace, branch, workspace_id,
    terminal_id, pane_id, awaiting_task, is_top, tier, about, task_id,
    request_id=None, request_job=None, mode=None,
) -> tuple:
    # `tier or None` rather than `tier`: an unset `--model` arrives as "" from the CLI just
    # as often as it arrives as None, and only NULL reads back as "no override was given".
    return (name, parent, role, tier or None, task, session_id, cwd, workspace, branch,
            workspace_id, terminal_id, pane_id, int(awaiting_task), int(is_top), about,
            task_id, now(), request_id, request_job, mode)


def create_agent(
    db: sqlite3.Connection,
    *,
    name: str,
    role: str,
    parent: Optional[str] = None,
    task: Optional[str] = None,
    session_id: Optional[str] = None,
    cwd: Optional[str] = None,
    workspace: Optional[str] = None,
    branch: Optional[str] = None,
    workspace_id: Optional[str] = None,
    terminal_id: Optional[str] = None,
    pane_id: Optional[str] = None,
    awaiting_task: bool = False,
    is_top: bool = False,
    tier: Optional[str] = None,
    about: Optional[str] = None,
    task_id: Optional[str] = None,
) -> sqlite3.Row:
    """Insert an agent row. Raises `sqlite3.IntegrityError` if the name is taken.

    Anything that might be racing another opener for the same name wants `claim_agent`
    instead — this one is for the case where the caller already knows the name is free.
    """
    db.execute(
        _INSERT_AGENT.format(or_ignore=""),
        _agent_values(name, role, parent, task, session_id, cwd, workspace, branch,
                      workspace_id, terminal_id, pane_id, awaiting_task, is_top, tier, about,
                      task_id),
    )
    db.commit()
    return get_agent(db, name)


def claim_agent(
    db: sqlite3.Connection,
    *,
    name: str,
    role: str,
    parent: Optional[str] = None,
    task: Optional[str] = None,
    session_id: Optional[str] = None,
    cwd: Optional[str] = None,
    workspace: Optional[str] = None,
    branch: Optional[str] = None,
    workspace_id: Optional[str] = None,
    terminal_id: Optional[str] = None,
    pane_id: Optional[str] = None,
    awaiting_task: bool = False,
    is_top: bool = False,
    tier: Optional[str] = None,
    about: Optional[str] = None,
    task_id: Optional[str] = None,
    request_id: Optional[str] = None,
    request_job: Optional[int] = None,
    mode: Optional[str] = None,
) -> bool:
    """Take the name, or find out somebody else already has it. -> did we get it?

    `agents.name` is a PRIMARY KEY, and that index is the only arbiter two concurrent
    openers of one workspace share. So the claim has to BE the insert: a
    `get_agent(...) or create_agent(...)` check-then-act is two statements with a race
    between them, and it lost that race about once in twenty-five workspace opens, with
    two faces: an IntegrityError, and a lost `created` count.

    False means join the winner rather than start a rival, which is the same "what is
    already there is somewhere to go" rule the rest of the workspace code follows.
    """
    cur = db.execute(
        _INSERT_AGENT.format(or_ignore="OR IGNORE"),
        _agent_values(name, role, parent, task, session_id, cwd, workspace, branch,
                      workspace_id, terminal_id, pane_id, awaiting_task, is_top, tier, about,
                      task_id, request_id, request_job, mode),
    )
    db.commit()
    return cur.rowcount == 1


def seed_capabilities(db: sqlite3.Connection, name: str, caps) -> None:
    """Record the capability set an agent was spawned with. Once, and never again.

    Two writes, and they say different things. The `capabilities` rows are what the agent
    HOLDS — a set that grants may add to later. `agents.seed_capabilities` is what the role
    said on the day it was made, which is the fact `restore` needs when it rebuilds a row
    and the fact nothing may edit; the `WHERE seed_capabilities IS NULL` is what makes
    "written once" a property of the store rather than a promise about callers.

    Called after the name is claimed, not inside the claim: the claim is the arbiter two
    concurrent spawners share and it stays one statement. A spawn that dies in between
    leaves a row with a NULL seed, which every reader already handles — it is the same
    shape as a row from before this column existed, and it derives the same set.
    """
    caps = sorted(set(caps))
    ts = now()
    db.execute("UPDATE agents SET seed_capabilities=? "
               "WHERE name=? AND seed_capabilities IS NULL", (" ".join(caps), name))
    for cap in caps:
        # HELD, never delegable. A worker seeded `write-tracked` that could not write
        # would defeat the point (§2.1), and a seed that arrived delegable-only would
        # cripple the agent while widening its children — the exact inversion.
        db.execute("INSERT OR IGNORE INTO capabilities"
                   "(agent, cap, delegable, held, granted_at) VALUES (?,?,0,1,?)",
                   (name, cap, ts))
    db.commit()


def reseed_capabilities(db: sqlite3.Connection, name: str, caps) -> int:
    """Put this agent's set back to the caps named, dropping everything else. -> grants dropped.

    `restore`'s write, and the only one that ever REMOVES a capability row. `cleanup` ends
    the grant lifetime and `restore` starts a fresh one (§2.1), so a restored agent comes
    back with its seed and nothing else — rehydrating grants would make a right that has no
    revoke effectively permanent.

    The count returned is what `restore` says out loud. A grant that vanishes silently is
    a narrowing nobody can act on, so the number of rows this deleted that were not the
    seed is part of the command's report, not an implementation detail.

    Deliberately NOT a re-derivation from the role: the caps passed in are the STORED seed
    (`agents.seed_capabilities`). A spawn seeds the full template now (§2.1), so for a row
    spawned since that change the stored seed and the template match; it still reads the
    stored seed because a LEGACY row narrowed by the old ∩-rule holds less than its template,
    and reseeding it from the template would silently widen it with no grant in the log.
    """
    caps = sorted(set(caps))
    dropped = len([r for r in
                   db.execute("SELECT cap, held, delegable FROM capabilities WHERE agent=?",
                              (name,))
                   if r["cap"] not in caps or not r["held"] or r["delegable"]])
    db.execute("DELETE FROM capabilities WHERE agent=?", (name,))
    ts = now()
    for cap in caps:
        db.execute("INSERT INTO capabilities(agent, cap, delegable, held, granted_at) "
                   "VALUES (?,?,0,1,?)", (name, cap, ts))
    db.commit()
    return dropped


def grant_capability(db: sqlite3.Connection, name: str, cap: str, *,
                     delegable: bool, granted_by: str, reason: Optional[str] = None,
                     commit: bool = True) -> None:
    """Write one granted capability row. The authorization happened in `Broker.grant`.

    UNION, never replacement. A `--delegable` grant over a cap the agent already holds
    leaves it held and adds the passable bit; a plain grant over a delegable-only cap adds
    the held bit and leaves the passable one. "Held" and "passable" are independent bits
    (§2.1), and `OR`-ing them is what makes that true of the row as well as of the prose —
    an assignment either way would silently take a capability away as the side effect of
    adding one.

    There is no removal counterpart, on purpose: no `sb revoke`, no TTL. The agent's
    lifecycle ends the grant, and `reseed_capabilities` is the only thing that unwrites it.

    `commit=False` leaves the row uncommitted for a caller that is inside `mutation()` —
    the grant and the signal telling its recipient commit as one (§2.1, C4).
    """
    db.execute(
        """INSERT INTO capabilities(agent, cap, delegable, held, granted_at, granted_by, reason)
           VALUES (?,?,?,?,?,?,?)
           ON CONFLICT(agent, cap) DO UPDATE SET
             delegable = delegable OR excluded.delegable,
             held      = held      OR excluded.held,
             granted_at = excluded.granted_at,
             granted_by = excluded.granted_by,
             reason     = excluded.reason""",
        (name, cap, 1 if delegable else 0, 0 if delegable else 1,
         now(), granted_by, reason))
    if commit:
        db.commit()


def held_capabilities(db: sqlite3.Connection, name: str) -> set:
    """What this agent may DO — the set `require_capability` reads.

    Only meaningful for a row that has been seeded — a NULL `seed_capabilities` means
    nobody has written these rows, and an empty set read here would be the substrate
    inventing a refusal for a row that predates it. The caller checks that first
    (`Broker._held_of`); this function just answers what the table says.
    """
    return {r["cap"] for r in
            db.execute("SELECT cap FROM capabilities WHERE agent=? AND held=1", (name,))}


def passable_capabilities(db: sqlite3.Connection, name: str) -> set:
    """What this agent may PASS DOWN with `sb grant` — held ∪ delegable-only.

    The second of the two read sites in the whole design, and there are exactly two: this
    one bounds the GRANT path (`Broker.grant`), and `held_capabilities` bounds the gate. The
    spawn no longer reads it — a spawn seeds the child its full role template (§2.1). A third
    site would be somebody deciding that "may pass it on" is close enough to "may do it".
    """
    return {r["cap"] for r in
            db.execute("SELECT cap FROM capabilities WHERE agent=?", (name,))}


def capability_rows(db: sqlite3.Connection, name: str) -> list[sqlite3.Row]:
    """Every capability row for this agent, provenance and all — for reporting, not deciding."""
    return db.execute(
        "SELECT * FROM capabilities WHERE agent=? ORDER BY cap", (name,)).fetchall()


def all_capabilities(db: sqlite3.Connection) -> dict[str, tuple[set, set]]:
    """Every agent's (held, delegable-only) sets, in one scan. The readout's read.

    `status.collect` needs this for the WHOLE fleet on every draw, and asking
    `held_capabilities` per row would be a query per agent on a board that redraws every
    two seconds. The split is the same one the two decision-time readers make — held is
    `held=1`, passable is every row — kept here as the two sets rather than as flags, so a
    renderer cannot accidentally read "may pass it down" as "may do it".
    """
    out: dict[str, tuple[set, set]] = {}
    for r in db.execute("SELECT agent, cap, held, delegable FROM capabilities"):
        held, deleg = out.setdefault(r["agent"], (set(), set()))
        if r["held"]:
            held.add(r["cap"])
        elif r["delegable"]:
            # DELEGABLE-ONLY, and the `elif` is what makes it that: a cap granted both ways
            # is held, and rendering it as a pass-through would tell the watcher this agent
            # cannot do the thing it can in fact do (§2.1 — the two bits are independent).
            deleg.add(r["cap"])
    return out


# ---------------------------------------------------------------------------
# Guidance cursors — the per-(agent, rule) repeat-policy state (spec §2.4)
# ---------------------------------------------------------------------------
#
# THE ROW IS THE CURSOR. Three functions, and no policy in any of them: which policy a rule
# carries, and what it means, is `guidance.py`'s — this file only records what was told to
# whom and when it stopped applying. That split is deliberate. `hooks._already_nudged` is
# the same fact for one hardcoded rule, and it reads the EVENT LOG for it precisely because
# there was no table; the moment a second rule existed, "was this one delivered?" needed a
# key, and the key is `(agent, rule_id)`.


def guidance_cursors(db: sqlite3.Connection, name: str) -> dict[str, sqlite3.Row]:
    """Every cursor this agent holds, by rule id. One query, not one per rule.

    Read whole because the resolver asks about every rule in the ledger on every turn: a
    query per rule would put the ledger's SIZE into the per-turn cost of a hook that is
    supposed to be free when it has nothing to say.
    """
    return {r["rule_id"]: r for r in
            db.execute("SELECT * FROM guidance WHERE agent=?", (name,))}


def record_guidance(db: sqlite3.Connection, name: str, rule_id: str) -> None:
    """This rule reached this agent, now. Sets the cursor and clears any `cleared_at`.

    UPSERT rather than INSERT OR REPLACE: the count has to survive the second delivery,
    and REPLACE would delete the row and write a fresh one with `deliveries` back at 1.
    """
    db.execute(
        "INSERT INTO guidance(agent, rule_id, delivered_at, deliveries, cleared_at) "
        "VALUES(?, ?, ?, 1, NULL) "
        "ON CONFLICT(agent, rule_id) DO UPDATE SET "
        "  delivered_at=excluded.delivered_at, deliveries=deliveries+1, cleared_at=NULL",
        (name, rule_id, now()),
    )
    db.commit()


def clear_guidance(db: sqlite3.Connection, name: str, rule_id: str) -> None:
    """The condition stopped holding: a `once-until-clear` rule may fire again.

    Only ever touches a cursor that is standing, so a clear on an already-cleared rule —
    which is every turn an agent spends in the ordinary state — writes nothing at all.
    That `WHERE cleared_at IS NULL` is what keeps the hook's cost zero on a quiet turn.
    """
    db.execute("UPDATE guidance SET cleared_at=? WHERE agent=? AND rule_id=? "
               "AND cleared_at IS NULL", (now(), name, rule_id))
    db.commit()


FORGOTTEN = "agent_forgotten"


def drop_agent(db: sqlite3.Connection, name: str) -> None:
    """Remove a row, and everything else keyed on the name.

    Two callers, and they mean different things by it. `Broker._release_name` undoes a
    claim whose spawn then failed — otherwise an agent that never started would hold its
    name against every later attempt. `Broker._forget_retired` means the other thing: this
    agent's workspace has been retired and deleted, so the row is the last trace of
    something that no longer exists anywhere (#77). Both want the same deletion, and both
    want the satellite rows below to go with it.

    The capability rows go with it. They are keyed on the NAME, and the name is about to be
    handed to a different agent — leaving them would let the next holder of it inherit a
    set nobody seeded for it, which is the one way a dropped row can still decide something.

    An agent that had a session is logged first, under no agent, so that its conversation
    can still be found.
    """
    row = get_agent(db, name)
    if row is not None and row["session_id"]:
        log_event(db, kind=FORGOTTEN, task_id=_value(row, "task_id"), commit=False,
                  **{k: _value(row, k) for k in (
                      "name", "session_id", "cwd", "created_at", "role", "parent", "branch",
                      "workspace", "about")})
    db.execute("DELETE FROM agents WHERE name=?", (name,))
    db.execute("DELETE FROM capabilities WHERE agent=?", (name,))
    # The guidance cursors go with them, by the same key and for the same reason: a name
    # about to be handed to a different agent must not hand it rules already marked as
    # delivered, or the next holder is silently born having "already been told".
    db.execute("DELETE FROM guidance WHERE agent=?", (name,))
    db.execute("DELETE FROM refreshes WHERE agent=?", (name,))
    db.commit()


def get_agent(db: sqlite3.Connection, name: str) -> Optional[sqlite3.Row]:
    return db.execute("SELECT * FROM agents WHERE name=?", (name,)).fetchone()


REFRESH_OPEN = (WRITING, REVIEW, SWAPPING, WAITING, UNCONFIRMED) = (
    "writing", "review", "swapping", "waiting", "unconfirmed")
# Seconds an agent that was asked for its handoff has to start its turn.
REFRESH_START = 30


def refreshing(db: sqlite3.Connection) -> dict[str, str]:
    """`{agent: state}` for every refresh of an agent's context that is still going."""
    try:
        return dict(db.execute(
            f"SELECT agent, state FROM refreshes WHERE state IN ({','.join('?' * 5)})",
            REFRESH_OPEN).fetchall())
    except sqlite3.OperationalError:            # a readonly reader of a store older than the table
        return {}


def refresh_stopped(agent: sqlite3.Row, record: dict) -> bool:
    """Did the agent end its turn without handing in the handoff it was asked for?"""
    return (record["state"] == WRITING and not record["preparing"]
            and agent["turn"] != TURN_WORKING and now() - record["at"] > REFRESH_START)


def refresh_of(db: sqlite3.Connection, name: str) -> Optional[dict]:
    """The last refresh of this agent's context, with its `state`."""
    try:
        row = db.execute("SELECT state, record FROM refreshes WHERE agent=?", (name,)).fetchone()
    except sqlite3.OperationalError:            # a readonly reader of a store older than the table
        return None
    return {**json.loads(row["record"]), "state": row["state"]} if row else None


def _write_refresh(db: sqlite3.Connection, name: str, record: dict) -> None:
    kept = {k: v for k, v in record.items() if k != "state"}
    db.execute("INSERT OR REPLACE INTO refreshes(agent, state, record, updated_at) "
               "VALUES(?,?,?,?)", (name, record["state"], json.dumps(kept), now()))


def begin_refresh(db: sqlite3.Connection, name: str, record: dict) -> bool:
    """Write a new refresh, unless one is still going."""
    with mutation(db):
        if name in refreshing(db):
            return False
        _write_refresh(db, name, record)
    return True


def change_refresh(db: sqlite3.Connection, name: str, states: Iterable[str],
                   **fields: Any) -> Optional[dict]:
    """Set `fields` on a refresh in one of `states`. -> the whole record, or None if it is not."""
    if (refresh_of(db, name) or {}).get("state") not in states:
        return None
    with mutation(db):
        record = refresh_of(db, name)
        if record is None or record["state"] not in states:
            return None
        record.update(fields)
        _write_refresh(db, name, record)
    return record


def past_sessions(db: sqlite3.Connection, name: str, created_at: int) -> list[dict]:
    """The conversations this agent has left, oldest first."""
    try:
        return [dict(r) for r in db.execute(
            "SELECT session_id, cwd, ended_at FROM past_sessions WHERE agent=? AND created_at=? "
            "ORDER BY ended_at, rowid", (name, created_at))]
    except sqlite3.OperationalError:            # a readonly reader of a store older than the table
        return []


def is_past_session(db: sqlite3.Connection, name: str, sid: str) -> bool:
    return db.execute("SELECT 1 FROM past_sessions WHERE agent=? AND session_id=?",
                      (name, sid)).fetchone() is not None


def leave_session(db: sqlite3.Connection, agent: sqlite3.Row, *, commit: bool = True) -> None:
    """Add the conversation this agent is in to the ones it has left."""
    db.execute("INSERT OR REPLACE INTO past_sessions(session_id, agent, created_at, cwd, ended_at) "
               "VALUES(?,?,?,?,?)", (agent["session_id"], agent["name"], agent["created_at"],
                                     agent["cwd"], now()))
    if commit:
        db.commit()


def return_to_session(db: sqlite3.Connection, sid: str, *, commit: bool = True) -> None:
    db.execute("DELETE FROM past_sessions WHERE session_id=?", (sid,))
    if commit:
        db.commit()


def move_session(db: sqlite3.Connection, name: str, sid: str) -> None:
    """Point this agent at the conversation it is in now, and keep the one it left."""
    with mutation(db):
        agent = get_agent(db, name)
        if agent["session_id"] and agent["session_id"] != sid:
            leave_session(db, agent, commit=False)
        return_to_session(db, sid, commit=False)
        db.execute("UPDATE agents SET session_id=? WHERE name=?", (sid, name))


def agent_by_session(db: sqlite3.Connection, session_id: str) -> Optional[sqlite3.Row]:
    """The agent that owns a Claude session id.

    NOT how identity is resolved — `Broker.whoami` matches on `HERDR_PANE_ID`, which is
    injected into every pane and therefore works before an agent has done anything and for
    agents we did not spawn. Session id is what `restore` resumes and what locates the
    on-disk transcript; it is recorded by `Broker._claim_session` on first call, so it is
    absent for exactly as long as it would take an identity lookup to need it.

    Kept as the reverse of that recording (a transcript path in hand, which agent is it?),
    and indexed for it. Nothing in the tree calls it today.
    """
    return db.execute(
        "SELECT * FROM agents WHERE session_id=? ORDER BY created_at DESC LIMIT 1",
        (session_id,),
    ).fetchone()


def attached_workspace(db: sqlite3.Connection, name: str) -> Optional[str]:
    """The workspace this agent is attached to, by NAME. None = attached to nothing.

    `agents.workspace` IS the attachment pointer (§2.2) — a single changeable name
    reference, not a structural consequence of being top — and this is the read that says
    so. The column is unchanged and every existing reader of it still reads the same
    thing; what changed is that `attach` may now move it after the spawn wrote it.
    """
    row = get_agent(db, name)
    return (row["workspace"] or None) if row is not None else None


def attach_workspace(
    db: sqlite3.Connection, name: str, workspace: Optional[str], *,
    branch: Optional[str] = None, checkout: Optional[str] = None,
    workspace_id: Optional[str] = None, commit: bool = True,
) -> None:
    """Point an agent at a workspace — the pointer and everything resolved through it.

    ONE STATEMENT, and that is the point of it being here rather than three
    `update_agent` calls: the pointer and the facts that resolve through it (the branch of
    that workspace's worktree, the checkout to run in, herdr's cached id for it) describe
    ONE place, and a row carrying half of a move names a place that does not exist.

    `commit=False` for a caller that is already inside `mutation()` — how the broker gets
    the move and the signal that announces it into one transaction.

    `branch` and `checkout` are written as given, NULL included: attaching to a bare
    workspace means no worktree and no checkout of its own, which is a value here.
    `workspace_id` is herdr's volatile cache and is written the same way — an id that
    belonged to the old workspace is worse than none.
    """
    db.execute(
        "UPDATE agents SET workspace=?, branch=?, workspace_id=?, "
        "cwd=COALESCE(?, cwd) WHERE name=?",
        (workspace, branch, workspace_id or None, checkout, name),
    )
    if commit:
        db.commit()


def agent_branch(db: sqlite3.Connection, name: str) -> Optional[str]:
    """The branch of the worktree this agent works in. None = it has no worktree.

    THE question the fork rule asks ("does my parent have a worktree?"), answered as a
    fact rather than by reading the workspace name — which says branch for one kind of
    space and says nothing at all for the other.

    RESOLVED THROUGH THE ATTACHMENT (§2.2). The branch belongs to the workspace now, so
    the workspace this agent is attached to is asked first and `agents.branch` is the
    back-compat read behind it: still written at spawn, still what answers for a row whose
    workspace has no row of its own (a store mid-migration), for a retired workspace whose
    branch was cleared with its checkout, and for an agent attached to nothing. The
    fallback only ever ADDS an answer — a workspace that states a branch always wins, and
    neither path can turn a worktree agent bare.
    """
    row = get_agent(db, name)
    if row is None:
        return None
    ws = row["workspace"]
    if ws:
        on = get_workspace(db, ws)
        if on is not None and _value(on, "branch"):
            return on["branch"]
    return row["branch"]


def workspace_branch(db: sqlite3.Connection, workspace: str) -> Optional[str]:
    """The branch of the worktree a NAMED workspace sits on. None = bare, or unknown.

    A property of the workspace, not of any one agent in it — which is now where it is
    STORED (§2.2) rather than something this function derives. The derivation is kept
    behind it, unchanged, and answers exactly the rows the column cannot yet: a store
    whose fill has not run, and a workspace name that has agent rows but no row of its own
    (`workspace_fill_gap`). Every agent in a worktree space shares its checkout, so the
    first row that recorded a branch answers for all of them.
    """
    on = get_workspace(db, workspace)
    if on is not None and _value(on, "branch"):
        return on["branch"]
    row = db.execute(
        "SELECT branch FROM agents WHERE workspace=? AND branch IS NOT NULL "
        "ORDER BY created_at LIMIT 1", (workspace,)
    ).fetchone()
    return row["branch"] if row else None


def known_workspace(db: sqlite3.Connection, workspace: str) -> bool:
    """Have we ever recorded an agent in this workspace?

    What tells "bare" apart from "never heard of it": `workspace_branch` returns None for
    both, and they deserve different answers — one is a place with no checkout, the other
    is a name we know nothing about.
    """
    return db.execute(
        "SELECT 1 FROM agents WHERE workspace=? LIMIT 1", (workspace,)
    ).fetchone() is not None


# ---------------------------------------------------------------------------
# Resolved identity: parent (§2.3)
# ---------------------------------------------------------------------------
#
# `agents.parent` is a MUTABLE column behind a THIN resolver. Thin is the whole
# specification: `current_parent` means exactly what `a["parent"]` meant before it existed
# — one equality read of one column, no derivation, no fallback, no second source of truth
# — because one of the six raw read sites CANNOT route through anything the broker owns.
#
# `hooks._has_live_child` is that site. The Stop hook runs in a process that must not
# import `broker` and must fail open, so its SQL is a deliberate raw `WHERE parent=?`. A
# resolver with any thickness at all — a join, an ancestry walk, a cache, a derived
# fallback — would make that copy WRONG the moment `parent` moved, and there is no place
# to fix it that the hook is allowed to reach. So the resolver bottoms out in the one
# column the hook can still query raw, and the hook keeps querying it raw.
#
# The torn-read rule for every reader of this column: ONE STATEMENT, or one snapshot.
# A single equality read observes the pre-state or the post-state of a re-parent `UPDATE`
# and never a mix; a multi-statement WALK over the column (`Broker._descendants`) needs
# `read_snapshot` around it, or it can see a row under its old parent and its new one in
# the same answer.


def current_parent(db: sqlite3.Connection, name: str) -> Optional[str]:
    """Who this agent reports to RIGHT NOW. None = root (or no such row).

    THE resolver for `parent`, and deliberately the whole of it. Read at the point of use
    rather than off a row fetched earlier in the call: that staleness is exactly what a
    mutable `parent` makes wrong, and `done`/`cleanup` are the two callers that must
    follow a change rather than a copy of the state before it.

    Torn-safe by shape: one statement, one row, one column.
    """
    row = db.execute("SELECT parent FROM agents WHERE name=?", (name,)).fetchone()
    return (row["parent"] or None) if row is not None else None


def current_parentage(db: sqlite3.Connection) -> dict:
    """`{name: (parent, is_top)}` for the whole store, in ONE statement.

    The bulk form of `current_parent`, for the readers that ask about every row at once
    (board rendering, `_root_of`). One statement rather than a walk per agent, and that is
    now load-bearing rather than merely cheap: a per-row walk over a moving column can see
    two different trees in one readout.

    `is_top` rides along and is NOT resolved — it is a one-time stamp and stays raw by
    design (§6.10). It is here only because the readers that want a parent want it in the
    same breath, and a second query for it would be a second snapshot.
    """
    return {r["name"]: (r["parent"], bool(r["is_top"]))
            for r in db.execute("SELECT name, parent, is_top FROM agents")}


@contextlib.contextmanager
def read_snapshot(db: sqlite3.Connection):
    """One consistent view of the store across SEVERAL reads.

    For the one reader that cannot be a single statement: a walk down `parent` asks the
    column once per level (`Broker._descendants`), and between two of those questions a
    re-parent can commit. Without this, the walk can miss a row entirely (moved out of a
    branch already visited) or return it twice (moved into one not yet visited) — a torn
    answer assembled from two different trees, which is what `cleanup` would then act on.

    `BEGIN DEFERRED` in WAL: the snapshot is taken at the first read and held to the end
    of the block. It takes no write lock, blocks no writer, and never upgrades — nothing
    inside may write.

    NESTING IS A NO-OP, not an error. A transaction already open on this connection is
    already a snapshot (or a writer's own consistent view), and joining it is the correct
    answer; `mutation` raises on nesting because a WRITE swept into someone else's
    half-written work is a different thing entirely.

    NEVER RAISES over the transaction itself. If `BEGIN` fails, the reads still happen —
    unsnapshotted, exactly as they did before this existed. A readout is not worth a
    crash, and the failure mode it guards against is rare and benign next to one.
    """
    if db.in_transaction:
        yield db
        return
    try:
        db.execute("BEGIN DEFERRED")
    except sqlite3.Error:
        yield db
        return
    try:
        yield db
    finally:
        try:
            db.commit()
        except sqlite3.Error:
            pass


def children_of(db: sqlite3.Connection, name: str) -> list[sqlite3.Row]:
    """This agent's direct children, oldest first.

    One statement, so it observes the pre-state or the post-state of a re-parent and never
    a mix. A CALLER that runs it repeatedly to walk a subtree gets no such guarantee for
    the walk as a whole — see `read_snapshot`, and `Broker._descendants` which uses it.
    """
    return db.execute(
        "SELECT * FROM agents WHERE parent=? ORDER BY created_at", (name,)
    ).fetchall()


def live_children_of(db: sqlite3.Connection, name: str) -> list[sqlite3.Row]:
    """The direct children whose work is still going. The rows a PROMOTE moves (§2.3).

    Deliberately the SAME predicate as `promote_children`'s `WHERE`, in the same
    transaction as it: the set that is signalled has to be exactly the set that moved, and
    two predicates that could drift apart would be a promote that told the wrong agents.

    Finished rows stay where they are. They report to nobody, nothing is waiting on their
    summaries, and moving an archived row up a level would rewrite history the event log
    is the record of.
    """
    return db.execute(
        f"SELECT * FROM agents WHERE parent=? AND state IN {LIVE_STATES} "
        f"AND ended_at IS NULL ORDER BY created_at", (name,)
    ).fetchall()


def promote_children(db: sqlite3.Connection, *, promoter: str,
                     new_parent: Optional[str], commit: bool = True) -> None:
    """Re-home a promoter's live children onto `new_parent`. THE topology write (§2.3, F2).

    The first `UPDATE agents SET parent` this codebase has ever had, and it is one
    statement on purpose. A torn intermediate is not merely prevented by the write lock —
    it has **no shape to take**: every reader of this column is a plain equality read
    (`current_parent`, `current_parentage`, `children_of`, `hooks._has_live_child`)
    and so observes the pre-state or the post-state, and the one
    multi-statement walk over it (`Broker._descendants`) holds a `read_snapshot`. NO ROW IS
    CREATED and no row is deleted; a set of pointers moves up one level.

    `new_parent=None` is legal and is not the top's case: a NON-top promoter that was
    spawned by the human has `parent IS NULL` itself, and its children simply inherit that
    — their `done` then takes the root branch and surfaces to the human. The TOP is refused
    a level up (`Broker.done`), because setting ITS children's parent to NULL would unhook
    the fleet from the row `top_agents` and `Broker._root_of` resolve against.

    ACYCLIC BY CONSTRUCTION, and more strongly than any move that could go downward: the
    new parent is an ancestor of every row moved, and a cycle would need it to sit BELOW
    one of them, which a tree forbids. Worth saying because `Broker._descendants` does not
    terminate on a cycle at all.

    `commit=False` for a caller inside `mutation()`: the topology write, the `done` it
    rides on and every signal it owes land together or not at all.
    """
    db.execute(
        f"UPDATE agents SET parent=? WHERE parent=? AND state IN {LIVE_STATES} "
        f"AND ended_at IS NULL", (new_parent, promoter),
    )
    if commit:
        db.commit()


def live_agents(db: sqlite3.Connection) -> list[sqlite3.Row]:
    return db.execute(
        f"SELECT * FROM agents WHERE state IN {LIVE_STATES} AND ended_at IS NULL"
    ).fetchall()


def live_tops(db: sqlite3.Connection) -> list[sqlite3.Row]:
    """`live_agents`, narrowed to the tops still up and ordered oldest first.

    The store keeps every top ever created, so the same query without the state and
    `ended_at` filters is a *history* — which is how `sb start` came to announce five
    finished tops as already running.

    THE FILTER IS THE STAMP, not the role string, and that is the whole point of this
    function. It asked for `role=?` until the day the top's role was renamed from
    `orchestrator` to `dispatcher`, and every row already in the store still said the old
    word — so the two tops running that afternoon went invisible, and the next bare `sb
    start` would have opened a third without the line telling the human how to get back to
    the one blocked and waiting on them. `is_top` is written by `_top` alone, backfilled
    once for the rows that predate the column, and it cannot go stale when a role is
    renamed, because it is not a name. Of the two facts, only the stamp decides anything,
    never the prompt.

    `parent IS NULL` stays alongside it. Every stamped row has always had it, so it selects
    nothing extra; it costs a term and it means a row that somehow carried the stamp under
    a parent cannot present itself as a top.

    Deliberately NOT fixed by migrating the stored role strings, though the machinery for a
    one-time fill is right there in `_BACKFILLS`. A running agent's row says the role it was
    spawned as, and it is still holding that role's prompt — rewriting `orchestrator` to
    `dispatcher` underneath it would make the board claim a relay-only agent where a
    working orchestrator is actually sitting, and it would have to guess `lead` or
    `dispatcher` for every historical row from a distinction nobody was recording. The role
    string is history and is read as history; everything that must be true NOW reads the
    stamp, or resolves the name through `[vocabulary] role_aliases` (`roles.get`).

    Still only the store's word. A row leaves `working` when the agent itself reports it,
    so a crashed one reads as live here forever; the caller is the one who has to ask
    herdr (see `Broker.running_tops`).
    """
    return db.execute(
        f"SELECT * FROM agents WHERE parent IS NULL AND is_top=1 "
        f"AND state IN {LIVE_STATES} AND ended_at IS NULL ORDER BY created_at"
    ).fetchall()


def set_state(db: sqlite3.Connection, name: str, state: str,
              commit: bool = True) -> None:
    """`commit=False` for a caller inside `mutation()` — see `put_message`.

    `done --preserve-children` is the caller that needs it: the state write is one of the
    four things (topology, `done` mail, state, signals) that has to land in one
    transaction, and a `set_state` that committed on its own would break the promote in
    half at exactly the point the signal rule exists to protect.
    """
    ended = now() if state in ("done", "failed") else None
    db.execute(
        "UPDATE agents SET state=?, ended_at=COALESCE(?, ended_at) WHERE name=?",
        (state, ended, name),
    )
    if commit:
        db.commit()


def set_turn(db: sqlite3.Connection, name: str, turn: Optional[str]) -> None:
    """Record that this agent's turn just started, just ended, or is unknown again.

    The write half of `agents.turn` — switchboard's own activity signal. Two callers on
    the happy path, both in `hooks.py`: the `UserPromptSubmit` hook writes TURN_WORKING,
    the `Stop` hook writes TURN_IDLE once it has decided to let the turn end. `None`
    clears the signal, which is what a restore does: a resumed session has taken no turn
    yet and the old row's word says nothing about it.

    Deliberately NOT folded into `set_state`. The two columns answer different questions
    (see the schema note) and every path that writes one would have to guess at the other:
    `sb done` writes a terminal `state` from inside a turn that is still running, and the
    turn does not end until the hook says so.

    Fails soft on a store too old to have the column, for `log_event`'s reason: this runs
    inside a hook, and a hook that raises is a hook that costs an agent its turn.
    """
    try:
        db.execute("UPDATE agents SET turn=? WHERE name=?", (turn, name))
        db.commit()
    except sqlite3.OperationalError:
        pass


def mode_of(row: sqlite3.Row) -> str:
    """How this agent works with Andrew: one of `MODES`."""
    return _value(row, "mode") or HANDS_FREE


def set_your_turn(db: sqlite3.Connection, name: str, said: Optional[str],
                  *, dismissed: bool = False) -> None:
    """Record that this agent waits on Andrew with `said`, or that it no longer does."""
    try:
        db.execute("UPDATE agents SET your_turn=?, your_turn_dismissed=? WHERE name=?",
                   (said, int(dismissed), name))
        db.commit()
    except sqlite3.OperationalError:
        pass


def update_agent(db: sqlite3.Connection, name: str, **fields: Any) -> None:
    allowed = {"session_id", "cwd", "workspace", "branch", "workspace_id", "terminal_id",
               "pane_id", "task"}
    bad = set(fields) - allowed
    if bad:
        raise ValueError(f"cannot update {bad}")
    if not fields:
        return
    sets = ", ".join(f"{k}=?" for k in fields)
    db.execute(f"UPDATE agents SET {sets} WHERE name=?", (*fields.values(), name))
    db.commit()


def mark_spawned(db: sqlite3.Connection, name: str) -> None:
    """The claim became a real agent: it is `working`, and it has not ended.

    Separate from `update_agent` because `state` and `ended_at` are deliberately NOT in
    that allowlist — nothing should be able to rewrite an end as a side effect of
    recording a pane id. This is the one narrow exception, and it exists because the row
    can be closed UNDER a spawn that is still in flight: `delegate` claims the row before
    herdr is called, `agent start` retries a flaky first attempt for seconds, and any
    `status.collect` in that window sees a running row herdr does not know yet and reaps
    it (`status._record_gone`). The reaper now holds off for the spawn window too, so this
    is the second of two guards rather than the only one — but it is the one that repairs
    a row already wrongly closed, which no reaper grace can do after the fact.

    Only ever called on the success path of a spawn, where `working` is the truth by
    construction: herdr has just returned an agent.
    """
    db.execute(
        "UPDATE agents SET state='working', ended_at=NULL WHERE name=?", (name,)
    )
    db.commit()


def next_seq(db: sqlite3.Connection, name: str) -> int:
    """The `--seq` for our next herdr state write.

    Must be strictly increasing per agent. herdr silently DROPS a stale or missing seq
    while still returning ok, so a mistake here shows up as a stale badge rather than an
    error. Scoped per (source, pane), so a plain per-agent counter is sufficient.
    """
    cur = db.execute(
        "UPDATE agents SET seq = seq + 1 WHERE name=? RETURNING seq", (name,)
    ).fetchone()
    db.commit()
    if cur is None:
        raise KeyError(f"no such agent: {name}")
    return cur["seq"]


# ---------------------------------------------------------------------------
# Workspaces
# ---------------------------------------------------------------------------
#
# The first first-class workspace entity in the store. Everything before it derived "the
# workspace" by grouping `agents` rows (`workspace_branch`, `known_workspace`), which
# cannot represent a workspace with no rows — a retired one, or a worktree nobody ever
# worked in — and has nowhere to put a fact about the workspace itself.


def get_workspace(db: sqlite3.Connection, name: str) -> Optional[sqlite3.Row]:
    return db.execute("SELECT * FROM workspaces WHERE name=?", (name,)).fetchone()


def all_workspaces(db: sqlite3.Connection) -> list[sqlite3.Row]:
    """Every workspace the table knows about, retired ones included.

    One of the three sources a workspace enumeration has to hold, and the only one that
    knows about a workspace with no worktree and no agent rows. Git knows the orphan
    worktree nobody was ever recorded in; `agents` knows the workspace that escaped this
    table. None of the three is a superset of the others.
    """
    return db.execute("SELECT * FROM workspaces ORDER BY name").fetchall()


def open_worktree_counts(db: sqlite3.Connection) -> dict[str, int]:
    """How many OPEN WORKTREES each agent has minted, in one scan. The readout's read.

    The already-available data D4 surfaces (spec §2.2). `created_by` is written by exactly
    one caller — the fork that mints a child's space (`broker._fork_for`) — so grouping by
    it answers "how many worktrees did this lead open" without a second source, and it
    keeps answering after the children it forked are gone, which is the honest reading: the
    worktree is still on disk.

    OPEN is `retired_at IS NULL AND checkout IS NOT NULL`, which is two facts and not one.
    A retired workspace's worktree has been taken away, and a BARE workspace never had one
    (`checkout` NULL is exactly what bare means, see the schema note) — the four
    orchestrators over one primary checkout are not four worktrees and must not count as
    them.

    One scan for the whole fleet, like `all_capabilities` and for the same reason: this
    runs on every draw of a board that redraws every two seconds.

    Fails soft on a store too old for the table, for `log_event`'s reason — a readout that
    dies on a store an older `sb` created is a readout you stop running. A reader's
    connection never migrates (`_connect_readonly`), so this is a real shape it will meet.
    """
    out: dict[str, int] = {}
    try:
        rows = db.execute(
            "SELECT created_by, COUNT(*) AS n FROM workspaces "
            "WHERE created_by IS NOT NULL AND retired_at IS NULL AND checkout IS NOT NULL "
            "GROUP BY created_by"
        ).fetchall()
    except sqlite3.OperationalError:
        return out
    for r in rows:
        out[r["created_by"]] = r["n"]
    return out


def record_workspace(
    db: sqlite3.Connection, name: str, checkout: Optional[str] = None, *,
    branch: Optional[str] = None, base_ref: Optional[str] = None,
    created_by: Optional[str] = None,
) -> None:
    """Write down what a workspace IS — on creation, and on every attach.

    A record of where the checkout *is*, not of where it once was, which is why attaching
    re-writes it rather than leaving the first answer standing. NULL is a value here like
    any other: passing it says "this workspace has no checkout of its own", which is what
    bare means.

    The three resource facts (§2.2) are NOT written on that rule, and the difference is
    deliberate. `checkout` is re-stated by every caller on every attach, so overwriting it
    with what the caller was just told is right. `branch`, `base_ref` and `created_by` are
    known to ONE caller at ONE moment — the fork that minted the workspace — and every
    attach afterwards passes nothing. Overwriting on the same rule would have the second
    attach erase the provenance the first recorded, so an omitted argument leaves what is
    there (`COALESCE`) and only a value given replaces one. Clearing them is retirement's
    job, where the worktree they describe stops existing.
    """
    db.execute(
        "INSERT INTO workspaces(name, checkout, branch, base_ref, created_by, created_at) "
        "VALUES(?,?,?,?,?,?) "
        "ON CONFLICT(name) DO UPDATE SET checkout=excluded.checkout, "
        "branch=COALESCE(excluded.branch, workspaces.branch), "
        "base_ref=COALESCE(excluded.base_ref, workspaces.base_ref), "
        "created_by=COALESCE(excluded.created_by, workspaces.created_by)",
        (name, checkout, branch, base_ref, created_by, now()),
    )
    db.commit()


def retire_workspace(db: sqlite3.Connection, name: str) -> None:
    """Stamp a workspace retired, clear its path and branch, and drop the retiring mark.

    The path goes because it is a record of where the checkout is, and after a retirement
    there is no checkout: leaving the old one behind would hand the next reader a path
    that re-validates as absent and reads as something still to clean up. The branch goes
    for that reason and no other — a retirement takes the worktree and the branch with it,
    so a name left standing here describes a ref that is gone. It does not demote the
    workspace to bare: `retired_at` is what says this one is not live, and an agent still
    pointing at the name goes on reading its branch off its own row (`agent_branch`).
    """
    db.execute(
        "UPDATE workspaces SET retired_at=?, checkout=NULL, branch=NULL, retiring=NULL, "
        "retiring_at=NULL WHERE name=?",
        (now(), name),
    )
    db.commit()


def forget_workspace(db: sqlite3.Connection, name: str) -> None:
    """Delete a retired workspace's row outright. The one DELETE this table has.

    Retirement was designed as a record of end-of-life and not a tombstone, and for a
    workspace that is reopened that is exactly right. What it was never designed to be is
    PERMANENT, and permanent is what it became: 111 of the 277 rows in the 2026-08-16
    census were retired, nothing in the codebase had ever deleted a `workspaces` row, and
    `sb workspace list` printed every one of them forever (#77).

    The caller is `Broker._forget_retired`, and it deletes the workspace's agent rows in
    the same breath. That pairing is the whole correctness argument and is not optional:
    `workspace_list` is a UNION of three sources, and the retired row is what SUPPRESSES
    the `agents`-derived reading of the same name. Delete the row on its own and
    `_recorded_path` answers from the agent rows instead, pointing at the checkout that
    was deleted — so the name comes straight back as `absent`, indistinguishable from real
    work still to clean up, and the sweep then holds it forever on "no workspace called
    'x' is recorded". That was measured in an isolated clone before this was written, and
    it is why this function is not safe to call by itself.

    `messages` and `events` are deliberately left alone. Neither is keyed on this table,
    both are history rather than state, and a message from a forgotten agent to a live one
    is part of the LIVE one's record — see the `capabilities` comment in the schema for
    the same rule stated from the other side.
    """
    db.execute("DELETE FROM workspaces WHERE name=?", (name,))
    db.commit()


def reopen_workspace(
    db: sqlite3.Connection, name: str, checkout: Optional[str] = None, *,
    branch: Optional[str] = None, base_ref: Optional[str] = None,
    created_by: Optional[str] = None,
) -> None:
    """Make a retired workspace live again, at wherever its checkout is now.

    Retirement is not a tombstone on the name — the name is identity, and a person who
    types it again means the workspace they are naming.

    The resource facts follow the same `COALESCE` rule as `record_workspace`, and a reopen
    is the one place it earns its keep twice over: retirement cleared the branch because
    the ref was gone, and the attach that reopens the name is the caller that knows what
    the new one is.
    """
    db.execute(
        "INSERT INTO workspaces(name, checkout, branch, base_ref, created_by, created_at) "
        "VALUES(?,?,?,?,?,?) "
        "ON CONFLICT(name) DO UPDATE SET checkout=excluded.checkout, retired_at=NULL, "
        "branch=COALESCE(excluded.branch, workspaces.branch), "
        "base_ref=COALESCE(excluded.base_ref, workspaces.base_ref), "
        "created_by=COALESCE(excluded.created_by, workspaces.created_by)",
        (name, checkout, branch, base_ref, created_by, now()),
    )
    db.commit()


def claim_retiring(db: sqlite3.Connection, name: str, owner: str) -> bool:
    """Take the retiring mark, or find out somebody else already holds it. -> did we?

    The same shape as `claim_agent`, for the same reason: a `get_workspace(...) is None`
    check followed by an `UPDATE` is two statements with a race between them, and this one
    guards a destructive command. The claim IS the write — `WHERE retiring IS NULL` — and
    `rowcount` is the arbiter, so of two invocations arriving together exactly one gets 1.

    The mark records its OWNER rather than being a flag, so a losing invocation cannot
    release a mark it never held (see `release_retiring`). It is still not a lock and no
    lock verb enters the tree for it: a workspace is non-exclusive as deliberate policy
    (`Broker._refuse_retiring`), and one path is no reason to teach the rest of the
    codebase a rule it does not otherwise follow.

    False for a workspace with no row at all, which is a caller that skipped
    `record_workspace` — nothing here invents a row for a workspace nobody has recorded.
    """
    cur = db.execute(
        "UPDATE workspaces SET retiring=?, retiring_at=? WHERE name=? AND retiring IS NULL",
        (owner, now(), name),
    )
    db.commit()
    return cur.rowcount == 1


def release_retiring(db: sqlite3.Connection, name: str, owner: str) -> bool:
    """Clear a retiring mark we hold. -> was it ours to clear?

    Only ever clears, and never restores an earlier value: there is one mark, its rollback
    is the owner's, and a mark held by somebody else is left exactly where it is.
    """
    cur = db.execute(
        "UPDATE workspaces SET retiring=NULL, retiring_at=NULL WHERE name=? AND retiring=?",
        (name, owner),
    )
    db.commit()
    return cur.rowcount == 1


# What re-validating a recorded checkout can conclude. Three answers, not a boolean: a
# path that is simply GONE is a resolved answer — nothing is there, so nothing can be lost
# — while a path that resolves to something unintelligible is not an answer at all. One
# boolean collapses those, and collapsing them makes the cheapest safe path refuse on
# precisely the workspaces it was written for: every path in the store is a filled-in one,
# and six of them point at directories that no longer exist.
CHECKOUT_OK = "ok"
CHECKOUT_ABSENT = "absent"
CHECKOUT_UNUSABLE = "unusable"


def checkout_verdict(path: Optional[str], cwd: Optional[Path] = None) -> str:
    """Re-validate a recorded checkout path against git. The record proposes; git decides.

    A path on a workspace row was derived once, at migration time, from rows that had no
    idea they were describing a checkout — so it is a candidate and never a live fact.
    This is what every use of it goes through first:

    - `CHECKOUT_OK` — the directory is there and `git worktree list` reports it as a
      worktree of this repo.
    - `CHECKOUT_ABSENT` — nothing is at that path. A *resolved* answer: the workspace's
      checkout is already gone, which is a route (deregister the worktree, delete the
      branch) rather than a refusal.
    - `CHECKOUT_UNUSABLE` — anything else. A path that is not a worktree of this repo, a
      directory that cannot be read, a path that is not a directory, no path at all on a
      workspace that is not bare, or a git that would not answer. This is where "unknown
      is not empty" keeps its full force, and a caller that cannot tell refuses.

    "A git that would not answer" includes one that never answers: this call is bounded
    like every other subprocess in this command, because the alternative to a refusal here
    is not a wrong verdict but no verdict at all — a hung git hanging the whole command,
    which for the destructive caller means hanging it before it has decided anything.

    `cwd` is where git is asked from, and it is deliberately not the path being validated:
    a directory that turns out to be a checkout of some OTHER repo would happily report
    itself as a worktree of itself.

    A bare workspace never reaches here. Its NULL path is read off the row as the fact it
    is, before any of this; a NULL arriving here is a workspace with nothing recorded,
    which is the third verdict.
    """
    if not path:
        return CHECKOUT_UNUSABLE
    p = Path(path)
    if not p.exists():
        return CHECKOUT_ABSENT
    if not p.is_dir():
        return CHECKOUT_UNUSABLE
    try:
        resolved = p.resolve()
    except (OSError, RuntimeError):            # unreadable, or a symlink loop
        return CHECKOUT_UNUSABLE
    try:
        out = subprocess.run(
            ["git", "worktree", "list", "--porcelain"],
            cwd=str(cwd) if cwd else None, capture_output=True, text=True,
            timeout=_SUBPROCESS_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError):
        return CHECKOUT_UNUSABLE               # unrunnable or hung is not the answer "no"
    if out.returncode != 0:
        return CHECKOUT_UNUSABLE               # no answer is not the answer "no"
    for line in out.stdout.splitlines():
        if not line.startswith("worktree "):
            continue
        try:
            if Path(line[len("worktree "):]).resolve() == resolved:
                return CHECKOUT_OK
        except (OSError, RuntimeError):
            continue
    return CHECKOUT_UNUSABLE


def workspace_fill_gap(db: sqlite3.Connection) -> Optional[str]:
    """Why this store cannot be asked about workspaces yet, or None when it can.

    The `workspaces` table is filled exactly once, from `agents.cwd`, and that input is
    not durable: anything that empties or rebuilds the store between this code shipping
    and the first `sb` that runs the fill leaves the fill permanently unperformed, and
    every workspace that predates the table unrecorded forever. Nothing recovers that
    except running it again by hand.

    What makes it *legible* is that the fill records its own completion. Without asking,
    an unfilled store and a store with genuinely no workspaces are the same empty query —
    so a destructive command that inferred "unrecorded" from an empty table would refuse
    every real workspace while reporting nothing wrong. Anything about to act on the
    absence of a workspace row asks this first and refuses with what it says.
    """
    if _backfill_recorded(db, "workspaces"):
        return None
    return (
        "the workspaces table has never been filled in from the agent rows, so this store"
        "\ncannot say which workspaces predate it — and an empty answer here is not the"
        "\nsame as no workspaces. Run any `sb` command that opens the store for writing"
        "\n(`sb status` will do) to fill it, and if that does not, the agent rows it"
        "\nderives from are gone and the workspaces have to be re-recorded by hand."
    )


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------


def put_message(
    db: sqlite3.Connection,
    *,
    from_agent: str,
    to_agent: str,
    kind: str,
    body: str,
    reply_to: Optional[int] = None,
    needs_reply: bool = False,
    no_reply: bool = False,
    commit: bool = True,
) -> int:
    # `failed` is the one kind no agent writes: `status._record_gone` writes it about an
    # agent that died, under that agent's name, so its parent hears about it through the
    # mailbox a `done` would have used. It is a separate word from `done` on purpose —
    # `status`'s summaries are the `done` rows, and a failure must never be readable as
    # something the agent reported.
    #
    # `signal` is the same argument one step further: a MUTATION signal (§2.1, C4) —
    # somebody changed this agent's rights, workspace or place in the tree, and it is being
    # told. Its own kind, and not `tell`, for two structural reasons rather than for
    # tidiness. It is exempt from the envelope digest by SHAPE: the digest reads `done`
    # rows, so news about a state change can never be merged into a count of finished
    # children. And it joins `broker.HELD_RING_KINDS`, which is what makes its doorbell
    # coalesce like a `done` burst instead of ringing once per grant.
    #
    # `request` is a person's text sent from the New task box. It is never pasted inline, so
    # `read_at` says exactly whether the agent has read it and Undo can still take it back.
    #
    # `commit=False` writes the row inside the caller's `mutation()` transaction, so the
    # mutation and the message it owes land together or not at all.
    if kind not in ("ask", "tell", "done", "failed", "signal", "request"):
        raise ValueError(f"bad message kind: {kind}")
    # A live fleet may briefly run this code against a store from before this additive
    # column was introduced. `connect()` normally migrates it in place; retaining the old
    # INSERT shape here keeps ordinary callers usable during a degraded read/write window.
    fields = "from_agent, to_agent, kind, body, reply_to, needs_reply"
    values = [from_agent, to_agent, kind, body, reply_to, 1 if needs_reply else 0]
    if "no_reply" in _columns(db, "messages"):
        fields += ", no_reply"
        values.append(1 if no_reply else 0)
    fields += ", created_at"
    values.append(now())
    cur = db.execute(
        f"INSERT INTO messages ({fields}) VALUES ({','.join('?' for _ in values)})",
        values,
    )
    # Somebody has now given this agent something, which is the whole of what
    # `agents.awaiting_task` records. Cleared HERE rather than in `Broker.tell`, because
    # `ask` and `interrupt` write their rows themselves and would each have to remember;
    # a bit three call sites clear by hand is a bit that goes stale at the fourth.
    #
    # EXCEPT a mutation signal, which is the one kind that is not somebody giving this
    # agent something to do. A grant, a re-attach or a promote is news about the agent, and
    # an agent still holding its placeholder task has been told nothing about what to work
    # on. Clearing the bit there would take away the excuse for being idle that
    # `status`/`hooks` read it for, and report an agent waiting for its first instruction
    # as stalled.
    if kind != "signal":
        db.execute("UPDATE agents SET awaiting_task=0 WHERE name=?", (to_agent,))
    mid = int(cur.lastrowid)
    # Into the one event log too, whole: the message row is current state (read, delivered,
    # undeliverable) and this is the history — who told whom what, and how (v2 §13). Under
    # the SENDER, who is the one acting; the messages half of `status._last_activity`
    # already counts every row it sends, at this same timestamp.
    log_event(db, kind="message", agent=from_agent, commit=False, id=mid, to=to_agent,
              message_kind=kind, body=body, reply_to=reply_to,
              needs_reply=bool(needs_reply), no_reply=bool(no_reply))
    if commit:
        db.commit()
    return mid


def withdraw_message(db: sqlite3.Connection, mid: int) -> bool:
    """Take back a message nobody has read. -> False when it was read first."""
    cur = db.execute("DELETE FROM messages WHERE id=? AND read_at IS NULL", (mid,))
    db.commit()
    return cur.rowcount == 1


def unread_for(db: sqlite3.Connection, name: str, *, mark: bool = True) -> list[sqlite3.Row]:
    """All unread messages, marked read in one shot.

    Returning everything at once rather than one-at-a-time is deliberate: a per-message
    loop costs the agent a turn each, and turns are the expensive thing (C0).
    """
    rows = db.execute(
        "SELECT * FROM messages WHERE to_agent=? AND read_at IS NULL ORDER BY id", (name,)
    ).fetchall()
    if rows and mark:
        db.execute(
            "UPDATE messages SET read_at=? WHERE to_agent=? AND read_at IS NULL",
            (now(), name),
        )
        db.commit()
    return rows


def undelivered(db: sqlite3.Connection, *, exclude: Iterable[str] = ()) -> list[sqlite3.Row]:
    """Messages written but never announced, oldest first. Says nothing about read.

    A message is only 'delivered' once we have rung the target's doorbell. We hold the
    ring back while the target is mid-turn, because `agent prompt` INTERLEAVES — it is
    injected into the current turn rather than queued after it — so ringing a working
    agent interrupts whatever it was doing.

    This answers "did our doorbell ring?", which is a question about US and is the right
    one for a sender checking its own send (`sb tell`'s report): a message written a
    moment ago cannot have been read yet, so there the two predicates coincide. It is the
    WRONG one for anything asking whether the target knows — use `unseen` for that.

    `exclude` is for addresses that are not agents and have no doorbell. The human is the
    only one: nothing is addressed to them any more (they have no mailbox — see
    broker.block), but a store written before that still holds such rows, and no ring was
    ever going to come for them. Passed in rather than written here because what the human
    is CALLED is `[vocabulary]`.
    """
    return _pending(db, exclude=exclude)


def unseen(db: sqlite3.Connection, *, exclude: Iterable[str] = ()) -> list[sqlite3.Row]:
    """Messages the target has no way of knowing about: never announced AND never read.

    The two come apart the moment an agent runs `sb inbox` of its own accord instead of
    waiting to be rung. It is mid-turn, so the doorbell is held back; it reads the mail
    anyway; `read_at` is set and `delivered_at` stays NULL — forever, because the ring
    those rows were owed is the ring that would have cleared it. Every one of them is
    still `undelivered`, and not one of them is news to the agent.

    So this is the predicate for anyone acting on the agent's behalf. Ringing on
    `delivered_at` alone costs the agent a whole turn to discover an empty inbox, and
    `Broker._ring` unblocks before it prompts — so a ring for mail already read puts an
    agent that stopped to ask a person back to `working` and drops it off
    `sb status --needs-me`, with the question never reaching anyone.
    """
    return _pending(db, exclude=exclude, unread_only=True)


def unseen_for(db: sqlite3.Connection, name: str) -> list[sqlite3.Row]:
    """Unannounced, unread mail for one recipient, oldest first."""
    return db.execute(
        "SELECT * FROM messages WHERE to_agent=? AND delivered_at IS NULL "
        "AND read_at IS NULL ORDER BY id",
        (name,),
    ).fetchall()


def _pending(
    db: sqlite3.Connection, *, exclude: Iterable[str], unread_only: bool = False
) -> list[sqlite3.Row]:
    """Shared body of `undelivered`/`unseen` — one predicate apart, oldest first."""
    names = list(exclude)
    holes = ",".join("?" * len(names))
    return db.execute(
        "SELECT * FROM messages WHERE delivered_at IS NULL"
        + (" AND read_at IS NULL" if unread_only else "")
        + (f" AND to_agent NOT IN ({holes})" if names else "")
        + " ORDER BY id",
        names,
    ).fetchall()


def mark_collected(db: sqlite3.Connection, mid: int) -> None:
    """One message, both read and announced — because it is neither, and never will be.

    An answer to a pending `ask` is collected by the blocked caller as that call's return
    value. There is no doorbell to ring and no inbox visit to wait for, so leaving the row
    unread would pin the asker (`cleanup` refuses to close an agent holding unread mail)
    and leaving it undelivered would have `flush_pending` ring for it later.
    """
    db.execute(
        "UPDATE messages SET read_at=COALESCE(read_at, ?), "
        "delivered_at=COALESCE(delivered_at, ?) WHERE id=?",
        (now(), now(), mid),
    )
    db.commit()


def mark_messages_collected(db: sqlite3.Connection, ids: Iterable[int]) -> int:
    """Mark the exact messages carried inline as both announced and read."""
    mids = list(ids)
    if not mids:
        return 0
    holes = ",".join("?" * len(mids))
    stamp = now()
    cur = db.execute(
        f"UPDATE messages SET read_at=COALESCE(read_at, ?), "
        f"delivered_at=COALESCE(delivered_at, ?) WHERE id IN ({holes})",
        (stamp, stamp, *mids),
    )
    db.commit()
    return cur.rowcount


def mark_unannounceable(db: sqlite3.Connection, mid: int) -> None:
    """Announced-as-far-as-anyone-ever-will-be, but still unread — and still readable.

    The half-way state `mark_collected` is too strong for. A finished agent whose name
    herdr has evicted can never be rung again (`Broker._finished_and_unreachable`), so
    every trigger that chases un-announced mail — `flush_pending` on every `sb` command,
    and the collector's doorbell every ten seconds — is chasing a ring that cannot happen.
    Stamping `delivered_at` is what takes those rows out of `unseen()` and out of
    `status._undelivered_counts`, which is the whole of "stop retrying".

    `read_at` is deliberately left alone. The pane is still open, so a person can put a
    turn back into it and that agent's own `sb inbox` still finds the mail waiting —
    reading it is the one thing that never stopped working. Marking it read here would
    destroy the only remaining way it gets read.
    """
    db.execute("UPDATE messages SET delivered_at=COALESCE(delivered_at, ?) WHERE id=?",
               (now(), mid))
    db.commit()


def mark_undeliverable(db: sqlite3.Connection, mid: int) -> None:
    """Nobody can ever deliver this, and nobody was ever going to read it.

    The end of the line for mail addressed to an agent whose turn has ended and whose pane
    is GONE — `mark_unannounceable` is the softer version for a pane that is still open,
    where a person can put a turn back in and the agent's own `sb inbox` is still a real
    way for the message to be read. Once the pane has gone there is no inbox to open, and
    the row's only remaining effect was on a person: `status._unread_counts` counts
    `read_at IS NULL`, so it kept the recipient in NEEDS YOU forever with nothing anyone
    could do to clear it (filed as `2026-08-09-233230`). This is what clears it.

    `read_at` is deliberately NOT set, and that is the difference from `mark_collected`,
    which is what this used to do. Marking it read would be a lie about a message nobody
    read, and it would cost the two places it can still be seen: `sb inspect <agent>`
    lists unread mail with its body, and `sb restore` brings back an agent whose own
    `sb inbox` (`unread_for`) then hands it over. Both still work. The message stops being
    a demand on the human; it does not stop existing.

    `delivered_at` is stamped for the reason `mark_unannounceable` stamps it: it is what
    takes the row out of `unseen()`, and so out of `flush_pending` and the collector's
    doorbell, which is the whole of "stop retrying".
    """
    db.execute(
        "UPDATE messages SET delivered_at=COALESCE(delivered_at, ?), "
        "undeliverable_at=COALESCE(undeliverable_at, ?) WHERE id=?",
        (now(), now(), mid),
    )
    db.commit()


def reannounce_for(db: sqlite3.Connection, name: str) -> int:
    """Put this agent's held backlog back in `unseen()`. -> how many rows moved.

    The inverse of the two holds above, and `restore`'s alone. Mail for an agent with no
    pane is stamped `delivered_at` so the doorbell stops chasing a ring that cannot happen
    (`mark_unannounceable`, `mark_undeliverable`) — a claim about the PANE, not about the
    agent, and a restored agent has a pane again. Un-stamping is what makes the backlog
    news once more, so `flush_pending` announces it instead of leaving a returning agent
    to think of running `sb inbox` for itself (migration_sb_v2.md §9: "Messages and
    answers held for a non-live agent are delivered on restore").

    `read_at IS NULL` is the whole scope. A message the agent already read is not news, and
    re-announcing it would cost it a turn to find nothing new — the mistake `unseen` exists
    to avoid.
    """
    cur = db.execute(
        "UPDATE messages SET delivered_at=NULL, undeliverable_at=NULL "
        "WHERE to_agent=? AND read_at IS NULL "
        "AND (delivered_at IS NOT NULL OR undeliverable_at IS NOT NULL)",
        (name,),
    )
    db.commit()
    return cur.rowcount


def mark_delivered(db: sqlite3.Connection, to_agent: str,
                   ids: Optional[Iterable[int]] = None, *, commit: bool = True) -> int:
    """Stamp this agent's unannounced mail as announced, or only `ids` of it."""
    mids = None if ids is None else list(ids)
    only = "" if mids is None else f" AND id IN ({','.join('?' * len(mids))})"
    cur = db.execute(
        "UPDATE messages SET delivered_at=? WHERE to_agent=? AND delivered_at IS NULL" + only,
        (now(), to_agent, *(mids or ())),
    )
    if commit:
        db.commit()
    return cur.rowcount


def release_delivery(db: sqlite3.Connection, ids: Iterable[int]) -> None:
    """Undo `mark_delivered` for a send that failed, inside the caller's transaction."""
    db.executemany("UPDATE messages SET delivered_at=NULL WHERE id=? AND read_at IS NULL",
                   [(i,) for i in ids])


def set_wait(db: sqlite3.Connection, name: str, mode: str,
             cohort: Optional[Iterable[str]] = None,
             resumed: Optional[Iterable[str]] = None) -> None:
    """Record one wait, rechecking the cohort under the watermark's own write lock.

    `resumed` names the members the CALLER proved are working again despite a terminal row
    — a child that reported `done` and was then told something, whose row nothing rewrites
    until the child itself runs an `sb` command (`Broker._still_going` is where that proof
    is made, and why it cannot be made here: it needs herdr, and this holds a write lock).
    For those names the state columns are known to be stale, so judging them by the two
    columns below would refuse exactly the cohort the caller just validated.

    They are still rechecked, on the one signal this transaction can trust: `turn`, which
    the agent's own `Stop` hook writes at the end of a turn. A resumed child whose turn has
    since ended reads `idle` here and the wait is refused, which is the same race the
    stored-state recheck below closes for an ordinary live child.

    ONE NARROWER WINDOW SURVIVES, and it is stated rather than chased. `sb done` writes the
    state synchronously; the `Stop` hook writes `turn` afterwards, from its own process, so
    the two are never one edge. A resumed child that reports between the caller's check and
    this one therefore still reads `working` here, the wait is accepted, and its result is
    already under the watermark — so nothing wakes the parent until `wake_expired_waits`
    pings it. How wide that window is has not been measured and no number is claimed for it;
    what bounds the cost is that it is self-healing, which is why the cheaper recheck is
    taken: a rare low-impact issue does not justify a large complex fix merely
    because it can be imagined.
    """
    if mode not in ("background", "any", "all"):
        raise ValueError(f"bad wait mode: {mode}")
    cohort_names = list(cohort or ())
    resumed_names = set(resumed or ())
    members = None if mode == "background" else json.dumps(cohort_names)
    db.execute("BEGIN IMMEDIATE")
    try:
        # Recheck under the same write lock as the message watermark. A child that
        # finishes between the broker's validation and this snapshot must make the wait
        # fail, not become an old result the new wait can never observe.
        for child_name in cohort_names:
            child = db.execute(
                "SELECT parent, state, ended_at, turn FROM agents WHERE name=?",
                (child_name,),
            ).fetchone()
            if child is None or child["parent"] != name:
                raise ValueError(f"{child_name} is no longer a live direct child of {name}")
            still_live = (child["turn"] == TURN_WORKING if child_name in resumed_names
                          else (child["state"] in LIVE_STATES
                                and child["ended_at"] is None))
            if not still_live:
                raise ValueError(f"{child_name} is no longer a live direct child of {name}")
        watermark = db.execute("SELECT COALESCE(MAX(id), 0) n FROM messages").fetchone()["n"]
        db.execute(
            "UPDATE agents SET wait_mode=?, wait_cohort=?, wait_started_at=?, "
            "wait_after_id=? WHERE name=?",
            (mode, members, now(), watermark, name),
        )
        db.commit()
    except BaseException:
        db.rollback()
        raise


def clear_wait(db: sqlite3.Connection, name: str, *, commit: bool = True,
               expected_started_at: Optional[int] = None) -> bool:
    """Clear one wait, optionally only if it is still the declaration the caller read."""
    where = "name=?" if expected_started_at is None else "name=? AND wait_started_at=?"
    args = ((name,) if expected_started_at is None else (name, expected_started_at))
    changed = db.execute(
        "UPDATE agents SET wait_mode=NULL, wait_cohort=NULL, wait_started_at=NULL, "
        "wait_after_id=NULL "
        f"WHERE {where}", args).rowcount
    if commit:
        db.commit()
    return bool(changed)


def wait_for(db: sqlite3.Connection, name: str) -> Optional[dict]:
    row = get_agent(db, name)
    if row is None or "wait_mode" not in row.keys() or not row["wait_mode"]:
        return None
    try:
        cohort = json.loads(row["wait_cohort"]) if row["wait_cohort"] else []
    except (TypeError, ValueError):
        cohort = []
    return {"mode": row["wait_mode"], "cohort": cohort,
            "started_at": row["wait_started_at"],
            "after_id": row["wait_after_id"] or 0}


def get_message(db: sqlite3.Connection, mid: int) -> Optional[sqlite3.Row]:
    return db.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()


# ---------------------------------------------------------------------------
# Questions
# ---------------------------------------------------------------------------

# The three words `questions.state` holds. Spelled once, here, for `[states]`' reason: the
# writer and every reader have to agree on them and two spellings is how they come apart.
Q_OPEN, Q_RESOLVED, Q_WITHDRAWN = "open", "resolved", "withdrawn"

# What `target` holds when the question is for a person. The same string `broker.HUMAN` is,
# and deliberately: an answer routed by name must be able to tell "the human" from an agent
# called anything else, and there is exactly one name that is not an agent's.
Q_HUMAN = "human"


def create_question(db: sqlite3.Connection, *, asker: str, target: str,
                    body: str, target_literal: Optional[str] = None,
                    parts: Optional[dict] = None, task_id: Optional[str] = None,
                    commit: bool = True) -> int:
    """Record an open Question. -> its id.

    `target` is already RESOLVED — `human`, or an agent name — because resolving `parent`
    is the broker's job and the column is an address (see the schema note).
    """
    cur = db.execute(
        "INSERT INTO questions (asker, target, target_literal, body, state, created_at, "
        "parts, task_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (asker, target, target_literal or target, body, Q_OPEN, now(),
         None if parts is None else json.dumps(parts), task_id))
    if commit:
        db.commit()
    return int(cur.lastrowid)


def get_question(db: sqlite3.Connection, qid: int) -> Optional[sqlite3.Row]:
    return db.execute("SELECT * FROM questions WHERE id=?", (qid,)).fetchone()


def end_question(db: sqlite3.Connection, qid: int, *, state: str,
                 answer: Optional[str] = None, by: Optional[str] = None,
                 commit: bool = True) -> None:
    """Move an open Question to `resolved` or `withdrawn`. Only that.

    The answer text is stored beside the state rather than sent and forgotten: the message
    it is also delivered as can be read, archived or lost with the agent, and the record of
    what was actually answered belongs with the question it answered.
    """
    db.execute(
        "UPDATE questions SET state=?, answer=COALESCE(?, answer), resolved_at=?, "
        "resolved_by=? WHERE id=?", (state, answer, now(), by, qid))
    if commit:
        db.commit()


def escalate_question(db: sqlite3.Connection, qid: int) -> None:
    """Repoint an open Question at the human, and stamp when.

    The whole of escalation (#325: "`escalate` = re-ask the human", and
    escalation-as-retargeting is explicitly not in scope). The row keeps its id, its asker
    and its body, so the question a person answers is the one that was asked.
    """
    db.execute("UPDATE questions SET target=?, escalated_at=? WHERE id=?",
               (Q_HUMAN, now(), qid))
    db.commit()


def askers_awaiting_an_agent(db: sqlite3.Connection,
                             only: Optional[str] = None) -> set[str]:
    """Agents with an open Question aimed at ANOTHER AGENT that could still answer it.

    The agent-targeted half of `open_questions_by_asker`, and it exists for the same
    reason: an obligation held against somebody who can never discharge it explains
    nothing. So the join requires BOTH ends to be live — an asker whose row has ended is
    not waiting (#325's dead-asker rule), and a target whose row has ended will never
    answer, which is the condition `hooks`/`status._awaiting_reply` already applies to an
    unanswered `--needs-reply` message.

    Never raises on a store that predates the table, for `open_questions_by_asker`'s reason.
    """
    scope = " AND q.asker = ?" if only is not None else ""
    params: list[Any] = [Q_OPEN, Q_HUMAN] + ([only] if only is not None else [])
    try:
        rows = db.execute(
            "SELECT q.asker AS asker FROM questions q "
            " JOIN agents a ON a.name = q.asker "
            " JOIN agents t ON t.name = q.target "
            f" WHERE q.state = ? AND q.target <> ? AND a.ended_at IS NULL "
            f"   AND t.ended_at IS NULL{scope}", params).fetchall()
    except sqlite3.OperationalError:            # a store older than the table
        return set()
    return {r["asker"] for r in rows}


def open_questions(db: sqlite3.Connection, *, asker: Optional[str] = None,
                   target: Optional[str] = None) -> list[sqlite3.Row]:
    """Open Questions, narrowed by asker and/or target. Newest last."""
    where, params = ["state = ?"], [Q_OPEN]
    if asker is not None:
        where.append("asker = ?")
        params.append(asker)
    if target is not None:
        where.append("target = ?")
        params.append(target)
    try:
        return db.execute(
            f"SELECT * FROM questions WHERE {' AND '.join(where)} ORDER BY id", params
        ).fetchall()
    except sqlite3.OperationalError:            # a store older than the table
        return []


def open_questions_by_asker(db: sqlite3.Connection, target: str,
                            only: Optional[str] = None) -> dict[str, str]:
    """Every LIVE agent with an open Question aimed at `target`. -> {asker: body}.

    The one read every readout goes through, and the two rules in it are the design:

    **A question whose asker is gone is dropped** (#325: "a question is open or resolved;
    if its asker is gone, it's dropped"). An agent whose row ended — it reported, it was
    swept, it was closed — is not waiting for anything, and a person summoned to answer it
    would be answering nobody. The join is what enforces that; there is deliberately no
    timer and no auto-clear, which the issue puts out of scope in as many words.

    **The NEWEST wins.** One agent may have several open questions and the readouts have
    one line each; `ORDER BY id` with a later row overwriting is the same "latest by id"
    rule `_last_summaries` uses, and for the same reason — whole-second timestamps cannot
    order two writes in one second.

    `only` is `status.collect`'s single-agent fast path, and it narrows exactly as the
    other scans there do.

    Never raises on a store that predates the table: the readers that reach this hold a
    read-only connection and cannot migrate one (see `connect`).
    """
    scope = " AND q.asker = ?" if only is not None else ""
    params: list[Any] = [Q_OPEN, target] + ([only] if only is not None else [])
    try:
        rows = db.execute(
            "SELECT q.asker AS asker, q.body AS body FROM questions q "
            " JOIN agents a ON a.name = q.asker "
            f" WHERE q.state = ? AND q.target = ? AND a.ended_at IS NULL{scope} "
            " ORDER BY q.id", params).fetchall()
    except sqlite3.OperationalError:            # a store older than the table
        return {}
    return {r["asker"]: r["body"] for r in rows}


# `pending_ask` and `reply_to_ask` were here — the correlation that let a plain `tell`
# satisfy a blocking `ask`. They went with `sb ask`: nothing has written `kind='ask'` since
# it was deleted, so both could only ever answer about rows older than that. `reply_to` and
# the kind itself stay in the schema, because rows in a live store still carry them.


# ---------------------------------------------------------------------------
# Events  (the one event log)
# ---------------------------------------------------------------------------


def log_event(
    db: sqlite3.Connection, *, kind: str, agent: Optional[str] = None,
    task_id: Optional[str] = None, commit: bool = True, **payload: Any
) -> Optional[int]:
    """Append-only. Every `sb` invocation lands here, including failures. -> the row id.

    THE ONE LOG (v2 §13). Anything with a history — an agent, a Task — writes it here,
    naming what the row is about in `task_id`, and reads it back through `history`. Nothing
    keeps a second log of its own. Store raw, structured facts in `payload` — full message
    text included — so metrics can be derived later; nothing here aggregates.

    Never swallow an adapter error — a discarded stderr is why we still cannot say what
    caused one spawn failure during validation. What IS swallowed is the log's own failure
    to write: on a degraded store (see `schema_deficit`) this table may not exist yet, and
    an audit trail that can take down the `sb done` it was trying to record is worth less
    than no audit trail at all. Every herdr call routes through here.

    `commit=False` is for a caller inside `mutation()`: the event is part of that
    transaction and is committed — or rolled back — with the mutation it records. It is
    NOT a payload key, so nothing that logs `commit=...` as a fact can reach it by
    accident; `**payload` sees only what is left. The subject id is not a payload key
    either, for the same reason.

    A row with no subject is written in exactly the shape it always was. A row WITH one,
    on a degraded store that has not taken the subject column yet, is still written — its
    subject goes into the payload instead — because dropping a Task's history on the floor
    for the length of a fleet's drain is the one outcome worse than a row a column filter
    cannot find.
    """
    try:
        if task_id is not None:
            try:
                cur = db.execute(
                    "INSERT INTO events (agent, kind, payload, created_at, task_id) "
                    "VALUES (?,?,?,?,?)",
                    (agent, kind, json.dumps(payload, default=str) if payload else None,
                     now(), task_id),
                )
            except sqlite3.OperationalError:
                payload = {**payload, "task_id": task_id}
                cur = db.execute(
                    "INSERT INTO events (agent, kind, payload, created_at) VALUES (?,?,?,?)",
                    (agent, kind, json.dumps(payload, default=str), now()),
                )
        else:
            cur = db.execute(
                "INSERT INTO events (agent, kind, payload, created_at) VALUES (?,?,?,?)",
                (agent, kind, json.dumps(payload, default=str) if payload else None, now()),
            )
        if commit:
            db.commit()
        return int(cur.lastrowid)
    except sqlite3.OperationalError:
        return None


def history(
    db: sqlite3.Connection, *, agent: Optional[str] = None, task_id: Optional[str] = None,
    kinds: Sequence[str] = (), limit: Optional[int] = None, newest_first: bool = False,
) -> list[sqlite3.Row]:
    """A filtered VIEW of the one event log. The only way any history is read.

    Agent and Task history are both this function with a different filter —
    never a log of their own (v2 §13). Filters AND together; none at all is the whole log.
    Oldest first unless `newest_first`, which is what a tail (`limit`) usually wants.

    Asking for a subject on a store too old to have the `task_id` column answers empty
    rather than raising: nothing on such a store was ever written about one.
    """
    where, params = [], []
    for col, val in (("agent", agent), ("task_id", task_id)):
        if val:
            where.append(f"{col}=?")
            params.append(val)
    if kinds:
        where.append(f"kind IN ({','.join('?' * len(kinds))})")
        params.extend(kinds)
    sql = "SELECT * FROM events"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id " + ("DESC" if newest_first else "ASC")
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit)
    try:
        return db.execute(sql, params).fetchall()
    except sqlite3.OperationalError:
        if task_id:
            return []
        raise


def recent_events(
    db: sqlite3.Connection, *, agent: Optional[str] = None, limit: int = 50
) -> list[sqlite3.Row]:
    """The newest `limit` rows, newest first — the log's tail, or one agent's history."""
    return history(db, agent=agent, limit=limit, newest_first=True)


# ---------------------------------------------------------------------------
# Transcripts
# ---------------------------------------------------------------------------


def transcript_dir(cwd: Optional[str]) -> Optional[Path]:
    """The bucket Claude Code keeps every session it ran in `cwd` under.

    Separate from `transcript_path` because there is one question that has to be asked
    BEFORE a session id exists: did the task we just sent actually arrive? At that moment
    the agent may have no session at all — a spawn that never took its prompt never
    starts one — so the id cannot be the way in, and the directory is.
    """
    if not cwd:
        return None
    return Path.home() / ".claude" / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", str(cwd))


def transcript_path(agent: sqlite3.Row) -> Optional[Path]:
    """Where the provider already wrote this agent's full transcript.

    Free debuggability: nothing is captured by us, and it survives pane close. For Claude
    Code it is bucketed by cwd, which is why cwd is stored alongside the session id.

    Codex keeps its own instead, under the private per-agent `CODEX_HOME` the spawn built
    — a date tree of `rollout-<iso>-<id>.jsonl` rather than a flat `<id>.jsonl` bucket, so
    it cannot be reached by pointing `transcript_dir` somewhere else. Asked of the agent's
    home rather than of its tier: the directory exists only because a codex spawn wrote
    it, whereas a tier is config that may since have been edited to mean something else.

    The codex branch is a strictly ADDITIVE first look. It answers None for every claude
    agent, at the cost of one `is_dir()`, and the Claude path below is untouched.
    """
    from . import codex                    # `codex` reaches back here for `store_dir`
    if agent["session_id"]:
        p = codex.rollout_path(agent["name"], str(agent["session_id"]))
        if p is not None:
            return p
    d = transcript_dir(agent["cwd"])
    if not agent["session_id"] or d is None:
        return None
    p = d / f"{agent['session_id']}.jsonl"
    return p if p.exists() else None


# ---------------------------------------------------------------------------
# Inspection
# ---------------------------------------------------------------------------


def _main(argv: Optional[list[str]] = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="python -m switchboard.store")
    ap.add_argument("cmd", nargs="?", default="info",
                    choices=["info", "agents", "messages", "events", "reset"])
    args = ap.parse_args(argv)

    p = db_path()
    print(f"store: {p}  ({'exists' if p.exists() else 'not created yet'})")
    # A debugging window onto a store that is usually somebody else's and usually live.
    # Looking at it must not migrate it: `connect()` would stamp, ALTER, backfill or drop
    # to suit whichever checkout this module was imported from. `reset` is a write by
    # definition and is the only subcommand that gets a writable connection.
    try:
        db = connect(readonly=args.cmd != "reset")
    except FileNotFoundError as e:
        print(f"  {e}")
        return 1

    if args.cmd == "info":
        for t in ("agents", "messages", "events"):
            n = db.execute(f"SELECT COUNT(*) c FROM {t}").fetchone()["c"]
            print(f"  {t:9} {n}")
        live = live_agents(db)
        print(f"  live      {len(live)}" + (f"  ({', '.join(r['name'] for r in live)})" if live else ""))
    elif args.cmd == "agents":
        for r in db.execute("SELECT * FROM agents ORDER BY created_at"):
            print(f"  {r['name']:20} role={r['role']:12} parent={r['parent'] or '-':12} {r['state']}")
    elif args.cmd == "messages":
        for r in db.execute("SELECT * FROM messages ORDER BY id"):
            flag = " " if r["read_at"] else "*"
            print(f" {flag}{r['id']:4} {r['from_agent']} -> {r['to_agent']} [{r['kind']}] {r['body'][:60]}")
    elif args.cmd == "events":
        for r in recent_events(db, limit=100)[::-1]:
            print(f"  {r['id']:4} {r['agent'] or '-':16} {r['kind']:16} {(r['payload'] or '')[:70]}")
    elif args.cmd == "reset":
        if live_agents(db):
            print("refusing: agents are live")
            return 1
        _reset(db)
        print("reset.")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())

"""M4 — the readouts: `sb status` (the board) and `sb inspect` (one agent).

The store says what an agent was *told* to be; the activity signal says whether it is
mid-turn; herdr says what its pane looks like. Read any one alone and you get a confident
answer that is regularly wrong, so this module exists to join them and to say so when they
disagree.

The disagreement that matters is one specific pair:

    state: working        turn: idle        →  STALLED

`turn` is `agents.turn`, switchboard's OWN signal, written by the two hooks in `hooks.py`
at the two edges of a turn (see that file for why the edges and not a heartbeat). It is
primary here. herdr's reading is the fallback for a row that has no signal yet, and the
corroboration for the one thing our signal cannot see — see `AgentStatus.signal_drift`.
That order is not a preference: herdr infers a running turn by matching Claude's spinner
glyphs in the terminal title, and when Claude Code 2.1.228 changed those glyphs every pane
on the machine read idle, so this file called every working agent STALLED and put the
whole fleet in front of a person as needing them.

That agent finished its turn and never called `sb done`. It happens constantly and
silently — nothing errors, nothing logs, the pane just goes quiet — and every readout
that trusts the store alone reports it as busy for the rest of the day. Naming it is the
whole point of this file. We deliberately do NOT repair it: marking it done here would
fabricate a summary its parent never received, and the parent is still waiting on that
message (see broker.done). Surfacing beats guessing (C9).

One exception, and it is about what the label MEANS rather than what to do about it: an
agent that has never been given anything beyond its spawn placeholder — a workspace lead,
or a top-level orchestrator from a bare `sb start` — is idle because nobody has asked it
for anything. STALLED there is false, and a warning that is routinely false is a warning
nobody reads. So the flag is not computed for those rows at all until the first thing
arrives for them (`agents.awaiting_task`); nothing about what gets swept changes.

Owning the signal buys one new way to be wrong, and it is the expensive kind: an edge that
fails to be written leaves `working` on a row for good, and a row that says `working` is one
nothing pings, nothing sweeps and nothing delivers mail to. So an edge is treated as a fact
with an age. A `working` edge with no event of the agent's own behind it, and herdr reading
no turn in its pane at every reading for long enough, is dropped back to "no signal" and the
row goes back to being read the way it was before the signal existed — `AgentStatus
.turn_doubted` for the rule, `_forget_turn` for what it writes and why NULL is the only safe
thing to write.

Two other joins fall out of the same table:

    store: unended        herdr: not listed  →  GONE     (pane closed under it)
    store: anything       herdr: blocked     →  a human is being asked something in the TUI

`unended` there is `REAPABLE` — every state that never reported an end — and pointedly not
`RUNNING`. An agent whose pane has gone is as dead as any other whatever it was doing, and
its pane is the only thing that tells waiting from dead.

Everything is computed from ONE `agent list` and one pass over the store. Per-agent herdr
calls are what make a status command too slow to run reflexively, and a status command you
hesitate to run is the same as not having one.

A third disagreement, in the mailbox rather than the pane:

    never announced AND never read            →  UNDELIVERED

A doorbell can be held back rather than rung: `sb tell --when-idle` waits for the target's
turn to end. `broker.flush_pending`
rings those once the wait is over, and that introduces a way for mail to sit forever: if the
flush never runs, nothing is on the agent's screen and nothing is in its inbox count.
(The default mode rings straight away — `agent prompt` queues rather than interleaving, so
a working agent is reached at its next step without losing the one it is on.)

Both halves of that predicate carry weight. Announcement alone says only whether WE rang;
it does not say whether the agent knows. An agent that runs `sb inbox` of its own accord
while mid-turn reads mail the doorbell was still holding back, and those rows stay
un-announced for good — so counting announcement alone warns that an agent is in the dark
about messages already in its context, on the same row where MAIL says `-`. Counting what
is BOTH un-announced and unread keeps UNDELIVERED a strict subset of MAIL: unread means we
rang and it has not looked, undelivered means it has no way to know yet. Only one of those
is the agent's fault, and only one of them is invisible from inside the agent.
`broker.flush_pending` rings on the same predicate, so the doorbell and this board cannot
disagree about what is still outstanding.

Reading status never mutates: mail is counted, never consumed (`mark=False` semantics),
and counting an undelivered message never delivers it. With one exception, and it is worth
knowing about — GONE is written back (`_record_gone`), because this is the only place that
ever learns it. That write ends an agent's turn, so it belongs only to a process that lives
for one command: a caller that outlives the code it started with passes `reap=False` and
gets the same flags with none of the writes. It also takes more than one reading: an
absence is remembered (`agents.absent_since`) and has to last (`_confirmed_gone`), because
one short `agent list` is a hiccup and used to be enough to end a live agent. And it takes
more than a lasting absence now: only an absence classified NOT RESTORABLE is written back
at all (`liveness`, §9). A session that is merely gone and could be brought back is not an
end, so nothing is written for it and the row waits for `sb restore`.

Three commands live here because all three are the same join, at three widths:

    status   every agent, one line each
    inspect  ONE agent, everything — including the tail of its terminal (via output.py)
    wait     block until the join says an agent has reached a state
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Collection, Optional

from . import config
from .herdr import (
    BLOCKED, DELIVER_ATTEMPTS, DELIVER_TIMEOUT_MS, SPAWN_ATTEMPTS, SPAWN_BACKOFF,
    SPAWN_TIMEOUT_MS, UNKNOWN, Herdr, HerdrError,
)

# Which states count as what — `[states]` in defaults/settings.toml. The state NAMES are
# the store's schema; the groupings are policy, and policy is config.

# herdr derives a fifth *display* state, `done` = idle and not yet looked at (Herdr
# .report_state documents it). For drift it means exactly what idle means: no turn is
# running. Treating it as its own thing is how a stalled agent gets missed.
IDLE_LIKE = frozenset(config.setting("states.idle_like"))

# The two words OUR OWN signal writes into `agents.turn` (see `hooks.py`). Read from
# `[states]` rather than imported from `store`, and that is not a stylistic choice: this
# module is in the renderers' import graph (`panel`, `board`) and a renderer must never
# load the store — an invariant `test_panel` pins in a fresh interpreter. Two spellings of
# one word is what settings.toml exists to prevent, so both sides read the same key.
TURN_WORKING = config.setting("states.turn_working")
TURN_IDLE = config.setting("states.turn_idle")

# Store states that claim the agent is still going, and so can be contradicted.
RUNNING = tuple(config.setting("states.running"))
FINISHED = tuple(config.setting("states.finished"))

# Store states that have never reported an end, and so can be found DEAD. Deliberately a
# second list rather than a widening of `RUNNING`, because the two answer different
# questions about the same row:
#
#     RUNNING   "is this row claiming to be busy?"  → contradicted by an idle pane.
#     REAPABLE  "could this row still be alive?"    → contradicted by NO pane.
#
# What `REAPABLE` gates is only `gone`, which needs `alive is False`: herdr answered and
# does not have the pane.
#
# IT IS WIDER THAN `RUNNING` BY ONE LEGACY WORD. `blocked` was the state `sb block` wrote,
# and that verb is gone (#325) — waiting on a person is an open Question now and the agent
# stays `working` the whole time. The word is kept in the list because live stores still
# hold rows carrying it, and a row nothing can reap is the shape this list exists to catch:
# never reaped, never `failed`, its parent never told, on the board forever.
REAPABLE = tuple(config.setting("states.reapable"))

# What a row becomes when herdr no longer has the agent (see `_record_gone`).
#
# `failed` rather than a new `lost` state, and the choice is deliberate. The store's state
# column is a small closed vocabulary — working | done | failed, plus the legacy `blocked`
# — that `sb
# wait --for` accepts verbatim, that `[states]` groups into policy, and that every readout
# renders; a fifth word costs all of those, and buys a distinction the state column is the
# wrong place for. `failed` already means exactly what happened: the agent's turn ended
# without it ever reporting success. HOW we learned that is not state, it is history, so
# it goes where the rest of the history goes — an event, which `sb log` and `sb inspect`
# already show. And `failed` is in `finished`, which is what lets `sb cleanup` reach these
# rows at all; a new state would have to be added to that list to work, at which point it
# is `failed` with extra steps.
GONE_STATE = "failed"

# THE THREE VALUES LIVENESS HAS (migration_sb_v2.md §9: "Liveness has three values:
# `live`, `not live, restorable` (the session is gone but can be reconstructed — a machine
# restart, a killed pane), and `not restorable` (the session is gone for good)").
#
# Derived, never stored. There is no liveness column and there must not be one: every
# input is already durable — herdr's own list, `absent_since`, the checkout on disk, and
# the row's own state — and a cached fourth copy of a fact four things already answer is
# the thing that comes to disagree with them. Switchboard owns identity and assignment;
# the RUNTIME owns whether a session is alive (§9, "Ownership of liveness"), so this is
# read fresh from the runtime each time it is asked, exactly as `alive` always was.
#
# The fourth answer is None, and it is not a quieter `not restorable`: it is "herdr could
# not be asked at all", the reading `collect`'s `alive` has always carried as None and
# `live.py` keeps structurally unable to conflate with an empty one. Nothing is written
# back on it.
LIVE = "live"
RESTORABLE = "restorable"
NOT_RESTORABLE = "not restorable"

# The `fallback_reason` herdr writes when its detection manifest matched NO rule against a
# pane it knows is running a known agent — it gave up and guessed idle. See
# `awaiting_keypress_screen`, the only thing that reads it.
NO_RULE_FALLBACK = "default_known_agent_idle_fallback"

# How many already-stalled rows one `collect` will spend a subprocess on, and how long
# before it will ask about the same row again.
#
# MEASURED, AND THE FIRST MEASUREMENT WAS WRONG. This was ~120 ms a call here, and that
# number was taken by differencing two one-shot `collect`s, so most of what it timed was
# the first call's warm-up. Timed directly, nine calls in a row: 8 ms median, the same as
# `agent list` (7.5 ms; qa-10 measured the same thing independently at 7.5 ms). What it
# really costs a tick, on a small store: 11 ms with nothing stalled, 31 ms with two rows
# probed every tick, 14 ms with two rows stalled inside the gap.
#
# THE FIRST CAP WAS 2 AND THAT WAS A BUG, not a conservative choice. At 8 ms a call there
# was nothing to protect, and a small cap over `agents` order meant WHICH rows got an
# opinion depended on who else in the fleet happened to be stalled — qa-10 flipped a parked
# modal between AWAITING KEYPRESS and STALLED frame after frame by toggling an unrelated
# agent, and with four stalled rows both modals silently read STALLED. A cap is only safe
# if it cannot decide a row's label, so:
#
# - the GAP bounds the rate, and is what keeps the steady-state cost at about nothing: a
#   stall lasts hours, and re-asking about the same still pane sixty times a minute buys
#   nothing. It also makes the cap self-scheduling — a row asked about this tick is out of
#   the running next tick, so the budget rotates through every candidate.
# - the CAP is a backstop against a fleet that has gone quiet all at once, sized so it
#   cannot bite a real fleet: eight rows is ~64 ms, and reaching it needs nine agents
#   stalled and past the settle window at the same moment.
# - and a row over budget KEEPS ITS LAST ANSWER (`_KEYPRESS_SEEN`) rather than reverting,
#   which is what makes the cap unable to flip a label at all. It can only delay a first
#   opinion, by a tick or two.
KEYPRESS_PROBE_MAX = 8
KEYPRESS_PROBE_GAP = 30
# The WALL-CLOCK backstop the count above is not. `KEYPRESS_PROBE_MAX` bounds the number of
# probes, which is the right cap when each is the ~8 ms the comment above assumes; it says
# nothing about their total time, and a herdr that is slow to read a pane (measured making a
# single probe take seconds on a loaded WSL fleet) turns "eight rows is ~64 ms" into tens of
# seconds — the tick that `collector._gap` then stretched into a minute-and-a-half board
# freeze. So the loop also stops once it has spent this long probing, whichever cap it hits
# first. Below `board_refresh` so the probes cannot dominate a tick; the first probe always
# runs so a quiet fleet still makes progress, one row per tick, through the same rotation.
KEYPRESS_PROBE_BUDGET = 0.4

# The answers, and when they were asked for — the memory that makes the gap above mean
# anything. Process-local and deliberately not a column: the collector is one process
# watching the same fleet for hours (this is `stamp_needs_for`'s argument for its own
# dict), and it is a READ-ONLY one, so a fact whose whole lifetime is a few frames of a
# screen must not be given a reason to write. A short-lived `sb status` starts with this
# empty, asks once, and throws it away with the process, which is exactly right for it.
#
# Never a source of truth: `_mark_awaiting_keypress` prunes it to the rows that are still
# candidates on every call, so a row that stops being stalled forgets its answer rather
# than carrying a stale one into its next stall.
_KEYPRESS_SEEN: dict[str, tuple[int, bool]] = {}

# How long a row with no session id is read as a *claim* rather than as a live agent.
#
# `delegate` inserts the row before herdr is asked to start anything (the name is the lock
# — see broker.delegate), and `agent start` is flaky enough to be retried with a backoff.
# For that whole window there is a `working` row that herdr has never heard of, which is
# indistinguishable from a pane that closed — and the board refreshes every 2 s, as does
# every `sb` invocation, so something WILL look. Reaping there marks a live agent failed
# during its own spawn.
#
# The window is herdr's own worst case, not a number of our own: every attempt it will
# make, each running its full timeout, and every backoff sleep between them — including
# the sleep `start_agent` takes after its LAST failure, before it raises (`herdr.py:370`).
# The backoff is linear, so those sleeps are a triangular number, not one interval:
#
#     3 attempts x 90 s  +  2 s x (1 + 2 + 3)  =  282 s
#
# Derived from `[retries]` and `[timeouts]` rather than restated, because restating it is
# how it went stale: it read `timeout x attempts` = 270 s, which is 12 s SHORT of the spawn
# it guards, and the 12 s it dropped are exactly the backoff. `test_status` pins the
# relationship by running the real retry loop, so a change to herdr's policy fails a test
# instead of quietly shortening this.
_SPAWN_WORST_CASE = (
    SPAWN_ATTEMPTS * (SPAWN_TIMEOUT_MS / 1000)
    + SPAWN_BACKOFF * (SPAWN_ATTEMPTS * (SPAWN_ATTEMPTS + 1) / 2)
)

# The per-attempt timeout is enforced on herdr's side, and it overshoots: the slowest
# `agent start` in the store is 90 198 ms against a 90 000 ms bound, three of which puts
# the true worst case ~0.6 s past the derivation. The row is also claimed a moment before
# the first attempt begins, and `age` is measured from the claim. A few seconds cover both.
#
# Erring long is the cheap direction — a genuinely dead claim is reaped one window later,
# whereas erring short kills real agents during their own spawn.
SPAWN_SLACK = 5
SPAWN_GRACE = _SPAWN_WORST_CASE + SPAWN_SLACK

# How long an agent that has NEVER run an `sb` command is allowed to look idle before that
# idleness is read as a stall. A third question again, and the narrowest of the three: not
# "is this row a claim" (SPAWN_GRACE) nor "is it dead" (GONE_CONFIRM_GRACE), but "has this
# agent ever taken a turn at all?"
#
# It has to be a clock, and that is the honest thing to say about it. Nothing in the store
# records that herdr once saw an agent `working`: the collector is the only process that
# watches continuously and it is read-only by design, so the fact is never written down.
# The one durable trace an agent leaves of having run is its `session_id`, claimed on its
# first `sb` call — after which "idle" really does mean a turn that started and ended.
# Before it, `idle` and `not started yet` are the same reading, and a freshly delegated
# agent read STALLED two seconds after its `delegate` event on the strength of it — the
# board saying "its turn ended without a report" about an agent whose turn has not begun.
#
# Sized as the delivery's OWN worst case, and derived from it rather than restated for the
# reason `_SPAWN_WORST_CASE` is: nothing should be able to say "the agent never started"
# before the machinery that hands it the task has given up trying. `deliver` re-sends
# `deliver_attempts` times, each waiting `deliver_ms` for a turn to appear, with the same
# backoff between them as a spawn retry.
#
# Not the delivery window alone: measured in an isolated clone, an agent delegated at t
# read `idle` to herdr until t+26s and the one-window version of this constant (20 s) still
# left four seconds of it exposed. Measured from the last thing that happened to the row
# rather than from its creation — a slow `agent start` can put a minute between the claim
# and the task, and it is the task that starts the clock that matters.
#
# Erring long costs a genuinely silent agent one window before the board says so, which
# the stop hook has already spoken to; erring short is the false alarm this exists to end.
STALL_GRACE = (
    DELIVER_ATTEMPTS * (DELIVER_TIMEOUT_MS / 1000)
    + SPAWN_BACKOFF * (DELIVER_ATTEMPTS * (DELIVER_ATTEMPTS + 1) / 2)
)

# How long a row has to stay CONTINUOUSLY absent from herdr before that absence is written
# down as a death (see `_record_gone`).
#
# A different question from SPAWN_GRACE, and deliberately a different constant: that one
# asks how long a session-less row still looks like a spawn in progress, this one asks how
# many readings an absence has to survive before we believe it. One `agent list` that comes
# back short — a herdr hiccup, a restart mid-answer, a machine under load — used to be
# enough to end a live agent's turn, and the store's own history has three agents marked
# failed during one night's startups because of it.
#
# Wall-clock rather than a count of readings: `collect` has no loop of its own, so "three
# polls" means "three separate `sb` invocations", which could be three seconds or three
# hours apart and therefore means nothing.
#
# Erring long is the cheap direction here too — a genuinely dead agent reads `working` for
# one window longer, which the next reaping command fixes, whereas erring short reproduces
# the bug this exists for.
GONE_CONFIRM_GRACE = config.setting("timeouts.gone_confirm_grace")

# The two halves of "this `working` edge is not to be trusted" — see `AgentStatus
# .turn_doubted` for the rule and `_forget_turn` for what is done about it.
#
# TURN_STALE_GRACE is how long a `working` row must have no event of its own behind it
# before the edge is even questioned. It is NOT the timeout the edge design exists to
# avoid, and the difference is the whole of why this is safe: a timeout decides on its own
# that a turn ended, and no N can do that (2.18% of this repo's tool calls run past 72 s and
# the longest ran 18 min). This N decides nothing. It only says when a row is worth asking
# herdr about, and it is set clear of both of those numbers — 30 min, against a measured
# p99 of 20.6 min for how long a live agent goes inside one turn without touching `sb`
# across 406 real sessions here.
#
# TURN_DOUBT_GRACE is how long the doubt must then hold CONTINUOUSLY, with herdr reporting
# no turn in that pane at every reading in between. That is the half that decides, and what
# makes it worth anything is the finding that herdr's busy detector is intermittent rather
# than uniformly dead: a genuinely working
# agent eventually reads `working` to it, and ONE such reading anywhere in the window clears
# the doubt — as does one `sb` command from the agent, which resets the staleness half.
# A row that is quiet because its turn really ended produces neither, ever.
TURN_STALE_GRACE = config.setting("timeouts.turn_stale_grace")
TURN_DOUBT_GRACE = config.setting("timeouts.turn_doubt_grace")

# The floor under `stalled` — how long the idleness has to have LASTED. Until this existed
# there was no duration term in `stalled` anywhere: it was the idle flag minus three
# excuses, computed on the same tick, so the `Stop` hook writing `turn='idle'` made an
# ordinary worker stalled at zero seconds.
#
# NOT a second debounce, and the distinction is the whole reason it is three seconds and not
# thirty. `NEEDS_SETTLE` gates one thing — when a BOARD draws a summons — and everything
# that ACTS on a stall is deliberately outside it (`display.needs_settle` says so in as many
# words): `--needs-me`, `--json`, DRIFT. Those paths had nothing at
# all under them, and this is what they now have. On the board the two are consecutive
# rather than alternative, which costs a real stall three seconds on top of thirty; see
# `collect` for why that is the honest arrangement and not a stack of two debounces.
STALLED_FLOOR = config.setting("timeouts.stalled_floor")

# THE TERM THAT DECIDES A STALL (§6, Appendix A `stalled`): how long an agent with none of
# the explained-idle rows applying must have done nothing before that is read as a stall.
# Repo-configurable, and `defaults/settings.toml` carries the whole argument for why it
# ships at `stalled_floor`'s own value and why the two are not one number.
#
# NOT A SECOND FLOOR. `STALLED_FLOOR` is an EXCUSE in the ladder below ("just finished a
# turn"), which is what keeps `stalled` exactly "idle and no excuse"; this is a duration
# term applied to the row that has no excuse left. They are spelled apart because they
# answer different questions, and a repo that raises one must be able to leave the other.
STALL_THRESHOLD = config.setting("timeouts.stall_threshold")

# How long a wake delivered to a stopped owner may go unacted on before the Step it still
# holds is put in front of a person (§6, "a stopped owner does not hide an incomplete
# Step"). Deliberately NOT `STALL_THRESHOLD`: §7 says tuning stall detection must not change
# how long an unprocessed obligation survives.
ATTENTION_TIMEOUT = config.setting("timeouts.attention_timeout")

# APPENDIX A'S AGENT ROWS, as named states rather than as the loose phrases `idle_excuse`
# has always carried. Seven words, and the tuple order IS the evaluation order the table
# specifies — "Only one applies at a time; rows are evaluated top-to-bottom, so an explained
# idle always beats `stalled`".
#
# DERIVED AND NOT STORED, like every other reading on this row. The store's `state` column is
# still the self-report it always was (`working | done | failed`) and nothing here rewrites it; this is what Switchboard CONCLUDES about an agent from what it
# owns and awaits, which is a different fact and belongs in a different field.
#
# IT SITS BESIDE `idle_excuse` RATHER THAN REPLACING IT. The phrases are what two readouts
# already draw and what every existing test pins; this is the canonical vocabulary §6, `sb
# context` and the browser have to agree on. The two are computed from one expression in
# `collect` for `idle_excuse`'s own reason — so no reader can find a row that is `stalled`
# here and says why it is idle there.
WORKING = "working"
WAITING_ON_CHILD = "waiting on child"
WAITING_ON_HUMAN = "waiting on human"
WAITING_ON_AGENT = "waiting on agent"
AWAITING_EXTERNAL = "awaiting external"
COMPLETED = "completed"
STALLED = "stalled"
DERIVED_STATES = (WORKING, WAITING_ON_CHILD, WAITING_ON_HUMAN, WAITING_ON_AGENT,
                  AWAITING_EXTERNAL, COMPLETED, STALLED)

# The two derived Step words `collect` has an opinion about, spelled here rather than
# imported from the plans plugin: sb must not depend on a plugin's module for a string, and
# `switchboard/obligations.py` is the seam that keeps the dependency pointing the other way.
# `blocked` is the one that excuses an owner (`awaiting external`); `active` and `failed`
# are the two that are incomplete work somebody has to be doing.
STEP_ACTIVE, STEP_BLOCKED, STEP_FAILED = "active", "blocked", "failed"

# An explicit wait explains an idle turn, but not forever. The stored timestamp makes the
# excuse ageable without mutating state from this read-only module; after this window the
# row is ordinary STALLED and reaches the same needs-human path as any other silent agent.
WAIT_EXCUSE_GRACE = config.setting("timeouts.wait_excuse_grace")

# `sb done "<summary>"` reaches the parent as a message body with this prefix (see
# broker.done). Stripping it here keeps the prefix an implementation detail of the
# mailbox rather than something every reader has to know about.
DONE_PREFIX = config.setting("vocabulary.done_prefix")

# Long enough to say what an agent is doing, short enough not to wrap a terminal.
TASK_CLIP = config.setting("limits.task_clip")

# How much text a ROLE cell may spend NAMING the capabilities a row diverged by, before it
# falls back to the bare sign (`AgentStatus.role_cell`). The column is sized to content and
# never clipped, so this is the only thing standing between one heavily granted agent and a
# line that wraps every terminal in the fleet. Two capability names' worth: a widening is
# usually one grant, and the sign — never the names — is the half that must survive.
ROLE_MARK_MAX = 24

# THE SOFT WORKTREE THRESHOLD (D4, spec §2.2) — a number consumed by the guidance ledger.
# Past it, a ledger rule nudges the lead; the judgement stays with the operator and NOTHING
# here refuses, caps or marks a row for exceeding it. A hard ceiling would refuse a
# legitimate 20-way fan-out at exactly the moment the fleet is doing its most valuable work,
# so the chosen answer is visibility, not policing. The status renderer only surfaces the
# count that the ledger's live-state fact independently reads from the store.
WORKTREE_SOFT_THRESHOLD = 8

# Whether whole archived subtrees are drawn row by row or collapsed to one line. Read here
# rather than in each renderer so `sb status` and the panel cannot end up on different
# defaults — `board.layout` takes this one too. `config.flag`, not `config.setting`,
# because a quoted "false" is a true string and would silently invert it.
SHOW_ARCHIVED = config.flag("display.show_archived")

# How long an INFERRED summons must hold before a board draws it — the NEEDS YOU debounce.
# Read here, beside the model it qualifies, so the two renderers cannot come to debounce by
# different amounts. See `AgentStatus.settled` for what it gates and
# `display.needs_settle` in defaults/settings.toml for the measurements behind the number.
NEEDS_SETTLE = config.setting("display.needs_settle")

# Event kinds that NAME an agent without being that agent acting — see `_last_activity`,
# which is the only thing that reads this and the only place the distinction costs anything.
#
# The events table is written by whoever is doing the writing, and `agent=` on a row means
# only "this row is about that name". For nearly every kind the two coincide: an agent's own
# `sb` calls, its `done`, its turn edges. These are the exceptions, and all of
# them are one process acting ON an agent from outside it:
#
#     ring_*        the doorbell we tried to ring at it (`Broker._ring`), and whether the
#                   ring was ever confirmed or had to be sent again (`_confirm_rings`)
#     mail_*        mail of its own we gave up on delivering (`_clear_unreadable_mail`)
#     notify_failed a desktop notification we failed to raise about it (`Broker._surface`)
#     read_output   somebody ran `sb inspect` and read its terminal (`output.py`)
#     cleanup_*     a sweep looked at it and left it alone (`Broker.cleanup`'s gates)
#
# A denylist here rather than moving those writes to `target=` in the payload, which is what
# `_nudge`, `mark_turn` and `_forget_turn` do. Two things pay for the difference:
# `sb log <name>` is `store.recent_events(agent=...)`, so re-homing them
# empties the log of exactly the delivery history the held-mail diagnosis was made from, and
# `Broker._delivery_failure` reads its own `ring_failed` rows back by that same column. The
# question being asked is a reader's question — "did this agent do anything" — so it is
# answered where it is asked. The cost is that a new event kind about an agent has to be
# added here, which is one line, and the same line either way.
#
# `read_output` is the one worth naming separately: `sb inspect` is what a person runs when
# they suspect an agent has gone quiet, and it was resetting that agent's idle clock as they
# looked at it.
#
# The `cleanup_*` refusals are that same sentence with teeth. A sweep that refuses a row
# writes `cleanup_refused` (or `cleanup_held`) against it, and every refusal was resetting
# the idle clock of the row it had just declined to touch — observed live going from 45s
# back to 1s. `turn_doubted` needs that clock to reach `turn_stale_grace` before anything
# doubts the edge, so a lead sweeping constantly, which the protocol tells leads to do, could
# keep the very rows it kept refusing from ever reaching the repair — and `Broker.cleanup`'s
# own stalled-row gate is built on that repair having fired. The refusals still name the
# agent in `agent=`, because `sb log <name>` is where somebody asks why a row was left.
DONE_TO_THE_AGENT = (
    "ring_deferred", "ring_held", "ring_failed", "ring_skipped",
    "ring_sent", "ring_confirmed", "ring_repaired", "ring_repair_failed",
    "ring_unconfirmed", "ring_covered",
    "mail_unannounced", "mail_cleared", "notify_failed", "read_output",
    "cleanup_refused", "cleanup_held",
    # The wait wake is the same sentence again: `Broker.wake_expired_waits` writes these
    # against the agent it pinged, so counting one as the agent's own activity would let
    # the poke reset the idle clock of the silence it was sent to break — the row read
    # `idle 0s` and not stalled immediately after being woken.
    "wait_expiry_pinged", "wait_expiry_ping_failed",
    # The stopped-owner wake is the same sentence a third time (§6): `Broker
    # .wake_stopped_owners` writes these against the agent it poked about a Step it still
    # holds, and `ATTENTION_TIMEOUT` is timed from that poke. Counting one as the agent's own
    # activity would reset the idle clock of the silence the poke was sent to break AND
    # restart the very timeout the poke starts — the row would read `idle 0s`, stop being a
    # stopped owner, and be woken again on the next tick, forever.
    "step_wake_sent", "step_wake_failed",
)

# Not an agent, and not a mailbox holder: nothing is ever addressed to the human. The name
# is still needed here because `--mine` accepts it — for a person, "my subtree" is every
# root and everything under it.
HUMAN = config.setting("vocabulary.human")


def working_again(state: Optional[str], turn: Optional[str],
                  alive: Optional[bool]) -> bool:
    """Is a row whose stored word is TERMINAL OR BLOCKED taking a turn right now?

    The one definition of "the store's word is stale and the agent is working again", read
    by everything that has to tell a revived agent from a finished one. `display_state`
    drew this reading and `Broker.waiting` did not — it went on believing the stored word —
    and that is exactly the disagreement Andrew reported: `sb status` said `working`, `sb
    waiting --all` said "needs at least one live child", about the same child in the same
    second. It is a function so that there is nowhere left for a third reader to disagree
    from.

    `state` is a SELF-REPORT about the task and it stays terminal until the agent's next
    `sb` command reopens it (`broker._revive`), which is lazy and may never come. `turn` is
    not lazy: `UserPromptSubmit` wrote `working` the moment the agent was poked. So our own
    turn edge, corroborated by herdr still having the pane, outranks the stale word.

    `alive is True`, not merely truthy: `None` is "herdr could not be asked", and nothing
    unobserved may contradict what the agent itself wrote down.

    THE ONE MISREAD IT INHERITS, stated because `display_state` states it: a `Stop` lost
    right after `sb done` leaves `turn` stuck at `working` on a finished row, and `sb done`
    does not evict the pane, so this reads that row as working until `sb cleanup` closes
    it. That was already the STATE column's answer; this only makes the other readers agree
    with it rather than inventing a second, quieter wrongness of their own.
    """
    return state not in RUNNING and turn == TURN_WORKING and alive is True


@dataclass
class AgentStatus:
    """One agent, as the store and herdr *jointly* describe it."""

    name: str
    role: str
    parent: Optional[str]
    depth: int                      # tree depth; 0 is a root (parent IS NULL)
    state: str                      # the store's state, never rewritten
    herdr_state: Optional[str]      # None = herdr has never heard of it
    alive: Optional[bool]           # None = we could not reach herdr at all
    stalled: bool
    gone: bool
    unread: int
    age: int                        # seconds since created
    idle: int                       # seconds since it last did anything
    last_activity: int              # epoch
    workspace: Optional[str]
    task: Optional[str]
    blocked_why: Optional[str]
    summary: Optional[str] = None   # what it said when it last called `sb done`
    # Switchboard's OWN activity signal — `agents.turn`, written by the two hooks in
    # `hooks.py` at the two edges of a turn. `working` | `idle`, and None for a row no
    # hook has ever fired for: a row predating the column, an agent nobody spawned with
    # our settings file, or one freshly restored. Every reader below treats None as "fall
    # back to herdr" and behaves exactly as it did before this existed.
    #
    # Defaulted, and last, because it has to be: a hand-built row in a test or a panel
    # snapshot from an older `sb --json` has no such field, and this must not be the thing
    # that makes those constructors fail.
    turn: Optional[str] = None
    # Mail neither announced nor read — see `undelivered_age` and the module note.
    undelivered: int = 0
    undelivered_age: int = 0        # seconds since the OLDEST one was written; 0 = none
    # Whether any of that mail came from the human — the one thing that lifts a block.
    undelivered_answer: bool = False
    # WHY this agent is idle, when something excuses it — the other half of `stalled`,
    # carried rather than left behind in `collect`. Five phrases, one of the exemptions
    # `stalled` is already computed from (`awaiting_task`, a live child, an unanswered
    # question of its own, a startup grace, the idle floor), and None when either the agent
    # is not idle at all or nothing excuses it. No new predicate: `stalled` is exactly
    # "idle and this is None", and the two are set from one expression in `collect` so they
    # cannot drift apart.
    #
    # It exists because `idle` alone reads the same on a lead waiting on its children as on
    # an agent that quietly died, and telling those two apart at a glance is the whole
    # point of showing `idle` at all.
    idle_excuse: Optional[str] = None
    # The one stalled shape that earns an automatic nudge: this agent explicitly declared
    # a wait and its configured quiet window elapsed. Ordinary stalls remain passive and
    # visible to a person, as before.
    wait_expired: bool = False
    # A fresh broker wait, already interpreted into the wording the board draws. Separate
    # from `idle_excuse`: this is a first-class declaration worth a headline, not merely
    # one of several reasons an idle row is not stalled. None means no live wait, including
    # one past WAIT_EXCUSE_GRACE.
    wait_excuse: Optional[str] = None
    # How long this row's INFERRED summons has held, in seconds, or None if nobody was
    # watching continuously enough to say. See `settled`, which is the only reader, and
    # `stamp_needs_for`, which is the only writer.
    #
    # Defaulted and last for the reason `turn` is: a hand-built row in a test, and a
    # snapshot published by a collector running older code, both have to construct.
    needs_for: Optional[int] = None
    # A NARROWER LABEL ON TOP OF `stalled`, never instead of it. herdr's own classifier
    # looked at this pane and matched nothing at all — the reading a first-run picker, a
    # login screen or a trust prompt produces, where the agent looks idle, anything sent
    # to it is swallowed by the dialog, and only a human pressing a key in that pane moves
    # it (`research/modal-captures`).
    #
    # A field and not a property, because unlike every other flag on this row it cannot be
    # derived from what `collect` already has: it costs a subprocess, so it is asked for
    # only on rows that are ALREADY stalled and stamped here (`_mark_awaiting_keypress`).
    # False therefore means "no opinion" as well as "no" — herdr unreachable, the probe
    # failed, the row was past `KEYPRESS_PROBE_MAX` — and every reader must treat it that
    # way: the row falls back to reading exactly as it does today.
    awaiting_keypress: bool = False
    # WHERE THIS AGENT IS, as herdr names panes — `agents.pane_id`, straight from the row.
    # It is here for one reader: a board pane resolving which agent shares its own tmux
    # tab (`board.Locator`). herdr's `pane list` gives the board its tab's other pane ids
    # and nothing else — the switchboard-level NAME lives only in the store, which a
    # renderer must never open, so the join key has to arrive on the published row or the
    # board cannot make the join at all.
    #
    # NOT AN IDENTITY, and nothing may start treating it as one. herdr renumbers a pane on
    # a move, so a row can disagree with the live agent it describes — which is exactly why
    # `collect` compares `terminal_id` and not this when deciding whether a listed agent is
    # ours (see the note there). The only failure a stale value can cause here is a
    # highlight that lands on nobody, and no highlight is this feature's normal resting
    # state anyway.
    #
    # Defaulted and last, for `turn`'s reason: hand-built rows in tests and snapshots from
    # an older collector both have to construct.
    pane_id: Optional[str] = None
    # WHAT THIS AGENT MAY DO, and what its role said it would — the three sets the ROLE
    # column's divergence marker is drawn from (§2.5). `caps_held` is the set
    # `require_capability` reads, `caps_delegable` is the pass-through half (delegable and
    # NOT held), `caps_template` is the effective role template
    # (`roles.template_capabilities`) they are read against.
    #
    # `None` means NOT COMPUTED, and it is a third value rather than an empty list on
    # purpose: an empty `caps_held` is a real answer — a researcher may do nothing — while
    # a hand-built row in a test, a snapshot published by an older collector, and a
    # `collect` that could not load the role table all know nothing about capabilities.
    # Only the third value draws no marker; an empty set draws whatever it diverges by.
    #
    # Lists, not sets, and sorted: this row goes out through `as_dict` as JSON and comes
    # back through `panel.agent_from_dict`, and a set does neither.
    caps_held: Optional[list] = None
    caps_delegable: Optional[list] = None
    caps_template: Optional[list] = None
    # Whether anything BENEATH this agent diverges — the aggregation §2.5 asks for, so a
    # lead's own row says "look below me" instead of leaving twenty leaf rows to be
    # scanned. Computed in `collect` by walking up from each diverged row, the way
    # `richboard.busy_below` aggregates liveness; False on a row nobody computed it for.
    diverged_below: bool = False
    # OPEN WORKTREES THIS AGENT MINTED, and how many its descendants hold between them
    # (§2.2).
    #
    # WHAT THIS REPLACES, named because it was never a decision: until D2, `fork` was fused
    # to `is_top`, so only a top-level orchestrator ever held an open worktree and the
    # fleet's worktree count was small BY CONSTRUCTION. That was an ACCIDENTAL resource
    # bound — nobody chose it, nothing enforced it, and it fell out of a coupling that
    # existed for a different reason. Decoupling the two removed it, and this count is what
    # went in its place: the number a person can see, not a ceiling a lead runs into.
    #
    # `worktrees` is `store.open_worktree_counts` for this row verbatim — spaces
    # this agent forked that still have a checkout; `worktrees_below` is the same number
    # summed over everything beneath it, EXCLUDING its own, so the two are never added up
    # twice by a reader and a lead that forked none itself still says what its subtree
    # costs.
    #
    # 0 on a row nobody computed it for, which is the same shape `diverged_below` uses:
    # the count is not a third-valued fact — an agent that minted nothing and a fleet
    # nobody counted both draw no mark, and drawing one on the second would be the readout
    # inventing news.
    worktrees: int = 0
    worktrees_below: int = 0
    # THE THREE-VALUED LIVENESS OF THIS ROW (§9) — `LIVE`, `RESTORABLE`, `NOT_RESTORABLE`,
    # or None where herdr could not be asked. `liveness()` computes it; see there for the
    # inputs and for why None is not a quieter `NOT_RESTORABLE`.
    #
    # It sits BESIDE `alive` rather than replacing it, and that is deliberate: `alive` is
    # the raw runtime reading ("does herdr list this session"), this is what Switchboard
    # concludes from it, and the two are different facts that different readers want. Every
    # reader that only ever wanted the raw one is untouched.
    #
    # Defaulted and last, for `turn`'s reason: a hand-built row in a test and a snapshot
    # published by a collector running older code both have to construct.
    # EVERYTHING STILL ADDRESSED TO THIS AGENT AND UNREAD, written off or not — what it
    # is HOLDING, as against `unread`, which is what somebody is still owed. The two differ
    # by exactly the mail `_clear_unreadable_mail` has given up on, which is all of it for
    # an agent that cannot come back; see `_held_counts`. Read by the `not_restorable`
    # attention item and nothing else.
    #
    # Defaulted and last, for `turn`'s reason: a hand-built row in a test and a snapshot
    # from an older collector both have to construct.
    held: int = 0
    liveness: Optional[str] = None
    # Whether somebody DECIDED this agent was finished — `sb done`, or a `cleanup` that
    # took its pane. `is_closed()` is the rule and says why a `failed` row is not one.
    #
    # Carried rather than re-derived because the row does not have the columns to re-derive
    # it from (`ended_at` is not on this dataclass), and because `not_restorable` — the
    # attention item — is exactly "gone for good AND nobody closed it". A cleaned-up agent
    # is not restorable either, and raising an item about every one of them would summon a
    # person to every agent that ever finished.
    closed: bool = False
    # THE APPENDIX A ROW THIS AGENT IS ON — one of `DERIVED_STATES`, or None on a row
    # nobody derived it for. Set in `collect` from the same expression `idle_excuse` and
    # `stalled` come from, so the three cannot disagree: `stalled` is true exactly when this
    # is `STALLED`, and every other value names the obligation that explains the idleness.
    #
    # Defaulted and last, for `turn`'s reason: a hand-built row in a test and a snapshot
    # published by a collector running older code both have to construct. None reads as "no
    # opinion" everywhere, which is what a row from before this existed is entitled to.
    derived_state: Optional[str] = None
    # THE INCOMPLETE STEP A STOPPED OWNER IS STILL HOLDING (§6, "a stopped owner does not
    # hide an incomplete Step") — `"<plan>/<step> <name>"`, or None when this agent has not
    # stopped or holds no such Step.
    #
    # `active` or `failed` only. A `blocked` Step is deliberately excluded: its owner is by
    # definition reactivatable and the Plan's own `Needs Human Review` item already
    # represents that wait, so counting it here would put one PR in the queue twice.
    #
    # Non-None is what `sb reconcile` wakes on. Being woken is NOT the attention item —
    # `step_attention` below is — because an ordinary Step-to-Step handoff to an agent that
    # has reported `done` is exactly this shape, and summoning a person to every one of them
    # would poison the queue with the fleet's normal working rhythm.
    stopped_step: Optional[str] = None
    # Whether that Step has reached `Needs You`: the owner cannot be woken at all (not
    # restorable), or the wake was delivered and nothing has happened for
    # `ATTENTION_TIMEOUT`. One more OR'd condition into `needs_human`, with `stopped_step`
    # as its explanation string — the shape that queue already has, rather than a second one.
    step_attention: bool = False

    @property
    def restorable(self) -> bool:
        """Not live, but `sb restore` can bring this exact agent back (§9)."""
        return self.liveness == RESTORABLE

    @property
    def not_restorable(self) -> bool:
        """Gone for good, with work nobody closed — the §12 attention item.

        THREE TERMS, and each of them keeps a whole class of row out of the queue.

        `liveness` is the verdict itself: the session is gone and no command can bring it
        back — its checkout was removed under it, or it never got far enough to have a
        session to resume.

        `not closed` keeps this off every finished row. An agent that reported `done` or
        was cleaned up is also un-restorable, and is nobody's problem; raising an item
        about each one would summon a person to every agent that ever finished.

        The last term is that the death was actually SEEN — either observed on this
        reading (`gone`: unended, absent, and past the spawn window) or already written
        down (`GONE_STATE`, which `gone` cannot be true for because the row has an end on
        it now). Without it the item would outlive nothing and precede everything: a row
        whose pane is plainly there but whose checkout was moved is not a death, and the
        one thing this queue must never become is a list of rows that are merely odd.
        """
        return (self.liveness == NOT_RESTORABLE and not self.closed
                and (self.gone or self.state == GONE_STATE))

    @property
    def caps_diverged(self) -> bool:
        """Whether this agent's live capabilities differ from its role's template.

        False when nothing was computed (`caps_held is None`): a row we know nothing about
        must read as an ordinary one, never as a diverged one — a marker that fires on
        rows nobody measured is a marker people learn to ignore.
        """
        if self.caps_held is None or self.caps_template is None:
            return False
        return (set(self.caps_held) != set(self.caps_template)
                or bool(self.caps_delegable))

    @property
    def role_cell(self) -> str:
        """The ROLE column's text: the frozen role name, plus what has happened to its
        capabilities since (§2.5).

        THE ROLE LABEL IS NEVER REWRITTEN — `agents.role` means "which template this row
        started from" and stays that — so divergence renders ADDITIVELY beside it. A
        mutable label would make the column unstable; a bare frozen one would be silently
        wrong about a `spawn`-granted reviewer forever.

        THE MARK IS SIGNED. `reviewer+` and `lead−` are two different pieces of news —
        "more powerful than its label" and "crippled" — and one undirected mark would
        collapse them into a bit nobody can act on. The `+` is the live case now that a
        spawn seeds the full template (§2.1); the `−` only reaches a LEGACY row narrowed by
        the old ∩-rule. A row that is both carries both signs.

        A DELEGABLE-ONLY cap is drawn distinctly (`researcher →write-tracked`), because
        "may pass this to its children" must never read as "does this itself" — that
        confusion is the whole reason the two bits are separate.

        `↓` says the divergence is BELOW this row, not on it. At twenty sibling rows,
        finding the one granted child by reading twenty leaf rows is not a glance.

        Provenance is deliberately absent: the column carries THAT it diverged and WHICH
        WAY, and `sb who-holds` carries who and why.

        The named forms are dropped for a bare sign past `ROLE_MARK_MAX`. The column is
        sized to content and never clipped (`render`), so naming every cap on a heavily
        granted row would push the rest of the line off a terminal — the sign is the half
        that must survive, exactly as `richboard.marker_short` keeps the word and drops
        the reason.
        """
        if self.caps_held is None or self.caps_template is None:
            return self.role
        held, template = set(self.caps_held), set(self.caps_template)
        deleg = set(self.caps_delegable or ())
        signs, named = "", []
        extra = held - template
        if extra:
            mark = _named_mark("+", extra)
            if mark:
                named.append(mark)
            else:
                signs += "+"
        if template - held:
            # Narrowed rows are not named: what a legacy ∩-narrowed row (§2.1: new spawns
            # seed the full template) is MISSING is the whole template minus what it got,
            # which is longer than the news is worth. The sign says "read this row's caps";
            # `sb who-holds` and `sb inspect` say which.
            signs += "\u2212"
        if deleg:
            mark = _named_mark("\u2192", deleg)
            if mark:
                named.append(mark)
            else:
                signs += "\u2192"
        if self.diverged_below:
            named.append("\u2193")
        return self.role + signs + "".join(" " + n for n in named)

    @property
    def workspace_cell(self) -> str:
        """The WORKSPACE column's text: where this agent IS, plus the worktrees it has
        OPENED (D4, §2.2).

        Two different facts in one column on purpose. `agents.workspace` is a pointer —
        one name, the space this row is attached to — and the count is a resource this row
        is responsible for; they share a column because they are the same subject and
        because the alternative is a new column on a line that already carries eight.

        THE NUMBER IS ALL IT IS. There is no threshold rendering, no colour and no mark for
        a large one: the design's answer to a wide fan-out is visibility, not policing
        (§2.2), and a renderer that started shouting past some number would be a hard cap
        wearing a different hat. Twenty reads as `wt20` and nothing else happens.

        `↓` is the subtree, and it means here what it means in `role_cell`: the news is
        BELOW this row. At twenty sibling rows, adding up twenty leaf counts to find what a
        lead's fan-out cost is not a glance. It EXCLUDES this row's own, so `wt2 ↓18` is
        twenty worktrees and never twenty-two.

        A row that minted none and has none beneath it is exactly what it was before this:
        the workspace name, or `-`.
        """
        cell = self.workspace or "-"
        if self.worktrees:
            cell += f" wt{self.worktrees}"
        if self.worktrees_below:
            cell += f" \u2193{self.worktrees_below}"
        return cell

    @property
    def blocked(self) -> bool:
        """Is this agent waiting on an answer from a person?

        AN OPEN HUMAN-TARGETED QUESTION, and nothing else. It used to be `state ==
        "blocked"` — a word `sb block` wrote into the store — and both the verb and the
        state are gone (#325). What is left is the fact itself, derived: `collect` fills
        `blocked_why` from the open Questions this agent has aimed at the human
        (`store.open_questions_by_asker`), and one of those is exactly what the word meant.

        The NAME is kept rather than churned through every renderer and every published
        envelope, and it is still the right word for the row: something is owed to this
        agent that only a person can pay. What is gone is the claim that the agent is
        *stopped* — nothing forces it to be any more (the Stop gate went with the verb), so
        an agent may perfectly well be working with a question open, and `_derived_row`
        reads the two together rather than assuming one from the other.
        """
        return self.blocked_why is not None

    @property
    def display_state(self) -> str:
        """The one word a readout shows for this agent. Five of them, not four.

        The store's `state` column is a self-report about the TASK — "still open", or the
        terminal word the agent itself wrote. It is not an observation of the pane, and
        drawing it raw is what let a single row say `working` in its STATE column and
        `STALLED — idle 12m` beside it: two vocabularies, un-reconciled, on one line
        (the contradiction Andrew reported). So
        the join this module already computes happens for the STATE column too, once,
        here, and every readout draws the result:

            task open  + herdr says a turn is running   →  working
            task open  + herdr says otherwise           →  idle
            anything else                               →  the store's word

        `idle` is not a new state and `stalled` is not a sixth one. Nothing is stored,
        no predicate is new: `state`, `alive` and `herdr_state` are all already on this
        row, and this reads the three together instead of one of them alone. `stalled`
        stays exactly what it is — idle with nothing to excuse it, no live child, no
        awaited first task, no startup grace — and it stays a QUALIFIER, drawn beside
        this word by `_flags` and `board.marker`, never instead of it.

        Both halves must be known, the rule `stalled` and `gone` are already built on.
        With herdr unreachable (`alive is None`) nothing was observed, so the store's own
        word stands and `render` says at the top that ALIVE is unknown. With herdr
        answered and the agent absent from its list (`alive is False`) no turn can be
        running, so the word is `idle` and the GONE note beside it says why — until the
        absence is confirmed and `_record_gone` writes `failed` into `state` for real.

        Since the activity signal exists, the middle line of that table is OURS and herdr
        is the fallback: `agents.turn` is a fact Claude Code's own runtime wrote down at
        the two edges of the turn, and herdr's reading is a screen-scrape that one
        cosmetic change upstream was able to invalidate for every pane on the machine.
        So the order is: our signal if we have one, herdr's if we do not.

        One herdr reading still outranks ours, and only one: `alive is False`, the agent
        is not in herdr's list at all. No turn can be running in a pane that is not there,
        whatever our last edge said — and that is exactly the reading the crash case needs,
        since a session that dies mid-turn leaves `working` behind forever. GONE says why,
        beside it.

        Honest, too, when the pane signal is wrong in the other direction: with no signal
        of our own, herdr reading a working agent as idle (its busy detector is a known
        upstream weak point) shows `idle` here rather than `working`, which is what the row
        is entitled to claim from what it observed. It never shows two answers at once.

        A terminal row that is TAKING A TURN AGAIN reads `working`, and that is the
        bug Andrew reported: an agent marks `done`, is then spoken to, and works — yet its
        STATE column stays `done` the whole time. `state` is a self-report about the TASK and
        it stays terminal until the agent's next `sb` command reopens it (`broker._revive`),
        which is lazy and may never come. But the turn edge is not lazy: `UserPromptSubmit`
        wrote `turn=working` the moment the agent was poked, and that is the same signal this
        method already trusts over herdr for a running row. So a terminal row with
        our own turn signal live — `turn == working` AND herdr confirming the pane is there
        (`alive is True`) — is drawn `working`, exactly as the resumed agent is. `alive is
        True`, not merely truthy: with herdr unreachable (`alive is None`) nothing confirms the
        pane, so the stored terminal word stands. That test is `working_again`, and it is a
        module function rather than three lines here because `Broker._still_going` asks the
        same question of the same row — a waiting cohort that read the stored word while this
        column read the live one is how one child came to be `working` here and "already
        finished" there. This is a READING only: `state` is not
        touched, so `sb cleanup` still closes the finished row, and `_revive` still does
        the real reopen when the agent acts.

        ONE HONEST LIMIT, because in this repo the docstring is the record and it is real.
        The lost-`Stop`-right-after-`sb done` corner is WIDER than `alive is True` would
        suggest, so do not read that guard as bounding it. `sb done` deliberately does not
        report to herdr, so a finished agent stays in herdr's list — `alive is True` — until
        `sb cleanup` closes it, which on this fleet is days. If that agent's `Stop` was the one
        that got lost, its `turn` is stuck at `working` and this draws it `working` for the
        whole of that time, and nothing repairs it: `stalled`, `signal_drift` and `turn_doubted`
        all begin `state in RUNNING`, which a `done` row is not. It is a real and potentially
        long-lived misread — but a strictly smaller and rarer one than the stale terminal word
        it replaces (which was EVERY resume, Andrew's daily workflow, not a lost-hook corner),
        and there is no cheap safe bound: gating on the idle clock breaks the fix (a chat turn
        runs no `sb`, so idle is already old), and leaning on herdr undoes it whenever herdr
        misreads the resumed pane. So it is stated, not chased.
        """
        if self.state not in RUNNING:
            if working_again(self.state, self.turn, self.alive):
                return TURN_WORKING
            return self.state
        if self.alive is False:
            return "idle"
        if self.turn is not None:
            return self.state if self.turn == TURN_WORKING else self._idle_word
        if self.alive is None:
            return self.state
        return self.state if self.herdr_state not in IDLE_LIKE else self._idle_word

    @property
    def _idle_word(self) -> str:
        """`waiting` when a live wait is in force, otherwise `idle`. The one place the STATE
        column says an idle turn is deliberate.

        Andrew asked for `waiting` to be a real STATUS that OVERRIDES idle, not only a note
        in the info column — where it already lives, as `wait_excuse` drawn by `board.marker`.
        A `waiting` word and a `WAITING — …` marker are the same fact at two widths, the way
        `idle` and `STALLED — …` are: the column says WHICH of the idle-shaped states this is,
        the marker says why.

        A READING like the rest of `display_state`, and it inherits that method's guards
        rather than adding its own. `wait_excuse` is set in `collect` only for a live,
        non-expired declaration (`wait_is_fresh`), and this is reached only where the row is
        already idle — never for a `working` turn (that returns above), a terminal
        row (handled first), or one herdr has dropped (`alive is False` returns `idle`, since
        a pane that is gone is not waiting for anything). So it can only ever turn an `idle`
        into a `waiting`, which is exactly the override that was asked for.

        `idle` stays the fallback whenever the wait has lapsed: past `WAIT_EXCUSE_GRACE`
        `collect` clears `wait_excuse`, and the row is an ordinary idle one that `stalled`
        can then reach — the same lapse the marker already honours.
        """
        return "waiting" if self.wait_excuse else "idle"

    @property
    def signal_drift(self) -> bool:
        """Our signal says a turn is running, and there is no agent in that pane at all.

        THE FAILURE MODE THE ACTIVITY SIGNAL INTRODUCES, named rather than left silent. A
        session that crashes, is killed, or is `/exit`ed mid-turn never fires `Stop`, so
        `agents.turn` says `working` for good: no doorbell will ever be released to it, no
        readout will ever call it stalled, and `sb cleanup` cannot reach a row that is not
        finished. Nothing in the fleet moves it. That is a strictly worse silence than the
        one this signal fixed, unless something independent notices — so this is herdr
        earning its keep as the cross-check (requirement 2 of the brief): it watches the
        pane, which we cannot.

        `herdr_state == UNKNOWN` and deliberately NOT `in IDLE_LIKE`, which is the reading
        you would reach for first and is currently useless. herdr's `unknown` means "plain
        shell or unrecognised program" — no Claude rule matched anything — and it is
        produced by the ABSENCE of a match, so it survives the broken spinner regex that
        took its `working` rule out. Its `idle`, by
        contrast, is what a live agent mid-tool-call reads as today, so drifting on that
        would light up every genuinely working agent in the fleet.

        `idle >= STALL_GRACE` is a debounce and not a timeout: a pane can read `unknown`
        for a moment during a spawn, or while a tool call has a full-screen program in it.
        No N is being asked to distinguish a long tool call from a finished turn — the
        edges already do that — so the constant here is only "long enough that a flicker
        is not a death", and the existing grace is the right size for that without
        inventing a new one.

        A flag, never a state: `stalled` is idle with no excuse, this is working with no
        pane to work in, and neither is a sixth word for the STATE column. Nothing is
        written back — surfacing beats guessing (C9) — and the row is left for a person,
        which is why `needs_human` counts it.

        This is NOT the wedge `turn_doubted` repairs, and the two are deliberately disjoint
        on `herdr_state`: here the pane runs nothing herdr recognises, there it runs a
        perfectly healthy Claude that herdr reads as idle because the turn genuinely ended
        and only the `Stop` hook's write was lost. The second is the ordinary one, and it is
        the one with a repair; a pane with no agent in it has nothing to be pinged back to
        life and stays a person's to decide about.
        """
        return (self.state in RUNNING and self.turn == TURN_WORKING
                and self.alive is True and self.herdr_state == UNKNOWN
                and self.idle >= STALL_GRACE)

    @property
    def turn_doubted(self) -> bool:
        """Our signal says a turn is running, and nothing else agrees any more.

        THE REPAIR PATH FOR A `working` EDGE THAT WAS NEVER CLOSED. `signal_drift` names
        the case where the pane is running nothing recognisable; this names the far more
        ordinary one, where the pane is a perfectly healthy Claude sitting at its prompt and
        the `Stop` hook simply never wrote. Three real paths reach it and all three are
        silent — `store.set_turn` swallows a locked database, `hooks.run` catches
        everything, and the `Stop` entry has a 10-second timeout that fails open — and the
        row it leaves behind is worse than anything this signal fixed: `stalled` is false so
        no readout ever names it, `gone` is false because the pane is alive,
        `signal_drift` is false because herdr answers `idle` rather than `unknown`, and
        `sb cleanup` refuses a row that has not reported an end. Its `--when-idle` mail is
        held for good. Constructed live and confirmed to behave exactly that way.

        So a `working` edge is a fact with an age, and past a point it stops being evidence.
        Both halves have to hold, and neither is enough alone:

            no event of its own for TURN_STALE_GRACE   — it has not run an `sb` command,
                                                          sent mail or read any, for 30 min
            herdr, asked and answering, says its pane   — `alive is True` and a state in
            is running no turn                            IDLE_LIKE

        `alive is True` and not merely truthy: a herdr outage (`alive is None`) observed
        nothing, and an agent herdr answered about and did not list is GONE's case, not
        this one. `herdr_state in IDLE_LIKE` and pointedly not `!= WORKING`, because
        `unknown` is `signal_drift`'s reading and `blocked` is a person being asked
        something in the TUI — an agent sitting on a permission prompt is mid-turn, and it
        is the shape that produces the longest silences of all.

        This is a doubt and not a verdict. It says a reading disagreed once; `_sustained`
        is what requires the disagreement to hold, and `_forget_turn` is the only thing that
        acts on it. Herdr's reading is intermittent, so one disagreement must never be
        enough to move a row — that is the finding this design is built on rather than
        around.
        """
        return (self.state in RUNNING and self.turn == TURN_WORKING
                and self.alive is True and self.herdr_state in IDLE_LIKE
                and self.idle >= TURN_STALE_GRACE)

    @property
    def stall_source(self) -> str:
        """Which signal said this agent's turn had ended. For the readouts, one phrase."""
        return ("its turn-end hook fired" if self.turn is not None
                else f"herdr says {self.herdr_state}")

    @property
    def at_prompt(self) -> bool:
        """herdr's own detector says the TUI is waiting on a person.

        We never report a state to herdr at all (`Herdr.report_state` carries the
        measurement: any report evicts the pane's named agent for good), so this only ever
        comes from herdr, and it means a permission prompt or similar is sitting unanswered
        on screen. Nothing to do with a Question — that is our own object, and herdr has
        never heard of it.
        """
        return self.herdr_state == BLOCKED

    @property
    def finished(self) -> bool:
        return self.state in FINISHED

    @property
    def waiting_to_be_rung(self) -> bool:
        """Mail is sitting here that this agent has no way of knowing about.

        Distinct from unread, and the distinction is the whole point (see the module
        note): unread means we rang and it has not looked, so the agent knows. This is the
        subset it was never told about AND has not read of its own accord either — nothing
        on its screen, nothing in its context. If the ring never comes, this mail sits
        forever with nothing to say so.
        """
        return self.undelivered > 0

    @property
    def ringable(self) -> bool:
        """Mail here that a doorbell could actually announce, right now.

        `waiting_to_be_rung` says mail is stuck; this says a ring would move it, and
        SINCE #325 THEY AGREE ON EVERY ROW. They used to differ in one case: an agent that
        had called `sb block` was stopped waiting on a person, `broker._ring` held its mail
        back for as long as that lasted, and a collector tick that kept rediscovering it
        paid a spawned process every ten seconds for nothing (85 of them for one block held
        thirteen minutes — `notes/PRINCIPLES.md` C10). There is no `blocked` state and no
        such holdback any more: an agent with an open Question is an ordinary idle agent
        and its mail rings like anyone else's.

        Kept rather than folded into its sibling because both are published in `as_dict`
        and read by the collector, and because the two questions are still different
        questions — this one is about the doorbell, that one about the mailbox.
        """
        return self.undelivered > 0

    @property
    def needs_human(self) -> bool:
        """Something is owed to this agent, and only a person can pay it.

        `stalled` belongs here for the same reason the other three do, even though the
        agent is not asking: its turn ended without `sb done` or a Question, so the store
        will say `working` about it forever, no doorbell will ever ring it again, and
        `sb cleanup` will not touch it — its turn edge ended cleanly, so it is not a row
        switchboard ever gave up on, which is the only unfinished row a sweep takes.
        Nothing in the fleet moves it. Left out of this predicate it appeared only in the DRIFT block at the bottom
        of a full readout and in `--json`, so `sb status --needs-me` — the filter for
        "what wants me" — was the one view that dropped it.

        `signal_drift` belongs here for exactly the same reason, one step further along:
        its turn never ended as far as anything can tell, its pane is running no agent,
        and there is no mechanism at all that will ever touch that row again. See that
        property for why it is not simply reaped.

        `not_restorable` is §12's own item type ("agents that are not restorable — their
        held Steps/Questions cannot resume themselves"), and it is the one row here that is
        beyond every mechanism at once: no doorbell, no stall nudge and no `sb restore`
        reaches it. Its restorable sibling is deliberately NOT here — that one is waiting
        for a command, not for a decision, and putting a whole restarted fleet in this
        queue is the flood §9 exists to prevent.

        `step_attention` is the stopped-owner backstop (§6): this agent has stopped while
        still owning an `active` or `failed` Step, and either it cannot be woken at all or
        the wake it was sent has gone unacted on past `ATTENTION_TIMEOUT`. It is the one
        condition here that is about work rather than about the agent, and it is here rather
        than in a queue of its own for the reason every other row is: the queue is a
        fleet-wide filter over this boolean plus a per-row explanation, and it is already
        general enough. The wake comes first and is not this — see `stopped_step`.
        """
        return (self.blocked or self.at_prompt or self.unread > 0
                or self.waiting_to_be_rung or self.stalled or self.signal_drift
                or self.not_restorable or self.step_attention)

    @property
    def inferred_summons(self) -> bool:
        """Whether the reason to summon a human here is INFERRED rather than declared.

        The two halves of NEEDS YOU are not the same kind of fact. `blocked` is an open
        Question this agent wrote down when it stopped to ask, and `gone` is an absence
        herdr confirmed and held for GONE_CONFIRM_GRACE; neither can be true for one tick
        and false the next. These three are read fresh every tick off signals that do go the
        other way a second later — a turn edge, a herdr screen-scrape — and they are
        exactly the rows that flashed into NEEDS YOU for a frame and back out.

        `signal_drift` is here for completeness rather than because it flickers: it already
        requires STALL_GRACE of quiet, so the debounce below can never be what decides it.

        `awaiting_keypress` is named for the same reason it is named in `board.wants_you`:
        it can only be set on a row that is already `stalled`, so it adds nothing to this
        set today, but it is the most inferred reading on the row — a single frame of
        herdr's screen classifier — and it must never come to be the one summons that
        reaches a human without settling first.
        """
        return bool(self.stalled or self.at_prompt or self.signal_drift
                    or self.awaiting_keypress)

    @property
    def settled(self) -> bool:
        """Has this row's summons held long enough that a board should draw it?

        A debounce and NOT a new predicate: `stalled`, `at_prompt` and `needs_human` are
        untouched, and so is everything that acts on them — the stop gate still gates,
        `--needs-me` still lists. What this gates is one thing, the
        SUMMONS: whether a human is called over to a row whose trouble may not outlive the
        frame it is drawn in.

        True for anything that is not an inferred summons at all, so a blocked agent and a
        gone one are drawn the instant they are seen — and true when `needs_for` is None,
        which is what a reader gets when nobody watched continuously enough to time the
        condition (`sb status`, any snapshot from a collector predating this). Unknown
        means SHOW: a debounce that hides a row because it has no history is a debounce
        that hides rows forever on the readouts that never had one.
        """
        if not self.inferred_summons or NEEDS_SETTLE <= 0:
            return True
        return self.needs_for is None or self.needs_for >= NEEDS_SETTLE

    @property
    def archived(self) -> bool:
        """Its pane is not on herdr, and it is old enough for that to mean something.

        A RENDERING FACT. Computed every tick and never written anywhere — no column, no
        state, no event. "Absent from herdr" is the same signal that, when it was
        *recorded*, ended live agents (`_record_gone` writing `failed` from a read path).
        Using it to decide what to DRAW is safe for one reason: a wrong guess costs one
        frame and the next tick corrects it. The moment anything stores this, that
        argument is gone and so is the safety.

        `alive is False`, not `if not self.alive`. `alive` is a tri-state and `None`
        means herdr could not be reached at all, so `is False` is reachable only when
        herdr *answered*. A herdr outage therefore archives nothing and the whole tree
        draws, with no branch anywhere having to remember to check for it — the type
        carries the rule, and a `None` cannot be forgotten the way an `if` can.

        `age >= SPAWN_GRACE` and deliberately not the exact `spawning` predicate, which
        also reads `session_id` (see `collect`) — not a field of this dataclass, so a
        renderer could not recompute it. Dropping that half makes the guard strictly
        WIDER, so this never archives anything the collector's own predicate would have
        spared; at worst a genuinely dead agent stays on screen for one grace window.
        That is the reversible direction: showing a dead row costs a line, hiding a live
        one costs the human an agent.

        It does not read `state`. Not `finished`, not `gone`. Archived
        means one thing — herdr does not have this pane — and what the store believes
        about the agent is the STATE column's question, answered next to it.
        """
        return self.alive is False and self.age >= SPAWN_GRACE

    def as_dict(self) -> dict:
        d = {f: getattr(self, f) for f in (
            "name", "role", "parent", "depth", "state", "herdr_state", "alive", "turn",
            "stalled", "gone", "unread", "age", "idle", "last_activity",
            "workspace", "task", "blocked_why", "summary",
            "undelivered", "undelivered_age", "undelivered_answer", "idle_excuse",
            "wait_expired", "wait_excuse",
            "needs_for", "awaiting_keypress", "pane_id",
            "caps_held", "caps_delegable", "caps_template", "diverged_below",
            "worktrees", "worktrees_below",
            # STORED, not derived, and both of them: a renderer reading a published
            # envelope cannot recompute either — `liveness` needs herdr and the filesystem,
            # `closed` needs columns this row does not carry — and `panel.agent_from_dict`
            # reads exactly the dataclass's own field names back.
            "liveness", "closed", "held",
            # Derived in `collect` and carried for the same reason `liveness` is: a
            # renderer reading a published envelope cannot recompute any of the three.
            # `derived_state` needs the whole fleet's obligations, and the two Step fields
            # need a plugin's state directory — neither of which a board may open.
            "derived_state", "stopped_step", "step_attention",
        )}
        # Derived, but part of the contract: a consumer must not have to re-derive drift
        # from a rule that lives in this file.
        d.update(display_state=self.display_state,
                 blocked=self.blocked, at_prompt=self.at_prompt,
                 finished=self.finished, needs_human=self.needs_human,
                 waiting_to_be_rung=self.waiting_to_be_rung,
                 ringable=self.ringable,
                 signal_drift=self.signal_drift,
                 settled=self.settled,
                 turn_doubted=self.turn_doubted,
                 restorable=self.restorable,
                 not_restorable=self.not_restorable,
                 archived=self.archived)
        return d


@dataclass
class Snapshot:
    now: int
    agents: list[AgentStatus]       # tree order: a parent immediately precedes its children
    herdr_error: Optional[str] = None    # set when `agent list` failed; alive is then None
    hidden: int = 0                      # finished agents dropped by live_only

    @property
    def counts(self) -> dict:
        return {
            "agents": len(self.agents),
            "alive": sum(1 for a in self.agents if a.alive),
            "stalled": sum(1 for a in self.agents if a.stalled),
            "gone": sum(1 for a in self.agents if a.gone),
            "blocked": sum(1 for a in self.agents if a.blocked),
            "at_prompt": sum(1 for a in self.agents if a.at_prompt),
            "unread": sum(a.unread for a in self.agents),
            "undelivered": sum(a.undelivered for a in self.agents),
            "waiting_to_be_rung": sum(1 for a in self.agents if a.waiting_to_be_rung),
            "hidden": self.hidden,
        }

    @property
    def needs_human(self) -> list[AgentStatus]:
        return [a for a in self.agents if a.needs_human]

    def as_dict(self) -> dict:
        return {
            "now": self.now,
            "herdr": "unavailable" if self.herdr_error else "ok",
            "herdr_error": self.herdr_error,
            "counts": self.counts,
            "agents": [a.as_dict() for a in self.agents],
        }


# ---------------------------------------------------------------------------
# Collection
# ---------------------------------------------------------------------------


def is_closed(row) -> bool:
    """Did somebody DECIDE this agent was finished? The closest thing to a closed Task.

    Two ways, and both are a decision somebody made rather than an absence anybody
    observed:

    - the agent reported a terminal word of its own — `sb done` writes `done`;
    - `cleanup` took its pane away — it ends the row and clears `pane_id` in the same
      breath (`broker._stop_panes`, `broker.cleanup`), so `ended_at set AND pane_id NULL`
      is precisely "we closed this one". `collect` already reads that pair exactly this
      way to decline a stale herdr listing.

    `failed` is deliberately NOT closed. It is `_record_gone`'s inference from an absence,
    not anybody's decision, and the whole of §9 is that a missing runtime session never
    ends a Switchboard agent. A row we inferred dead is still ours to bring back.

    WHY THIS FUNCTION EXISTS AT ALL, stated rather than buried: §9 wants restore scope to
    follow TASK lifecycle — an open Task restores its agents, an explicitly closed one does
    not. The first-class Task object with that lifecycle is a later wave (#332/#333) and
    does not exist yet, so this is the durable PROXY for "belongs to an open Task": an
    agent nobody closed. It is deliberately the narrower reading — every row that restored
    before still does — and the literal `Task.open/closed` gate replaces it when Task
    arrives.
    """
    if row["state"] in FINISHED and row["state"] != GONE_STATE:
        return True
    return row["ended_at"] is not None and row["pane_id"] is None


def liveness(row, alive: Optional[bool], *, spawning: bool = False,
             checkouts: Optional[dict] = None) -> Optional[str]:
    """`live` / `restorable` / `not restorable` for one row — or None if herdr was not asked.

    §9's three values, derived from four durable inputs and nothing else: whether the
    runtime still lists the session (`alive`, the caller's own reading), whether anybody
    closed the row (`is_closed`), whether there is a session id to resume, and whether the
    checkout is still on disk.

    The last two are exactly `Broker.restore`'s own refusals, and that is the point rather
    than a coincidence: "restorable" has to mean the thing `sb restore` can actually do,
    or the board promises a recovery that the command then declines. Restore refuses a row
    with no session id ("nothing to restore") and one whose checkout is gone ("restore is
    gone once the worktree is; the push is the recovery path"), so both are `not
    restorable` here.

    `alive is None` returns None and never `not restorable`: an unreachable herdr observed
    NOTHING, and rounding that down to "gone for good" is how a hiccup would raise an
    attention item about a fleet that never stopped. Every caller treats None as "leave
    this row exactly as it was".

    `spawning` returns None for the same reason and is the same answer: a row `delegate`
    has written but herdr has not started yet is absent because it has not arrived, and
    absence proves nothing about it until `SPAWN_GRACE` is over (see `collect`, which
    computes it). Without this a claim mid-spawn reads `not restorable` on its session-id
    branch below — which would drop it out of its parent's `live_parent` set and summon a
    human about an agent that is two seconds old.

    `checkouts` is an optional `{path: exists}` memo for a caller classifying many rows in
    one pass — a fleet shares a handful of checkouts between hundreds of rows, and the
    `is_closed` short-circuit above already keeps the finished ones from ever asking.
    """
    if alive is None:
        return None
    if alive:
        return LIVE
    if spawning:
        return None
    if is_closed(row):
        return NOT_RESTORABLE
    if not row["session_id"]:
        return NOT_RESTORABLE
    where = _col(row, "cwd")
    if where:
        if checkouts is None:
            checkouts = {}
        if where not in checkouts:
            checkouts[where] = Path(where).is_dir()
        if not checkouts[where]:
            return NOT_RESTORABLE
    return RESTORABLE


def awaiting_keypress_screen(explain: object) -> bool:
    """Does herdr's classifier admit it does not recognise what is on this pane?

    A PLAIN FUNCTION OVER ONE PARSED `herdr agent explain --json` PAYLOAD, and that is the
    whole of the decision — the wiring around it only decides who gets asked. It is a
    function and not a method so it can be unit-tested on the captured payloads directly,
    with no herdr and no fake herdr in the way (the fakes model `agent list` and nothing
    else, and are not to be grown).

    The rule, checked against all nine captures in `research/modal-captures`: herdr matched
    NO rule (`matched_rule: null`) and fell back to its known-agent-idle default. Three
    real modals read that way; all six negative controls did not, including the one that
    matters most — capture 07, an agent that ended its turn without `sb done` and is
    sitting at an ordinary prompt box, which is honest STALLED and which herdr matches
    `live_prompt_box` on. `agent_status` alone cannot tell those two apart: both say
    `idle`, both say `interactive_ready`.

    WHAT IT DOES NOT SAY. Not "a dialog is on screen" — only that herdr's manifest has no
    rule for this screen, which is what makes a dialog it has never seen look idle. A modal
    herdr happens to have a rule for reads as False here and stays plain STALLED, and so
    does any unfamiliar screen this has never been tried against. That is the required
    failure direction: false negatives degrade to today's row.

    Everything unrecognisable is False, deliberately and at every step — a payload that is
    not a dict (a timeout swallowed upstream, an empty result, a shape herdr changes under
    us), a matched rule of any kind, a different fallback reason, a state that is not idle.
    "No opinion" and "not a modal" are the same answer here because they lead to the same
    row, and only ever the row that would have been drawn anyway.
    """
    if not isinstance(explain, dict):
        return False
    if explain.get("matched_rule") is not None:
        return False
    if explain.get("fallback_reason") != NO_RULE_FALLBACK:
        return False
    # herdr's own verdict for the pane, as the same payload reports it. Belt and braces
    # over the caller's gate rather than a second opinion: `working` or `blocked` here
    # would mean something IS happening, and neither is this state whatever the rule field
    # says. `IDLE_LIKE` rather than `== "idle"` because `done` is herdr's fifth display
    # state for the same reading (see the note on that constant).
    return explain.get("state") in IDLE_LIKE


def _mark_awaiting_keypress(h: Optional[Herdr], agents: list[AgentStatus],
                            now: int) -> None:
    """Stamp the narrower label on the rows that already earned the broader one.

    IDLE MUST STAY FREE. `collect` costs one herdr subprocess for the whole fleet, and the
    collector re-runs it every `display.board_refresh` seconds — now 0.5 s, not 2 s;
    `agent explain` is one subprocess PER AGENT and reads the pane to answer, so asking it
    about every row every tick would multiply the most expensive part of the tick by the
    size of the fleet (collector.py's docstring measures where a tick's time actually
    goes). So the question is only ever asked about rows `collect` has ALREADY decided are
    stalled — normally none, occasionally one — and a healthy fleet pays nothing at all
    for this.

    THREE GATES, and at 0.5 s all three earn their place:

    - `stalled and alive is True`, below, which is what makes the normal cost zero.
    - the stall must have HELD for `NEEDS_SETTLE`, the same window the NEEDS YOU debounce
      uses. A turn gap is 2 s and the tail of a spawn is 30 s, and neither will be drawn
      as a summons before it settles, so asking herdr about one buys a reading nothing
      would draw — while costing a fifth of a frame at the exact moment a person is
      watching the board move. `a.idle` is the cheap form of that question: it is on the
      row already, it needs no memory, and for a row this function can see at all it is
      counting the same silence `settled` counts.
    - `KEYPRESS_PROBE_GAP` since this row was last asked about. The two above bound a
      transient; a real stall lasts hours, and without this it would spend 120 ms of every
      500 ms tick for the whole of it — which `collector._gap` would answer by slowing the
      board down, undoing the interval PR #66 shortened.

    That gate is also what keeps the label honest about the case it would most easily get
    wrong. A freshly spawned agent that has been sent a message and is not yet detected as
    working is STARTING, not stuck, and can sit in NEEDS YOU for more than a frame; it is
    excused out of `stalled` by `idle_excuse` (`starting up`, the session-id grace) before
    this function ever sees the row, and this adds no path back in — it only ever narrows
    an existing stall, never creates one.

    That gate is doing real work there, not being careful about nothing. A healthy,
    authenticated Claude read as an unmatched screen for the first few seconds after
    `agent start`, while its splash screen was still drawing and its prompt box did not
    exist yet to be matched, and read as `live_prompt_box` on every reading after — which
    is a STARTING agent producing this signal, and is precisely the row the stall gate
    keeps away from here.

    What the row does with the answer is the debounce's business and not this function's:
    `awaiting_keypress` is in `inferred_summons`, so a board draws it only once the row's
    summons has `settled`, exactly as it draws the STALLED underneath it.

    `alive is True` and not merely truthy, for the reason `turn_doubted` gives: there is no
    pane to explain if herdr answered and did not list the agent, and nothing was observed
    at all if herdr could not be reached.

    Anything that goes wrong leaves the row alone. A herdr that times out, refuses, or
    answers in a shape we cannot read is not evidence of a dialog — it is no evidence — and
    the row keeps the STALLED it already had.
    """
    if h is None:
        return
    # A herdr that cannot answer this question is one more way to have no opinion, and the
    # only one worth naming: `collect` is handed test doubles and older objects that model
    # `agent list` and nothing else, and none of them should have to learn about panes to
    # keep working (house rules — the fakes are not to be grown).
    ask = getattr(h, "explain_agent", None)
    if ask is None:
        return

    candidates = [x for x in agents
                  if x.stalled and x.alive is True and x.idle >= NEEDS_SETTLE]
    # Forget every row that is not a candidate now, BEFORE anything is read back: a row
    # that worked again and stalled again is a new stall, and must not inherit the answer
    # given about the pane it had last time.
    for name in set(_KEYPRESS_SEEN) - {x.name for x in candidates}:
        del _KEYPRESS_SEEN[name]

    # Least recently asked about first, and never `agents` order — an order that depends on
    # the rest of the fleet is an order that can decide one row's label from another row's
    # state, which is exactly the flicker qa-10 caught. Name breaks the tie so two rows
    # asked about in the same second still have a fixed order.
    spent = 0
    started = time.monotonic()
    for a in sorted(candidates, key=lambda x: (_KEYPRESS_SEEN.get(x.name, (0, False))[0],
                                               x.name)):
        asked_at, answer = _KEYPRESS_SEEN.get(a.name, (0, False))
        # Inside the gap, and over either budget outside it, all answer from what was last
        # seen. Over budget is the load-bearing one: a row that HAS an answer keeps it rather
        # than reverting to "no opinion", so a busy tick can delay a first reading but can
        # never take a label off a row that already earned one. The wall-clock budget is
        # checked with `spent` so it never trips before the first probe of a tick — a quiet
        # fleet still makes progress one row at a time — and stops the rest the moment a slow
        # herdr has cost this tick its share.
        over_budget = spent >= KEYPRESS_PROBE_MAX or (
            spent and time.monotonic() - started >= KEYPRESS_PROBE_BUDGET)
        if now - asked_at < KEYPRESS_PROBE_GAP or over_budget:
            a.awaiting_keypress = answer
            continue
        spent += 1
        try:
            a.awaiting_keypress = awaiting_keypress_screen(ask(a.name))
        except (HerdrError, OSError):
            # No answer is not an answer, and it is not the OLD answer either: a herdr that
            # has stopped answering must not leave a row telling a human to go and press a
            # key on the strength of a reading nothing can confirm any more. The row degrades
            # to plain STALLED for as long as the outage lasts (`answer` False).
            #
            # RECORDED, not forgotten — `(now, False)`, so `KEYPRESS_PROBE_GAP` throttles the
            # RETRY. Popping the row made it "never asked", which sorts it first and passes the
            # gap check, so it was re-probed every single tick — and once the probe deadline is
            # short (`timeouts.keypress_probe`), a herdr slow enough to miss it makes every
            # such probe fail, so every tick paid the full deadline on that row forever. That
            # was the collector cost this whole change exists to cut. Recording the failure
            # costs one thing and it is worth naming: recovery is up to a gap slower once herdr
            # answers again, which for a label this incidental is the right trade.
            _KEYPRESS_SEEN[a.name] = (now, False)
            a.awaiting_keypress = False
            continue
        _KEYPRESS_SEEN[a.name] = (now, a.awaiting_keypress)


def _match(row, agent, tracks_terminal: bool):
    """herdr's listed agent for this row, or None if that listing is not about this row.

    Lifted out of `collect`'s loop unchanged so the liveness pre-pass and the row build can
    ask it once each without two copies of the rule. The two guards are the two ways
    herdr's answer can be about somebody else, and both are documented in place below.
    """
    # A NAME IS NOT AN IDENTITY. herdr's `agent list` is machine-global and every
    # switchboard store mints names from the same small role vocabulary independently
    # (`broker._compose_name`), so a row that died days ago in this store matches a live
    # agent belonging to a fleet in some other checkout — and is then drawn as alive,
    # a different ghost each time, on nothing but a shared name. Worse, the false
    # "present again" clears the gone debounce below (`_confirmed_gone`), so the row
    # can never be confirmed dead for as long as the stranger runs.
    #
    # Both sides already carry identifiers this store never compared. When one is
    # known on both sides and the two DISAGREE, this is somebody else's agent wearing
    # our name — not found, exactly as if herdr had never listed it. When either side
    # is blank the question cannot be asked and the name match stands, which is the
    # behaviour that shipped: a row mid-spawn has neither id yet (see `spawning`
    # below), and that window is covered by grace, not by this.
    #
    # TERMINAL ID is the one that does the work, and the choice is measured rather
    # than preferred. herdr's `agent list` carries no `agent_session` at all on 0.8.x
    # — every `Agent.session_id` off that path is `""` (checked against every agent
    # herdr listed on this machine), so a session-id comparison alone would be a
    # guard that can never fire. `terminal_id` is on every listed agent, is unique per
    # agent, and is the handle herdr itself documents as STABLE (`herdr.Agent`); our
    # side writes it at the only two moments a row can acquire a pane, spawn and
    # restore (`broker._spawn`, `broker.restore`), and 459 of this store's 463 rows
    # carry one. `pane_id` is deliberately NOT used: herdr changes it on a pane move,
    # so a live agent could disagree with its own row and be read as dead.
    #
    # The session id is compared too, for nothing it catches today: should herdr start
    # reporting `agent_session`, it is the stronger identity and this already uses it.
    if agent is not None and (
            (tracks_terminal and row["terminal_id"] and agent.terminal_id
             and agent.terminal_id != row["terminal_id"])
            or (row["session_id"] and agent.session_id
                and agent.session_id != row["session_id"])):
        agent = None
    # A PANE WE CLOSED is gone whatever herdr still lists, and this is the second way
    # the store outranks `agent list`. `cleanup` and `_stop_panes` end the row and clear
    # its `pane_id` in the same breath they close the pane (`broker._stop_panes`,
    # `broker.cleanup`), so `ended_at set AND pane_id NULL` is precisely "we took this
    # agent's pane away". herdr's own reaper can lag that close by minutes — measured at
    # ~5 min after a mass force-close on the lore fleet, where every closed row kept
    # `alive` and stayed drawn on the board the whole time, then vanished together the
    # instant herdr finally reaped the batch. We hold the more authoritative fact, so we
    # decline the stale match exactly as the identity guard above does: `alive` reads
    # False and the row archives on the NEXT tick rather than waiting on herdr. It can
    # only ever be a finished, pane-cleared row — a live agent always carries a `pane_id`
    # (spawn and `restore` both set it) and a null `ended_at` — so this never hides
    # anything still running.
    if agent is not None and row["ended_at"] is not None and row["pane_id"] is None:
        agent = None
    return agent


def _bound_waits(agents: list, awaited_children: dict, plan_peers: dict,
                 awaiting_reply: dict) -> None:
    """Break a derived wait whose every subject is itself getting nowhere (§6).

    THE LOOPHOLE THIS CLOSES. A derived wait is an obligation, and an obligation held
    against an agent that is itself parked explains nothing: a chain of leads each waiting
    on the lead below it, all the way down to one stalled worker, used to read as a fleet
    of patiently-waiting agents with a single quiet row at the bottom that nobody was
    looking at. §6: "It is also bounded, to stop a chain of parked agents mutually
    explaining itself all the way up."

    TWO THINGS HAVE TO BE TRUE, both of them. The waiter must be idle past
    `STALL_THRESHOLD` — a wait that has only just begun is not evidence of anything — and
    EVERY agent it awaits must be unproductive. One awaited agent that is working, or that
    is waiting for a reason already in a person's queue, holds the wait: "A child that is
    idle for a *surfaced* reason (it is `waiting on human`, or `awaiting external`) does not
    break the parent's wait, because that reason is already in the queue; only an
    unproductive, unexplained-or-chained child does."

    ONE LEVEL AND NOT A FIXPOINT, which is #324's own Not-in-scope. Every reading below is
    the subject's PROVISIONAL row — what it derived before this pass ran — so two agents
    waiting on each other both break on the same pass and neither is resolved against the
    other's post-break verdict. Iterating to a fixpoint would break longer rings too and is
    exactly the recursion that was left out; a longer ring breaks on the pass after the one
    that breaks its innermost link, which is one derivation tick later.

    An EMPTY awaited set is not a bound and never breaks anything, and neither is a DECLARED
    wait. `sb waiting` is a first-class declaration with an expiry of its own —
    `WAIT_EXCUSE_GRACE`, and DESIGN-TRUTH pins that stall detection recognises each
    declaration for its window — so a row carrying one is left to that mechanism whatever its
    children are doing. Two opinions about one declaration is how the fleet comes to say
    "waiting" on one readout and "stalled" on the next.
    """
    was = {a.name: a.derived_state for a in agents}
    live = {a.name: a for a in agents}

    def unproductive(name: str, chained: tuple) -> bool:
        other = live.get(name)
        # Not in the snapshot, or gone for good: an obligation held against an agent that
        # cannot come back is no explanation at all (§6, the dead-asker escape).
        return other is None or other.not_restorable or was.get(name) in chained

    for a in agents:
        if (a.stalled or a.idle_excuse is None or a.wait_excuse is not None
                or a.idle < STALL_THRESHOLD):
            continue
        if a.derived_state == WAITING_ON_CHILD:
            # The table's own pair: a child that is `stalled` or is itself `waiting on
            # child` is the chain this exists to cut. Nothing else about a child breaks it.
            awaited, chained = awaited_children.get(a.name, ()), (STALLED, WAITING_ON_CHILD)
        elif a.derived_state == WAITING_ON_AGENT:
            # `waiting on agent` is bounded "the same way", and the ring it has to cut is
            # its own: agents waiting on each other are each `waiting on agent`, so that
            # word joins `stalled` and the child chain in the unproductive set here.
            awaited = sorted(set(plan_peers.get(a.name, ()))
                             | set(awaiting_reply.get(a.name, ())))
            chained = (STALLED, WAITING_ON_CHILD, WAITING_ON_AGENT)
        else:
            continue
        if not awaited or not all(unproductive(n, chained) for n in awaited):
            continue
        a.stalled, a.idle_excuse, a.derived_state = True, None, STALLED


def _stopped_owners(agents: list, duties, woken: dict, now: int) -> None:
    """A stopped owner does not hide an incomplete Step (§6). -> nothing; rows are stamped.

    EVALUATED ON EVERY READING and not only at a transition, which is the sentence §6 spends
    a line on: "an owner that goes `stalled` while already holding an `active` Step is caught
    like one that stopped earlier". There is no edge to hook — the owner did not do anything
    when it stopped, that is what stopping is — so the only honest place for this is the
    recompute that runs anyway.

    `blocked` Steps are excluded, and the exclusion is load-bearing rather than tidy: a
    `blocked` Step is a `Merge` whose PR is waiting on a person, its owner is by definition
    reactivatable, and the Plan's `Needs Human Review` item is already that wait in the
    queue. Including it would put one pull request in front of a person twice, under two
    different headings, for as long as it took them to merge it.

    TWO STAGES, and only the second one is an attention item. `stopped_step` says the Step
    wants its owner woken — an ordinary Step-to-Step handoff to an agent that reported `done`
    is exactly this shape, and it must stay inside the agent tree. `step_attention` is what
    reaches a person: the owner cannot be woken at all, or a wake was delivered and nothing
    happened for `ATTENTION_TIMEOUT`.
    """
    if not duties.steps:
        return
    rows = {a.name: a for a in agents}
    for step in duties.steps:
        if str(step.get("state") or "") not in (STEP_ACTIVE, STEP_FAILED):
            continue
        owner = rows.get(str(step.get("owner") or ""))
        if owner is None or owner.stopped_step is not None:
            continue
        if not (owner.not_restorable or owner.derived_state in (COMPLETED, STALLED)):
            continue
        # `<plan>/<step>` first, because that is what somebody TYPES to act on it, and the
        # display name after it only where it is one — a step whose author left it nameless
        # falls back to its own id, and `p-1/step-4 step-4` says the id twice.
        sid, label = str(step.get("step") or ""), str(step.get("name") or "")
        owner.stopped_step = (f"{step.get('plan')}/{sid}"
                              + (f" {label}" if label and label != sid else ""))
        sent = woken.get((owner.name, step_ref(owner.stopped_step)))
        owner.step_attention = bool(
            owner.not_restorable or (sent is not None and now - sent >= ATTENTION_TIMEOUT))


def step_ref(label: Optional[str]) -> str:
    """The `<plan>/<step>` half of a `stopped_step` label — what somebody types.

    A label is `"p-1/step-4 review"`: the reference first, then the step's display name
    where it has one. Everything that has to MATCH two mentions of one step — the wake's
    event and the timeout read against it — keys on the reference alone, because a display
    name is renamed freely and a wake whose key changed under it would start its clock
    again with nothing having happened.
    """
    return str(label or "").split(" ", 1)[0]


def _step_wakes(db: sqlite3.Connection,
                only: Optional[str] = None) -> dict[tuple[str, str], int]:
    """When each Step's owner was last woken about it. -> (agent, `<plan>/<step>`) -> epoch.

    The clock `ATTENTION_TIMEOUT` runs against, and it is read off the event log rather than
    stored on a row for the reason every other timing here is: the wake IS an event, and a
    column would be a second copy of it that could disagree. `Broker.wake_stopped_owners`
    is the only writer.

    KEYED ON THE STEP AND NOT ONLY THE AGENT. An agent keeps holding steps after it stops —
    it completes one, stops again later still holding another — and an agent-keyed clock
    hands the second step the first one's timestamp: an old wake makes a step that has never
    been poked reach `Needs You` at once, and a recent one hides a step that has. Each wake
    times the step it was actually sent about.

    Scoped by `only` on the single-agent fast path, like every other scan in this file, so
    `sb inspect` hits `idx_events_agent` rather than grouping the fleet's whole event table.
    Read in Python rather than by a SQL `GROUP BY`, because the step is inside the payload
    JSON — ordered by `id` so the last row
    read is the latest.
    """
    scope = " AND agent = ?" if only is not None else ""
    params = (only,) if only is not None else ()
    out: dict[tuple[str, str], int] = {}
    for r in db.execute(
        "SELECT agent, payload, created_at FROM events "
        f"WHERE kind='step_wake_sent' AND agent IS NOT NULL{scope} ORDER BY id", params
    ):
        try:
            ref = step_ref((json.loads(r["payload"] or "{}") or {}).get("step"))
        except json.JSONDecodeError:
            continue
        if ref:
            out[(r["agent"], ref)] = int(r["created_at"])
    return out


def _derived_row(row, *, idle: bool, excuse: Optional[str], turn: Optional[str],
                 alive: Optional[bool], asking_human: bool, child: bool,
                 awaiting_task: bool, agent: bool, external: bool) -> str:
    """Which Appendix A row this agent is on — one of `DERIVED_STATES`.

    THE LADDER IS THE TABLE, read top to bottom, and the whole of what that ordering buys is
    the table's own sentence: "an explained idle always beats `stalled`". So every row that
    NAMES an obligation is tested before the one that says nothing explains this.

    `working` is first and means what the table says — actively taking turns or running
    tools. A row that is not parked is working whatever else is true of it: an agent with a
    live child, a pending reply and three owned Steps is not *waiting* on any of them while
    it is mid-turn, it is at work, and drawing "waiting on child" over a running agent is the
    misread `idle_excuse` already refuses to make.

    `waiting on human` IS AN OPEN QUESTION AIMED AT A PERSON, and it is tested above
    `waiting on child` rather than in the table's position for it. It is the single most
    specific thing that can be true about why a row is not moving, and a lead that asked a
    person something while a child of its own happens to be alive is waiting on the person,
    not on the child. The table's ordering is about which derived obligation outranks which;
    a question somebody DECLARED outranks all of them.

    It used to be the `blocked` state, which `sb block` wrote and only a human could clear.
    The reading is the same and the mechanism is not: the question is a durable object with
    an id, several of them can be open at once, and none of them stops the agent — so this
    is reached only when the row is parked, exactly like every other obligation here.
    `awaiting_task` — a root that nobody has given a first task — is the second way to be
    waiting on a human and is unchanged.

    `completed` sits BELOW the waiting rows, exactly as the table puts it, and that is not a
    detail: an agent that called `sb done` and left a question open displays `waiting on
    agent`, while every rule elsewhere that says "completed" still means it called `sb done`
    (Appendix A says so in as many words). This is a READING; `state` is untouched.

    The tail is the honest one. A row inside `SPAWN_GRACE` or inside the anti-flicker floor
    has an excuse that is not an obligation — it is "ask again shortly" — and calling that
    `stalled` would be false while calling it a wait would invent an obligation nobody has.
    It reads `working`, which is what the row is entitled to claim from what was observed.
    """
    finished = row["state"] in FINISHED and not working_again(row["state"], turn, alive)
    if not (idle or finished):
        return WORKING
    if asking_human:
        return WAITING_ON_HUMAN
    if child:
        return WAITING_ON_CHILD
    if awaiting_task:
        return WAITING_ON_HUMAN
    if agent:
        return WAITING_ON_AGENT
    if external:
        return AWAITING_EXTERNAL
    if finished:
        return COMPLETED
    return STALLED if excuse is None else WORKING


def collect(
    db: sqlite3.Connection,
    h: Optional[Herdr] = None,
    *,
    now: Optional[int] = None,
    live_only: bool = False,
    needs_me: bool = False,
    mine: Optional[str] = None,
    tree: Optional[Collection[str]] = None,
    reap: bool = True,
    repo: Optional[Any] = None,
    only: Optional[str] = None,
) -> Snapshot:
    """The whole readout: one herdr call, one pass over the store.

    The three filters narrow *which rows are shown*, never what is computed — everything
    is still joined first, so a hidden agent can never change what a visible one says.
    They AND together, and each reports what it dropped as `hidden`.

    `live_only` drops finished agents, but keeps any that still hold unread mail (mail on
    a finished agent is mail nobody will ever read unless it is visible).
    `needs_me` keeps only agents with an open question for a person, sitting at a prompt,
    holding unread mail, or stalled — the ones an action is owed to.
    `mine` scopes to one agent's own subtree (pass `human` for the roots and everything
    under them, which for a human is the whole tree).
    `tree` is THE BOUNDARY rather than a filter: the names the caller is allowed to see at
    all, computed by `Broker.tree_of`. `None` is the human, who is bounded by nothing.

    All four keep the ancestors of whatever survives, or the indentation would lie about
    who reports to whom. `mine` and `tree` bound that: neither re-adds anything from
    outside the caller's scope.

    `repo` is the checkout whose role definitions the ROLE column's divergence marker is
    read against (`roles.template_capabilities`). `None` resolves the shipped roles alone,
    which is right for a caller outside a repo and wrong-but-harmless inside one: a repo
    that redefined a role's bundle would have its own rows measured against the shipped
    template, so the marker is drawn from a baseline the spawn did not use. Every caller
    that has a repo passes it; the default is for tests and for a reader with no checkout.

    `reap=False` computes every flag exactly as before but writes nothing: the drift is
    still rendered, it is just not recorded (see `_record_gone`). It is for a caller that
    is not a short-lived `sb` process. A `sb board` runs for hours on the `status.py`
    Python imported at startup, so it re-collects every two seconds with whatever grace
    window and heuristics were current when the human opened it — three of them, still
    reaping on code from before `SPAWN_GRACE` existed, is how every spawn in one night
    came to be marked `failed` during its own startup. A readout should not be able to
    end an agent's life on the strength of code nobody is running any more.

    `only` is the SINGLE-AGENT FAST PATH (#227): `inspect` needs one agent's row and used
    to pay the whole-fleet collect to get it — the three `done`/question/activity scans
    are `GROUP BY` over every event and message in the store and measured 7–11 s on a busy
    WSL fleet, all to read one cwd. With `only` set, the six per-fleet SQL aggregates are
    scoped to that agent — the event scans, which dominated the profile, hit
    `idx_events_agent` instead of grouping the whole table (the smaller `messages` scans on
    `from_agent` have no index and still walk that table) — so the row the caller asked for
    is built with its OWN counts, activity, open question and summary intact
    — every other row is still built, but from empty aggregates, because nothing reads them.
    That partial data is exactly why `only` also forces `reap` off: `gone`/`stalled`/
    `turn_doubted` for the OTHER rows are now wrong (their idle clock reads from creation),
    and acting on them would end healthy agents. Reaping is the collector's job on the full
    snapshot anyway, so a single-agent read giving it up costs nothing. `only` narrows what
    is COMPUTED for the unread rows, never what is shown: `_filter` still returns the whole
    fleet, and a caller that wants correct drift for everyone must not pass it.
    """
    from . import store                      # local: keeps this module importable alone

    now = store.now() if now is None else now

    live: dict[str, Any] = {}
    herdr_error: Optional[str] = None
    if h is not None:
        try:
            live = {a.name: a for a in h.list_agents()}
        except HerdrError as e:
            # Never fatal. A status command that dies when herdr hiccups is a status
            # command you stop trusting; we degrade to store-only and SAY so.
            herdr_error = str(e)
        except OSError as e:                 # herdr binary missing entirely
            herdr_error = str(e)
    # Whether we actually have herdr's side. Absent it, "not in the list" means nothing —
    # so aliveness is unknown rather than False, and no drift can be claimed either way.
    consulted = h is not None and herdr_error is None

    rows = db.execute("SELECT * FROM agents ORDER BY created_at, name").fetchall()
    unread = _unread_counts(db, only)
    # The same mailbox counted the other way, for §9's not-restorable item — see
    # `_held_counts` for why one number cannot serve both readers.
    held = _held_counts(db, only)
    pending = _undelivered_counts(db, only)
    activity = _last_activity(db, only)
    awaiting_reply = _awaiting_reply(db, only)
    why = _human_questions(db, only)
    # The agent-targeted half of the same object — see `_agent_questions`.
    asked_agents = _agent_questions(db, only)
    summaries = _last_summaries(db, only)
    # WHAT EVERY AGENT OWNS, from whichever plugins derive it (§6, Appendix A Step). One
    # call for the whole fleet, and an empty answer on a caller with no repo — see
    # `obligations` for the seam and for why sb asks a plugin rather than opening its files.
    #
    # Imported HERE and not at the top, for `store`'s reason one line up: this module is
    # imported by both boards, and the seam reaches `plugins`, which reaches `store`.
    from . import obligations as obligations_mod
    duties = obligations_mod.collect_facts(repo)
    # When each stopped owner was last poked about a Step it still holds. Read off the same
    # event log everything else is, and NOT counted as the agent's own activity — see
    # `DONE_TO_THE_AGENT`, where `step_wake_sent` is listed for exactly `wait_expiry_pinged`'s
    # reason: a poke that reset the clock of the silence it was sent to break would make the
    # timeout it starts unreachable.
    woken = _step_wakes(db, only) if duties.steps else {}

    # THE CAPABILITY SIDE OF EVERY ROW, in two reads for the whole fleet rather than two
    # per agent: this runs on every draw of a board that redraws every two seconds.
    caps = store.all_capabilities(db)
    templates = _templates(rows, repo)
    # And the worktree side, on the same rule and for the same reason: one scan of the
    # workspaces table for the whole fleet, not one query per row (§2.2).
    worktrees = store.open_worktree_counts(db)

    ordered = _tree(rows)
    # Whether this store can remember an absence at all. A store an older `sb` last stamped
    # has no `absent_since`, and a reader cannot add it (see `store.connect`); the debounce
    # then degrades to what this file did before it existed, which is documented at
    # `_record_gone`.
    tracks_absence = bool(rows) and "absent_since" in rows[0].keys()
    # And whether it can remember a doubt about a turn edge. Same defensive read, same
    # degradation: a store too old for the column simply never repairs a stale edge, which
    # is the behaviour that shipped before this existed.
    tracks_doubt = bool(rows) and "turn_doubt_since" in rows[0].keys()
    # And whether it can tell one agent from another at all — see the identity guard in the
    # loop. Same defensive read for the same reason: a reader cannot migrate the store, and
    # a store too old for the column degrades to the bare-name match that shipped.
    tracks_terminal = bool(rows) and "terminal_id" in rows[0].keys()
    # Parents with work still out, by exactly the rule the stop gate asks it by
    # (a child row still `working` or `blocked` and not ended).
    # Computed from the rows already in hand rather than re-queried, so this costs nothing
    # and no reader needs a second connection.
    #
    # It joins `awaiting_task` and the two grace windows as an EXCUSE for being idle, and
    # for the same reason they are excuses: an orchestrator that ended its turn because the
    # protocol told it to and is waiting to be poked has done exactly what was asked of it.
    # Calling that STALLED — on the board, in `--needs-me`, in DRIFT — says something false
    # about the one agent shape the design most expects to see idle.
    #
    # The stop gate already exempts the same rows itself (`hooks.stop_gate`) and is
    # deliberately left alone: its copy of this test now agrees with the flag instead of
    # correcting it.
    #
    # SINCE WAVE 4 THE TWO AGREE ON THE CASE THAT MATTERS AND NOT ON THE WHOLE TEST, and
    # the difference is worth naming rather than leaving to be found. `hooks._has_live_child`
    # is DB-only by necessity — a hook runs with no herdr to ask — so it reads the state
    # and `ended_at` half and nothing else. A RESTORABLE child is `working` in both, which
    # is the answer §9 wants from both ("`waiting on child` requires a child that is still
    # `live` or `restorable`"), so the one case wave 4 is about reads the same either side.
    # A NOT-RESTORABLE child drops out of this set on the reading, and out of the stop
    # gate's a confirmation grace later when `_record_gone` writes its end — which is the
    # same lag the stop gate always had, not a new disagreement.
    #
    # THE LIVENESS PRE-PASS (§9). The join with herdr and the three-valued verdict it
    # produces are needed BEFORE the row build, because `live_parent` below is a fact about
    # children that the parents' own rows then read — so it cannot be computed inside the
    # one loop that would otherwise produce it. `_match` is the loop's own guard set,
    # lifted out verbatim, and the row build reads `matched` rather than asking again.
    #
    # `checkouts` memoises the one filesystem question `liveness` can ask, per call: a
    # fleet shares a handful of checkouts between hundreds of rows, and a closed or live
    # row never reaches that branch at all.
    matched = {row["name"]: _match(row, live.get(row["name"]), tracks_terminal)
               for row, _ in ordered}
    checkouts: dict[str, bool] = {}
    alive_of = {name: ((agent is not None) if consulted else None)
                for name, agent in matched.items()}
    spawning_of = {row["name"]: (row["session_id"] is None
                                 and (now - row["created_at"]) < SPAWN_GRACE)
                   for row, _ in ordered}
    liveness_of = {row["name"]: liveness(row, alive_of[row["name"]],
                                        spawning=spawning_of[row["name"]],
                                        checkouts=checkouts)
                   for row, _ in ordered}
    # `waiting on child` REQUIRES A CHILD STILL `live` OR `restorable` (§9). The state and
    # `ended_at` half is the rule this set always had; the liveness half is what wave 4
    # adds, and it moves in both directions at once:
    #
    #   restorable   stays IN, and now stays in indefinitely — its row is never rewritten
    #                to `failed` any more (`_record_gone`), so a machine restart no longer
    #                releases every parent in the fleet at once.
    #   not restorable  drops out AT ONCE rather than a `gone_confirm_grace` later, when
    #                the terminal write used to be what took it out. "The parent's own
    #                idleness begins to derive normally rather than the dead child masking
    #                it forever" is the sentence this implements.
    #
    # An unreachable herdr (`liveness` None) changes nothing: None is not NOT_RESTORABLE,
    # so the set is exactly what it was before this existed.
    awaited_children: dict[str, list[str]] = {}
    for row in rows:
        if (row["parent"] and row["state"] in ("working", "blocked")
                and row["ended_at"] is None
                and liveness_of.get(row["name"]) != NOT_RESTORABLE):
            awaited_children.setdefault(row["parent"], []).append(row["name"])
    live_parent = set(awaited_children)
    # THE TWO STEP-SHAPED OBLIGATIONS (§6). Both are statements about ONE agent read off the
    # whole fleet's steps, which is why `obligations.Facts` carries every step rather than
    # only the owned ones.
    #
    # `awaiting_external` is Appendix A verbatim: "idle owning ≥1 `blocked` Step and no
    # `active` Step". `pending` steps do not defeat it — they are not work this agent can
    # act on — and that falls out of testing for `active` rather than for "incomplete".
    #
    # `plan_peers` is the second half of `waiting on agent`: "owning a Plan end-to-end whose
    # only incomplete Steps are owned by other `live`/`restorable` agents". THERE IS NO
    # END-TO-END-OWNER FIELD to read — no plan document records one — so this is the step
    # ownership derivation that stands in for it: an agent that owns at least one step of a
    # plan (it is on the job), owns nothing incomplete of its own there (it has nothing to
    # do), and whose plan still has incomplete steps owned by somebody else, is waiting on
    # those somebodies. A recorded end-to-end owner would narrow it and is #329/#335
    # territory; until one exists, this is what the plan actually says.
    liveish = {name for name, v in liveness_of.items() if v != NOT_RESTORABLE}
    awaiting_external: set[str] = set()
    plan_peers: dict[str, set[str]] = {}
    if duties.steps:
        by_plan: dict[str, list[dict]] = {}
        for step in duties.steps:
            by_plan.setdefault(str(step.get("plan") or ""), []).append(step)
        owned_states: dict[str, set[str]] = {}
        for step in duties.steps:
            owner = step.get("owner")
            if owner:
                owned_states.setdefault(owner, set()).add(str(step.get("state") or ""))
        awaiting_external = {who for who, states in owned_states.items()
                             if STEP_BLOCKED in states and STEP_ACTIVE not in states}
        for pid, steps in by_plan.items():
            incomplete = [s for s in steps
                          if str(s.get("state") or "") in (STEP_ACTIVE, STEP_FAILED)]
            others = {str(s.get("owner")) for s in incomplete if s.get("owner")}
            if not others:
                continue
            for who in duties.owners.get(pid, ()):
                # Nothing incomplete of its own here, and every agent that DOES hold this
                # plan's incomplete work can still come back to it. An awaited owner that is
                # not restorable is no explanation at all — §6's "an end-to-end owner whose
                # driving agents all become not restorable falls through to the stopped-owner
                # and stalled derivations rather than waiting on the dead forever".
                rest = others - {who}
                if who not in others and rest and rest <= liveish:
                    plan_peers.setdefault(who, set()).update(rest)
    absent_since: dict[str, Optional[int]] = {}
    doubt_since: dict[str, Optional[int]] = {}
    agents = []
    for row, depth in ordered:
        name = row["name"]
        agent = matched[name]
        hstate = agent.state if agent else None
        alive = alive_of[name]
        running = row["state"] in RUNNING and row["ended_at"] is None
        # The wider half of the same question, and the ONLY thing `gone` is built on: a row
        # that never reported an end. See REAPABLE.
        unended = row["state"] in REAPABLE and row["ended_at"] is None
        # A row with no session id that is younger than the spawn window is a CLAIM, not a
        # live agent: `delegate` writes it before herdr is called, and herdr will not list
        # the name until `agent start` finally succeeds. Absence proves nothing yet, so it
        # is neither gone nor stalled. See SPAWN_GRACE.
        #
        # Both halves, and the session half is the one to be careful with: it ends the
        # grace EARLY, so if anything could set a session id while herdr still did not
        # have the agent, the window would close mid-spawn and the guard would be a
        # formality. Nothing can, today — herdr's `agent start` reply carries no
        # `agent_session` at all (checked against every stored reply in the event log), so
        # `delegate`'s write lands NULL and the only real writer is `_claim_session`, which
        # needs the agent itself to have run an `sb` command. An agent that has run `sb` is
        # an agent herdr had. Should `agent start` ever start returning a session id, this
        # becomes a live hole and the condition has to go.
        #
        # Computed in the liveness pre-pass above and read back here: `liveness` needs
        # the same window (an absent claim mid-spawn is "cannot tell", not "gone for
        # good") and two spellings of one grace is how the two come to disagree.
        spawning = spawning_of[name]
        # An agent nobody has asked for anything yet is idle for the only reason it could
        # be, and calling that STALLED says something false about it — a workspace lead or
        # a top-level orchestrator waiting for its first instruction has finished exactly
        # the work it was given. It is the label that changes here and nothing else: the
        # row is still `working`, still swept by the same rules, still shown. See
        # `agents.awaiting_task`, which `broker` sets at spawn and the first message clears.
        #
        # Read defensively because the readers that reach this first — the board, the
        # collector — hold a READ-ONLY connection and cannot migrate the store (see
        # `store.connect`). Missing the column reads as 0, which is the label the row
        # already had; the alternative is every tick raising until a writer runs.
        awaiting = "awaiting_task" in row.keys() and bool(row["awaiting_task"])
        wait_mode = (row["wait_mode"] if "wait_mode" in row.keys() else None)
        wait_started = (row["wait_started_at"]
                        if "wait_started_at" in row.keys() else None)
        wait_expired = bool(wait_mode and wait_started is not None
                            and now - wait_started > WAIT_EXCUSE_GRACE)
        wait_is_fresh = bool(wait_mode and wait_started is not None and not wait_expired)
        wait_excuse = ({"background": "WAITING — background work",
                        "any": "WAITING·ANY — waiting on a child",
                        "all": "WAITING·ALL — waiting on all children"}.get(wait_mode)
                       if wait_is_fresh else None)
        # Read defensively for the same reason, and remembered per row rather than
        # re-queried: the write that uses it is in the reap path (`_record_gone`), which is
        # the only place that both can write and is running current code.
        if tracks_absence:
            absent_since[name] = row["absent_since"]
        if tracks_doubt:
            doubt_since[name] = row["turn_doubt_since"]
        last = max(row["created_at"], activity.get(name, 0))
        # An agent with no session id has never run an `sb` command, so nothing here has
        # ever seen it take a turn — and for `STALL_GRACE` after the last thing that
        # happened to it, "idle" is as likely to mean "has not started" as "ended without
        # saying anything". Calling that a stall is what pinged a two-second-old agent.
        # Once the session id is there the grace is over for good, whatever the clock says.
        starting = row["session_id"] is None and (now - last) < STALL_GRACE
        # OUR signal, read defensively for the reason `awaiting_task` is: the board and
        # the collector reach this on a READ-ONLY connection and cannot migrate a store
        # older than the column. Missing reads as None, which is exactly what None means
        # anyway — no turn edge has ever been recorded here — and every predicate below
        # falls back to herdr for it.
        turn = row["turn"] if "turn" in row.keys() else None
        # Whether this agent's turn is OVER. The one question `stalled` actually asks,
        # answered by our own signal where we have one and by herdr where we do not. Before
        # the signal existed this line WAS the whole of it, and it is the line that broke:
        # herdr infers a running turn from Claude's spinner glyphs in the terminal title,
        # Claude Code 2.1.228 changed them, and every pane on the machine read idle — so
        # every working agent was stalled, and had its held mail delivered into the turn it
        # was still running.
        turn_over = (turn == TURN_IDLE) if turn is not None else (
            bool(alive) and hstate in IDLE_LIKE)
        # The three exemptions, as one answer instead of three `not`s. `stalled` is
        # unchanged — it was already `idle and none of these` — and this is the same test
        # read the other way round, so the row can say WHICH excuse applies rather than
        # only that one did. Ordered as the audit orders them (§2, "telling idle apart from
        # stalled"): never given anything, still has work out, has not started yet.
        # Phrases, not tokens, because two readouts want the same words and a second
        # vocabulary is how they come to disagree.
        idle_for = max(0, now - last)
        excuse = (
                  # FIRST, above every other obligation, for `_derived_row`'s reason: a
                  # question this agent declared to a person outranks anything derived
                  # about it. Without this the row would be idle with nothing excusing it
                  # — STALLED — which is exactly what the old `blocked` state kept it out
                  # of, and the phrase has to exist here because `stalled` is "idle and no
                  # excuse" and nothing else.
                  "waiting on an answer from a person" if name in why
                  else "awaiting first task" if awaiting
                  else wait_excuse if wait_excuse
                  else "waiting on children" if name in live_parent
                  else "waiting on a reply" if name in awaiting_reply
                  else "waiting on an answer from another agent" if name in asked_agents
                  # THE TWO STEP-SHAPED OBLIGATIONS (§6), in Appendix A's own order —
                  # `waiting on agent` above `awaiting external`. They join the ladder
                  # rather than sitting beside it, which is what keeps `stalled` exactly
                  # "idle and no excuse" with two more things now able to excuse a row.
                  else "waiting on another agent's step" if name in plan_peers
                  else "awaiting an external event" if name in awaiting_external
                  else "starting up" if starting
                  # LAST, so a row that has a reason of its own says that reason instead:
                  # every excuse above is a fact about the agent, and this one is only
                  # "not long enough to mean anything yet". See STALLED_FLOOR.
                  else "just finished a turn" if idle_for < STALLED_FLOOR
                  # THE THRESHOLD TERM (§6, Appendix A `stalled`: "no activity for
                  # `stall_threshold`"). Unreachable at the shipped default, where the
                  # threshold IS the floor and the line above has already caught everything
                  # shorter; a repo that raises `timeouts.stall_threshold` is what brings it
                  # into play. It is an excuse and not a separate term for the floor's own
                  # reason — `stalled` stays "idle and no excuse" and no reader can find a
                  # row that is stalled and also says why it is idle.
                  else "idle, but not yet for stall_threshold"
                  if idle_for < STALL_THRESHOLD
                  else None)
        idle = bool(running and turn_over and alive is not False)
        derived = _derived_row(
            row, idle=idle, excuse=excuse, turn=turn, alive=alive,
            # The open human Question, read off the same map `blocked_why` is filled from
            # so the two cannot say different things about one row.
            asking_human=(name in why),
            # `wait_is_fresh` and not `wait_mode`, and the distinction is the whole of a
            # bug this had: `wait_mode` is the DECLARATION, and only `sb reconcile` ever
            # clears it (`Broker.wake_expired_waits`). A declaration that outlived
            # `WAIT_EXCUSE_GRACE` with no reconcile behind it — no collector running, or a
            # wake prompt that kept failing into an unreachable pane — stays on the row
            # indefinitely. Read raw, it went on explaining a row that `stalled` and
            # `idle_excuse` had already, correctly, given up on: the one field this wave
            # exists to add said `awaiting external` beside `stalled: true`. The ladder
            # above reads `wait_excuse`, which is None past the grace; this reads the same
            # fact, so the two cannot come apart again.
            child=(name in live_parent or (wait_is_fresh and wait_mode in ("any", "all"))),
            awaiting_task=awaiting,
            agent=(name in awaiting_reply or name in plan_peers
                   or name in asked_agents),
            external=(name in awaiting_external
                      or (wait_is_fresh and wait_mode == "background")))
        agents.append(AgentStatus(
            name=name,
            role=row["role"],
            parent=row["parent"],
            depth=depth,
            state=row["state"],
            herdr_state=hstate,
            alive=alive,
            turn=turn,
            # The join this file exists for, now with a signal of our own on one side of
            # it. Idle with no excuse left: its turn is over (`turn_over` above), it is
            # not awaiting a first task, not still starting, has nothing of its own still
            # running, is not waiting on a reply it asked for, and has been idle for
            # longer than STALLED_FLOOR. See `live_parent` and `_awaiting_reply`.
            #
            # THE FLOOR IS AN EXCUSE AND NOT A SEPARATE TERM, which is what keeps
            # `idle_excuse`'s invariant true — `stalled` is exactly "idle and no excuse",
            # both set from the one expression above, so no reader can find a row that is
            # stalled and also says why it is idle.
            #
            # It is three seconds and NEEDS_SETTLE is thirty, and on a board they are
            # consecutive: the row is not stalled until 3 s, and the debounce then times
            # the summons from there, so a real stall reaches a person at ~33 s instead of
            # ~30 s. Seeding the debounce from when the silence began instead would make
            # the two overlap, and was not done — `stamp_needs_for` times what the
            # collector CONTINUOUSLY OBSERVED, and paying three seconds is cheaper than
            # giving that clock a second, inferred way to start.
            #
            # `alive is not False` rather than `alive`, and the change is deliberate. It
            # used to require herdr to be reachable AND to be listing the agent, because
            # herdr was the only thing that could say a turn had ended; with our own
            # signal, a herdr outage no longer hides a stall. What the guard still does is
            # keep STALLED and GONE mutually exclusive: an agent herdr answered about and
            # did not list has no pane to be pinged in, and that row is GONE's to report.
            stalled=idle and excuse is None,
            # Only ever set on a row that IS idle: an excuse for something that is not
            # happening would be a note about nothing, and a working agent that happens to
            # have children is working, not waiting on them.
            idle_excuse=excuse if idle else None,
            # THE SAME VERDICT IN APPENDIX A'S VOCABULARY. Computed from the same `excuse`
            # above, so `derived_state == STALLED` is true exactly when `stalled` is — and
            # unlike `idle_excuse` it is set on every row, because "working" and "completed"
            # are answers a canonical vocabulary has to be able to give.
            derived_state=derived,
            wait_expired=wait_expired and idle and excuse is None,
            wait_excuse=wait_excuse,
            # `unended` and not `running`, so a row carrying the legacy `blocked` state,
            # and a row that never reported at all, are deaths like any other once their
            # pane goes. `alive is False` carries that on its own, and `_confirmed_gone`
            # still makes it hold for GONE_CONFIRM_GRACE before anything is written.
            gone=bool(unended and alive is False and not spawning),
            # THE THREE-VALUED VERDICT (§9), from the pre-pass above. `gone` is unchanged
            # beside it and still means what it always meant — the pane is not there — and
            # this says what follows from that. The two are not redundant: the readouts ask
            # different questions of them, and only one of them decides what is WRITTEN
            # (see the reap path at the end of this function).
            liveness=liveness_of[name],
            closed=is_closed(row),
            unread=unread.get(name, 0),
            held=held.get(name, 0),
            age=max(0, now - row["created_at"]),
            idle=idle_for,
            last_activity=last,
            workspace=row["workspace"],
            task=row["task"],
            # THE OPEN HUMAN QUESTION, verbatim (#325). It is the field the readouts
            # already draw, now sourced from the Question object instead of from the
            # `blocked` state and the `blocked` event that the removed `sb block` wrote.
            # None means nothing is owed to this agent by a person.
            blocked_why=why.get(name),
            summary=summaries.get(name),
            undelivered=pending.get(name, (0, 0, False))[0],
            # Age of the OLDEST, not the newest: the question is how long this has been
            # sitting, and a fresh message arriving behind a stuck one must not reset it.
            undelivered_age=(max(0, now - pending[name][1]) if name in pending else 0),
            undelivered_answer=pending.get(name, (0, 0, False))[2],
            # The store's value verbatim, never herdr's: `agent list` is machine-global and
            # matching by name is what the identity note above refuses to do. A row whose
            # pane has moved carries a stale id and matches nothing, which is the harmless
            # end of this field's only use — see the field's own note.
            pane_id=row["pane_id"] or None,
            # THE WORKTREES THIS ROW MINTED (§2.2). `worktrees_below` is stamped after
            # the loop, with `diverged_below`, because it needs every row built first.
            worktrees=worktrees.get(row["name"], 0),
            # THE THREE CAPABILITY SETS, or None where this store cannot say (a row older
            # than the substrate, a role table that would not load). See `role_cell` for
            # what is drawn from them, and `_capability_sets` for why NULL is not empty.
            **_capability_sets(row, caps, templates),
        ))

    # THE TWO PASSES THAT NEED EVERY ROW FIRST (§6). Both are here rather than in the loop
    # because both are statements about one row read against OTHER rows' finished verdicts —
    # the same reason `live_parent` is computed in the pre-pass above, one level further on.
    # The order matters and is the only order that works: bounding can CREATE a stall, and
    # the backstop asks whether an owner has stopped, which a fresh stall is one way to have
    # done. Everything downstream — the keypress probe, the debounce, the reap — then reads
    # one settled verdict rather than a provisional one.
    _bound_waits(agents, awaited_children, plan_peers, awaiting_reply)
    _stopped_owners(agents, duties, woken, now)

    # Every row is built before this and none is changed by it except in the one field it
    # stamps. It goes here, after the loop, because it needs the finished `stalled` verdict
    # to know who to ask about — and it asks about nobody on a fleet where nothing is
    # stalled, which is the normal case and the reason this is affordable at all.
    # On the single-agent fast path only the asked-for row has a trustworthy idle clock, so
    # only it may be a keypress candidate — every other row's empty activity would read as
    # stalled and fan `explain_agent` out across the fleet, which is the cost `only` exists
    # to avoid. NOTE: `_mark_awaiting_keypress` prunes the module-global `_KEYPRESS_SEEN` to
    # the names it is handed, so this hands it only the target. That is safe ONLY because
    # `only` has a single caller — the one-shot `sb inspect` CLI process, whose cache is
    # empty and dies at exit. A long-running caller passing `only` would evict every other
    # agent from that cache each call; give this its own path before adding one.
    keypress_rows = [a for a in agents if a.name == only] if only is not None else agents
    _mark_awaiting_keypress(h if consulted else None, keypress_rows, now)

    # THE LEAD-ROW AGGREGATE (§2.5). A divergence three rows down is still divergence the
    # lead answering for that subtree has to know about, and at 20+ siblings finding it by
    # reading every leaf is not a glance.
    below = _diverged_below(agents)
    for a in agents:
        a.diverged_below = a.name in below

    # THE SAME AGGREGATE FOR THE SAME REASON, over a count rather than a bit (§2.2): a
    # lead's row says what its whole fan-out is holding, so nobody adds twenty leaf rows
    # up by eye. Separate from the walk above because the two facts are aggregated
    # differently — divergence is an OR and this is a SUM — and one pass computing both
    # would be a function whose name could only be `_stuff_below`.
    beneath = _worktrees_below(agents)
    for a in agents:
        a.worktrees_below = beneath.get(a.name, 0)

    # Guarded on `consulted`, and that guard is the whole safety of it: without herdr's
    # side every row looks gone, and this would reap the table on a hiccup.
    #
    # Both writes live inside this one gate, and that is the point rather than tidiness:
    # the process that remembers an absence and the process that acts on it have to be the
    # same one, or the debounce has a writer with no reader. A `reap=False` caller — the
    # board, the collector — holds a read-only connection and cannot write either half.
    # `only` forces reap off: the other rows were built from empty aggregates, so their
    # drift is not real and must not be acted on (see the `only` note above).
    if consulted and reap and only is None:
        absent = [a.name for a in agents if a.gone]
        # THE SPLIT WAVE 4 IS ABOUT (§9). Every absence used to end here as `state=failed`
        # plus a ping to the parent — a crash, a closed pane, a herdr restart and a whole
        # machine reboot in one bucket. Now the absence is classified first, and only the
        # half that cannot come back is written down:
        #
        #   restorable      NOTHING is written. The row keeps its identity, its
        #                   assignments and its last derived status "waiting to be
        #                   restored", its parent is not told and not released, and
        #                   `sb restore` (or `--sweep`) is what ends the wait. This is the
        #                   whole of "a machine restart does not flood Needs You".
        #   not restorable  exactly what every absence got before — see `_record_gone` —
        #                   plus the `not_restorable` attention item `_attention` raises
        #                   off the same verdict.
        #
        # THE DEBOUNCE STILL RUNS OVER BOTH, and its stamp is now KEPT for the restorable
        # half rather than cleared on confirmation. `absent_since` stops being only a
        # debounce for those rows and becomes the durable record of when the session went
        # away — which is the one §9 field that was genuinely not persisted before, and is
        # what `Broker._crash_time` needs to place an old absence on the clock at all.
        restorable = {a.name for a in agents if a.restorable}
        if tracks_absence:
            absent = _confirmed_gone(db, absent, absent_since, now, keep=restorable)
        _record_gone(db, [n for n in absent if n not in restorable])
        # The same debounce over a different disagreement, and the reason it is here rather
        # than anywhere cheaper is the same: this is the one path that both reads herdr and
        # is allowed to write. A store with nowhere to remember the doubt does nothing,
        # which is what shipped before the column.
        if tracks_doubt:
            _forget_turn(db, _sustained(
                db, "turn_doubt_since",
                [a.name for a in agents if a.turn_doubted and a.name not in absent],
                doubt_since, now, TURN_DOUBT_GRACE))

    kept = _filter(agents, live_only=live_only, needs_me=needs_me, mine=mine, tree=tree)
    hidden = len(agents) - len(kept)

    return Snapshot(now=now, agents=kept, herdr_error=herdr_error, hidden=hidden)


def _col(row, name: str, default=None):
    """A column that may not be there. Same defensive read the rest of this file makes
    inline (`turn`, `absent_since`): a reader cannot migrate a store, and a store older
    than a column must degrade rather than raise on a `sb status`.
    """
    try:
        return row[name]
    except (IndexError, KeyError, TypeError):
        return default


def _templates(rows, repo) -> Optional[dict]:
    """`(role, is_top) -> effective template`, for every distinct pair in the fleet.

    Memoised over the pair rather than over the row, because a fleet of forty agents runs
    on four or five roles and `roles.get` resolves aliases and settings each time it is
    asked.

    Returns None — "no answer for anybody" — when the role table will not load at all. A
    readout must never fail because a repo's `roles.toml` has a typo in it: every row then
    carries `caps_* = None` and draws its plain role name, which is exactly what `sb
    status` did before this existed.
    """
    from . import roles as roles_mod            # local: status.py must stay importable alone
    try:
        table = roles_mod.load(repo)
    except Exception:                           # noqa: BLE001 — a readout never fails on config
        return None
    out: dict = {}
    for row in rows:
        key = (row["role"], bool(_col(row, "is_top")))
        if key not in out:
            try:
                out[key] = sorted(roles_mod.template_capabilities(table, key[0], key[1], repo))
            except Exception:                   # noqa: BLE001 — same reason, one role at a time
                out[key] = None
    return out


def _capability_sets(row, caps: dict, templates: Optional[dict]) -> dict:
    """The three `AgentStatus` capability fields for one row, or all-None where the store
    cannot say.

    ALL-NONE IN TWO CASES, and both mean "nothing is known" rather than "nothing is held":
    a row whose `seed_capabilities` is NULL predates the substrate and has no capability
    rows either (`Broker._held_of` derives its set at the gate, and a derived set is by
    construction its template — there is nothing to diverge), and a fleet whose role table
    would not load has no baseline to read anything against.

    Everything else reads the table: `held` is what `require_capability` answers to, and
    `delegable` is the pass-through half, kept apart for the reason `--delegable` exists.

    THE TEMPLATE IS UNIONED IN, exactly as `Broker._held_of` does it and for the same
    reason (#326): a row seeded before roles became soft guidance carries the narrow set its
    role's template had at the time, and the gate reads that row against the template as it
    stands now. Rendering the raw rows instead would draw a NARROWED mark on every agent in
    a running fleet the moment this shipped — a mark saying the row is refused something it
    is not.
    """
    try:
        seeded = row["seed_capabilities"] is not None
    except (IndexError, KeyError, TypeError):
        seeded = False                          # a store older than the column
    template = (templates or {}).get((row["role"], bool(_col(row, "is_top"))))
    if not seeded or template is None:
        return {}
    held, deleg = caps.get(row["name"], (set(), set()))
    return {"caps_held": sorted(set(held) | set(template)), "caps_delegable": sorted(deleg),
            "caps_template": list(template)}


def _diverged_below(agents: list[AgentStatus]) -> set:
    """Every agent with at least one DIVERGED agent somewhere beneath it.

    Walks up from each diverged row rather than down from each candidate — one pass over
    the fleet, no recursion to blow up on a deep tree — and survives the two shapes of
    broken data a live snapshot can hold, for the reasons `richboard.busy_below` gives:
    a parent naming a row that is not in the snapshot ends the walk, and a cycle is stopped
    by `seen`, which starts holding the agent itself so nothing is ever its own descendant.
    """
    by_name = {a.name: a for a in agents}
    out: set = set()
    for a in agents:
        if not a.caps_diverged:
            continue
        seen = {a.name}
        up = by_name.get(a.parent) if a.parent else None
        while up is not None and up.name not in seen:
            seen.add(up.name)
            out.add(up.name)
            up = by_name.get(up.parent) if up.parent else None
    return out


def _worktrees_below(agents: list[AgentStatus]) -> dict[str, int]:
    """Open worktrees held BENEATH each agent, excluding its own. `{name: count}`.

    Walks up from each row that minted something, the way `_diverged_below` walks up from
    each diverged one: one pass over the fleet, no recursion to blow up on a deep tree, and
    the same two guards against the shapes a live snapshot can hold — a parent naming a row
    that is not in the snapshot ends the walk, and `seen` (which starts holding the agent
    itself) stops a cycle and keeps anything from being its own descendant.

    The agent's own count is never added to its own entry: `worktrees` already carries it,
    and a reader that wanted the subtree total would otherwise have no way to get it
    without double-counting the row it is standing on.
    """
    by_name = {a.name: a for a in agents}
    out: dict[str, int] = {}
    for a in agents:
        if not a.worktrees:
            continue
        seen = {a.name}
        up = by_name.get(a.parent) if a.parent else None
        while up is not None and up.name not in seen:
            seen.add(up.name)
            out[up.name] = out.get(up.name, 0) + a.worktrees
            up = by_name.get(up.parent) if up.parent else None
    return out


def stamp_needs_for(snap: Snapshot, since: dict[str, int]) -> dict[str, int]:
    """Time each row's inferred summons, in place. -> the memory for the next call.

    `_sustained`'s question — has this reading held CONTINUOUSLY? — asked by the one process
    that can ask it without a column. `absent_since` and `turn_doubt_since` are columns
    because the readers that need them live for one `sb` command and share nothing else; the
    collector is the opposite case, a single process ticking against the same fleet for
    hours, and it is a READ-ONLY one. Writing a `needs_since` column would give the one
    process the split exists to keep out of the store a reason to be in it, for a fact whose
    whole lifetime is a few frames of a screen.

    So the memory is a dict the caller keeps and hands back, and the cost of losing it is
    stated rather than hidden: a collector that is replaced re-times every summons from
    zero, and a row that was already stuck stays out of NEEDS YOU for one settle window
    after the takeover. One window, once, on a restart that is itself seconds long.

    A name that stops summoning is DROPPED, not zeroed — continuously is the word that
    matters here as much as it does in `_sustained`, and a row that goes quiet, works for a
    minute and goes quiet again is at the start of a new summons, not thirty seconds into
    the old one.
    """
    out = {}
    for a in snap.agents:
        if not a.inferred_summons:
            continue
        out[a.name] = since.get(a.name, snap.now)
        a.needs_for = max(0, snap.now - out[a.name])
    return out


def _confirmed_gone(db: sqlite3.Connection, absent: list[str],
                    since: dict[str, Optional[int]], now: int,
                    keep: Collection[str] = ()) -> list[str]:
    """Of the rows herdr did not list, the ones that have been absent long enough to mean it.

    The debounce, and the whole of it. An absence is remembered in the store (`absent_since`)
    rather than in this process, because the process is gone a moment later: two readings a
    minute apart are two `sb` commands, and a column is the only thing they share.

    Three moves, and the third is the one worth being careful about:

    - absent, nothing remembered → remember it, write nothing. This is the reading that used
      to end an agent's turn on its own.
    - absent, remembered, and continuously so past GONE_CONFIRM_GRACE → hand it back to be
      recorded.
    - present again → FORGET the earlier absence. Continuously is the word that matters: an
      agent seen once in between has not been dying for a minute, it has been up and down,
      and accumulating those gaps would confirm a death that never happened.

    A confirmed row is cleared too. Its verdict is about to be written and the row is
    finished after that, so a stamp left behind would only say an absence is still being
    counted for an agent nothing will look at again.

    Every stamp is written and committed here rather than left for `_record_gone`, so a
    command that dies between the two still leaves the absence remembered. Callers MUST be
    in the reap path — this writes.

    `keep` is the exception to "a confirmed row is cleared too", and it is what makes
    `absent_since` durable for a RESTORABLE agent (§9). Such a row is never written off, so
    there is no verdict for the stamp to outlive — and the moment the session went away is
    a fact worth keeping rather than a counter to reset: `Broker._crash_time` reads it to
    place the absence on a clock, and re-stamping it every grace would make an agent that
    went down at breakfast look like one that went down a minute ago, for ever. Names in
    `keep` that herdr LISTS again are cleared by the ordinary rule above — coming back is
    what ends the absence, and it is the only thing that does.

    The mechanics are `_sustained`, which the stale-turn repair asks the same question of
    against its own column. One debounce written twice is a debounce whose two copies end up
    disagreeing about what "continuously" means.
    """
    return _sustained(db, "absent_since", absent, since, now, GONE_CONFIRM_GRACE,
                      keep=keep)


def _sustained(db: sqlite3.Connection, column: str, flagged: list[str],
               since: dict[str, Optional[int]], now: int, grace: float,
               keep: Collection[str] = ()) -> list[str]:
    """Of the rows a reading flagged, the ones it has flagged CONTINUOUSLY for long enough.

    The debounce itself, for both of the disagreements this file remembers between readings:
    `absent_since` (herdr no longer lists the agent → `_confirmed_gone`) and
    `turn_doubt_since` (our `working` edge has nothing behind it → `_forget_turn`). Both are
    a single reading that must not be believed on its own, and both are read by processes
    that live for one command, so the memory has to be a column.

    Three moves, and the third is the one worth being careful about:

    - flagged, nothing remembered → remember it, return nothing. This is the reading that
      must never act alone.
    - flagged, remembered, and continuously so past `grace` → hand it back to be acted on.
    - not flagged this time → FORGET the earlier reading. Continuously is the word that
      matters: a row that read clean once in between has not been in trouble the whole time,
      and accumulating the gaps would confirm something that never happened. For the stale
      turn this is the entire safety of it — one herdr `working`, or one `sb` command from
      the agent, and the clock starts again from nothing.

    A confirmed row is cleared too, so the stamp never outlives the verdict it was counting
    towards — unless it is named in `keep`, which is for the one caller whose confirmation
    writes no verdict at all (`_confirmed_gone`, for a restorable absence). A kept name is
    still RETURNED as confirmed; only the clearing is skipped, so it goes on being reported
    every tick and the caller decides what that means.

    Written and committed here rather than left to the caller, so a command that dies
    between the two still leaves the reading remembered. Callers MUST be in the reap path —
    this writes.
    """
    flagged_set = set(flagged)
    confirmed = [n for n in flagged
                 if since.get(n) is not None and now - since[n] >= grace]
    fresh = [n for n in flagged if since.get(n) is None]
    back = ([n for n, first in since.items()
             if first is not None and n not in flagged_set]
            + [n for n in confirmed if n not in keep])
    if fresh:
        db.executemany(f"UPDATE agents SET {column}=? WHERE name=?",
                       [(now, n) for n in fresh])
    if back:
        db.executemany(f"UPDATE agents SET {column}=NULL WHERE name=?",
                       [(n,) for n in back])
    if fresh or back:
        db.commit()
    return confirmed


def _forget_turn(db: sqlite3.Connection, names: list[str]) -> None:
    """Drop a `working` edge nothing has stood behind for long enough. The repair.

    What it writes is NULL, and that choice is the whole design. NULL is not a third word
    and not an invented end: it is the value `agents.turn` already has for a row no hook has
    ever fired for, and every reader in the package — `collect`'s `turn_over`,
    `display_state`, `Broker._busy` — already treats it as "we have no signal here, ask
    herdr", which is precisely how this row behaved before the activity signal existed. So
    the worst case of being wrong about a live agent is that one row goes back to the
    behaviour the whole fleet had last week, and it self-corrects at that agent's very next
    turn edge or `sb` command, both of which write the column again. Nothing is lost, no
    summary is fabricated, and no end is recorded — the row is still `working` and still its
    agent's to finish (C9).

    What it buys is everything the wedge took away, and none of it is new machinery: with
    the edge gone the row is `idle` to the readouts, so it is STALLED and visible as one;
    `_busy` reads herdr again, so its held mail is rung; and an agent that is genuinely at
    its prompt is woken by that mail, reports, and is sweepable like any other.
    A permanent wedge becomes a delay of TURN_STALE_GRACE + TURN_DOUBT_GRACE.

    Logged against NO agent with the target in the payload, for `hooks._turn_edge`'s reason:
    `_last_activity` counts every event that names an agent, and stamping this one on the
    row would reset the idle clock of exactly the silent agent it was just written about —
    both hiding the staleness from the next reading and delaying the stall it exists to
    surface.

    Callers MUST have consulted herdr and be in the reap path. See `collect`.
    """
    if not names:
        return
    from . import store                      # local: keeps this module importable alone

    db.executemany("UPDATE agents SET turn=NULL, turn_doubt_since=NULL WHERE name=?",
                   [(n,) for n in names])
    db.commit()
    for name in names:
        store.log_event(db, kind="turn_forgotten", target=name,
                        held=int(TURN_STALE_GRACE + TURN_DOUBT_GRACE))


def _record_gone(db: sqlite3.Connection, names: list[str]) -> None:
    """Write the drift back: an agent herdr no longer has AND cannot get back is finished.

    Reached by the NOT RESTORABLE half of a confirmed absence only (§9) — its checkout was
    removed under it, or it never got a session id to resume, so `sb restore` would refuse
    it and no command in the system can bring this agent back. Everything below is what
    that half has always got, unchanged. The restorable half no longer reaches here at all:
    see the reap path in `collect` for what happens instead, which is nothing.

    The one write on the read path, and it is here because this is the only place that
    ever learns it. Nothing else closes a row that died abnormally — a crash, a pane
    closed from the outside, a herdr restart, a reboot — because the only writers of an
    end are the agent's own `sb done` and a `sb cleanup` that gates on the row being
    finished, or on a turn edge switchboard gave up on — which a row whose turn ended
    cleanly does not have. So the row claims `working` forever, `sb cleanup` cannot
    reach it,
    and `sb start` counts it as an orchestrator that is still up. Recording it here is
    what unsticks all three.

    Invents nothing. A summary its parent never received would be a lie; "its turn ended
    and it never reported success" is what we actually observed. `sb restore`, and
    `Broker._revive` for an agent that simply calls `sb` again, both bring it back — this
    ends a turn, not an existence.

    It is not written off ONE absent reading any more: `_confirmed_gone` is what decides
    which names get here, and only a row that has been continuously absent past
    GONE_CONFIRM_GRACE does. The exception is a store too old to have `absent_since`, where
    there is nowhere to remember an absence and this falls back to recording it on sight —
    the behaviour that shipped before the column, and the reason it is that way round is
    that a row nothing can ever record as gone is a row `sb cleanup` can never reach.

    **The parent is TOLD, and told the way a `done` tells it** (DESIGN-TRUTH.md: "We
    should detect failures, and can start with just telling the parent that it has
    failed."; Andrew: "needs to act same way as sb done. pings the parent when idle").
    Recording the row was passive — the failure was on the board, and only an agent
    already looking at the board learned of it, which for a parent that has ended its turn
    to wait for a poke is never. So a row written here also puts a message in the parent's
    mailbox, and that single message is the whole mechanism: it is a `messages` row with
    `delivered_at` NULL, exactly like the one `Broker.done` writes, so
    `Broker.flush_pending` — the thing that already rings a `done`'s deferred doorbell —
    picks it up on the next `sb` command anyone runs and the collector's own `sb flush`
    guarantees one within the tick. `_ring`'s when-idle guards then apply unchanged and
    unduplicated: a parent mid-turn is not rung (`ring_deferred`), a BLOCKED parent is not
    rung at all until its block is answered (`ring_held`), so a human's reply is never
    buried under this. Nothing here rings anything itself, and that is deliberate — this
    runs on a read path in whatever process happened to call `collect`, and a second
    delivery mechanism is a second set of rules to keep in step with the first.

    **Exactly once per failure, decided by the state column and not by a memory.** The
    UPDATE is conditional on the row still being REAPABLE and the message is written only
    if it changed a row, so the transition — not the reading — is what pings. A row that
    is already `failed` matches nothing, which is why every later `collect` that sees the
    same dead agent is silent (`gone` needs `state in REAPABLE` too, so such a row does not
    even reach here). The condition is REAPABLE and not RUNNING for the reason `gone` is:
    a BLOCKED agent whose pane is gone arrives here now, and a guard that named only
    `working` would silently match nothing and leave it exactly as stuck as before — the
    state ends the same way regardless of which of the two it stopped in, because what is
    being recorded is that its turn ended without it reporting success. Both writes ride the same connection with one commit, so a process
    that dies mid-way leaves neither the state nor the ping. And a second `sb` racing the
    first loses the UPDATE rather than the message: SQLite serialises them, and the loser
    matches zero rows.

    The conditional UPDATE also stops something that was never intended: a row that
    reported `done` in the gap between the herdr reading and this write is no longer
    overwritten with `failed`. That is `broker._took_a_turn`'s rule, in the one place that
    was still able to break it.

    **The message invents nothing**, which is the point of it being a new kind rather than
    a `done`: `status`'s summaries come from `kind='done'` rows, so a failure can never be
    read back as something the agent said. It carries what we observed and what the row
    already knew it was doing — a bare "an agent failed" makes the parent go digging — and
    stops there. It is a notification, not a report.

    **A parent that is itself gone costs nothing.** The row is written either way and no
    delivery is attempted here, so nothing can raise; `flush_pending` finds the parent
    finished-and-unreachable and writes the mail off through `_clear_unreadable_mail`,
    which is the same path a `done` to a dead parent already takes. A ROOT agent has no
    parent and the human has no mailbox, so its failure stays a row and an event — as it
    was before this — and is the one case a person still has to see on the board.

    Callers MUST have consulted herdr. See `collect`.
    """
    if not names:
        return
    from . import store                      # local: keeps this module importable alone

    ts = store.now()
    reapable = ",".join("?" * len(REAPABLE))
    for name in names:
        # Read BEFORE the write, because the write is what makes it `failed`: the parent
        # and the task are what the message is made of.
        row = store.get_agent(db, name)
        changed = db.execute(
            f"UPDATE agents SET state=?, ended_at=COALESCE(ended_at, ?) "
            f"WHERE name=? AND state IN ({reapable})",
            (GONE_STATE, ts, name, *REAPABLE)).rowcount
        if not changed:
            db.commit()                  # nothing of ours to keep; do not hold the lock
            continue
        parent = row["parent"] if row else None
        if parent:
            # Same connection, so this call's own commit is what makes the state change
            # durable too — the failure and the ping land together or not at all. Its
            # `awaiting_task=0` on the parent is a side effect and a true one: an agent
            # that has been told a child of its died has been given something, and an
            # agent still awaiting its first instruction has no children to lose.
            store.put_message(db, from_agent=name, to_agent=parent, kind="failed",
                              body=_failure_note(name, row["task"]))
        else:
            db.commit()
        # The distinction the state column does not carry: this end was observed, not
        # reported. See GONE_STATE. `told` is who the ping was written for, so the log
        # says whether anybody was reachable at all.
        store.log_event(db, kind="gone", agent=name, state=GONE_STATE, told=parent)


def _failure_note(name: str, task: Optional[str]) -> str:
    """The line a parent reads in `sb inbox` when a child of its died.

    Written here rather than in `prompts.toml` for the reason every other sentence this
    module composes is (`_drift` and its neighbours): `collect` is reached with no repo in
    hand, so a prompts key would be one no repo could actually override — and this is not a
    doorbell text but the content of a stored message, which `sb inspect` and `sb log`
    replay verbatim long afterwards.

    Both facts and no more: which child, and what it was doing. The task is clipped to the
    width the board already clips it to, so the notification stays one line.
    """
    return (f"[failed] {name} stopped without reporting and its pane is gone, so nothing "
            f"more is coming from it. "
            + (f"It was: {clip(task)}" if task else "No task was ever recorded for it."))


def _unread_counts(db: sqlite3.Connection, only: Optional[str] = None) -> dict[str, int]:
    """`store.unread_for(..., mark=False)` for everyone at once.

    Aggregated rather than looped so status stays one pass, and read-only for the same
    reason `--peek` exists: looking at the board must never eat somebody's mail.

    Mail written off as UNDELIVERABLE is not counted, and that is what stops the human's
    queue filling up with rows nothing can ever move. `needs_human` reads this count, so
    one message to an agent that later died kept that agent in NEEDS YOU for the life of
    the store, with no verb — not even for the human — that could clear it
    (`2026-08-09-233230`). The message is still unread and still there; what it has lost is
    any recipient who could read it, and `broker._clear_unreadable_mail` is the only thing
    that decides that. See `store.mark_undeliverable` for what survives.

    Read defensively for the reason `collect` reads `absent_since` defensively: the board
    and the collector reach this on a READ-ONLY connection and cannot migrate a store older
    than the column, and a viewer that raises every two seconds until some writer happens
    to run is worse than one that counts the way it always did.
    """
    where = "read_at IS NULL"
    if _has_column(db, "messages", "undeliverable_at"):
        where += " AND undeliverable_at IS NULL"
    # `only` scopes the whole aggregate to one agent so a single-agent reader (`inspect`)
    # can use `idx_msgs_inbox` instead of scanning the whole mailbox. See `collect`'s note.
    params: tuple = ()
    if only is not None:
        where += " AND to_agent = ?"
        params = (only,)
    return {r["to_agent"]: r["n"] for r in db.execute(
        f"SELECT to_agent, COUNT(*) n FROM messages WHERE {where} GROUP BY to_agent", params
    )}


def _held_counts(db: sqlite3.Connection, only: Optional[str] = None) -> dict[str, int]:
    """Per agent: everything still addressed to it and unread, WRITTEN OFF OR NOT.

    `_unread_counts` with the one exclusion removed, and the difference is the whole reason
    this exists. That function drops mail marked undeliverable on purpose — it feeds
    `needs_human`, and a demand on a person that nothing can ever clear is the queue that
    fills up for good (`2026-08-09-233230`). This one is the opposite question: not "what is
    somebody still owed" but "what is this agent HOLDING", which is what §9's not-restorable
    item reports and which `mark_undeliverable` does not change one bit. The message is
    still there, still unread, still that agent's — what it lost is its claim on a person.

    Without this the item counted zero in exactly the case it was written for: a
    not-restorable row is `failed` + ended + unreachable, which is
    `Broker._finished_and_unreachable`, so the next `sb` command anybody runs writes its
    whole backlog off and `_unread_counts` stops seeing it. The line then told a human that
    an agent which cannot come back was holding nothing.

    A Question is a `messages` row with `needs_reply` set, so held Questions are counted
    here by construction. Steps are the plans plugin's and are not in this store at all —
    see the item itself for what the wording promises and what a count can say today.
    """
    where = "read_at IS NULL"
    params: tuple = ()
    if only is not None:
        where += " AND to_agent = ?"
        params = (only,)
    return {r["to_agent"]: r["n"] for r in db.execute(
        f"SELECT to_agent, COUNT(*) n FROM messages WHERE {where} GROUP BY to_agent", params
    )}


def _has_column(db: sqlite3.Connection, table: str, column: str) -> bool:
    return any(r[1] == column for r in db.execute(f"PRAGMA table_info({table})"))


def _undelivered_counts(db: sqlite3.Connection,
                        only: Optional[str] = None) -> dict[str, tuple[int, int, bool]]:
    """Per agent: how much mail it cannot know about, when the oldest arrived, and
    whether any of it is the human's.

    Aggregated for the same reason as `_unread_counts` — one pass, and strictly read-only.
    `store.unseen()` is the per-message reader and takes exactly this view; this is the
    counting version, so a board with fifty agents does not become fifty queries.

    `read_at IS NULL` is half the predicate and it is not optional. A message an agent read
    proactively, before the ring it was owed, is un-announced and already in that agent's
    context at the same time; counting it here is what let one row read `MAIL -` and
    `<< UNDELIVERED 8` about the same mailbox. `broker.flush_pending` rings on the same
    pair, so what this counts and what the doorbell chases are one set.

    The human is excluded because they are not an agent and have no doorbell. Nothing is
    addressed to them any more, but a store written before the human mailbox was removed
    still holds such rows, and reporting them as undelivered would put a permanent warning
    on a board about mail that was never going to be announced to anybody.

    The third field used to be the one thing `AgentStatus.ringable` read that
    `waiting_to_be_rung` did not: `broker._ring` held a BLOCKED agent's mail back unless
    the human's answer was among it, so "is any of this from the human" was what
    separated mail a doorbell could announce from mail that could not move until a
    person acted. That holdback is gone (#325 — see `AgentStatus.ringable`), and with it
    the one reader this field had; it is still computed and published as
    `undelivered_answer` because nothing has needed to remove it yet, not because
    anything still reads it.
    """
    # `only` scopes to one agent so a single-agent reader (`inspect`) uses
    # `idx_msgs_undelivered` rather than scanning every mailbox. See `collect`'s note.
    scope = " AND to_agent = ?" if only is not None else ""
    params = (HUMAN, HUMAN) + ((only,) if only is not None else ())
    return {r["to_agent"]: (r["n"], r["oldest"], bool(r["answer"])) for r in db.execute(
        "SELECT to_agent, COUNT(*) n, MIN(created_at) oldest, "
        "       MAX(from_agent = ?) answer FROM messages "
        f"WHERE delivered_at IS NULL AND read_at IS NULL AND to_agent <> ?{scope} "
        "GROUP BY to_agent", params
    )}


def _last_activity(db: sqlite3.Connection, only: Optional[str] = None) -> dict[str, int]:
    """When each agent last *did* something.

    Three signals, because no single one covers a working agent: events (every `sb` call
    it makes lands there), messages it sent, and messages it read. Mail *arriving* is
    pointedly not activity — that is somebody else acting, and counting it would reset the
    idle clock on exactly the silent agent you are trying to spot.

    `DONE_TO_THE_AGENT` is that same sentence applied to the events table, which until now
    it was not: the rule here was "every event that NAMES an agent is that agent acting",
    and a handful of writes name an agent because they are ABOUT it. The doorbell is the
    expensive one — `_ring` logs `ring_deferred` against the recipient every time it holds
    a message for a busy agent, so mail arriving advanced the recipient's clock through the
    events table after being excluded from the messages half of it. Measured on `main-7`:
    nine deferrals in a day, six less than thirty minutes apart, which is what kept
    `turn_doubted` (30 min of quiet) from ever doubting a stale `working` edge and so kept
    `_forget_turn` from ever repairing it. `stalled` reads this clock, so a held message
    was resetting the idle clock of the agent it was held for.
    """
    seen: dict[str, int] = {}
    kinds = ",".join("?" * len(DONE_TO_THE_AGENT))
    # `only` scopes each of the three signals to one agent so a single-agent reader
    # (`inspect`) reads one agent's rows instead of grouping the whole fleet's events and
    # mail. The column differs per query — the agent that ACTED is the event's `agent`, the
    # sender's `from_agent`, then the reader's `to_agent`. The events scan and the read scan
    # hit an index (`idx_events_agent`, `idx_msgs_inbox`); the sender scan has no
    # `from_agent` index, so it still walks `messages`, but that table is far smaller than
    # the events table this exists to stop grouping. See `collect`'s note.
    ev_scope = " AND agent = ?" if only is not None else ""
    sent_scope = " WHERE from_agent = ?" if only is not None else ""
    read_scope = " AND to_agent = ?" if only is not None else ""
    one = (only,) if only is not None else ()
    for sql, params in (
        ("SELECT agent a, MAX(created_at) t FROM events "
         f"  WHERE agent IS NOT NULL AND kind NOT IN ({kinds}){ev_scope} GROUP BY agent",
         DONE_TO_THE_AGENT + one),
        (f"SELECT from_agent a, MAX(created_at) t FROM messages{sent_scope} "
         "  GROUP BY from_agent", one),
        ("SELECT to_agent a, MAX(read_at) t FROM messages "
         f"  WHERE read_at IS NOT NULL{read_scope} GROUP BY to_agent", one),
    ):
        for r in db.execute(sql, params):
            if r["t"] and r["t"] > seen.get(r["a"], 0):
                seen[r["a"]] = r["t"]
    return seen


def _awaiting_reply(db: sqlite3.Connection,
                    only: Optional[str] = None) -> dict[str, set[str]]:
    """Agents that asked a question and have not been answered. -> asker -> who it asked.

    The sharpest case the eager stall got wrong. `sb tell <who> "..." --needs-reply` is how
    the protocol says to ask another agent something, and it says in the same breath that
    nothing waits: you send, you end your turn, you are poked when the answer comes. An
    agent doing exactly that was STALLED the instant its `Stop` hook fired — summoned a
    person to a row whose only fault was following the instructions.

    A message rather than a column, because the message IS the fact: `needs_reply` is
    already stored (`store.put_message`) precisely so that "whoever later looks for one
    still unanswered" can. Nothing writes `reply_to` any more — it went with `sb ask` —
    so the answer is correlated the only way left, and the only way that matches what an
    agent actually does: ANY message back from the agent it asked, sent since the question.

    Three conditions, and the last two are what stop this excusing a row forever:

    - a `needs_reply` message from this agent, with nothing from its recipient since. A
      later question supersedes an answered earlier one, so a row is excused by its most
      recent unanswered question and by nothing else.
    - the recipient is still open. An agent whose `sb done` has landed will never answer,
      and waiting on it is a stall like any other — the row goes back to STALLED.
    - the question is still deliverable. `undeliverable_at` is set when the recipient's
      turn ended with no pane left to open (`store`), which is the same sentence one step
      earlier: nothing is coming.

    What is deliberately NOT bounded is time. A question sent to a live agent that has not
    answered it yet leaves this row excused for as long as that lasts, and that is right
    because the open item belongs to the OTHER row: unanswered mail sits unread on the
    recipient, and unread mail is its own NEEDS YOU condition. The fleet still surfaces the
    situation, at the agent that can actually do something about it.

    `>=` on the timestamps, not `>`: they are whole seconds, so a reply written in the same
    second as the question would otherwise never count. The cost is that an unrelated
    message from the recipient in that one second ends the excuse early, which errs toward
    STALLED — the direction that summons rather than the direction that hides.

    Both columns read defensively, for the reason `_unread_counts` reads its one that way:
    the board and the collector arrive here on a READ-ONLY connection and cannot migrate a
    store older than either column. A store without `needs_reply` has no questions to find
    and excuses nobody — which is the behaviour it has always had.

    A MAPPING RATHER THAN A SET, since wave 5, and every existing reader is untouched by
    that: `name in awaiting_reply` reads the keys exactly as it read the set. The values are
    WHO each asker is waiting on, which is what `waiting on agent` has to bound itself
    against (§6: "it breaks if every agent it awaits is itself `stalled` or waiting, so a
    ring of agents cannot mutually explain each other"). The recipient's own liveness is
    already half-checked by the `ended_at IS NULL` join above; the other half — whether that
    agent is itself getting anywhere — is a derived reading and belongs to `collect`.
    """
    if not _has_column(db, "messages", "needs_reply"):
        return {}
    deliverable = ("AND q.undeliverable_at IS NULL "
                   if _has_column(db, "messages", "undeliverable_at") else "")
    # `only` scopes to the one asker a single-agent reader (`inspect`) cares about, so the
    # question is "is THIS agent waiting on a reply" rather than the whole fleet's. See
    # `collect`'s note.
    scope = "AND q.from_agent = ? " if only is not None else ""
    params = (only,) if only is not None else ()
    out: dict[str, set[str]] = {}
    for r in db.execute(
        "SELECT DISTINCT q.from_agent, q.to_agent FROM messages q "
        "  JOIN agents a ON a.name = q.to_agent "
        f" WHERE q.needs_reply = 1 {deliverable}{scope}"
        "   AND a.ended_at IS NULL "
        "   AND NOT EXISTS (SELECT 1 FROM messages r "
        "                    WHERE r.from_agent = q.to_agent "
        "                      AND r.to_agent = q.from_agent "
        "                      AND r.id <> q.id AND r.created_at >= q.created_at)",
        params
    ):
        out.setdefault(r["from_agent"], set()).add(r["to_agent"])
    return out


def _human_questions(db: sqlite3.Connection, only: Optional[str] = None) -> dict[str, str]:
    """What each agent is waiting on a person for. -> {agent: question text}.

    THE ROW `blocked_why` USED TO COME FROM WAS AN EVENT. `sb block` wrote a `blocked`
    event and this scanned the log for the latest one per agent; the verb is gone and the
    fact is a durable object now, so this is a plain read of the open Questions aimed at
    the human (`store.open_questions_by_asker`, which also drops the ones whose asker is
    gone).

    `only` scopes to one agent, exactly as the other scans here do for `inspect`'s
    single-agent fast path.
    """
    from . import store                      # local: keeps this module importable alone
    return store.open_questions_by_asker(db, store.Q_HUMAN, only)


def _agent_questions(db: sqlite3.Connection, only: Optional[str] = None) -> set[str]:
    """Agents waiting on an ANSWER FROM ANOTHER AGENT. -> their names.

    The other half of the Question object, and the reason it is a separate read: a question
    put to an agent is not a claim on a person, so it must never reach `blocked_why` or the
    board's NEEDS YOU. What it does do is explain the asker's idle turn, exactly as an
    unanswered `tell --needs-reply` does — `waiting on agent` in Appendix A's words — which
    is what stops an agent that asked and stopped reading STALLED.
    """
    from . import store                      # local: keeps this module importable alone
    return store.askers_awaiting_an_agent(db, only)


def _last_summaries(db: sqlite3.Connection, only: Optional[str] = None) -> dict[str, str]:
    """What each agent said when it last called `sb done`.

    Two sources, and the mailbox wins where it has one: the message is the summary the
    parent actually received, whereas the event is clipped for debugging. Maxing on `id`
    for the same reason as every other latest-wins read here — one-second timestamps cannot order two
    summaries.

    A ROOT agent has no parent and the human has no mailbox, so its `done` writes no
    message at all (see broker.done) and the event log is the only record of what it said.
    That record is the point — this is where a root agent's summary reaches you, on its
    row here and in full in `sb inspect`.
    """
    # `only` scopes both sources to one agent so a single-agent reader (`inspect`) reads one
    # agent's `done` rows rather than grouping every `done` in the fleet. The events scan
    # hits `idx_events_agent`; the message scan has no `from_agent` index and still walks
    # `messages`, which is far smaller than the events table. See `collect`'s note.
    ev_scope = " AND agent = ?" if only is not None else ""
    msg_scope = " AND from_agent = ?" if only is not None else ""
    params = (only,) if only is not None else ()
    out = {}
    for r in db.execute(
        "SELECT agent, payload, MAX(id) FROM events "
        f"WHERE kind='done' AND agent IS NOT NULL{ev_scope} GROUP BY agent", params
    ):
        try:
            body = ((json.loads(r["payload"] or "{}") or {}).get("summary") or "").strip()
        except json.JSONDecodeError:
            continue
        if body:
            out[r["agent"]] = body
    for r in db.execute(
        "SELECT from_agent, body, MAX(id) FROM messages "
        f"WHERE kind='done'{msg_scope} GROUP BY from_agent", params
    ):
        body = (r["body"] or "").strip()
        if body.startswith(DONE_PREFIX):
            body = body[len(DONE_PREFIX):].strip()
        if body:
            out[r["from_agent"]] = body
    return out


def _tree(rows) -> list[tuple[Any, int]]:
    """Parent-before-children order, with a depth for each.

    Robust to a store that has lost rows, which is a normal state and not corruption: the
    database is disposable by construction (see store.connect), so an agent whose parent
    was dropped, or adopted rows with no parent at all, must still appear. An unknown
    parent is treated as a root; a cycle is broken rather than followed.
    """
    names = {r["name"] for r in rows}
    kids: dict[Optional[str], list] = {}
    for r in rows:
        parent = r["parent"] if r["parent"] in names and r["parent"] != r["name"] else None
        kids.setdefault(parent, []).append(r)

    out: list[tuple[Any, int]] = []
    seen: set[str] = set()

    def walk(parent: Optional[str], depth: int) -> None:
        for r in kids.get(parent, []):
            if r["name"] in seen:
                continue
            seen.add(r["name"])
            out.append((r, depth))
            walk(r["name"], depth + 1)

    walk(None, 0)
    for r in rows:                      # anything stranded in a cycle: show it, at the left
        if r["name"] not in seen:
            seen.add(r["name"])
            out.append((r, 0))
    return out


def _filter(agents: list[AgentStatus], *, live_only: bool, needs_me: bool,
            mine: Optional[str], tree: Optional[Collection[str]] = None
            ) -> list[AgentStatus]:
    """Apply the filters, then put back the ancestors the tree needs to read straight."""
    if not (live_only or needs_me or mine is not None or tree is not None):
        return agents

    by_name = {a.name: a for a in agents}
    keep = {a.name for a in agents}

    scope: Optional[set[str]] = None
    if tree is not None:
        scope = set(tree)
        keep &= scope
    if mine is not None:
        sub = _subtree(agents, mine)
        scope = sub if scope is None else (scope & sub)
        keep &= sub
    if live_only:
        keep &= {a.name for a in agents if not a.finished or a.unread}
    if needs_me:
        keep &= {a.name for a in agents if a.needs_human}

    for name in list(keep):                 # ancestors, or the indentation lies
        cur, seen = by_name.get(name), {name}
        while cur is not None and cur.parent and cur.parent not in seen:
            if scope is not None and cur.parent not in scope:
                break                       # never climb back out of the caller's subtree
            keep.add(cur.parent)
            seen.add(cur.parent)            # a cycle is broken, not followed (see _tree)
            cur = by_name.get(cur.parent)
    return [a for a in agents if a.name in keep]


def _subtree(agents: list[AgentStatus], root: str) -> set[str]:
    """`root` and everything below it.

    `human` is not an agent and owns no row, so it means the roots — every agent a person
    started directly, and their descendants. That is the whole tree, which is correct: a
    human's agents are all of them.
    """
    kids: dict[Optional[str], list[str]] = {}
    for a in agents:
        kids.setdefault(a.parent, []).append(a.name)

    # Module-level HUMAN, not `from .broker import HUMAN`: the deferred import was here to
    # keep this module importable on its own, and it stopped being needed the moment the
    # name was read from `[vocabulary]` at the top of the file. Two ways to spell one
    # constant is how the two of them come to disagree.
    start = kids.get(None, []) if root == HUMAN else (
        [root] if root in {a.name for a in agents} else [])

    out: set[str] = set()
    frontier = list(start)
    while frontier:
        name = frontier.pop()
        if name in out:
            continue                        # a cycle is broken, not followed (see _tree)
        out.add(name)
        frontier.extend(kids.get(name, []))
    return out


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _named_mark(sign: str, caps: Collection[str]) -> str:
    """`+spawn`, `→write-tracked` — or "" when naming them would cost more width than the
    news is worth, which tells `role_cell` to draw the bare sign instead.

    One function for both signs so the budget cannot come to differ between them.
    """
    mark = sign + ",".join(sorted(caps))
    return mark if len(mark) <= ROLE_MARK_MAX else ""


def fmt_age(seconds: int) -> str:
    """Two significant units, never more — this is scanned, not measured."""
    if seconds < 60:
        return f"{seconds}s"
    m, s = divmod(int(seconds), 60)
    if m < 60:
        return f"{m}m"
    h, m = divmod(m, 60)
    if h < 24:
        return f"{h}h{m:02d}"
    d, h = divmod(h, 24)
    return f"{d}d{h:02d}h"


@dataclass
class Collapsed:
    """One row standing in for whole archived subtrees, at the depth they were drawn.

    Not an agent and deliberately not shaped like one: a renderer that maps a screen row
    back to an object must be made to notice the difference (`board.agent_at` returns
    whatever the row carries, and a click on this must not focus somebody).
    """

    depth: int
    count: int                      # every agent hidden here, the whole subtree
    needs_human: int = 0            # how many of them were still asking for a person
    # The workspace every agent this row stands for was in, or None if they were in
    # more than one (or in none). NOT decoration: the board's workspace gutter brackets
    # runs of consecutive rows sharing a workspace, and without this the row that ends a
    # workspace's block was read as belonging to no workspace and so ended the bracket
    # one row early — a group whose last member was archived lost its own closing corner.
    # None is the honest answer for a mixed group and keeps the old behaviour for it.
    #
    # Defaulted and last, because a caller that builds one of these by hand (a test, a
    # renderer's fixture) must not be the thing this breaks.
    workspace: Optional[str] = None


def collapsed_text(c: Collapsed) -> str:
    """The WORDS of a collapsed row, with no indentation of its own.

    `· N need you` is what stops the collapse from being able to bury anything. Archived
    is archived and a blocked agent whose pane died still collapses — but a blocked agent
    is a question nobody can answer any more, so the row that replaced it says how many it
    is carrying. No per-row logic and nothing extra hidden: it labels a row that is
    already there. (Every one of them is still listed by name in NEEDS YOU below, which
    reads `snap.agents` and never sees this.)

    Separate from the indent because the two renderers indent by different units and one
    of them cannot be handed the spaces at all: `board._clip` flattens runs of whitespace,
    so a pre-indented string arrives at the panel with its indentation gone.
    """
    out = f"+ {c.count} archived"
    if c.needs_human:
        out += f" · {c.needs_human} need you"
    return out


def collapsed_label(c: Collapsed, indent: str = "  ") -> str:
    """`collapsed_text`, indented to the level it stands in for.

    `indent` is ONE RUNG, and the caller's to choose because a rung is: `sb status` draws
    the tree two spaces at a time and the boards draw it `board.INDENT` at a time, and a
    collapsed row that indents by the other one does not line up with the siblings it
    stands among.
    """
    return (indent * c.depth) + collapsed_text(c)


def display_rows(agents: list[AgentStatus], *, show_archived: bool = False
                 ) -> list[Any]:
    """The tree with fully-archived subtrees replaced by one `+ N archived` row each.

    ONE function for every renderer. `sb status` and the panel are two drawings of one
    snapshot, and a tree rule written twice is a tree rule that ends up disagreeing with
    itself — which is the failure `summary_line`'s docstring already names.

        sealed(x)  ≡  archived(x)  ∧  ∀ c ∈ children(x): sealed(c)

    A *collapse root* is a sealed node whose parent is not sealed. Everything under a
    collapse root is hidden, and for each drawn parent its sealed children merge into a
    single row carrying the size of all their subtrees.

    Two properties do all the work, and both are consequences of the rule rather than
    cases handled in it:

    - **No row that is not archived is ever hidden**, because every hidden node lies in a
      sealed subtree and every node of a sealed subtree is archived.
    - **No row with a visible descendant is ever hidden.** If `x` has a drawn descendant
      then that descendant is not archived, so `x` is not sealed. So there is no such
      thing here as an archived parent whose live child must still be drawn — the rule
      simply declines to hide it, and draws it as an ordinary archived row.

    Collapse is per *whole subtree, at the highest level*: nested sealed levels give ONE
    row, never a chain of `+ 1 archived` at each depth, and `count` is the whole subtree
    rather than the number of direct children.

    The collapsed row goes AFTER its visible siblings so that a live row never changes
    position when an unrelated sibling archives. A group appearing, growing or vanishing
    then moves only the footer of that sibling block, and this is a thing people click.

    Computed over the rows it is GIVEN and nothing else — it never re-derives the tree
    from the store and never re-reads herdr. Under `--live` or `--mine` the filter has
    already dropped rows, so this counts only the archived rows that survived, which is
    the honest reading of "N archived, of what you asked to see"; the filter's own drop
    is `Snapshot.hidden` and stays a separate number.
    """
    rows = list(agents)
    if show_archived or not rows:
        return rows

    # From the rows PRESENT, the same way `_tree` and `_subtree` do it: a parent that was
    # filtered out, or an agent that is its own parent, is a root here. Re-deriving from
    # the store instead would collapse against a tree the caller is not looking at.
    names = {a.name for a in rows}
    kids: dict[Optional[str], list[AgentStatus]] = {}
    for a in rows:
        parent = a.parent if a.parent in names and a.parent != a.name else None
        kids.setdefault(parent, []).append(a)

    sealed: dict[str, bool] = {}
    walking: set[str] = set()

    def is_sealed(a: AgentStatus) -> bool:
        if a.name in sealed:
            return sealed[a.name]
        if a.name in walking:
            # A cycle, which `_tree` breaks rather than follows. Treat the way back round
            # as no obstacle: the cycle's members then stand or fall on being archived,
            # which is what makes a stranded loop one collapse group instead of a hang.
            return True
        walking.add(a.name)
        try:
            out = a.archived and all(is_sealed(c) for c in kids.get(a.name, ()))
        finally:
            walking.discard(a.name)
        sealed[a.name] = out
        return out

    def subtree(a: AgentStatus) -> list[AgentStatus]:
        out, frontier, seen_here = [], [a], set()
        while frontier:
            cur = frontier.pop()
            if cur.name in seen_here:
                continue                    # a cycle is broken, not followed (see _tree)
            seen_here.add(cur.name)
            out.append(cur)
            frontier.extend(kids.get(cur.name, ()))
        return out

    def collapsed(group: list[AgentStatus]) -> Collapsed:
        hidden = [a for g in group for a in subtree(g)]
        # The workspace of the rows this one replaced, when they agree — the whole
        # subtree's and not just the roots', because the row stands for all of them. They
        # usually do agree: a sealed subtree is a finished delegation and a delegation is
        # what opens a workspace. When they do not, None, and the board's gutter then
        # treats this row as belonging to no workspace exactly as it did before the field
        # existed.
        spaces = {a.workspace for a in hidden}
        # The depth the hidden rows would have been drawn at — they are siblings, so they
        # share one. Taken from the rows themselves rather than from this walk, so the row
        # lands at the nest level of what it replaced even for a tree `_tree` had to
        # straighten out.
        return Collapsed(depth=min(g.depth for g in group), count=len(hidden),
                         needs_human=sum(1 for a in hidden if a.needs_human),
                         workspace=next(iter(spaces)) if len(spaces) == 1 else None)

    out: list[Any] = []
    drawn: set[str] = set()

    def emit(siblings) -> list[AgentStatus]:
        """Draw the visible ones in order; hand back the sealed roots among them."""
        group = []
        for a in siblings:
            if a.name in drawn:
                continue
            if is_sealed(a):
                group.append(a)
                drawn.update(x.name for x in subtree(a))
                continue
            drawn.add(a.name)
            out.append(a)
            inner = emit(kids.get(a.name, ()))
            if inner:
                out.append(collapsed(inner))
        return group

    group = emit(kids.get(None, ()))
    # Anything a cycle kept out of the walk, exactly as `_tree` rescues it — at the left
    # margin, and into the SAME root-level group, because one level gets one row.
    group += emit([a for a in rows if a.name not in drawn])
    if group:
        out.append(collapsed(group))
    return out


def board_rows(agents: list[AgentStatus], *, show_archived: bool = False
               ) -> list[AgentStatus]:
    """The BOARD's rows: agents only, and never a `+ N archived` stand-in.

    `sb status` collapses a finished subtree into one counted row (`display_rows`); the
    board does not, and this is the whole difference between the two. A stand-in row is
    something you cannot click, cannot focus and cannot act on — the board is a thing
    Andrew steers the fleet from, so a row that is only a number is a row that costs a
    line and answers nothing. The rows an agent no longer has are simply not drawn.

    What `a` then shows is archived agents UNDER A LIVE ANCESTOR — a tree somebody is
    still working in. An archived agent whose whole line of ancestors is archived too
    belongs to a job that ended: the dispatcher that owned it is gone, nobody is going to
    restore it from this screen, and it is never drawn whatever `a` says.

    Two rules, and one invariant on top of them:

    - A row that is NOT archived is never hidden, `a` or no `a`.
    - An archived row with a live descendant is never hidden either, `a` or no `a`. It is
      the only path to that descendant, and hiding it would orphan a drawn row.
    - Beyond those, an archived row is drawn only when `show_archived` and some ancestor
      of it is live.

    The tree cannot come apart under this: if `x` is drawn for a live ancestor `P`, then
    every node between `P` and `x` has `P` above it too and is drawn; if `x` is drawn for
    a live descendant, its parent has that same descendant below it and is drawn.

    Computed over the rows it is GIVEN — like `display_rows`, and for the same reason: a
    filter (`--live`, `--mine`) has already had its say, and re-deriving the tree from the
    store would judge these rows against one the caller is not looking at.
    """
    rows = list(agents)
    if not rows:
        return rows

    names = {a.name for a in rows}
    by_name = {a.name: a for a in rows}

    def up(a: AgentStatus) -> Optional[AgentStatus]:
        """The parent AMONG THESE ROWS, or None — a self-parent is a root, as in `_tree`."""
        if a.parent in names and a.parent != a.name:
            return by_name[a.parent]
        return None

    kids: dict[Optional[str], list[AgentStatus]] = {}
    for a in rows:
        parent = up(a)
        kids.setdefault(parent.name if parent else None, []).append(a)

    below: dict[str, bool] = {}
    walking: set[str] = set()

    def live_below(a: AgentStatus) -> bool:
        if a.name in below:
            return below[a.name]
        if a.name in walking:
            return False            # a cycle is broken, not followed (see `_tree`)
        walking.add(a.name)
        try:
            out = any(not c.archived or live_below(c) for c in kids.get(a.name, ()))
        finally:
            walking.discard(a.name)
        below[a.name] = out
        return out

    def live_above(a: AgentStatus) -> bool:
        seen = {a.name}
        cur = up(a)
        while cur is not None and cur.name not in seen:
            if not cur.archived:
                return True
            seen.add(cur.name)
            cur = up(cur)
        return False

    def keep(a: AgentStatus) -> bool:
        if not a.archived or live_below(a):
            return True
        return show_archived and live_above(a)

    return [a for a in rows if keep(a)]


def render(snap: Snapshot, *, show_archived: Optional[bool] = None) -> str:
    """Compact enough to run reflexively; loud enough that drift cannot be missed.

    `show_archived=None` means "whatever `display.show_archived` says", so a caller with
    no opinion cannot accidentally hard-code one. `sb status --archived` passes True.
    """
    if show_archived is None:
        show_archived = SHOW_ARCHIVED
    lines: list[str] = []
    if snap.herdr_error:
        lines.append(f"! herdr unreachable ({snap.herdr_error}) — "
                     f"showing the store alone, so ALIVE and STALLED are unknown")
    if not snap.agents:
        lines.append("(no agents)" + (f"  [{snap.hidden} hidden by filters]" if snap.hidden else ""))
        return "\n".join(lines)

    rows = display_rows(snap.agents, show_archived=show_archived)
    labels = [collapsed_label(r) if isinstance(r, Collapsed)
              else ("  " * r.depth) + r.name for r in rows]
    # Defaults rather than `max(x, *seq)`: with every root archived, `rows` is a single
    # collapsed row and there is no agent left to measure a ROLE or a WORKSPACE against.
    w_name = max([len("AGENT")] + [len(x) for x in labels])
    # `role_cell`, not `role`: the column is sized to CONTENT and never clipped, so the
    # divergence marker widens the column rather than being cut off it (§2.5).
    w_role = max([len("ROLE")]
                 + [len(r.role_cell) for r in rows if not isinstance(r, Collapsed)])
    # `workspace_cell`, not `workspace`: like ROLE, this column is sized to CONTENT, so
    # the worktree count widens it rather than pushing the flags off the line (§2.2).
    w_ws = max([len("WORKSPACE")]
               + [len(r.workspace_cell) for r in rows if not isinstance(r, Collapsed)])

    lines.append(f"{'AGENT':<{w_name}}  {'ROLE':<{w_role}}  {'STATE':<8}  {'HERDR':<7}  "
                 f"{'MAIL':>4}  {'AGE':>6}  {'IDLE':>6}  {'WORKSPACE':<{w_ws}}")
    for label, a in zip(labels, rows):
        if isinstance(a, Collapsed):
            lines.append(label)     # no columns: it is not an agent and must not read as one
            continue
        lines.append(
            f"{label:<{w_name}}  {a.role_cell:<{w_role}}  {a.display_state:<8}  {_herdr_cell(a):<7}  "
            f"{(str(a.unread) if a.unread else '-'):>4}  {fmt_age(a.age):>6}  "
            f"{fmt_age(a.idle):>6}  {a.workspace_cell:<{w_ws}}{_flags(a)}"
        )
        lines.extend(_what(a))

    lines.append("")
    lines.append(summary_line(snap))
    lines.extend(_attention(snap))
    return "\n".join(l.rstrip() for l in lines)


def render_compact(snap: Snapshot, *, show_archived: Optional[bool] = None) -> str:
    """The default agent-facing status view: one decision-bearing line per row.

    ``render`` remains the complete pre-v2 table for ``--full``. The compact view keeps
    identity, role, state, task and attention markers while dropping duplicate telemetry
    columns and per-row explanatory lines. Warnings and the summary remain, so reducing
    output cannot hide work that needs a decision.
    """
    if show_archived is None:
        show_archived = SHOW_ARCHIVED
    lines: list[str] = []
    if snap.herdr_error:
        lines.append(f"! herdr unreachable ({snap.herdr_error}) — store-only status")
    if not snap.agents:
        lines.append("(no agents)" + (f"  [{snap.hidden} hidden by filters]" if snap.hidden else ""))
        return "\n".join(lines)

    rows = display_rows(snap.agents, show_archived=show_archived)
    for row in rows:
        if isinstance(row, Collapsed):
            lines.append(collapsed_label(row))
            continue
        indent = "  " * row.depth
        line = f"{indent}{row.name} ({row.role})  {row.display_state}"
        if row.task:
            line += f" — {clip(row.task, 120)}"
        elif row.finished and row.summary:
            line += f" — {clip(row.summary, 120)}"
        if row.unread:
            line += f" · {row.unread} unread"
        flags = _flags(row)
        if flags:
            line += flags
        lines.append(line.rstrip())

    lines.append("")
    lines.append(summary_line(snap))
    lines.extend(_attention(snap))
    return "\n".join(l.rstrip() for l in lines)


def compact_dict(snap: Snapshot, *, field_limit: int = 240) -> dict:
    """Stable JSON status with large free-text fields reduced to summaries.

    The key set intentionally matches :meth:`Snapshot.as_dict`; consumers can migrate by
    changing only their requested level, while task and summary text stays bounded.
    """
    data = snap.as_dict()
    for agent in data.get("agents", ()):
        for key in ("task", "summary", "blocked_why"):
            value = agent.get(key)
            if isinstance(value, str):
                agent[key] = clip(value, field_limit)
    return data


def _what(a: AgentStatus) -> list[str]:
    """What this agent is actually doing, under its row.

    A second line rather than a column: "who is doing what" is the question people open
    this readout to answer, and a task wide enough to answer it would push every other
    column off a terminal. On a finished agent the summary comes too — the row says `done`
    and the next thing anyone wants is *done with what*.
    """
    pad = "  " * a.depth + "    "
    out = []
    if a.task:
        out.append(f"{pad}↳ {clip(a.task)}")
    if a.finished and a.summary:
        out.append(f"{pad}✓ {clip(a.summary)}")
    return out


def clip(text: str, width: int = TASK_CLIP) -> str:
    flat = " ".join((text or "").split())
    return flat if len(flat) <= width else flat[:width - 1] + "…"


def _herdr_cell(a: AgentStatus) -> str:
    if a.alive is None:
        return "?"
    return (a.herdr_state or "-") if a.alive else "-"


def _flags(a: AgentStatus) -> str:
    f = []
    if a.stalled:
        # One flag, not two: the keypress reading is the same stall said more precisely,
        # and a row carrying both words would read as two problems. See `board.marker`,
        # which ranks it the same way.
        f.append("<< AWAITING KEYPRESS" if a.awaiting_keypress else "<< STALLED")
    if a.gone:
        f.append("<< GONE")
    if a.signal_drift:
        # Same class as the two above — the board looks fine and something is silently not
        # happening — and the one thing OUR signal cannot see for itself. See
        # `AgentStatus.signal_drift`.
        f.append("<< NO SESSION")
    if a.waiting_to_be_rung:
        # Flagged beside STALLED and GONE because it is the same class of problem: the
        # board looks fine and something is silently not happening.
        f.append(f"<< UNDELIVERED {a.undelivered}, {fmt_age(a.undelivered_age)}")
    if a.at_prompt:
        f.append("<< AT PROMPT")
    elif a.blocked:
        f.append("<< ASKING")
    return ("  " + " ".join(f)) if f else ""


def summary_bits(snap: Snapshot) -> list[str]:
    """`summary_line` in pieces, headline first, so a renderer can draw the first one
    differently without parsing the joined string back apart. See `board.layout`.

    ALIVE LEADS, and that is the whole ordering rule. It used to lead with a total that is
    mostly history — `51 agents · 1 alive · 253 hidden` — so the number a person reads
    first was the one that had least to do with what is happening now. Alive is what is
    happening now; then whatever of it is trouble; then, last and secondary, the counts
    that are there for scale rather than for action. Nothing is dropped: the total and the
    hidden count still say how much history stands behind the fleet.
    """
    c = snap.counts
    bits = [f"{c['alive']} alive"]
    for key, word in (("stalled", "stalled"), ("gone", "gone"),
                      # The COUNT key stays `blocked` — it is the published envelope's
                      # name and `panel` reads it back — while the WORD follows the row,
                      # which says ASKING since #325.
                      ("blocked", "asking you"), ("at_prompt", "at a prompt")):
        if c[key]:
            bits.append(f"{c[key]} {word}")
    if c["unread"]:
        bits.append(f"{c['unread']} unread")
    if c["undelivered"]:
        bits.append(f"{c['undelivered']} undelivered")
    bits.append(f"{c['agents']} agents")
    if c["hidden"]:
        # Name the flag: the finished rows are dropped by default now, and a reader who did
        # not know that would take the smaller tree for the whole of it.
        bits.append(f"{c['hidden']} hidden (--all)")
    return bits


def summary_line(snap: Snapshot) -> str:
    """The one-line count. Public because the board shows the same line, and two
    hand-maintained copies of "how many agents, and how many of them are trouble" is how
    two readouts of one store come to disagree in front of you."""
    return " · ".join(summary_bits(snap))


def _attention(snap: Snapshot) -> list[str]:
    """The two lists worth acting on, each with the command that acts on it.

    Kept to one line per agent. A status readout that needs scrolling to reach the part
    that matters is one whose warnings get skimmed past.
    """
    out: list[str] = []

    needs = snap.needs_human
    if needs:
        # Not the human's inbox — `sb board` is what Andrew watches, and a blocked agent
        # is a marked row there (DESIGN-TRUTH.md: "`sb status` is for agents; `sb board`
        # is Andrew's view of the tree."). This list is for an agent reading its own
        # cohort, which is why the rows name the agent rather than addressing the reader
        # as the one who answers.
        w = max(len(a.name) for a in needs)
        out.append("")
        out.append("NEEDS YOU")
        for a in needs:
            if a.not_restorable:
                # FIRST, and above `blocked` deliberately. This row's session is gone for
                # good, so every other line in this block would offer an action that
                # reaches nobody — `sb tell` types into a pane that is not there, and even
                # the blocked row's "the human answers it" is an answer with nowhere to
                # land. What is left is held work that cannot resume itself (§9, §12).
                #
                # The count is what this store can durably say is HELD for it, and it
                # is `held` and NOT `unread` — the distinction is the whole of this line
                # being true. A not-restorable row is `failed` + ended + unreachable, so
                # the next `sb` command writes its backlog off (`_clear_unreadable_mail`)
                # and `unread` drops to zero; what the mail lost there was its claim on a
                # PERSON, not its existence, and this item is about what the agent is
                # holding. Counted off `unread` the line said "0 Steps/Questions held" in
                # exactly the case §9 wrote the sentence for.
                #
                # Steps and Questions are not first-class objects yet: a Question is a
                # `messages` row with `needs_reply` and so is already counted, and Steps
                # live in the plans plugin's own store, which this module must not open.
                # The wording is §9's; when Steps become objects the count widens to them
                # and this line does not have to change.
                out.append(f"  {a.name:<{w}}  is not restorable — {a.held} "
                           f"Steps/Questions held"
                           f"  →  its work is on its branch: sb inspect {a.name}")
            elif a.blocked:
                # Names the verb that actually closes it. A bare `sb tell` reaches the
                # agent and resolves NOTHING (#325) — only `sb answer <id>` records the
                # answer against the question and wakes the asker for it.
                why = a.blocked_why or "no question recorded"
                out.append(f"  {a.name:<{w}}  asking you: {why[:70]}"
                           f"  →  answer it: sb answer <id> \"...\" (ids: sb questions)")
            elif a.at_prompt:
                out.append(f"  {a.name:<{w}}  waiting at a prompt in its own TUI"
                           f"  →  sb inspect {a.name}")
            elif a.waiting_to_be_rung:
                # BEFORE the unread branch, because undelivered mail is unread by
                # definition — nobody told the agent it exists. Reporting it as "not
                # picked up" would blame the agent for silence that is ours.
                #
                # Plain subtraction, no clamp: undelivered is `unread AND un-announced`,
                # so it is a subset of unread and this cannot go negative. It used to be
                # clamped, which is how the impossible case printed a fluent wrong
                # sentence instead of an obviously broken one.
                told = a.unread - a.undelivered
                extra = f", plus {told} unread it WAS told about" if told else ""
                out.append(f"  {a.name:<{w}}  {a.undelivered} never announced to it, "
                           f"oldest {fmt_age(a.undelivered_age)}{extra}"
                           f"  →  sb inspect {a.name}")
            elif a.awaiting_keypress:
                # ABOVE the stalled branch and worded away from it, because the advice is
                # the opposite: `sb tell` writes text into a pane, and this is the one row
                # where the pane cannot read text — herdr's classifier recognises nothing
                # on that screen, and anything sent goes into whatever is drawn over it.
                # Only a person at the keyboard clears this one.
                out.append(f"  {a.name:<{w}}  idle {fmt_age(a.idle)} on a screen herdr "
                           f"cannot read  →  press a key in its pane: "
                           f"sb inspect {a.name}")
            elif a.step_attention and a.stopped_step:
                # ABOVE `stalled`, because the two can be true of one row and this is the
                # one that says what is actually at stake. A stalled agent is a row nobody
                # is moving; a stalled agent still holding an unfinished Step is a piece of
                # a plan nobody is moving, and the Step is what a person needs to see —
                # they may hand it to someone else rather than nurse this agent back.
                #
                # The wake has already been tried and has not worked (that is what
                # `step_attention` means), so the advice is not "poke it" — it is the
                # ownership verb, which is what actually clears the item.
                out.append(f"  {a.name:<{w}}  stopped holding {a.stopped_step}"
                           f"  →  hand it on: sb plugin plans take "
                           f"{a.stopped_step.split(' ')[0]} --steal")
            elif a.stalled:
                # After the mail branches, which are the more actionable read of the same
                # agent: mail nobody announced is fixed by ringing it, and this is not.
                # Before the unread one, because a stalled agent has already been rung and
                # did not move — reporting it as "not picked up" blames it for being stuck.
                out.append(f"  {a.name:<{w}}  stalled {fmt_age(a.idle)} — its turn ended "
                           f"without sb done  →  sb tell {a.name} "
                           f"\"wrap up and run sb done\"")
            elif a.signal_drift:
                # A different sentence from STALLED on purpose: that agent is there and
                # not answering, this one's session is gone from a pane that is still
                # open, so telling it anything reaches nobody. See `signal_drift`.
                out.append(f"  {a.name:<{w}}  its session is gone but its turn never "
                           f"ended — no hook can end it now"
                           f"  →  sb inspect {a.name}, then sb restore {a.name}")
            else:
                out.append(f"  {a.name:<{w}}  {a.unread} unread, not picked up"
                           f"  →  sb inspect {a.name}")

    pending = [a for a in snap.agents if a.waiting_to_be_rung]
    if pending:
        w = max(len(a.name) for a in pending)
        out.append("")
        out.append("UNDELIVERED — written, never announced, and unread, so the agent has no")
        out.append("way to know it exists. The doorbell is held back while an agent is")
        out.append("mid-turn (`agent prompt` interleaves), and released when it goes idle.")
        out.append("Mail an agent read of its own accord is never counted here, however we")
        out.append("came to ring — it is already in front of it.")
        for a in pending:
            out.append(f"  {a.name:<{w}}  {a.undelivered} waiting, "
                       f"oldest {fmt_age(a.undelivered_age)}, "
                       f"{'still working' if a.state in RUNNING and not a.stalled else a.state}")
        out.append(f"  {'':<{w}}  →  sb inspect <name> to read it; the doorbell rings when "
                   f"the agent next goes idle")


    drift = [a for a in snap.agents if a.stalled or a.gone or a.signal_drift]
    if drift:
        w = max(len(a.name) for a in drift)
        out.append("")
        out.append("DRIFT — the store still has these open; their panes are running nothing,")
        out.append("which is why STATE reads idle above. A pane that has gone is read two")
        out.append("ways, and the difference is whether the agent can come back. AWAITING")
        out.append("RESTORE keeps its identity, its assignments and its last status and is")
        out.append("waiting for a command — nothing is written about it and its parent is")
        out.append("still waiting on it. GONE is the other half: its checkout went with it,")
        out.append("or it never had a session to resume, so nothing can bring it back and it")
        out.append(f"is recorded as {GONE_STATE} once the absence has held "
                   f"{fmt_age(int(GONE_CONFIRM_GRACE))}")
        out.append("(so a herdr hiccup does not end a live agent). A STALLED one is left")
        out.append("alone: its pane is still there, and marking it done here would invent a")
        out.append("summary its parent never received.")
        for a in drift:
            if a.restorable:
                what = ("AWAITING RESTORE  its pane is gone, its checkout and session are "
                        "not — sb restore brings this exact agent back")
            elif a.gone:
                what = "GONE     no longer in herdr — its pane closed under it"
            elif a.signal_drift:
                # The one row here our own signal did NOT find: it still says the turn is
                # running, and herdr's independent look at the pane is what contradicts it.
                what = ("NO SESSION  our signal still says working, but herdr sees no "
                        "agent in that pane — the session died mid-turn")
            elif a.awaiting_keypress:
                # The one row in this block that a `tell` cannot reach — see the NEEDS YOU
                # branch above, and `awaiting_keypress_screen` for what was actually
                # observed (herdr matched no rule; not "there is a dialog").
                what = ("AWAITING KEYPRESS  herdr's classifier recognises nothing on "
                        "that screen — text sent to it goes into whatever is drawn over it")
            else:
                what = (f"STALLED  {a.stall_source} — turn ended, "
                        f"`sb done` never called")
            out.append(f"  {a.name:<{w}}  {what}, quiet {fmt_age(a.idle)}")
        out.append(f"  {'':<{w}}  →  sb inspect <name>, then: "
                   f"sb tell <name> \"wrap up and run sb done\"")
        if any(a.restorable for a in drift):
            # Said here rather than left to be inferred, because the line above is the
            # wrong advice for this row twice over: there is no pane to tell anything
            # into, and the row is NOT going to be reaped into a `failed` state that a
            # sweep could then close. Either bring it back or close it by name.
            out.append(f"  {'':<{w}}  →  for an AWAITING RESTORE one: sb restore <name> "
                       f"(or sb restore --sweep for the fleet), or sb cleanup <name> "
                       f"--force to let it go")
        if any(a.awaiting_keypress for a in drift):
            out.append(f"  {'':<{w}}  →  except an AWAITING KEYPRESS one: go to its pane "
                       f"and press a key, a tell cannot reach it")
    return out


# ---------------------------------------------------------------------------
# `sb inspect` — one agent, everything
# ---------------------------------------------------------------------------
#
# `sb status` answers "what is the board doing". This answers the next question, the one
# that used to need hand-written python against the store: "what is going on with THIS
# agent". It is the same join, plus the four things that only matter once you have picked
# an agent — where it lives (workspace, pane, cwd, session, transcript), what mail is owed
# to it, what it last said, and what its terminal actually printed.
#
# The terminal tail comes from output.py unchanged — the reader that falls back from a
# live pane to the on-disk transcript. That fallback is why this stays useful on an agent
# whose pane was closed hours ago, which is exactly when it is asked for.

DEFAULT_EVENTS = config.setting("display.events")

# Lines of terminal tail. Same setting output.py reads — imported there rather than from
# there because output.py is imported lazily inside `inspect` to keep the two decoupled.
DEFAULT_LINES = config.setting("display.output_lines")


@dataclass
class Detail:
    """One agent, at full width."""

    agent: AgentStatus
    pane_id: Optional[str] = None
    terminal_id: Optional[str] = None
    cwd: Optional[str] = None
    session_id: Optional[str] = None
    transcript: Optional[str] = None
    unread: list[dict] = field(default_factory=list)
    # Never announced and never read. A subset of `unread`, kept apart for the reason the
    # module note gives: this agent has no way to know these exist, so they are not mail
    # it ignored.
    undelivered: list[dict] = field(default_factory=list)
    # There were two more lists here — unanswered asks in each direction. They went with
    # `sb ask`: no agent waits on another agent, so nothing has written `kind='ask'` since
    # phase 3 and neither panel could fire for a row made after it. Old rows in a live
    # store still carry that kind, and they are deliberately NOT given a panel of their
    # own: the panel's whole content was an action ("X is blocked until you answer") that
    # is false of every one of them, since nothing is blocked on an ask any more. They
    # still show as ordinary mail in `unread` / `undelivered`, which is what they are.
    events: list[dict] = field(default_factory=list)
    output: Any = None                                  # output.Output, or None

    def as_dict(self) -> dict:
        # The message LISTS get their own keys rather than overwriting the counts they
        # came from. `unread` means a number in `sb status --json`, and one key that is a
        # number in one command and a list in another is a trap for anything consuming
        # both — so the counts stay exactly what they are on the board, and the bodies
        # arrive alongside them.
        d = self.agent.as_dict()
        d.update(
            pane_id=self.pane_id, terminal_id=self.terminal_id, cwd=self.cwd,
            session_id=self.session_id, transcript=self.transcript,
            unread_mail=self.unread, undelivered_mail=self.undelivered,
            events=self.events,
            output=({"source": self.output.source, "detail": self.output.detail,
                     "path": self.output.path, "text": self.output.text}
                    if self.output is not None else None),
        )
        return d


def inspect(
    db: sqlite3.Connection,
    h: Optional[Herdr],
    name: str,
    *,
    lines: int = DEFAULT_LINES,
    events: int = DEFAULT_EVENTS,
    now: Optional[int] = None,
    repo: Optional[Any] = None,
) -> Detail:
    """Everything about one agent. Raises KeyError if there is no such agent."""
    from . import output as output_mod
    from . import store

    row = store.get_agent(db, name)
    if row is None:
        raise KeyError(f"no such agent: {name}")

    # `only=name` is the whole point of #227: inspect wants ONE row, and collect used to
    # scan every event and message in the fleet to hand it over (7–11 s on a busy store).
    # Scoped, it builds this row from indexed single-agent aggregates; see collect's `only`.
    snap = collect(db, h, now=now, repo=repo, only=name)
    agent = next((a for a in snap.agents if a.name == name), None)
    if agent is None:                       # _tree drops nothing, so this cannot normally happen
        raise KeyError(f"no such agent: {name}")

    path = store.transcript_path(row)
    d = Detail(
        agent=agent,
        pane_id=row["pane_id"] or None,
        terminal_id=row["terminal_id"] or None,
        cwd=row["cwd"] or None,
        session_id=row["session_id"] or None,
        transcript=str(path) if path else None,
        unread=[_msg(m) for m in db.execute(
            "SELECT * FROM messages WHERE to_agent=? AND read_at IS NULL ORDER BY id",
            (name,))],
        # Same predicate as `_undelivered_counts`, and it must stay the same or the count
        # in the header and the bodies underneath it would be about different sets.
        undelivered=[_msg(m) for m in db.execute(
            "SELECT * FROM messages WHERE to_agent=? AND delivered_at IS NULL "
            "AND read_at IS NULL ORDER BY id",
            (name,))],
        # Read BEFORE the output, so this call's own `read_output` event is not the first
        # thing an inspect reports back to you.
        events=[{"id": r["id"], "kind": r["kind"], "at": r["created_at"],
                 "payload": r["payload"]} for r in store.recent_events(
                     db, agent=name, limit=events)[::-1]],
    )
    if h is not None and lines:
        d.output = output_mod.read_output(db, h, name, lines=lines)
    return d


def _msg(m) -> dict:
    return {"id": m["id"], "from": m["from_agent"], "to": m["to_agent"],
            "kind": m["kind"], "body": m["body"], "at": m["created_at"],
            "read": m["read_at"] is not None}


def render_detail(d: Detail, *, now: Optional[int] = None) -> str:
    """One screen, most-urgent first: what it is, then what is owed, then what it said."""
    from . import store

    now = store.now() if now is None else now
    a = d.agent
    out: list[str] = []

    head = f"{a.name}  ({a.role})"
    head += f"  child of {a.parent}" if a.parent else "  (top level)"
    out.append(head)
    out.append(f"  task       {clip(a.task, 200) if a.task else '(none recorded)'}")
    # Both signals, side by side and labelled, because this is the one readout where the
    # question "which of them said that?" is worth a column: `turn` is ours (the hooks in
    # `hooks.py`), `herdr` is the pane's screen. `-` for a row no hook has fired for.
    out.append(f"  state      {a.state}   turn: {a.turn or '-'}   "
               f"herdr: {_herdr_cell(a)}{_flags(a)}")
    if a.blocked_why:
        out.append(f"  asking     {a.blocked_why}")
    out.append(f"  age        {fmt_age(a.age)}   idle {fmt_age(a.idle)}")
    out.append(f"  workspace  {a.workspace or '-'}")
    out.append(f"  cwd        {d.cwd or '-'}")
    out.append(f"  pane       {d.pane_id or '-'}   session {d.session_id or '-'}")
    out.append(f"  transcript {d.transcript or '-'}")

    if d.undelivered:
        out.append("")
        out.append(f"UNDELIVERED — {len(d.undelivered)} written, never announced to it, "
                   f"never read (oldest {fmt_age(a.undelivered_age)})")
        out.append("  The doorbell is held while an agent is mid-turn and released when it")
        out.append("  goes idle; until then this agent does not know these exist. Anything")
        out.append("  it has already read is excluded — every row below has `read: false`.")
        for m in d.undelivered:
            out.append(f"  [{m['id']}] from {m['from']}: {clip(m['body'], 90)}")

    # Undelivered mail is unread too, and it was just listed above under a heading that
    # explains WHY it is unread. Repeating it here under "not picked up" would both
    # duplicate it and contradict that explanation, so this section is the remainder:
    # mail the agent was actually told about and has still not looked at.
    silent = {m["id"] for m in d.undelivered}
    ignored = [m for m in d.unread if m["id"] not in silent]
    if ignored:
        out.append("")
        out.append(f"MAIL — {len(ignored)} unread, announced and not picked up")
        for m in ignored:
            out.append(f"  [{m['id']}] from {m['from']}: {clip(m['body'], 90)}")

    if a.summary:
        out.append("")
        out.append("LAST SUMMARY")
        out.append(f"  {clip(a.summary, 200)}")

    if d.events:
        out.append("")
        out.append("RECENT EVENTS")
        for e in d.events:
            out.append(f"  {fmt_age(max(0, now - e['at'])):>6} ago  {e['kind']:<18} "
                       f"{clip(e['payload'] or '', 60)}")

    out.append("")
    if d.output is None:
        out.append("OUTPUT  (not read)")
    else:
        head = f"OUTPUT  ({d.output.source}"
        head += f": {d.output.path}" if d.output.path else ""
        head += ")"
        out.append(head)
        if d.output.detail:
            out.append(f"  ({d.output.detail})")
        body = d.output.text.rstrip("\n")
        if body:
            out.extend(f"  {l}" for l in body.splitlines())
        else:
            out.append("  (nothing)")
    return "\n".join(l.rstrip() for l in out)


def render_compact_detail(d: Detail) -> str:
    """The default ``inspect`` view, focused on the caller's next action."""
    a = d.agent
    head = f"{a.name} ({a.role})  {a.display_state}"
    if a.parent:
        head += f"  parent {a.parent}"
    out = [head]
    out.append(f"  task       {clip(a.task, 160) if a.task else '(none recorded)'}")
    out.append(f"  workspace  {a.workspace or '-'}")
    if a.blocked_why:
        out.append(f"  asking     {clip(a.blocked_why, 160)}")
    if d.undelivered:
        out.append(f"  mail       {len(d.undelivered)} undelivered, oldest "
                   f"{fmt_age(a.undelivered_age)}")
    elif d.unread:
        out.append(f"  mail       {len(d.unread)} unread")
    else:
        out.append("  mail       none")
    if a.summary:
        out.append(f"  last done  {clip(a.summary, 160)}")
    if d.output is not None:
        out.append(f"  output     {d.output.source}" +
                   (f" ({d.output.detail})" if d.output.detail else ""))
    else:
        out.append("  output     not read (use --full for terminal detail)")
    return "\n".join(out)


def compact_detail_dict(d: Detail, *, field_limit: int = 240,
                        output_limit: int = 1000) -> dict:
    """Stable inspect JSON with free text summarized but board paths preserved."""
    data = d.as_dict()
    for key in ("task", "summary", "blocked_why"):
        value = data.get(key)
        if isinstance(value, str):
            data[key] = clip(value, field_limit)
    for group in ("unread_mail", "undelivered_mail"):
        for message in data.get(group, ()):
            if isinstance(message.get("body"), str):
                message["body"] = clip(message["body"], field_limit)
    for event in data.get("events", ()):
        if isinstance(event.get("payload"), str):
            event["payload"] = clip(event["payload"], field_limit)
    output = data.get("output")
    if isinstance(output, dict) and isinstance(output.get("text"), str):
        output["text"] = clip(output["text"], output_limit)
    return data

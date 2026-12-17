"""M3 — the broker.

The whole agent-facing contract. The handful of verbs an agent ever needs; a few more for
the human.

Everything here obeys one rule: the agent states an intent, the tooling does the work
(P0). Correlation, retries, seq counters, pane ids, and model names never surface.

Some verbs look like duplicates of each other and are not. The distinctions are
load-bearing, so they are written down where the code is rather than argued about again:

- **`tell`'s two delivery modes.** `tell` writes a durable message and, when it fits a
  safe single prompt, carries that tagged payload directly. Otherwise it rings a mailbox
  doorbell. *next-turn*, the default, sends straight away: the prompt QUEUES and
  the agent's own system delivers it at the next point the model can act, so nothing is
  cancelled and nothing waits. *interrupt* cancels the turn with `esc` and puts the
  instruction itself on the wire. Deferring an interrupt would defeat it; interrupting on
  every `tell` is what NORMAL exists to stop. Legacy *next-turn* and *when-idle* spellings
  are accepted as NORMAL. See `TELL_MODES`.
- **asking somebody vs telling them.** The human has NO mailbox, so needing a person is
  always a Question: `sb ask human "<q>"` records a durable row, the agent ends its turn,
  and `sb answer <id>` rings the doorbell — which for an answer that may take hours is the
  only shape that is not a trap. Nothing here ever waits, `sb ask` included: it writes the
  row and returns, exactly as `tell` does. (An older `sb ask` DID wait, polling its caller
  in a loop; that one is gone, and this verb is not it.)
- **`wait` vs explicit holdback.** They are deliberately not merged; see status.py.
  `wait` serves callers that are not agents, while a small set of internal mutation
  signals may still use an explicit coalescing holdback.
"""

from __future__ import annotations

import contextlib
import fcntl
import inspect
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import time
import re
from pathlib import Path
from typing import Callable, Collection, Iterable, Optional, Sequence

from . import capacity as capacity_mod
from . import codex as codex_mod
from . import config
from . import guidance
from . import newtask
from . import output
from . import plugins as plugins_mod
from . import pr_comment
from . import presets as presets_mod
from . import roles as roles_mod
from . import stages
from . import store
from . import sweep as sweep_mod
from . import tasks
from . import terminals
from . import validate
from . import herdr as herdr_mod
from .herdr import WORKING, Agent, Herdr, HerdrError
from .status import (GONE_CONFIRM_GRACE, GONE_STATE, REAPABLE, RUNNING,
                     WAIT_EXCUSE_GRACE, fmt_age, is_closed, working_again)
from . import live

# Vocabulary, read from `defaults/settings.toml` rather than written here. The two
# addresses that are not agents, and the role the top-level agent has (today `dispatcher`;
# everything nested is a `lead`).
HUMAN = config.setting("vocabulary.human")
UNTITLED = "untitled"       # the topic of an agent a person spawned without saying why
PARENT = config.setting("vocabulary.parent")
MAIN = config.setting("vocabulary.main_role")
# The agent NAME `sb start` uses, which is not the same thing as its role: the role says
# what the top IS, and the top-level agent still wants an obvious name.
MAIN_NAME = config.setting("vocabulary.main_name")

# THE CAPABILITY STRINGS, defined in `roles.py` and imported here so the gate and the role
# bundles that seed it cannot drift into two vocabularies. Read the block there for what
# the set is and why `start` is not in it — a gated action is one of these, checked through
# `Broker.require_capability`, and adding a rule means adding a string, not another refusal
# function beside the gate.
CAP_SPAWN = roles_mod.CAP_SPAWN
CAP_FORK = roles_mod.CAP_FORK
CAP_DISPATCH = roles_mod.CAP_DISPATCH
CAP_WRITE_TRACKED = roles_mod.CAP_WRITE_TRACKED

# THE SIDE-EFFECT BOUNDARIES (spec §2.1/§2.2, unit E4). The sb-mediated points at which a
# side-effect capability is checked, and there are exactly two because there are exactly two
# places sb itself stands between an agent's work and its landing:
#
#   BOUNDARY_MERGE — `sb merge <child>`, checked ON THE CHILD. The question is whether the
#       agent that PRODUCED the branch was allowed to produce it, so a child that lacks the
#       cap has its branch refused and everyone else's still folds in (per-child, D3).
#   BOUNDARY_DONE  — `sb done`, a FLAG and never a refusal. A report that fails is a report
#       an agent starts inventing ways around (`hooks.BLOCK_REASON` carries the same worry),
#       so the agent and its parent are TOLD and the call still succeeds.
#
# WHICH capabilities are checked at each is DATA, not code — `[capabilities.side_effects]`
# in settings, read by `roles.side_effect_capabilities`. That is the generality this unit
# buys: a deploy repo adds `deploy = ["merge"]` to its own settings file and gets the same
# gate, the same grants and the same refusals with NO new enforcement path. Adding a
# boundary is the only thing that is code, and two is all the sanctioned path has.
BOUNDARY_MERGE = "merge"
BOUNDARY_DONE = "done"
SIDE_EFFECT_BOUNDARIES = (BOUNDARY_MERGE, BOUNDARY_DONE)

# ISOLATION — what a spawn asks for when nothing else has already decided where the child
# goes. Two values and no third: `own` is a worktree and branch of the child's own,
# `shared` is a tab in the caller's own space, and `shared` is the default for every role
# (spec §2.2). It is NOT derived from the capability set in either direction — holding
# `write-tracked` does not imply isolation, and an isolated agent is not thereby allowed
# anything. The only capability in it is the gate: `own` requires `fork` ON THE CALLER.
def with_handoff(task: Optional[str], handoff: Optional[str]) -> str:
    """The first message a spawn delivers: the assignment, then what the receiver needs.

    ONE FORMATTER, because `cli._validate` length-checks the composition it cannot make —
    the taskless spawn's placeholder is the broker's and does not exist yet at validation —
    and a second spelling of the join would make that check measure a different string from
    the one that is sent.
    """
    text = (task or "").strip()
    extra = (handoff or "").strip()
    return f"{text} HANDOFF: {extra}" if extra else text


def done_report(summary: str, verified: str, not_done: str) -> str:
    """The one line `sb done` delivers: what was done, what verified it, what was not done."""
    return f"{summary} | verified: {verified} | not done: {not_done}"


ISOLATION_OWN = "own"
ISOLATION_SHARED = "shared"
ISOLATIONS = (ISOLATION_OWN, ISOLATION_SHARED)

# Config that must follow work into a worktree. Deliberately NOT committed: it is local
# setup, not source. Worktrees get symlinks to the main checkout's copies, so there is
# exactly one true file and no per-worktree `sb init`.
LINKED_CONFIG = tuple(config.setting("paths.linked_config"))

# A workspace is a *named place to work*: one git worktree, one herdr workspace, one lead
# orchestrator. The name is the whole identity — the same name reached twice, by two
# agents, or by an agent and a human at the same moment, lands in the SAME place.
#
# There is deliberately no lock, no owner, no "in use" flag, and no name suffixing. A
# workspace that only one party may hold is just a checkout; being shareable is the point.
# So reuse is the normal path, not an error path: we try to open, and only create when
# there is nothing to open (or the other way round, when the store already knows it).
#
# The workspace name IS the branch name — no prefix. An earlier draft namespaced branches
# as `sb/<name>`, which meant opening `main` forked it into `sb/main` instead of
# attaching to the checkout you were standing in. Attaching is the whole point: a branch
# that already exists is somewhere to go, not a collision to route around. herdr agrees —
# `worktree create --branch` checks out an existing branch and only creates a new one when
# there is nothing to check out.
BASE_BRANCH = config.setting("vocabulary.base_branch")
DEFAULT_ROLE = config.setting("vocabulary.default_role")
# The role that reviews existing work and so never forks a worktree of its own (see
# `Broker.isolates`). A name, not behaviour: the never-fork rule is in Python and reads
# this to know which role it applies to.
REVIEW_ROLE = config.setting("vocabulary.review_role")
# The read-and-report role. A name, not behaviour: the direct-comm nudge
# (`spawn.researcher_direct`) is in Python and reads this to know which role, spawned by a
# top, it applies to.
RESEARCHER_ROLE = config.setting("vocabulary.researcher_role")
# States an agent will never move out of on its own — the same `[states]` grouping the
# readouts use, so "finished" cannot come to mean two different things in two files.
FINISHED = tuple(config.setting("states.finished"))

# THE MESSAGES AN AGENT GETS AFTER ITS SPAWN, and the event that sends each one. Read by
# the effective-prompt renderer only (`Broker._lifecycle_segments`); nothing dispatches
# from it, so a row going stale costs a wrong line in an inspection tool rather than a
# wrong delivery.
#
# It is a TABLE OF CONDITIONS, not a table of text: the wording lives in `prompts.toml`
# where a repo may override it, and the keys are read back from there so a repo's own
# doorbell shows up too. What cannot be read off that file is WHEN each one is sent —
# that is a fact about the code that sends it, and the second column is the only place
# the manifest can get it from.
LIFECYCLE_PROMPTS = (
    ("spawn.start_task",
     "`sb start` with no task typed — the human types the real one into the pane"),
    ("spawn.delegate_task",
     "`sb delegate` with no task — the real one arrives later as a tagged message"),
    ("notify.mail",
     "a message too large or too mixed to travel inline; the fetch is `sb inbox`"),
    ("notify.child_done",
     "a child finished and its report could not be delivered inline"),
    ("notify.wait_expired",
     "a declared `sb waiting` outlived `timeouts.wait_excuse_grace`"),
    ("notify.interrupt",
     "`sb tell --interrupt` cancels what this agent is doing, mid-turn"),
    ("notify.needs_reply",
     "a message arrived with `--needs-reply`; the sender wants an answer eventually"),
    ("notify.no_reply",
     "a message arrived with `--no-reply`; the sender wants no answer unless something is wrong"),
    ("notify.approved",
     "a person approved merging one commit of a pull request, with `sb task approve`"),
    ("notify.approval_taken_back",
     "a person took that approval back, or gave it to another agent"),
    ("notify.preset",
     "`sb presets <name> --apply` pastes a preset into this agent's own session"),
    ("notify.granted",
     "`sb grant` gives this agent a capability it was not seeded with"),
    ("notify.granted_held",
     "the granted capability is held: every gate asking for it now lets this agent through"),
    ("notify.granted_delegable",
     "the granted capability is pass-through only: spawnable, not usable"),
    ("notify.attached",
     "`sb workspace attach` moves this agent to another checkout"),
    ("notify.promoted_child",
     "this agent's parent finished with `sb done --preserve-children`"),
    ("notify.promoted_to_you",
     "a child of this agent finished with `--preserve-children`, handing its own "
     "children up to report here"),
)

# PROMPT SEPARATION (INV-62, spec §5). Starting configuration stays conceptually separate
# rather than mashed into one opaque generated prompt:
#
#     Role guidance | Custom agent prompt | Preset A | Preset B | Task assignment
#
# The assembly has always BEEN a list of segments — `effective_instructions` below builds
# one, each row knowing its kind, its source file and who owns it — and the structure was
# then thrown away at the last step, where the texts were concatenated with a single space.
# What the agent received was one unbroken paragraph running from the protocol through its
# role prompt into three presets, with nothing in it to say where one ended. So the
# separation existed for `sb instructions` and for nobody who had to act on it.
#
# These labels are that last step, and they are deliberately the ONLY change to prompt
# content: the segment texts are untouched, the order is untouched, and what is added is one
# markdown heading per segment naming where it came from. `##` rather than bare capitals
# because the codex path delivers this as a markdown file (`AGENTS.md`) and the Claude path
# as a system-prompt file, and a heading reads as one in both.
#
# The fifth column of the spec's diagram is NOT here, and that is the separation working:
# the Task assignment is delivered as a separate first user message and never joins
# the standing prompt at all (see `delivery.initial_task` and the external boundaries).
#
# The table in `prompts.toml` holding one heading per segment KIND. The words are not here
# for the reason no prompt text is (`test_config` pins it): every sentence an agent is sent
# lives in `defaults/`, and a repo overrides an entry without touching Python. What IS here
# is the key, because a segment's kind is a fact about the assembly code.
SEGMENT_LABELS = "section"


def segment_label(segment: dict, labels: dict) -> str:
    """The heading one assembled segment is delivered under.

    A role prompt and a preset are the two that carry a NAME, and the name is the whole
    value of the label for them: `PRESET house-rules` says which file to go and read when
    an instruction in it turns out to be wrong, and `ROLE GUIDANCE (worker)` says the same
    for a role. Everything else is one-of-a-kind and its label is the bare heading.

    A kind with no entry in the table falls back to its own name in capitals, so adding a
    segment and forgetting the heading costs legibility rather than an unlabelled fragment
    or a crash at spawn.
    """
    base = labels.get(segment["kind"]) or segment["kind"].upper()
    if segment.get("binding"):
        return f"{base} {segment['binding']}"
    if segment.get("role"):
        return f"{base} ({segment['role']})"
    return base


def labelled_segments(segments: Sequence[dict]) -> list[str]:
    """The included segments as the separate sections a provider is handed.

    ONE function, consumed by the live spawn and by the renderer that previews it, for the
    same reason they share `effective_instructions`: a preview of a shape the real spawn
    does not have is worse than no preview.
    """
    return [f"{herdr_mod.SECTION_PREFIX}{segment['label']}\n{segment['text']}"
            for segment in segments if segment["included"]]


# HOW FAR BACK THE AUTOMATIC SWEEP CALLS A DEATH RECENT, in seconds — and the automatic
# half only. Both halves used to share one `SWEEP_RECENT`, which is why the paragraphs
# below are about what a TYPED sweep stopped doing before they are about what this bounds.
#
# `SWEEP_RECENT` used to bound the whole command's
# cohort to deaths inside the last ten minutes, on the reasoning that the window was not the
# crash but how long a human takes to notice one. migration_sb_v2.md §9 rules the other way,
# and for the case the window was always wrong about: "Restore operates from durable
# Task/Agent state, not heuristics such as how recently an agent was used: an agent
# belonging to an open Task is eligible however old it is." A long-lived session that went
# down before breakfast is exactly the agent a person most wants back, and it was the one
# the window silently dropped. The cohort is enumerated from durable state instead — see
# `_crash_cohort` — and the bound that replaces the window is the Task lifecycle proxy
# `status.is_closed`: an agent somebody closed is never offered.
#
# THE AUTOMATIC HALF KEEPS THE WINDOW, and that is deliberate rather than an oversight.
# §9's "however old it is" is about what restore can DO; the collector's unattended sweep
# is the narrower thing §9 separately calls "explicit environment recovery after a crash or
# restart", and a person typing the command is the one trusted to mean it. Without a window
# the cluster test below is the only bound left, and it is a test on the cohort rather than
# a filter of it — two unrelated deaths that happened to fall two minutes apart last month
# would read as a restart and take the whole store's worth of old rows back up with them.
# Ten minutes rather than one, for the reason it always was: the window is not the crash,
# it is how long a human takes to notice a restart and let the collector act. A typed sweep
# reaches every one of the rows this drops.
AUTO_RESTORE_RECENT = 600

# What tells a fleet-wide herdr restart from a single pane dying, for the AUTOMATIC sweep
# only (`restore_sweep(auto=True)`; a human typing the command is trusted to mean it and is
# never gated). A restart takes out every agent at one instant; a pane closed in herdr's UI,
# a lone `kill`, or one dropped binding takes out exactly one — and those two look identical
# to `_crash_cohort`, which is why the automatic half must not act on cohort membership
# alone. So it acts only on a CLUSTER: at least `RESTART_MIN_COHORT` agents whose crash
# moments (`_crash_time`) fall inside one `RESTART_WINDOW`. This is the "several simultaneous
# deaths" narrowing, not a herdr process-identity check — it needs no new herdr call and no
# new snapshot field, and its cost is a rare false negative (a genuine restart of a fleet
# that happened to hold a single agent is left for `sb restore --sweep`, typed) far cheaper
# than the false positive it removes (a hand-closed pane silently resumed a minute later).
#
# `RESTART_WINDOW` is wider than a tick on purpose: at the moment the sweep runs, a real
# restart's cohort is part still mid-debounce and part already confirmed, and `_crash_time`
# puts both back on the crash-instant clock to within about a `gone_confirm_grace`. Two
# minutes absorbs that spread while staying narrow enough that two unrelated deaths minutes
# apart do not read as one event. It is now the ONLY time bound on the automatic half —
# the cohort itself has none (see `_crash_cohort`) — so it bounds what may be resumed
# unattended, not what a person may ask for.
RESTART_MIN_COHORT = 2
RESTART_WINDOW = 120.0

# The protocol travels as a system prompt, NOT a file.
#   - ~/.claude/CLAUDE.md would leak into every ordinary Claude session
#   - a repo CLAUDE.md would leak into every ordinary session in that repo, and in most
#     repos it is a tracked file we must not touch
# herdr rejects newlines in agent args, not length, so one long line is fine — and being
# generated at every spawn it can never go stale.
#
# The text itself is `defaults/protocol.md`, not a quoted string here: it is prose, it gets
# edited, and it belongs in a file where a diff of it is readable. A repo replaces it with
# its own `.switchboard/protocol.md` — see `Broker._protocol`.
PROTOCOL_LINE = config.protocol()

# What an interrupt waits for the escape keypress to land before sending the new
# instruction. Without the pause the interrupt races the cancel it depends on.
INTERRUPT_SETTLE = config.setting("timeouts.interrupt_settle")

# Mail below this size is cheap enough to save the recipient an inbox turn. Larger or
# coalesced payloads stay durable and receive the ordinary notice instead; `limits.text`
# remains the separate admission cap for one stored message.
INLINE_MAIL_MAX = config.setting("limits.inline_mail")

# §7: `sb tell` has two delivery modes. They differ only in WHEN the
# doorbell is allowed to ring and whether the turn in progress survives it:
#
#   next-turn   ring now. `agent prompt` queues the text and the agent's own system hands
#               it over at the next point the model can act — the instant the in-flight
#               tool call returns. Nothing is cancelled and nothing waits. The default.
#   interrupt   cancel the turn with `esc` and put the instruction itself on the wire.
#
# `next-turn` and `when-idle` remain accepted as compatibility spellings by the Python
# API, but both now mean NORMAL. Keeping their names here avoids breaking older callers
# while making the externally visible mode set the two values specified by §7.
#
# That next-turn is reachable at all is a measured fact, not an assumption: `agent prompt`
# was sent into three genuine 90-second single tool calls and all three ran to completion
# with the text delivered at the boundary after them. The older note here — "`agent
# prompt` INTERLEAVES" — was wrong; see `Herdr.prompt`.
NORMAL = "normal"
NEXT_TURN = "next-turn"       # legacy spelling; normalized to NORMAL
WHEN_IDLE = "when-idle"       # legacy spelling; normalized to NORMAL
INTERRUPT = "interrupt"
TELL_MODES = (NORMAL, INTERRUPT)


def normalize_tell_mode(mode: str) -> str:
    """Map pre-v2 tell modes onto the two §7 delivery modes."""
    if mode in (NORMAL, NEXT_TURN, WHEN_IDLE):
        return NORMAL
    if mode == INTERRUPT:
        return INTERRUPT
    raise ValueError(f"no such delivery mode: {mode} (one of {', '.join(TELL_MODES)})")


def tag(sender: str) -> str:
    """`[sb: from <name>]` — every line sb puts in front of an agent starts with this.

    Two questions, one mark. *Did a person type this, or did the tooling?* — a doorbell
    arrives in the pane looking exactly like Andrew's own typing, and an agent that cannot
    tell them apart cannot weigh them —
    DESIGN-TRUTH: "Every sb message is prefixed so it is clearly an sb message".
    And *who is this from?*, which the old bare doorbell could not answer at all: an agent
    read "You have mail" with no idea whether its parent had redirected it or a sibling had
    said hello, and had to spend the turn on `sb inbox` to find out.

    Here in code rather than baked into each `prompts.toml` string, because it is one
    shape decided once: a repo that overrides a doorbell's wording still gets the tag, and
    `sb inbox` (which is not a prompt at all) spells it the same way instead of inventing
    a second shape — which is exactly what it used to do (`[3] from w1: ...`).
    """
    return f"[sb: from {sender}]"
# How long `sb workspace close`'s re-confirmation waits for the panes it just closed to
# leave the process table before it is allowed to refuse on them. See `_gate`.
TEARDOWN_SETTLE = config.setting("timeouts.teardown_settle")
TEARDOWN_SETTLE_POLL = config.setting("timeouts.teardown_settle_poll")
# Every git we shell out to. A fork waits on `git fetch`, which is a network call and the
# one command here that can hang for as long as a bad connection wants it to.
SUBPROCESS_TIMEOUT = config.setting("timeouts.subprocess")
# How long a spawn queues for its turn at creating a worktree. See `Broker._fork_lock`.
FORK_LOCK_WAIT = config.setting("timeouts.fork_lock")
FORK_LOCK_POLL = 0.05
# Proving a spawning pane's shell answers, and pinning its `sb`. See `_ready_pane`.
PIN_MS = config.setting("timeouts.pin_ms")
PIN_ATTEMPTS = config.setting("retries.pin_attempts")
PIN_BACKOFF = config.setting("retries.spawn_backoff")
# How much of a summary or a reason reaches the event log and a desktop notification.
EVENT_CLIP = config.setting("limits.event_clip")
NOTIFY_CLIP = config.setting("limits.notify_clip")
# How far back `unreachable` reads an agent's events to find the last doorbell. Only the
# newest ring matters, and rings are rare next to the herdr call logged on every command.
EVENT_SCAN = 200
# How old a doorbell must be before `_confirm_rings` is allowed to judge it, and how many
# times a doorbell nobody could confirm is sent again. Both are `defaults/settings.toml`,
# where the measurements behind the numbers sit next to them.
RING_SETTLE = config.setting("timeouts.ring_settle")
RING_REPAIRS = config.setting("retries.ring_repairs")
# The event kinds `_rings` reconstructs a ring's state from. `ring_sent` opens a cycle;
# `ring_confirmed`/`ring_unconfirmed` close it; `ring_repaired` is one attempt, and is
# COUNTED — it is written by `_claim_repair` before the send rather than after it, so the
# row is the claim on the slot and not a report of having used one.
#
# `ring_repair_failed` is deliberately absent. It annotates a `ring_repaired` whose send
# then raised; counting it too would spend two of `RING_REPAIRS` on one attempt.
RING_OPEN = "ring_sent"
RING_TRY = "ring_repaired"
RING_FALLBACK_CLAIM = "ring_fallback_claimed"
RING_CLOSED = ("ring_confirmed", "ring_unconfirmed", RING_FALLBACK_CLAIM)
# Mail that went out under an inbox notice the recipient has not acted on yet.
RING_COVERED = "ring_covered"
# How long an arrived but unread inbox notice stops another being sent, in seconds. Bounded
# because `turn` can stay `working` after a turn that died without its Stop hook.
NOTICE_COVERS = 600
# How long a coalescible doorbell is held back before it is allowed to ring, in seconds.
# A burst of sibling `done`s used to ring an idle parent once EACH — five children
# finishing inside a second put five doorbells in one pane, and every one of them said the
# same thing, because each was only a mailbox notice. The holdback is the quiet period
# that turns that burst into one delivery: while `done` rows for a recipient keep arriving,
# nothing rings; once the newest of them is this old, `flush_pending` rings once and names
# every sender in it.
#
# **Five is a tuning guess and is written down as one.** It is `DOORBELL_GAP`'s kind of
# number — a floor that divides a cost rather than a measured threshold — and the only
# thing it trades is "the parent hears about the first child a few seconds later" against
# "the parent hears about all of them once". Nothing downstream depends on the value: a
# held ring is a LATE ring and never a lost one, because the messages themselves are
# committed whole and `sb inbox` reads them whatever the doorbell did.
#
# The store stamps `created_at` in whole seconds (`store.now`), so the comparison has
# one-second granularity; a holdback smaller than a couple of seconds would be noise.
RING_HOLDBACK = 5
# The message kind every state mutation writes to the agents it affects (§2.1, C4): a
# grant to its recipient, and — when D1 and F2 land on the same mechanism — a workspace
# re-attach to the agent, a promote to each re-homed child and the grandparent. Its own
# kind, so that the two properties it needs are structural rather than a filter somebody
# has to remember: the envelope digest reads `done` rows and can therefore never merge a
# state change into a count, and the tuple below is what makes its doorbell coalesce.
#
# It is NOT a third carve-out. A mutation signal is exempt from the DIGEST only; it rides
# the idle-ring holdback like everything else in the held class (§2.4).
SIGNAL = "signal"
# The message kinds whose doorbell may be held back and coalesced — the "held ring class".
# One class, not a `done`-only special case: a child finishing (`done`) and a child dying
# (`failed`, written by `status._record_gone`) are the same news to a parent, arrive in
# the same fan-out bursts, and mutation rings (`signal` — grant now, promote and re-attach
# when D1/F2 land) join this tuple rather than growing a second mechanism.
#
# What is NOT here is the point. `tell` and `ask` are direct mail — somebody wrote to this
# agent on purpose, and delaying that would be a new latency for the sake of a burst that
# does not happen. And the two absolute carve-outs are not in this tuple's gift at all:
# a human-targeted Question writes no message row and rings nothing (it goes to
# `_surface`), and
# `--interrupt` is `mode=INTERRUPT`, which never reaches the explicit holdback. Neither
# is exempted by being missing from a kind list;
# both are exempt because they are not this shape of thing.
HELD_RING_KINDS = ("done", "failed", SIGNAL)
# The event `_ring` writes when it holds a doorbell back on the IDLE path, and the one
# thing `_burst_still_arriving` reads to know a burst is in progress. A kind of its own
# rather than a `reason=` on `ring_deferred` because it is queried, not just read by a
# human in `sb log`: `ring_deferred` is the BUSY hold, it is written on every command for
# as long as an agent works, and the two must never be confused — a busy backlog is
# already coalesced and is held for nothing.
RING_HELD_BACK = "ring_held_back"
# There is deliberately NO ceiling on the wait, and that is a design decision and not an
# omission (§9.2, and A1's own objectives): a hard deadline on a holdback is the extra
# this unit DECLINED. The quiet period is the whole rule — the wait resets on every fresh
# `RING_HELD_BACK`, and it ends when the burst does. What eventually fires a held ring is
# the opportunistic drain at the top of every `sb` command anyone runs, with the
# collector's own `sb flush` on its tick as the backstop; nothing expires, nothing is
# scheduled, and there is no second mechanism to keep in step with the first.

class AgentNameTaken(ValueError):
    """Somebody else holds this agent name.

    A ValueError so `sb` already reports it as a caller mistake rather than a traceback —
    which is what `sb delegate --name <existing>` used to produce, because the collision
    only surfaced as a raw `sqlite3.IntegrityError` from the middle of a spawn.

    Not always a mistake, though: two spawners racing for one name is a normal state, and
    `delegate` distinguishes a real owner from the husk a dead spawn left behind rather
    than treating every collision as somebody's work.
    """

    def __init__(self, name: str):
        self.name = name
        super().__init__(f"the agent name {name!r} is already taken")


class BranchTaken(ValueError):
    """A fork would have to reuse a branch that already exists.

    A ValueError so `sb` reports it as a caller mistake rather than a traceback, and
    refused BEFORE anything is claimed or spawned.

    Never silently attached to, which is the difference between this and
    `join_workspace`: joining a NAMED workspace means "take me to that branch", so an
    existing one is somewhere to go. A fork means "give this agent a tree of its own", and
    an existing branch of that name is somebody else's work, with somebody else's commits
    on it. Both ways forward are in the message because they are genuinely different
    intents — a different agent, or joining the workspace this branch already has.
    """

    def __init__(self, name: str):
        # One argument, because the branch IS the agent's name — that is the rule, and
        # two parameters holding the same string would only invite them to drift apart.
        self.branch = self.agent = name
        super().__init__(
            f"the branch {name!r} already exists, so {name!r} cannot be forked a worktree "
            f"of its own — that branch is somebody else's work, and switchboard will not "
            f"reuse it. Either spawn under a different name (--name <other>), or join the "
            f"workspace that branch already has (--workspace {name})"
        )


class ForkFailed(HerdrError):
    """A child was owed a worktree of its own and could not be given one.

    The spawn is REFUSED rather than degraded. It used to fall through to the parent's own
    cwd with nothing but a `fork_failed` row to say so — and for a top-level orchestrator
    that cwd is the human's main checkout, so a child that was supposed to write on a
    branch of its own wrote in the one place everybody else's uncommitted work lives.
    Sharing a checkout is not a smaller version of forking one; it is a different and
    unrecoverable outcome, and nobody asked for it. See DESIGN-TRUTH: "A fork that fails
    refuses the spawn and tells the parent. It never falls back to Andrew's own checkout."

    A HerdrError so the parent is TOLD — `sb delegate` prints it and exits 1, in the same
    shape as every other spawn failure — rather than reading a name and believing the
    child is off working somewhere safe.
    """

    def __init__(self, name: str, where: Path, cause: HerdrError):
        self.name, self.where, self.cause = name, where, cause
        super().__init__(
            "fork_failed",
            f"{name} could not be given a worktree of its own, so it was not spawned — "
            f"{cause.message}. It is not being put in {where} instead: that checkout is "
            f"somebody else's working copy. Fix the fork, or place the child deliberately "
            f"with `sb delegate --workspace <name>`",
            [name],
        )


class TaskUndelivered(HerdrError):
    """An agent started, its first task could not be got into it, AND it is not running.

    A HerdrError so `sb` reports it as a failed herdr call rather than a traceback, on the
    same path every other spawn failure takes. It is raised in place of returning the
    agent's name, because a name printed for an agent that never received its task is the
    failure this whole spawn path exists to prevent: the caller believes it delegated, and
    the work is never done by anyone.

    BOTH HALVES ARE REQUIRED, and the second one was not always checked. "The delivery
    could not be confirmed" alone is not this: the confirmation is a file the agent flushes
    on its own schedule, and under a six-way fan-out it has been seen tens of seconds late,
    so a spawn twice told its caller a working agent had never taken its task — once for an
    agent that had already reported `done`. Following the advice this used to print
    (respawn, then `sb cleanup --force`) duplicates the work and closes a live pane
    mid-turn. `Broker._spawn` therefore raises this only for an agent that is neither
    running a turn nor has reported anything, and says so in the words below.

    Even then the caller is asked to look before it acts: the one thing that is certain
    here is that we could not confirm the task, and a remedy that closes a pane deserves a
    second pair of eyes.
    """

    def __init__(self, name: str, cause: HerdrError):
        self.name, self.cause = name, cause
        super().__init__(
            "task_undelivered",
            f"{name} started, and its task could not be got into it — {cause.message}. "
            f"herdr reports it is not running a turn and it has reported nothing, so as "
            f"far as anything here can tell nobody is doing that work. Look before you "
            f"act on that: `sb inspect {name}` shows what is in its pane and `sb status` "
            f"whether it has moved since. If it is idle with the task nowhere in it, "
            f"delegate the work again — and close this one with "
            f"`sb cleanup {name} --force` only once you have seen that it is idle",
            [name],
        )


class Undeliverable(HerdrError):
    """A ring that had to land in the target's current turn could not be delivered.

    A HerdrError so `sb` already reports it as a failed herdr call rather than a
    traceback, and so nothing that catches herdr failures around a ring stops catching
    this one.

    It exists because the alternative used to be typing the text into the pane's shell
    (`pane run`), where a backtick or a `$(` in an agent-authored interrupt executes as a
    command. That fallback is gone; what replaces it for an interrupt is this — the
    caller is a human reacting to something urgent, and they are owed the news that their
    instruction did not arrive, immediately, rather than a message in the store that looks
    exactly like one the agent already read.
    """

    def __init__(self, who: str, cause: HerdrError):
        self.who, self.cause = who, cause
        super().__init__(
            "undeliverable",
            f"{who}: nothing can be injected into its current turn — herdr answered "
            f"[{cause.code}] {cause.message}, which is what a lost name binding looks "
            f"like, and no later report re-registers it. The message is queued, so it "
            f"will reach {who} on its next `sb inbox`; if it has to land now, that needs "
            f"a human in that pane.",
        )


class PaneUnusable(HerdrError):
    """The pane a spawn was about to type into never answered, so the spawn is refused.

    Two shapes, one rule (see `Broker._ready_pane`): a pane that cannot be pinned would
    run the wrong build, and a pane that will not answer at all would take the provider
    CLI's 12KB command line into a shell that is not reading it yet — which the tty
    truncates at 1024 bytes, mid-quote. Callers that clean up after a refused spawn catch
    this base; the two subclasses exist because the two reasons read differently to
    whoever has to fix it.
    """


class PaneNotReady(PaneUnusable):
    """The pane's shell never came back from one short command.

    Nothing is asserted about `sb` here — this is any other project's checkout — so the
    only claim is that the shell is at an interactive prompt. Until it is, the tty is in
    canonical mode and drops everything past 1024 bytes of a typed line, which is how a
    perfectly valid `--append-system-prompt` arrives with its quote unclosed.
    """

    def __init__(self, name: str, pane_id: str):
        super().__init__(
            "pane_not_ready",
            f"{name}: the pane's shell never answered a one-line command, so the agent's "
            f"command line — which carries the whole system prompt — would have been "
            f"typed into a shell that is not reading yet and cut off mid-quote. Refused "
            f"rather than spawned into a shell parse error. The pane is {pane_id}; "
            f"`herdr pane read {pane_id}` shows what it did with the command.",
            [name, pane_id],
        )


class SbUnpinned(PaneUnusable):
    """A pane's `sb` could not be pointed at the checkout the agent is about to work in.

    Refuses the spawn rather than starting the agent anyway, and the reason is the whole
    point of the check: an agent that falls back to the installed `sb` runs the MAIN
    checkout's code no matter which branch its own worktree is on. That is not a
    degradation anybody notices — every command still works, it is simply the wrong build
    — so a whole phase of fixes was acceptance-tested against code that was never running.
    Silence is what made that possible; this is the noise instead.
    """

    def __init__(self, name: str, pane_id: str, bin_dir: str):
        super().__init__(
            "sb_unpinned",
            f"{name}: the pane never confirmed `sb` resolving to {bin_dir}/sb, so it "
            f"would have run whichever build is on PATH — usually the main checkout's, "
            f"not this checkout's. Refused rather than spawned against the wrong code. "
            f"The pane is {pane_id}; `herdr pane read {pane_id}` shows what it did with "
            f"the command.",
            [name, pane_id],
        )


def _own_sb_bin(cwd) -> Optional[Path]:
    """The `bin/` of the checkout at `cwd`, if that checkout ships an `sb` of its own.

    Every worktree and every clone of this repo has a real `bin/sb` — only the installed
    entrypoint is a symlink — and `bin/sb` puts its OWN parent's parent on `sys.path`. So
    naming this directory is the whole of "run the code you are standing in".

    None for anything that is not a checkout of a repo shipping `sb`: an agent sent into
    some other project keeps the installed build, which is the only one it could mean.
    """
    try:
        root = store.worktree_root(Path(cwd))
    except (RuntimeError, OSError):
        return None
    sb = root / "bin" / "sb"
    return sb.parent if os.access(sb, os.X_OK) else None



def _accepts(fn: Callable, param: str) -> bool:
    """Whether the adapter supports an argument yet.

    Placing a tab *in* a workspace needs `create_tab(workspace=...)`, which is an M2
    concern on its own release schedule. Rather than crash a spawn when it is absent, we
    ask — the child then lands in the focused workspace instead of the right one, which is
    cosmetic and self-corrects the moment the adapter grows the argument.
    """
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return True
    return param in sig.parameters or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )


def _column(row, name: str) -> str:
    """A column that may predate this row.

    The store drops and recreates on a schema change rather than migrating, so a row
    missing `workspace_id` only happens in-process (a hand-built row, a stub). Asking a
    sqlite3.Row for a column it does not have raises IndexError, and a spawn is too
    expensive to lose to that.
    """
    try:
        return row[name] or ""
    except (IndexError, KeyError, TypeError):
        return ""


def _names(found: Sequence[str]) -> str:
    """A list of agent names as a phrase, with the verb that goes with it."""
    return f"{', '.join(sorted(found))} {'is' if len(found) == 1 else 'are'}"


class CleanupResult(list):
    """The names `cleanup` closed, and — the point of it — why it closed nothing else.

    A `list` of the closed names, because that is what every caller has always read out
    of `cleanup` and the refusals are the new half, not the replacement. `refused` carries
    one `(name, reason)` per candidate that a gate held back, in the order the candidates
    were considered.

    It exists because `closed: (nothing)` is not a report. Every gate in `cleanup` used to
    `continue` in silence except the live-descendants one, so an agent that named an agent
    outright and got a blank line back had no way at all to learn which rule had
    fired — and `--force`, the documented way through, is exactly the wrong thing to reach
    for before you know that.

    `expected` splits those refusals into the two kinds a *sweep* has, which is the whole
    reason a sweep can say something short instead of nothing. A sweep is FOR skipping
    rows that are already closed and agents that are simply still working: naming those
    is a list of the fleet, it grows with the fleet, and nobody reading it learns
    anything. Every other gate held back a row a human might have meant — one still
    working, `failed` with a pane herdr still has, mail it has not read, live children
    underneath — and those are news whatever else the sweep did. `refused` keeps every
    one of them and `--json` reports every one of them; `expected` only says which are
    not worth a line on their own.

    `panes` is the agents whose panes came down inside those closed spaces — the nested
    close's own `closed` list, kept rather than discarded. A pane leaving the board
    without being named is the thing this class was written about; the bare-workspace
    cascade closes nothing itself and would otherwise report one pane while taking two.

    It is filled on every path and read on one, and a future reader must not simply add it
    to `closed`: on the `cleanup` path those agents are ones cleanup closed itself and
    already named there, so the two lists overlap and a report that sums them counts the
    same pane twice. The cascade is the case where they cannot overlap — it closes no
    agents of its own — which is why it is the one that folds them in.

    `spaces` and `spaces_refused` are the same two halves one level up: the workspaces
    this cleanup closed once nothing was left in them, and the ones it looked at and left
    standing, with the gate's own words for why. They are separate lists rather than more
    names in `closed` because closing an agent costs a pane and closing a space deletes a
    directory — a caller reading "closed: three names" must not have to wonder which of
    the two happened.

    `terminals` is the panes of idle shells, no agent's, that go with those spaces. Only a
    dry run fills it.
    """

    def __init__(self, closed: Sequence[str] = (),
                 refused: Optional[list[tuple[str, str]]] = None,
                 expected: Optional[set[str]] = None,
                 spaces: Optional[list[str]] = None,
                 spaces_refused: Optional[list[tuple[str, str]]] = None,
                 panes: Optional[list[str]] = None,
                 terminals: Optional[list[str]] = None):
        super().__init__(closed)
        self.refused: list[tuple[str, str]] = [] if refused is None else refused
        self.expected: set[str] = set() if expected is None else expected
        self.spaces: list[str] = [] if spaces is None else spaces
        self.spaces_refused: list[tuple[str, str]] = (
            [] if spaces_refused is None else spaces_refused)
        self.panes: list[str] = [] if panes is None else panes
        self.terminals: list[str] = [] if terminals is None else terminals

    @property
    def notable(self) -> list[tuple[str, str]]:
        """The refusals a sweep must not swallow. See `expected`."""
        return [(n, why) for n, why in self.refused if n not in self.expected]


class RestoreSweepResult(list):
    """What `restore_sweep` brought back, and — as with `CleanupResult` — what it did not.

    A `list` of the restored names, for the same reason: that is the answer, and the rest
    is why the rest of the cohort is not in it. Three refusal lists rather than one,
    because they are three different things to do next and a caller must not have to read
    a sentence to tell them apart:

    - `skipped` — already running. This is the sweep being idempotent, and it is the only
      one of the three that is not news.
    - `unrestorable` — in the crash cohort and carrying no session id, so `restore` can
      never bring it back. Excluded from the attempt, NEVER from the report: a row that
      quietly does not appear reads as a row that came back, and this is the one failure
      mode that costs somebody their work without saying so.
    - `failed` — attempted and refused or errored, one row at a time, with `restore`'s own
      words. A checkout that has been deleted lives here, already naming its branch.

    Each carries `(name, reason)`. A `--dry-run` fills exactly the same shape from exactly
    the same classification, with `restored` holding what would have been restored.
    """

    def __init__(self, restored: Sequence[str] = (),
                 skipped: Optional[list[tuple[str, str]]] = None,
                 unrestorable: Optional[list[tuple[str, str]]] = None,
                 failed: Optional[list[tuple[str, str]]] = None):
        super().__init__(restored)
        self.skipped: list[tuple[str, str]] = [] if skipped is None else skipped
        self.unrestorable: list[tuple[str, str]] = (
            [] if unrestorable is None else unrestorable)
        self.failed: list[tuple[str, str]] = [] if failed is None else failed

    @property
    def considered(self) -> int:
        """Every row the cohort query found, restorable or not."""
        return len(self) + len(self.skipped) + len(self.unrestorable) + len(self.failed)


def _resolved(path: str) -> Optional[Path]:
    """One directory's identity — its resolved path — or None when it will not resolve.

    The single notion of "the same directory" this command has, and it has to be single.
    It was not: re-validation matched a recorded checkout by resolving it while the
    deregistration matched it as a string, so a path that was equivalent but spelled
    differently — a symlinked parent, which is what `/tmp` and `/var` are on macOS —
    passed the gate as a good worktree, took the whole destructive route, deregistered
    nothing, and still reported success and deleted the branch. Two notions of identity in
    one command is one of them being wrong somewhere.

    `store.checkout_verdict` answers by resolving both sides too, which is what makes the
    two ends of that route agree about which directory is being talked about.

    `RuntimeError` alongside `OSError` because `pathlib` catches the loop's `ELOOP` itself
    and re-raises it as one — so the case this comment names was the case it let through,
    as a traceback out of the middle of the destructive window.
    """
    try:
        return Path(path).resolve()
    except (OSError, RuntimeError):            # unreadable, or a symlink loop
        return None


def _same_dir(a: str, b: str) -> bool:
    """One directory, compared as resolved path components rather than as strings.

    Two paths we cannot resolve are treated as the SAME, because the only caller is asking
    "is this the one directory I must never touch" and the answer to that question is never
    allowed to be a guess.
    """
    ra, rb = _resolved(a), _resolved(b)
    return ra is None or rb is None or ra == rb


def _ancestry(pid: int, parents: dict) -> set:
    """A pid, its parent, its parent's parent, up to the top of the tree.

    Cycle-safe rather than trusting the process table to be a tree: this decides which
    processes do not count against a destructive gate, and a loop in it would hang the
    command instead of refusing.
    """
    chain: set = set()
    while pid and pid not in chain:
        chain.add(pid)
        pid = parents.get(pid, 0)
    return chain


# `_close_target`'s one refusal that proves nothing about the pane: herdr could not be
# reached, so it said neither "that pane is somebody else's" nor "it is yours". Callers
# that have to tell a proven mismatch from a blackout compare against this exact reason,
# so it lives here rather than being written out twice and drifting apart.
NO_HERDR_ANSWER = "herdr could not be asked whose pane that is"


class Broker:
    def __init__(self, db, herdr: Herdr, repo: Optional[Path] = None):
        self.db = db
        self.h = herdr
        self.repo = repo or Path.cwd()
        self.roles = roles_mod.load(self.repo)
        self._alive_cache: Optional[dict] = None
        # The subset of the above whose names herdr is actually BOUND to, filled by the
        # same `agent list` — see `Agent.bound` and `_finished_and_unreachable`.
        self._bound_cache: set[str] = set()
        # Who herdr currently has in each pane, from the same `agent list`. Keyed by PANE
        # and not by name on purpose: it is what `_pane_still_theirs` checks a close
        # against, and a name is the one thing that cannot be trusted there.
        self._pane_cache: dict[str, Agent] = {}
        # Set once herdr has been asked and refused to answer. Distinct from an empty
        # cache, which means herdr answered and is running nothing — see `_agent_states`.
        self._alive_unknown = False
        self._ws_ids: dict[str, str] = {}   # workspace name -> herdr id, this call only
        # Only if this repo wrote one. Absent — the normal case — leaves the module-level
        # PROTOCOL_LINE in charge, which is also what makes it patchable in a test.
        self._protocol_override = config.protocol_override(self.repo)
        # What the last spawn's delivery could not promise, if anything. A spawn either
        # confirms the task (returns the name), or cannot confirm it for an agent that is
        # plainly doing something (returns the name AND leaves this), or fails loudly
        # (raises). The middle case exists because the confirmation is a file the child
        # flushes on its own schedule; it is a caveat and it has to reach the caller, and a
        # `delegate` that returned a name plus a warning object would change three call
        # sites and every test that spawns. Read by `cli` immediately after the call.
        self.delivery_note: Optional[str] = None
        # Set by `done` when the call was a REPEAT — the row was already `done` on entry,
        # so nothing was mailed or rung. Same shape and same reason as `delivery_note`
        # above: the CLI has to tell the caller what happened, and the return value of
        # `done` is already the live-children list. Read by `cli` right after the call.
        self.done_repeat = False
        # Set by `done` when the call was a RESTORE REPLAY — the old summary, word for
        # word, on the first turn back from a restore (#148). Same shape and reason as
        # `done_repeat` above, and a separate flag because the two need different words:
        # a repeat is an agent saying something twice, a replay is an agent that has not
        # yet noticed it was given something new.
        self.done_replay = False
        # The side-effect capabilities this agent's `done` FLAGGED (E4) — declared at the
        # `done` boundary, not held, and with tracked work standing behind them. Same shape
        # and reason as `delivery_note`: the CLI has to say it, and `done`'s return value is
        # already the live-children list. A list because a repo may declare more than one.
        self.done_flags: list[str] = []
        # Who the last `done --preserve-children` handed up (F2). Same shape and reason as
        # the two above: the CLI has to say whose reporting line just moved and to whom,
        # and `done`'s return value is already the live-children list — which after a
        # promote is EMPTY, since the whole point is that nothing is left underneath.
        self.promoted: list[str] = []
        # Where the last command's `--stage` landed, and what to tell its caller about it.
        self.landing = stages.Landing()
        self._unsummarised: list[str] = []
        # What the last `restore` did to that agent's capability set: it comes back on its
        # STORED SEED and any grants it held are gone (§2.1). Same shape and reason as the
        # two above — the operator has to be told, because a narrowing nobody can see is
        # one nobody can put right with the one cheap line (`sb grant`) that would.
        self.restore_note: Optional[str] = None

    def _protocol(self) -> str:
        return config.flatten(self._protocol_override) if self._protocol_override \
            else PROTOCOL_LINE

    def _say(self, key: str, /, **fields) -> str:
        """One of the shipped prompt fragments, filled in. See defaults/prompts.toml.

        Positional-only, because `**fields` carries the template's placeholders and one of
        them is called `name`.
        """
        return config.prompt(key, repo=self.repo, **fields)

    def _operator_menu(self) -> tuple[list[config.OperatorSkill], str]:
        """The operator-skill registry, and it rendered as one flat line for the prompt.

        Rendered `description — command`, readable name first: the human picks a
        procedure by what it does, and the dispatcher needs the plain words before the
        verb it will type.

        Every field goes through `config.flatten` on the way in. `config.prompt` flattens
        the TEMPLATE and then interpolates, so a multi-line `description` would arrive
        unflattened in the finished fragment — and `Herdr.start_agent` refuses a prompt
        containing a newline, which would turn a wrapped line in someone's
        `operator_skills.toml` into a dead `sb start` for every dispatcher.

        Returns the list too, so the caller can suppress the fragment entirely when a repo
        has reset the registry to nothing.
        """
        skills = config.operator_skills(self.repo)
        menu = "; ".join(f"{config.flatten(s.description)} — {config.flatten(s.command)}"
                         for s in skills)
        return skills, menu

    def _first_task(self, key: str, task: Optional[str]) -> tuple[str, bool]:
        """What a new agent is told to do, and whether that is anything at all.

        Some agents are spawned before anyone has work for them — a workspace lead, a
        top-level orchestrator from a bare `sb start` — and are handed a placeholder that
        says to wait. The second half of the answer is the bit `agents.awaiting_task`
        holds, and `status` reads it to keep those rows out of STALLED.

        Derived from whether a caller supplied a task at all, never by comparing the text
        back against the placeholder. The placeholder lives in `prompts.toml` and a repo
        may override it; a copy of the string here, or a comparison against it, would go
        stale the moment a prompt was edited — and go stale SILENTLY, which is the
        failure worth designing out: the agent would read STALLED for the rest of its
        life with nothing to say why.
        """
        return (task, False) if task else (self._say(key), True)

    # -- identity --------------------------------------------------------

    def whoami(self) -> str:
        """Who is calling.

        `HERDR_PANE_ID` is injected into every pane, so it works before the agent has done
        anything and for agents we did not spawn.

        **An agent that has reported done is still itself.** Matching only on
        `ended_at IS NULL` made a finished agent resolve to HUMAN, at which point it sent
        messages attributed to the human, could not call `sb done` at all, and — before
        the human mailbox was removed — silently ate the human's mail. Reporting done ends a *turn*, not an existence (C3) — the pane is
        still there and something in it is running `sb` right now, which is proof enough.
        So a finished row still resolves, and is revived on the spot.

        Session id is preferred over pane id because it is unambiguous: pane ids are
        recycled once a pane closes, and a stale row could otherwise capture a new agent.

        `SB_AGENT` sits between them and is better than either. It is switchboard's own,
        set on the pane at creation (`_spawn_env`) and inherited by every process the
        agent runs — including, for codex, the subprocesses its shell tool spawns, which
        is where every `sb` verb an agent types actually runs. It names the AGENT rather
        than a pane, so no recycled pane id can capture it, and it needs nothing from the
        provider: `CLAUDE_CODE_SESSION_ID` is one provider's variable and codex sets no
        equivalent at all. Still checked after the session id, because the session id is
        also proof of WHICH session, and still checked against the store rather than
        trusted — an env var naming an agent this store has never heard of is a clone's
        agent, not this one's (`cli._agent_caller` is where that case is caught).
        """
        sid = os.environ.get("CLAUDE_CODE_SESSION_ID")
        if sid:
            row = self.db.execute(
                "SELECT name, state, ended_at FROM agents WHERE session_id=? "
                "ORDER BY created_at DESC LIMIT 1", (sid,)
            ).fetchone()
            if row:
                return self._revive(row)

        me = os.environ.get("SB_AGENT")
        if me:
            row = self.db.execute(
                "SELECT name, state, ended_at FROM agents WHERE name=?", (me,)).fetchone()
            if row:
                name = self._revive(row)
                self._claim_session(name)
                return name

        pane = os.environ.get("HERDR_PANE_ID")
        if pane:
            row = self.db.execute(
                "SELECT name, state, ended_at FROM agents WHERE pane_id=? "
                "AND ended_at IS NULL ORDER BY created_at DESC LIMIT 1", (pane,)
            ).fetchone() or self.db.execute(
                "SELECT name, state, ended_at FROM agents WHERE pane_id=? "
                "ORDER BY created_at DESC LIMIT 1", (pane,)
            ).fetchone()
            if row:
                name = self._revive(row)
                self._claim_session(name)
                return name
        return HUMAN

    def _revive(self, row) -> str:
        """An agent that is calling `sb` again is working again.

        `state` is a self-report about the TASK and it stays terminal until the agent's own
        next `sb` command reopens it — deliberately lazy, because nothing watches panes and
        nothing needs to: whatever restarted the agent, the command it is now running is
        the agent taking a turn again.

        `_turn_passed_since` is what keeps that honest. "The next `sb` command from inside
        that pane" was never the same claim as "a turn boundary passed", and an agent that
        reported and then ran one more command in the SAME turn used to reopen its own row
        on the strength of it. So the branch asks for the turn edge before it acts —
        except in the no-hooks case, which still revives on the spot, because a session
        that can never produce the edge would otherwise be wedged terminal for good.

        THE OTHER HALF OF THIS USED TO BE BLOCKING. `sb block` put an agent into a
        `blocked` state that only the human could clear, and this method's second branch
        was how a block answered by typing into the pane got cleared. Both are gone with
        the verb: waiting on a person is an open Question now (`ask`), it is not a state at
        all, and the only thing that closes it is `sb answer`/`sb resolve` — which is the
        point, because a Question that cleared itself the moment somebody said anything to
        the agent was exactly the accident the old design could not prevent.
        """
        name = row["name"]
        if row["ended_at"] is not None:
            if not self._turn_passed_since(name, ("done", "failed")):
                return name
            # `state` ONLY, and `turn` pointedly left alone. This used to stamp
            # `turn='working'` as well, on the reasoning that an agent running an `sb`
            # command is inside a turn — true, and the exact wrong thing to write down.
            #
            # An `sb` command proves a turn STARTED. Nothing in this process can promise
            # the matching end will ever be recorded, because that end is the `Stop` hook's
            # to write and the hook belongs to the agent's session, not to us. The case the
            # old comment named as the one it was covering — "a session that started before
            # this settings file carried the hook" — is precisely the session that has no
            # `Stop` hook either. So the write manufactured an edge that nothing in the
            # fleet could ever close: `_busy` reads `working` forever, every `--when-idle`
            # message to that agent is deferred forever, and the row cannot be pinged,
            # swept or doubted out of it. That is what wedged this repo's own top
            # orchestrator for a day.
            #
            # For a session that DOES carry the hooks there is nothing here to corroborate:
            # `UserPromptSubmit` fires when the prompt is submitted, which is before the
            # agent can run any command at all, so `turn` already says `working` by the
            # time this runs. For one that does not, leaving the column NULL is the whole
            # fix — NULL means "no signal, ask herdr", which is how that row behaved before
            # the activity signal existed and how it must keep behaving.
            self.db.execute(
                "UPDATE agents SET ended_at=NULL, state='working' WHERE name=?", (name,))
            self.db.commit()
            store.log_event(self.db, kind="revived", agent=name)
        return name

    def _turn_passed_since(self, name: str, kinds: tuple[str, ...]) -> bool:
        """Has a real turn boundary passed since this agent reported? FAILS OPEN.

        This is what tells the human answering apart from the agent itself, and it is one
        fact: a `turn_end` event for this agent with an id after the id of the report it is
        being asked about (`done`/`failed`).

        Why that is the discriminator. A report writes an event and the turn it was written
        in then ends — so a genuine boundary writes `turn_end`, and whatever started the
        next turn (a human
        typing into the pane, a doorbell, `sb tell`) happened after it. An agent's own next
        command in the SAME turn has no `turn_end` between, because `Stop` has not fired
        yet. The bare `turn` column cannot say this: `UserPromptSubmit` fires before the
        agent can run anything, so `turn` reads `working` in both cases.

        The `turn_end` rows are logged against NO agent, with the name in the payload's
        `target` — `hooks.mark_turn` explains why (an event that names an agent resets its
        idle clock), and `store._repair_unhooked_turn` reads them the same way. So the
        match is on `json_extract(payload,'$.target')`, not on `events.agent`.

        FAILS OPEN, in three places, all of them to today's behaviour — revive:
        - a session carrying no hooks can never produce the edge, so demanding one would
          wedge it terminal for good. This is the same case `hooks.py` and the docstring
          above already fail open for, and it must stay open. It is read off the `turn`
          column: `mark_turn` writes the column and the event together, so a NULL `turn` is
          a row no hook has ever written (`store._repair_unhooked_turn` restores that
          invariant for rows an older `_revive` stamped). Note what this does NOT cover — an
          agent that HAD hooks and lost them keeps a stale `turn`, stays gated, and can then
          only be answered with `sb tell`. Narrow, recoverable, and not fixed here.
        - no report event to anchor on (a row put into `done`/`failed` by something other
          than the verbs — `store.set_state` direct, an old store, a repair).
        - the query itself failing: a degraded store, or a sqlite without JSON1.

        This is the FAIL-OPEN half of the pair, and it is the right half for `_revive`: the
        cost of being wrong is one row reopening itself, which is where we started.
        `done`'s repeat guard takes the other half — see `_reported_done_and_stayed_there`,
        which asks the same question and counts "cannot tell" as a repeat, because the cost
        of being wrong there is a parent that gets two reports for one piece of work.

        """
        try:
            anchor = self._last_report(name, kinds)
            if anchor is None:
                return True
            if self._turn_ended_after(name, anchor):
                return True
            turn = self.db.execute(
                "SELECT turn FROM agents WHERE name=?", (name,)).fetchone()
            return turn is None or turn["turn"] is None          # no hooks, ever
        except sqlite3.OperationalError:
            return True

    def _last_report(self, name: str, kinds: tuple[str, ...]) -> Optional[int]:
        """The id of this agent's most recent `done`/`failed` event, or None.

        Indexed: `idx_events_agent` is `(agent, id)`, and these rows DO name their agent.
        """
        row = self.db.execute(
            "SELECT id FROM events WHERE agent=? AND kind IN (%s) "
            "ORDER BY id DESC LIMIT 1" % ",".join("?" * len(kinds)),
            (name, *kinds)).fetchone()
        return None if row is None else row["id"]

    def _turn_ended_after(self, name: str, event_id: int) -> bool:
        """Did a turn of this agent's end after that event?

        BOUNDED ON PURPOSE. `id > ?` first, because `events.id` is the rowid and the log is
        append-only, so this reads only the events written since the report — a handful —
        rather than the whole table. The obvious spelling (`MAX(id) … GROUP BY kind`) has no
        usable index for these rows: a turn edge names no agent, so `idx_events_agent` does
        not apply and `json_extract` cannot be indexed either. It measured 5.4ms per `sb`
        command against a 28k-event store, and that store only grows.
        """
        return self.db.execute(
            "SELECT 1 FROM events WHERE id>? AND kind='turn_end' "
            "AND json_extract(payload,'$.target')=? LIMIT 1",
            (event_id, name)).fetchone() is not None

    def _reported_done_and_stayed_there(self, name: str) -> bool:
        """Has this agent already reported done, with nothing since to make it new work?

        `done`'s repeat guard, and the FAIL-CLOSED twin of `_turn_passed_since`. Same
        question — is there a turn boundary after the report — and the opposite answer when
        the store cannot tell, because the two are protecting different things. `_revive`
        guesses in favour of the agent, and the worst case is a row that reopens itself.
        Here the worst case is a parent holding two reports for one piece of work, unable to
        tell which is the real one, with the board showing the second. So: no boundary
        recorded, no session that could have recorded one — still a repeat.

        The cost of that choice, stated rather than hidden: on a session with NO hooks a
        genuine second `done` — a follow-up question, answered, then finished again — is
        recorded as a repeat and its summary is not mailed. Nothing is lost (it is in the
        log, and the caller is told plainly), and every session `sb` spawns or restores
        carries the hooks (`hooks.stop_hook_args`, added on every spawn and every restore),
        so this is the hand-started session only. It is the deliberate direction to be
        wrong in.

        `restore` counts as the boundary too, and must: it is the verb for "this agent is
        being given new work", it writes `state='working', ended_at=NULL, turn=NULL`, and a
        restored agent's next report is a first report, not a repeat.
        """
        try:
            anchor = self._last_report(name, ("done",))
            if anchor is None:
                return False                                 # never reported: not a repeat
            if self._turn_ended_after(name, anchor):
                return False
            return self.db.execute(
                "SELECT 1 FROM events WHERE id>? AND agent=? AND kind='restore' LIMIT 1",
                (anchor, name)).fetchone() is None
        except sqlite3.OperationalError:
            # A store too degraded to answer must not swallow a report — that is the one
            # message in the protocol a parent is waiting on. Same direction as everywhere
            # else the log cannot be read: the verb does its work.
            return False

    def _replayed_done_after_restore(self, name: str, summary: str) -> bool:
        """Is this `sb done` the old one, replayed on the first turn back from a restore?

        The narrow companion to `_reported_done_and_stayed_there`, and it exists because
        that guard cannot see this case by construction. The repeat guard asks "was there a
        turn boundary after the report" — and here there was: the agent reported, its turn
        ended, it was closed, it was restored, and something (an `sb tell` with new work,
        typically) poked it into a fresh turn. Every signal the repeat guard reads says
        this is new work. What arrives is the OLD summary: a resumed session carries the
        finished report in its context, and the first thing the agent does on being poked
        is act it out again, before it has read the mail that was the point of restoring it.
        The parent then holds a `[done]` that landed AFTER it handed over new work, with no
        way to tell it from a real completion (#148).

        THREE CONDITIONS, all of them, and the conjunction is the whole safety of this:

        * the summary is **byte-identical** to the last one this agent reported. Different
          words are a different report, always, and are delivered untouched. Identical text
          is by definition not news to a parent that already holds it.
        * a `restore` happened after that report — this is a resumed session, not an agent
          that simply said the same thing twice in one life.
        * **no turn of this agent's has ended since that restore.** So it is the FIRST turn
          back, which is the only turn the replay can happen on. An agent that has already
          worked a turn since coming back and then reports is reporting deliberately, even
          if the words happen to match, and nothing here touches it.

        The residual cost, stated rather than hidden: an agent restored, given new work,
        and finishing it inside its first turn back with a summary word-for-word identical
        to its previous one has that report recorded and not mailed. Its parent holds that
        exact sentence already, the CLI tells the agent plainly what happened, and one
        different word delivers it. That is a far cheaper wrong direction than the one this
        replaces, which is a parent believing work it handed over a second ago is finished.
        """
        try:
            row = self.db.execute(
                "SELECT id, json_extract(payload,'$.summary') AS summary FROM events "
                "WHERE agent=? AND kind='done' ORDER BY id DESC LIMIT 1",
                (name,)).fetchone()
            if row is None or row["summary"] is None:
                return False
            # The event log clips what it stores, so the live summary is clipped the same
            # way before they are compared — otherwise a long report never matches itself.
            if row["summary"] != summary[:EVENT_CLIP]:
                return False
            restored = self.db.execute(
                "SELECT id FROM events WHERE id>? AND agent=? AND kind='restore' "
                "ORDER BY id DESC LIMIT 1", (row["id"], name)).fetchone()
            if restored is None:
                return False
            return not self._turn_ended_after(name, restored["id"])
        except sqlite3.OperationalError:
            # Same direction as every other unreadable-log path around `done`: a store too
            # degraded to answer must not swallow a report.
            return False

    def _claim_session(self, name: str) -> None:
        """Register this agent's own session id, once.

        The bundled claude integration would do this for us, but it must stay uninstalled
        — it claims pane session ownership and then herdr silently rejects our state
        writes. So we claim it ourselves, under our own source.
        """
        sid = os.environ.get("CLAUDE_CODE_SESSION_ID")
        a = store.get_agent(self.db, name)
        if not a or not a["pane_id"]:
            return
        if not sid:
            # THE OTHER PROVIDER. Codex sets no session variable at all, so there is
            # nothing in this process's environment to claim from — the id was captured
            # from the hook payload instead, the first time either hook fired
            # (`hooks._claim_session`), which is the earliest moment it exists. What is
            # left to do here is the half a hook cannot: tell herdr, which needs the
            # adapter. Once per agent, guarded by the log rather than by comparing ids,
            # because the id on the row is the very thing being reported.
            if a["session_id"] and not self._session_reported(name):
                self._report_session(name, a["pane_id"], a["session_id"])
            return
        if a["session_id"] == sid:
            return
        store.update_agent(self.db, name, session_id=sid, cwd=str(Path.cwd()))
        self._report_session(name, a["pane_id"], sid)

    def _session_reported(self, name: str) -> bool:
        return self.db.execute(
            "SELECT 1 FROM events WHERE agent=? AND kind='session_reported' LIMIT 1",
            (name,)).fetchone() is not None

    def _report_session(self, name: str, pane: str, sid: str) -> None:
        """Tell herdr which session this pane holds. Never fatal — it is herdr's own
        bookkeeping for its own restore path, and nothing switchboard does reads it back
        (`herdr pane get`/`agent get` never surface it, checked directly for both
        providers). The store's column is what `sb restore` uses."""
        try:
            self.h.report_session(pane, name, sid, store.next_seq(self.db, name))
            store.log_event(self.db, kind="session_reported", agent=name)
        except HerdrError as e:
            store.log_event(self.db, kind="claim_session_failed", agent=name, error=str(e))

    def current_parent(self, name: str) -> Optional[str]:
        """Who this agent reports to RIGHT NOW — the resolver, broker side (§2.3).

        One line on purpose. `parent` is a mutable column behind a THIN resolver, and the
        thinness is the design: `hooks._has_live_child` is a second, deliberately
        broker-independent copy of the same `WHERE parent=?` that cannot route through
        anything here, so the resolver must stay a plain read of the one column that copy
        can still ask about raw. See `store.current_parent`.

        Every broker reader that decides something about a live parent link goes through
        this rather than off an `agents` row fetched earlier in the same call: reading the
        column at the point of USE is what makes `done` and `cleanup` follow a change
        instead of a copy of the state before it.
        """
        return store.current_parent(self.db, name)

    def _resolve(self, who: str, me: str) -> str:
        if who == PARENT:
            # RESOLVED, not read off a spawn-time row: `sb tell parent` addresses whoever
            # this agent reports to at the moment it is typed (§2.3, raw reader 1).
            return self.current_parent(me) or HUMAN
        return who

    # -- structure: who may spawn, and who may see whom ------------------

    def require_capability(self, agent: str, cap: str) -> None:
        """The gate. Raise unless this caller holds `cap`.

        ONE function for every gated action, and a new gated action is a new capability
        STRING — not a new refusal function beside this one. That is the whole reason the
        set is data: `spawn` (a bare agent does not spawn — DESIGN-TRUTH: "A bare agent's
        delegate is refused outright — and since 2026-08-31 no SHIPPED role is bare, so
        that refusal is now for a role a repo declared without `spawn`.") and `fork`
        (whose spawn mints a space of its own) were two hardcoded checks reading two
        different columns, and every rule added beside them would have been a third.

        THREE-VALUED, and that is not a boolean read with a default. *No row for this
        caller* ⇒ allow; *row present, cap held* ⇒ allow; *row present, cap absent* ⇒
        refuse. The first of those is the fail-open, and it is load-bearing rather than
        lenient — see `_capability_row`.

        It reads the HELD set and only the held set. A cap granted `--delegable` counts in
        what this agent may PASS DOWN and NEVER in what it may do itself — the passable set
        (`passable_for`) is read at `grant` to bound what a granter may hand on, not at the
        spawn any more (a spawn seeds the child its full role template, §2.1). That split is
        the whole of #163's motivating case: an agent can equip others without holding the
        right itself, and a `--delegable`-only holder still cannot use the cap.
        """
        row = self._capability_row(agent)
        if row is None or cap in self._held_of(row):
            return
        raise ValueError(self._capability_refusal(row["role"], cap))

    def holds_capability(self, agent: str, cap: str) -> bool:
        """`require_capability` as a predicate, for the gates that BRANCH rather than
        refuse.

        Same three values and the same fail-open — a caller with no row answers True here
        for exactly the reason it is not refused there. Two spellings of one check, so a
        rule cannot come to mean one thing where it raises and another where it decides.
        """
        row = self._capability_row(agent)
        return row is None or cap in self._held_of(row)

    def _capability_row(self, agent: str) -> Optional[sqlite3.Row]:
        """The row the check reads, or None where there is nothing to read — which is the
        allow case, deliberately.

        The human is not an agent, holds no row and is refused nothing. A caller we hold no
        row for is not refused either: there is no role to read, and inventing one would
        refuse `sb start` on a store that has not caught up yet. Dropping either of those
        is the one way this becomes a regression rather than a refactor — `sb start` has to
        survive a cold store.
        """
        if agent == HUMAN:
            return None
        return store.get_agent(self.db, agent)

    def _held_of(self, row: sqlite3.Row) -> set:
        """What this row may DO: the stored set UNIONED with its role's live template.

        The union is #326's migration for a running fleet — see `_template_of`. The rest
        of this is the older story, and still true:

        A NULL `seed_capabilities` is a row written before the substrate existed — an older
        store, or a row inserted straight into `agents` by something that never read a role
        — and it has no capability rows for the same reason. Reading the empty table for it
        would refuse an agent that has always been allowed, so it falls back to deriving
        the set the same way a spawn would today — the role's default bundle and the
        `is_top` stamp (`seed_for`). That fallback is what makes adding the substrate a
        no-op for every row that already exists.
        """
        # NOT `_column`: that collapses NULL to "", and "" is a row seeded with NOTHING —
        # a worker — while NULL is a row nobody seeded. Those are the two sides of this
        # branch, so the read has to keep them apart.
        try:
            seed = row["seed_capabilities"]
        except (IndexError, KeyError, TypeError):
            seed = None                 # a store or a stub row older than the column
        if seed is None:
            return self._template_of(row)
        return self._template_of(row) | store.held_capabilities(self.db, row["name"])

    def _passable_of(self, row: sqlite3.Row) -> set:
        """What this row may PASS DOWN — held ∪ delegable-only. Same derived fallback.

        The fallback derives the same set as `_held_of` and that is right rather than
        lazy: a row nobody seeded has no grants either, so nothing about it can be
        delegable-only.
        """
        try:
            seed = row["seed_capabilities"]
        except (IndexError, KeyError, TypeError):
            seed = None
        if seed is None:
            return self._template_of(row)
        return self._template_of(row) | store.passable_capabilities(self.db, row["name"])

    def _template_of(self, row: sqlite3.Row) -> set:
        """What this row's ROLE is seeded with TODAY — the live template, re-read per gate.

        THE UNION WITH IT IS #326's MIGRATION, and it is what keeps a running fleet whole.
        Roles are soft guidance now: every role resolves to the whole vocabulary. But an
        agent spawned BEFORE that change carries the narrow set its role's template had at
        the time, written into `agent_capabilities` at spawn — a live `qa` holding `spawn`
        alone, a `py-qa` holding `write-tracked` alone. Reading only those rows would leave
        exactly the agents that exist today refused for a role reason nothing else believes
        in any more, which is the orphan this change is not allowed to create.

        So the held set is the stored rows UNIONED with what the role resolves to now. It
        only ever widens: a grant is still additive and still recorded, and no agent loses
        something it was seeded with because a template moved under it.
        """
        return set(self.seed_for(row["role"], bool(_column(row, "is_top"))))

    def passable_for(self, agent: str) -> Optional[set]:
        """What this agent may hand DOWN with `sb grant`. `None` means "no ceiling".

        Read by the grant path (`grant` bounds a granter to its passable set), not by the
        spawn any more — a spawn seeds the child its full role template (§2.1). `None` is the
        rowless fail-open: the human, and a caller this store has no row for, are bounded by
        nothing, so the human can grant anything and `sb start` survives a cold store.
        """
        row = self._capability_row(agent)
        return None if row is None else self._passable_of(row)

    def held_for(self, agent: str) -> Optional[set]:
        """What this agent may DO, or `None` for a caller with no row. `passable_for`'s twin."""
        row = self._capability_row(agent)
        return None if row is None else self._held_of(row)

    def seed_for(self, role: str, is_top: bool) -> list:
        """The set an agent of this role gets at spawn: its role's FULL TEMPLATE.

        Read off the role (`roles.Role.capabilities`) through `template_capabilities`, never
        off the role's NAME, so a repo's own orchestrating role is seeded correctly and a
        `roles.toml` that still says `delegate = true` loads onto the bundle it always meant
        (`roles._bundle`). `status` renders divergence against the SAME call, so the seed and
        the marker cannot come to disagree about what a role normally gets.

        A SPAWN SEEDS THE FULL TEMPLATE regardless of the spawner's own set (§2.1). The
        spawner chooses the child's ROLE, and the role's template decides what the child
        holds: a read-only `researcher` (holding only `spawn`) can therefore spawn a
        `builder` that writes, without holding `write-tracked` itself. This is the top's old
        behaviour extended to every spawner — minting a fully-capable child while holding
        none of its rights used to be the top's exclusive job and is now anyone's.

        The two gates are deliberately different. What a spawner may DO is bounded by its own
        HELD set (`require_capability`); what it may SPAWN is bounded by the role templates
        this repo defines, not by that set. The `sb grant` path is the one that stays bounded
        by possession — an agent may grant, or `--delegable` pass down, only a capability it
        holds — because a grant hands a right to an EXISTING agent, whereas a spawn equips a
        NEW one of a chosen role. `write-tracked` is a post-hoc review gate, not a preventive
        security control (`roles.side_effect_capabilities`), so a builder a researcher spawns
        still lands every write through review and a PR, exactly as one a lead spawns does.

        A STAMPED TOP still takes its fixed set and nothing else (§2.0,
        `roles.TOP_CAPABILITIES`) — no `write-tracked`, whatever its role template says. That
        is now the only way `is_top` changes the answer, and `template_capabilities` already
        applies it; the narrowing branch the top used to be the exception to is gone.

        There is no `start` in this function and there is none anywhere: `sb start` is a
        hardcoded human-only gate in the CLI, and a grantable version of it is how a top
        would come to mint another top.
        """
        # THE TEMPLATE, from the one function that defines it — `status` renders divergence
        # against the same call, and a second copy of "what a lead normally gets" is how the
        # seed and the marker would come to disagree. `is_top` is handled inside it.
        return sorted(roles_mod.template_capabilities(self.roles, role, is_top, self.repo))

    def _capability_refusal(self, role: str, cap: str) -> str:
        """What a refused caller is told. Word for word what the spawn gate said before
        this was generic — a refusal message is a contract with the agent reading it, and
        the point of this unit is that nothing observable moved.
        """
        if cap == CAP_SPAWN:
            return (
                f"a {role} does not spawn agents — only a role that holds `spawn` does "
                f"(today: {', '.join(self._delegating_roles()) or 'none'}). If this task is "
                f"bigger than one agent, or needs a decision you were not given, say so to "
                f"your parent with `sb done` rather than growing a tree under yourself."
            )
        if cap == CAP_FORK:
            # The only raise site is `delegate(isolation="own")`: `mints_space` asks the
            # same question as a predicate and never refuses. So this says what was asked
            # for and what happens without it, rather than only naming the missing string.
            return (
                f"a {role} may not fork: `--isolation own` gives a child a worktree and "
                f"branch of its own, and that is the `fork` capability, which this agent "
                f"does not hold. Spawn it shared (the default, in your own checkout), or "
                f"ask the agent above you for `fork` with `sb grant`."
            )
        return f"a {role} may not {cap}: that is not one of this agent's capabilities."

    def _delegating_roles(self) -> list[str]:
        """The roles that may spawn, generated from the roles themselves.

        Named in the refusal so it says what to do instead of only what went wrong, and
        read from the definitions so a repo that adds its own orchestrating role is
        described correctly rather than told about `orchestrator`.

        Membership in the role's default bundle, not a bool field: "does this role
        delegate" was never a second fact about a role, only the first question anyone
        asked of its capabilities.
        """
        return sorted(n for n, r in self.roles.items() if CAP_SPAWN in r.capabilities)

    # -- grants ----------------------------------------------------------

    def side_effect_capabilities(self, boundary: str) -> list[str]:
        """The side-effect caps this repo checks at ONE boundary, in a fixed order.

        THE CLASS, RESOLVED (spec §2.1, unit E4). `write-tracked` is the shipped instance
        and this function knows nothing about it: it reads
        `[capabilities.side_effects]`, so a repo that mints `deploy` there is enforced by
        the same call at the same chokepoint, with no branch anywhere that names either
        string. That is what "one instance of a reusable class" has to mean in code — if
        adding the second capability took a structural change, the first was never an
        instance of anything.

        Sorted, so a repo with two of them refuses in a stable order rather than in
        whatever order its TOML happened to be written.

        Fails OPEN on a broken table and says so in the log, deliberately, and it is the
        one place in this unit that does: this is not a security control (§2.1), the
        boundaries it feeds include `done`, and a typo in a settings file that made every
        agent unable to report finished would cost far more than the check ever buys.
        """
        try:
            declared = roles_mod.side_effect_capabilities(self.repo)
        except config.ConfigError as e:
            store.log_event(self.db, kind="side_effects_unreadable", error=str(e))
            return []
        return sorted(cap for cap, at in declared.items() if boundary in at)

    def known_capabilities(self) -> set:
        """Every capability string this repo has a meaning for. What `sb grant` will accept.

        The shipped vocabulary (`roles.CAPABILITIES`) plus anything a repo's own role
        templates name, because a repo that adds a string to a template has added it to the
        vocabulary — refusing to grant a cap the seeder happily hands out would be two
        vocabularies again, which is the thing C1 collapsed.

        PLUS this repo's own side-effect capabilities (E4). A repo that declares `deploy` in
        `[capabilities.side_effects]` has declared a string sb will REFUSE a merge over, and
        a gate you cannot grant past is a gate with no key: the declaration and the
        vocabulary have to be one fact or minting a capability would take two edits and a
        role file nobody wanted.

        `start` is subtracted whatever any file says. It is the one string that is not a
        capability and must never become grantable: `sb start` is a hardcoded, fail-closed,
        human-only gate, and a grantable version of it is how a top comes to mint a second
        top. A repo naming it in a template does not get to reopen that.
        """
        return (set(roles_mod.CAPABILITIES) | self._template_caps()
                | set(self._declared_side_effects())) - {"start"}

    def _declared_side_effects(self) -> list[str]:
        """Every side-effect capability this repo declares, checked anywhere or nowhere.

        A cap declared against no boundary is vocabulary a repo has minted and not yet wired
        to a chokepoint — legitimate, seedable and grantable, and not an error.
        """
        try:
            return sorted(roles_mod.side_effect_capabilities(self.repo))
        except config.ConfigError:
            return []

    def grant(self, target: str, cap: str, *, delegable: bool = False,
              reason: Optional[str] = None, me: Optional[str] = None) -> dict:
        """Hand another agent a capability, for the rest of its life. `sb grant`.

        ONE-SHOT AND LIFETIME-SCOPED (§2.1, §6.4). There is no `sb revoke` and no TTL: the
        agent's lifecycle ends the grant, `cleanup` closes the lifetime and `restore`
        starts a fresh one from the stored seed. That bound is what makes a grant cheap to
        give and impossible to forget about.

        THE GRANT PATH FAILS CLOSED, and it is a DIFFERENT PREDICATE from the gate above.
        `require_capability` is three-valued and allows a caller with no row, because
        `sb start` has to survive a cold store. A grant is durable, silent and irrevocable,
        so it requires a real agent row that actually holds the cap, and a rowless caller —
        the human, or an agent standing in a fresh clone whose store has no rows at all
        (`cli._agent_caller` documents how that clone resolves to HUMAN) — is REFUSED.
        Clone-based verification is this repo's own convention, so "rowless ⇒ allow" here
        would mean any clone bootstrap silently grants anything.

        The refusals, in the order they are asked:

        1. **An unknown capability string** — a typo is refused, not written (fail-closed).
        2. **No such target** — nothing is granted into thin air.
        3. **NO SELF-GRANT.** A grant never targets the granter, whatever the cap and
           whichever bits the caller holds. Without it a delegable-only holder grants
           itself the held form and the split lasts as long as it takes to type one line.
           No agent widens its own HELD set by any path: held caps come from exactly two
           places, the seed at spawn and a grant from SOMEBODY ELSE. This does not
           conflict with promote being self-service (§2.3) — reorganizing yourself is
           position and takes rights over no third party; widening yourself takes one from
           the lead who authorized a routing hub and would silently get a writer.
        4. **A rowless caller** — the fail-closed predicate above.
        5. **THE TOP IS NEVER A TARGET.** Its capability set is fixed (§2.0), so the
           refusal is one predicate here rather than a special case scattered downstream.
        6. **SUBTREE REACH.** A grant reaches only inside the granter's own subtree;
           cross-subtree sharing routes through the common ancestor that owns both. A grant
           affects a third party — the recipient's lead, whose span of control now holds a
           more-capable agent it never authorized — so it stays inside a region one agent
           can already see. **This is a grant-TIME admission check, NOT a maintained
           invariant:** a later promote (F2) may lift a granted agent under a lead that
           never authorized it and NOTHING RE-CHECKS. That residual is carried by what
           travels with the agent — the divergence marker in `sb status`'s ROLE column, the
           promote signal, and `sb who-holds` (all C3/F2).
        7. **THE GRANTER MUST ALREADY HOLD IT** — held or delegable, i.e. its PASSABLE set.
           No escalation past your own ceiling on the GRANT path (the spawn is the other
           story — §2.1 — and seeds a child its full role template regardless). A
           delegable-only holder may grant, passing the cap one hop down without holding it.
        8. **THE TOP'S EXEMPTION**, and it is the only way past 7: the top may grant any
           capability in any role template it may spawn, even one it does not itself hold.
           Without it cross-subtree sharing has no mechanism at all when the common ancestor
           is the top — it holds no `write-tracked`, so two sibling subtrees under it could
           be minted capable and never repaired afterwards.
        9. **A GRANT THE GRANTER DOES NOT ITSELF HOLD MUST BE `--delegable`** — the bound on
           8. A delegable-only grant never widens what the target may DO: its held set, and
           every `require_capability` answer about its own actions, is untouched. What it adds
           is the target's own PASSABLE set — the right to grant the cap ON to a third agent
           in its subtree, one hop further, still without ever doing it itself. (It does NOT
           reach what the target SPAWNS: a spawn seeds the child its full role template
           regardless, §2.1 — the delegable bit is a fact about the grant path alone now.)
           The top still never gains `write-tracked` and the read-only agent it grants through
           still never holds it.

           **Spec conflict, resolved and flagged.** §2.1 and objective 24 word this bound as
           *"a grant beyond the TARGET's own template must be `--delegable`"*. Taken
           literally that refuses two cases the same documents require: §2.1's own headline
           example (*"a lead hands a worker `spawn` for a fan-out"* — `spawn` is not in the
           worker template) and objective 27's promote chain (*a top grants a researcher
           **held `spawn`*** — the researcher template is `{}`). Both are grants of a cap
           the granter genuinely holds. So the bound is written where it actually bites —
           on the caps the granter does NOT hold, which is exactly the set the top's
           exemption adds — and the target's template is honoured as the additional
           licence it was meant to be: within the target's own template, a held grant is
           fine even from a delegable-only holder. Everything objective 24 refuses on the
           exemption path is still refused.
        """
        me = me or self.whoami()
        if cap not in self.known_capabilities():
            raise ValueError(
                f"'{cap}' is not a capability. The ones that exist: "
                f"{', '.join(sorted(self.known_capabilities()))}."
                + ("  `start` is not one of them and never will be: only a human starts a "
                   "top dispatcher." if cap == "start" else ""))
        row = store.get_agent(self.db, target)
        if row is None:
            raise KeyError(f"no such agent: {target}")
        if target == me:
            raise ValueError(
                f"a grant never targets the granter — {cap} would be you widening your own "
                f"rights, and rights are always somebody else's to give. If you need it, "
                f"ask your parent with `sb tell parent \"...\"`.")
        if self._capability_row(me) is None:
            raise ValueError(
                "granting is an agent's act and this store has no row for you, so there is "
                "nothing to grant FROM — a grant is permanent and has no revoke, so it is "
                "refused rather than assumed. (A human hands capabilities out by spawning "
                "the role that carries them.)")
        if bool(_column(row, "is_top")):
            raise ValueError(
                f"{target} is a top dispatcher: its capabilities are fixed and it is never "
                f"the target of a grant.")
        self.require_same_tree(me, target)
        if target not in {a["name"] for a in self._descendants(me)}:
            raise ValueError(
                f"{target} is not in your subtree, and a grant reaches no further than "
                f"that: it hands a right to somebody another lead is answerable for. Ask "
                f"the agent you both report to — `sb tell parent \"...\"` — to grant it.")
        passable = self.passable_for(me) or set()
        if cap not in passable:
            # THE TOP'S EXEMPTION. Any cap in any template it may spawn, and `--delegable`
            # is the bound on it.
            if not self.is_top(me):
                raise ValueError(
                    f"you do not hold {cap}, so you cannot grant it — a grant never "
                    f"escalates past the granter's own ceiling. You hold: "
                    f"{', '.join(sorted(passable)) or 'nothing grantable'}.")
            if cap not in self._template_caps():
                raise ValueError(
                    f"{cap} is in no role you can spawn, so there is nothing to endow.")
            if not delegable:
                raise ValueError(
                    f"you do not hold {cap} yourself, so it can only be passed THROUGH "
                    f"{target} to what it spawns: use `--delegable`. A capability nobody "
                    f"in the chain holds is not one this agent can be handed to use.")
        # THE GRANT AND THE SIGNAL ARE ONE TRANSACTION (§2.1, C4). The recipient's rights
        # just changed, and a grant that committed while the message telling it about that
        # was lost is the silent divergence the signal exists to prevent: an agent holding
        # a capability it does not know it has does not use it, and the lead that granted
        # it has no way to tell. So the capability row, the provenance event and the
        # recipient's mail land together, or none of them do.
        with store.mutation(self.db):
            store.grant_capability(self.db, target, cap, delegable=delegable,
                                   granted_by=me, reason=reason, commit=False)
            # PROVENANCE. The row carries `granted_by` and `reason`; the event log carries
            # the same facts in the order they happened, which is what a person reads
            # after a promote has moved the agent somewhere the row alone no longer
            # explains.
            store.log_event(self.db, kind="grant", agent=target, cap=cap,
                            granted_by=me, delegable=delegable, reason=reason,
                            commit=False)
            told = self._mutation_signals(
                [(target, self._say("notify.granted", cap=cap, granter=me,
                                    use=self._say("notify.granted_delegable" if delegable
                                                  else "notify.granted_held", cap=cap),
                                    why=(f' Reason given: "{reason}".' if reason else "")))],
                frm=me)
        # OUTSIDE the transaction, and it has to be: the doorbell is a herdr subprocess.
        # The message is already durable either way — this only says "now".
        self._ring_mutation_signals(told, frm=me)
        return {"agent": target, "cap": cap, "delegable": delegable,
                "granted_by": me, "reason": reason}

    def who_holds(self, cap: str) -> list[dict]:
        """Who holds `cap`, project-wide. `sb who-holds`.

        THE REVERSE QUERY, and it ships with the grant model rather than as later polish:
        per-row rendering answers "what may this agent do?" and can never answer "who can
        `fork` project-wide?" — the question somebody asks after a divergence marker
        (§2.5) has told them a grant happened somewhere. One indexed scan over the
        capability rows plus one over `agents`, and no tree walk at all: the audit does not
        depend on tree shape, so a promote (F2) cannot invalidate it — which is what makes
        it the residual audit the grant model's grant-TIME subtree check leans on.

        HELD and DELEGABLE-ONLY come back apart, for the reason `--delegable` exists: a
        pass-through holder is not somebody who can do the thing, and an audit that mixed
        them would read as a list of writers when half of them cannot write.

        A row whose `seed_capabilities` is NULL predates the substrate and has no
        capability rows at all; its set is DERIVED at the gate (`_held_of`), so it is
        derived here too and marked as such. Leaving it out would make the audit quietly
        wrong on exactly the old rows nobody has looked at.

        Unknown capability strings are refused rather than answered "nobody", for
        `grant`'s reason: a typo that returns an empty list reads as an all-clear.
        """
        if cap not in self.known_capabilities():
            raise ValueError(
                f"'{cap}' is not a capability. The ones that exist: "
                f"{', '.join(sorted(self.known_capabilities()))}.")
        rows = {a["name"]: a for a in
                self.db.execute("SELECT * FROM agents ORDER BY name")}
        out = []
        for r in store.capability_holders(self.db, cap):
            a = rows.get(r["agent"])
            if a is None:
                continue                    # a capability row outliving its agent
            out.append({
                "agent": r["agent"],
                "role": a["role"],
                "state": a["state"],
                # `held` is the bit `require_capability` reads; `delegable` is the bit the
                # grant path reads (`passable`). Both, because they are independent (§2.1 obj 20).
                "held": bool(r["held"]),
                "delegable": bool(r["delegable"]),
                "granted_by": _column(r, "granted_by") or None,
                "reason": _column(r, "reason") or None,
                "derived": False,
            })
        for name, a in rows.items():
            # NOT `_column`, which collapses NULL to "": "" is a row seeded with NOTHING
            # and NULL is a row nobody seeded, and only the second derives (`_held_of`).
            try:
                seeded = a["seed_capabilities"] is not None
            except (IndexError, KeyError, TypeError):
                seeded = False
            if seeded or name in {o["agent"] for o in out}:
                continue
            if cap in self._held_of(a):
                out.append({"agent": name, "role": a["role"], "state": a["state"],
                            "held": True, "delegable": False, "granted_by": None,
                            "reason": None, "derived": True})
        return sorted(out, key=lambda o: o["agent"])

    # -- self-configuration (E3, spec §2.4) -------------------------------

    def configure(self, setting: Optional[str] = None, value: Optional[str] = None, *,
                  me: str) -> dict:
        """Tune the CALLER'S OWN reminder settings, within its role template's ceiling.

        SELF-DIRECTED, AND THERE IS NO TARGET PARAMETER. That is the whole shape of the
        verb: `sb grant` acts on somebody else and is therefore bounded by a subtree check
        and a granter's own set, and this acts on nobody but the caller, so the only bound
        it needs is the ceiling. One agent cannot configure another by any path, because
        there is no path — not a flag, not a broker argument, not a store column
        (`store.config`'s schema note says why it has no `set_by`).

        THE CEILING IS THE ROLE TEMPLATE'S (obj. 2). It is read through
        `roles.template_ceiling` off `agents.role`, which §6.10 pins as fixed at spawn, so
        a `sb promote` that re-homes this agent under a more permissive parent moves
        nothing: there is no parent in this function to read.

        IT TUNES CONFIG AND NEVER RIGHTS (obj. 5). The setting vocabulary is a closed table
        in settings.toml that shares no string with the capability vocabulary, so
        `sb configure spawn true` is refused by `roles.check_setting` as a name that is not
        a setting — the same refusal a typo gets, and no special case that has to remember
        to enumerate the capabilities.

        With no `setting`, this is the READ: what the caller is tuned to and how far it may
        go. A verb whose refusal names a ceiling has to have a way to ask what that ceiling
        is, or the only route to it is trial and error against an error message.
        """
        if me == HUMAN or store.get_agent(self.db, me) is None:
            raise ValueError(
                "`sb configure` tunes the settings of the agent that runs it, and you are "
                "not one of them. To change what every agent of a role may do, edit that "
                "role's template.")
        row = store.get_agent(self.db, me)
        ceiling = roles_mod.template_ceiling(self.roles, row["role"], self.repo)
        if setting is None:
            return {"agent": me, "role": row["role"], "setting": None,
                    "config": guidance.configuration(self.db, me, repo=self.repo,
                                                     roles=self.roles),
                    "ceiling": ceiling}
        if value is None:
            raise ValueError(
                f"`sb configure {setting}` needs a value — `sb configure` with no "
                f"arguments prints what the settings are and what your role allows.")
        base, category = roles_mod.check_setting(setting, self.repo)
        if category in guidance.SAFETY_CATEGORIES:
            # Obj. 3, said at the moment it is asked for rather than only enforced at
            # delivery. Both halves exist on purpose: this one tells an agent that the
            # thing it is trying to do is not a thing, and `guidance.audible` makes the
            # answer the same for a row that reached the table some other way.
            raise ValueError(
                f"`{category}` is a safety-critical reminder category: it cannot be "
                f"quietened or silenced, by you or by anything above you. The other "
                f"categories are tunable — `sb configure {base} <value>` sets them all, "
                f"`sb configure {base}.<category> <value>` sets one.")
        checked = roles_mod.check_value(setting, value, role=row["role"],
                                        ceiling=ceiling.get(base), repo=self.repo)
        before = guidance.configuration(self.db, me, repo=self.repo, roles=self.roles)
        store.set_config(self.db, me, setting, checked)
        return {"agent": me, "role": row["role"], "setting": setting, "value": checked,
                "was": before.get(setting), "ceiling": ceiling.get(base),
                "config": guidance.configuration(self.db, me, repo=self.repo,
                                                 roles=self.roles)}

    def _template_caps(self) -> set:
        """Every capability named by any role template — what the top may endow.

        Its own fixed bundle is NOT unioned in: the top's set is what it holds, and it is
        already allowed to grant those by the ordinary hold-or-delegable rule.
        """
        return set().union(*(r.capabilities for r in self.roles.values())) \
            if self.roles else set()

    def top_of(self, name: str) -> str:
        """Which tree this agent stands in, named by its top. The unit of scope.

        DESIGN-TRUTH: "Siblings are not invisible to each other; any other dispatcher's
        entire tree is invisible." That is a whole tree, so the question is
        about roots, not about descendants — `_descendants(me)`, which `cleanup` correctly
        uses for its own tighter rule, would hide a sibling from a sibling.

        Walk to the root ancestor; if that root is a STAMPED top, the tree is its. If it is
        not — an agent the human spawned straight from a terminal, which is parentless and
        unstamped — the tree is the HUMAN's. Those agents are siblings of each other in
        every sense that matters here, and the rule as written makes only "another top
        orchestrator's tree" invisible, which is not what they are in. A name with no row
        answers the human's group too: nothing is known about it, and inventing a tree for
        it would refuse a typo with a message about a boundary.

        Cycle-safe: a parent chain that loops stops at the first name seen twice rather
        than spinning. `_tree` in status.py breaks cycles the same way, for the same
        reason — the store has held one.
        """
        return self._root_of(name, self._parentage())

    def _parentage(self) -> dict:
        """`{name: (parent, is_top)}` for the whole store, read once.

        One query rather than a walk per agent: `tree_of` asks this question of every row,
        and doing it per row is a few hundred statements for a readout.

        THE SINGLE STATEMENT IS ALSO THE TORN-READ GUARANTEE (§2.3, raw reader 2). `parent`
        moves under this reader now, and a per-row walk could draw one half of the board
        from the tree before a re-parent and the other half from the tree after it. One
        statement sees one of them. `is_top` comes along raw and unresolved, by design.
        """
        return store.current_parentage(self.db)

    @staticmethod
    def _root_of(name: str, rows: dict) -> str:
        seen = {name}
        cur = name
        while True:
            parent = rows.get(cur, (None, False))[0]
            if not parent or parent in seen:
                break
            seen.add(parent)
            cur = parent
        return cur if rows.get(cur, (None, False))[1] else HUMAN

    def tree_of(self, me: str) -> Optional[set]:
        """Every agent name `me` may see. `None` means no boundary at all — the human.

        A set rather than a root name because the human's group has no single row to name
        it: several parentless unstamped agents are one group, and no ancestor holds them
        together.
        """
        if me == HUMAN:
            return None
        rows = self._parentage()
        mine = self._root_of(me, rows)
        return {n for n in rows if self._root_of(n, rows) == mine}

    def same_tree(self, me: str, target: str) -> bool:
        """May `me` see `target` at all?

        The human crosses freely into any tree —
        DESIGN-TRUTH: "Only agents have the scope constraints."
        And so does anything addressed to the human.
        """
        if me == HUMAN or target == HUMAN or me == target:
            return True
        rows = self._parentage()
        if target not in rows:
            # Not ours to refuse: a name nothing knows is a typo, and "that is in another
            # tree" is the wrong thing to tell somebody who mistyped. Whatever handled an
            # unknown name before this rule existed still handles it.
            return True
        return self._root_of(me, rows) == self._root_of(target, rows)

    def require_same_tree(self, me: str, target: str) -> None:
        """Refuse across the boundary, and SAY it is a boundary.

        The message names the reason on purpose. A bare "no such agent" is what a caller
        gets from a typo, and a workflow that quietly stops crossing trees after this
        shipped would look exactly like one that mistyped a name — which is the failure
        this refusal is most likely to cause and the hardest one to diagnose.
        """
        if self.same_tree(me, target):
            return
        raise ValueError(
            f"{target} is in another dispatcher's tree, which is invisible from "
            f"here — agents cannot reach across that boundary. Ask your own parent, or "
            f"`sb ask human` for a person, who can."
        )

    # -- setup -----------------------------------------------------------

    def link_config(self, worktree: Optional[Path] = None) -> list[str]:
        """Point a worktree's config at the main checkout's, if it isn't already.

        Called before anything spawns into a worktree. Idempotent, and it never
        overwrites a real file that is already there.

        A symlink we already own is REPOINTED when the pinned main moves, rather than
        left alone. The guard used to read `dst.exists() or dst.is_symlink()`, which
        treats any symlink as finished — including one whose target has gone. That is
        exactly the state a relocated checkout leaves behind: every worktree keeps a
        `.switchboard -> <old main>/.switchboard` that no longer resolves, and a dangling
        symlink answers False to `exists()` and True to `is_symlink()`, so the old guard
        took the skip branch forever. The worktree then read NO repo-local config at all —
        no `settings.toml`, no local roles or presets — and said nothing about it, because
        every one of those layers is optional by design. Silence is the whole cost here,
        which is why the repair is unconditional rather than something a flag turns on.

        Staleness is "does not point at the pinned main", not "is broken". Both halves of
        a move are ordinary: the old tree may still be sitting there (a checkout copied
        before the original was retired), in which case the link resolves perfectly and
        still feeds the worktree a config tree nobody is writing to any more. Only
        `store.main_checkout` says where config lives, so only agreement with it counts.

        A real file or directory at `dst` is still never touched — that is a human's or an
        orphan's, and adopting it would silently discard whatever it holds. See #263 for
        the neighbouring case this deliberately does not fix: a main checkout that has no
        `.switchboard` for the worktree to point AT.
        """
        wt = Path(worktree or self.repo).resolve()
        try:
            main = store.main_checkout(wt).resolve()      # recorded by `sb init`
        except RuntimeError:
            return []                                     # not a git repo: nothing to link
        if wt == main:
            return []

        linked, repaired = [], []
        for name in LINKED_CONFIG:
            src, dst = main / name, wt / name
            if not src.exists():
                continue
            if dst.is_symlink():                          # ours, and possibly stale
                if self._points_at(dst, src):
                    continue
                try:
                    dst.unlink()
                except OSError as e:
                    store.log_event(self.db, kind="link_failed", error=f"{name}: {e}")
                    continue
                repaired.append(name)
            elif dst.exists():
                continue                                  # a real file: not ours to replace
            try:
                dst.symlink_to(src)
                linked.append(name)
            except OSError as e:
                store.log_event(self.db, kind="link_failed", error=f"{name}: {e}")
        if linked:
            self._exclude(main, LINKED_CONFIG)
            store.log_event(self.db, kind="link_config", linked=linked, worktree=str(wt))
        if repaired:
            store.log_event(self.db, kind="link_repaired", relinked=repaired,
                            worktree=str(wt), main=str(main))
        return linked

    @staticmethod
    def _points_at(link: Path, src: Path) -> bool:
        """Does this symlink already name `src`, however it spells it?

        `os.readlink` rather than `Path.resolve`: resolve() follows the target's own
        symlinks too, so a main checkout reached through one would compare unequal to
        itself and be "repaired" on every spawn. A relative link is resolved against the
        link's own directory, which is what the kernel does with it.
        """
        try:
            target = Path(os.readlink(link))
        except OSError:
            return False
        if not target.is_absolute():
            target = link.parent / target
        return os.path.normpath(target) == os.path.normpath(src)

    @staticmethod
    def _exclude(main: Path, names: Sequence[str]) -> None:
        """Keep the symlinks out of `git status`.

        `.git/info/exclude` is shared by every worktree and is not committed — the right
        home for local-only ignores.
        """
        f = store.repo_root(main) / "info" / "exclude"
        f.parent.mkdir(parents=True, exist_ok=True)
        have = f.read_text().splitlines() if f.exists() else []
        add = [n for n in names if n not in have]
        if add:
            with f.open("a") as fh:
                if have and have[-1].strip():
                    fh.write("\n")
                fh.write("# switchboard (local config, not committed)\n")
                fh.write("\n".join(add) + "\n")

    def init(self) -> Path:
        """Pin this repo. Writes no protocol file anywhere.

        The protocol is a system prompt (see PROTOCOL_LINE), so only agents we spawn ever
        see it — ordinary Claude sessions, in this repo or elsewhere, are unaffected.
        """
        try:
            store.write_config({"main_checkout": str(self.repo)}, self.repo)
            self._exclude(self.repo, LINKED_CONFIG)   # keep local config out of git status
        except RuntimeError:
            pass                                      # not a git repo
        return self.repo

    def start(self, *, name: Optional[str] = None, task: Optional[str] = None,
              model: Optional[str] = None, about: Optional[str] = None) -> str:
        """The one command worth remembering. Everything else, an agent does for you.

        Always a NEW orchestrator, in a new workspace of its own — a bare one, laid over
        the main checkout rather than a checkout of its own, because a top-level
        orchestrator does no writes (see `_top`). Everything it delegates lands in that
        workspace, so a line of work stays in one findable place.

        It used to mean "take me back", reusing or restoring the last orchestrator unless
        told otherwise. That intent is `sb restore <name>` now, and `sb start` is only ever
        the start of something — named or not.

        A NAME, then, is a place rather than a session. `--name general` joins the general
        orchestrator if one is running and hands it the task; if none is, it opens a fresh
        session standing under that name (see `_reopen_name`). So typing it every morning
        gives a new `general` each morning, and never a resumed one.

        `model` is a TIER name, exactly as `sb delegate --model` takes one, and it is the
        one thing about a top that was never selectable: `sb start` has had no say in what
        the dispatcher it makes runs on since it existed, so a top has always been whatever
        the `main` role's tier says. It is threaded rather than resolved here — `_top` is
        the only path that makes a top, so it is the only place that may decide anything
        about one — and it is recorded on the row like any other override, which is what
        lets `sb restore` bring the same top back on the same backend.

        Refused from inside a worktree — see `_refuse_outside_main_checkout`.
        """
        self._refuse_outside_main_checkout()
        if name:
            return self._top(name, task, model=model, about=about)
        return self._top(self._next_top_name(), task, model=model, about=about)

    def _reopen_name(self, name: str) -> None:
        """Retire the row standing under a top-level name so the name can be spawned into.

        The row is DELETED, exactly as the husk branch above deletes one, and for the same
        reason: `agents.name` is the primary key, so there is no way to put a second agent
        under a name while the first row is still there. What that costs is honest and
        worth saying — the ended session's id goes with the row, so `sb restore <name>` is
        no longer a route back to it once the name has been reopened. Coming back to that
        session is `sb restore` BEFORE typing `sb start --name` again, not after.

        Its unread mail is marked read first, and that is not tidiness. `unread_for` keys
        on the NAME alone, so mail written to the agent that has ended would otherwise be
        handed to the fresh session's first `sb inbox` — a new agent reading a dead one's
        instructions as its own. Marked read rather than deleted: the messages keep their
        bodies, their senders and their place in `sb log`, and it is only the claim on
        somebody's attention that ends with the session it was addressed to.
        """
        unread = store.unread_for(self.db, name)     # marks them read in the same call
        if unread:
            store.log_event(self.db, kind="mail_closed", agent=name, count=len(unread))
        self._release_name(name)
        store.log_event(self.db, kind="name_reopened", agent=name)

    def _release_name(self, name: str) -> None:
        """Drop the row standing under `name` so somebody else can take it — and take the
        codex home with it.

        The home is what `codex.is_codex_agent` reads to answer "which provider is this
        agent?", and it is deliberately outlived by `sb cleanup` so a closed codex agent
        stays restorable and readable. That contract is about an agent whose NAME still
        belongs to it. Here the name is being handed to somebody else, and the row —
        which is where the session id lives — is going with it, so `sb restore <name>` has
        already stopped being a route back to that agent. Leaving the directory would not
        preserve anything reachable; it would only make the NEXT agent under this name
        look like a codex one. `sb start --name general --model gpt-5.5`, then tomorrow
        `sb start --name general` on claude: the claude top would get the codex delivery
        proof, which can never confirm, so its first task is delivered three times, and
        `_capture_session_id` would take the codex fallback and record nothing.

        Delegate-composed names are untouched by this: `_compose_name` suffixes while a
        row exists, so a live agent's name is never released underneath it.
        """
        store.drop_agent(self.db, name)
        codex_mod.forget_home(name, self.repo)

    def _refuse_outside_main_checkout(self) -> None:
        """`sb start` belongs in the main checkout, and nowhere else.

        A top-level orchestrator's space is laid over the checkout `sb` was run in
        (`_top` passes `self.repo` as the cwd), and `self.repo` is THIS worktree. Typed
        inside somebody's worktree, `sb start` therefore quietly puts a new top — and,
        through the fork rule, everything it delegates that cannot fork — over an agent's
        working copy, on that agent's branch. Nothing about the command says so.

        The check is skipped, never guessed, when the main checkout cannot be established:
        a repo that `sb init` has not pinned and whose layout defeats the inference is a
        reason not to answer, not a reason to refuse. See DESIGN-TRUTH: "`sb start` run
        inside a worktree is refused too, naming the main checkout to run it from."
        """
        try:
            main = Path(store.main_checkout(self.repo)).resolve()
        except Exception:                       # noqa: BLE001 — not a repo, no config
            return
        if self.repo.resolve() == main:
            return
        raise ValueError(
            f"`sb start` starts a top-level dispatcher over the checkout it is run in, "
            f"and this is a worktree ({self.repo}) — starting one here would lay it over "
            f"somebody's working copy and their branch. Run it from the main checkout "
            f"instead: cd {main} && sb start. To get an agent working in THIS tree, "
            f"delegate to one from the lead that owns it."
        )

    def running_tops(self) -> list[str]:
        """Tops that could still be going, oldest first — whatever role they were spawned
        as, since the store answers this from the `is_top` stamp (`store.live_tops`).

        Two filters, and the second is why this is not just a query. `live_tops` drops
        the ones that ended; herdr drops the ones that ended without saying so, which
        nothing else can — a row only leaves `working` when the agent itself reports it,
        so a crash, an externally closed pane or a herdr restart leaves one claiming to
        work forever.

        Fails OPEN: an unreachable herdr proves nothing, so a row claiming to work is
        left claiming it. Same rule as `status.collect`. Nothing
        branches on this any more — `sb start` reads it only to tell the human which tops
        they already have, and naming a dead one there costs a line of text, while
        omitting a live one costs them the way back to it. That second cost is why the
        stamp and not the role decides: a rename of the top's role emptied this list
        while two tops were running, one of them waiting on an answer from him.
        """
        tops = [r["name"] for r in store.live_tops(self.db)]
        known = self._agent_states()
        return tops if known is None else [n for n in tops if n in known]

    def _top(self, name: str, task: Optional[str], *, model: Optional[str] = None,
             about: Optional[str] = None) -> str:
        """Each top-level orchestrator gets its OWN herdr workspace.

        Not a worktree, and not the repo's main workspace: a top-level orchestrator does
        no writes, so it needs somewhere to live, not a checkout. Its own workspace is
        what makes several of them navigable — switching workspaces is one keystroke,
        while hunting the right tab among everyone else's is not.
        """
        held = self._name_held_by(name)
        if held == "worktree":
            # One namespace, one kind of workspace per name. Silently sharing it is how a
            # bare space and a worktree space come to be one row describing two places in
            # two directories — the exact confusion `agents.branch` exists to end.
            raise ValueError(
                f"the name {name!r} already belongs to a workspace with a checkout of its "
                f"own, and a dispatcher's space has none — one name is one "
                f"workspace. Work in that one with `sb delegate --workspace {name}`, or "
                f"start this dispatcher under another name."
            )
        # A bare space is closeable too, and `sb start --name X` is a door into one:
        # without this the refusal would guard the spawn paths and leave a top-level
        # orchestrator free to reopen the name a teardown is mid-way through.
        self._refuse_retiring(name)
        self._record_workspace(name, None)

        a = store.get_agent(self.db, name)
        if a is not None:
            if not a["pane_id"] and not a["session_id"]:
                # A row with no pane AND no session is a husk; replace it rather than
                # orphan it. The rule is `session id → restore; pane, no session →
                # join; neither → husk` — this used to claim that rule and test only the
                # session id, which made "pane, no session" a husk too.
                #
                # That shape is not exotic, it is every agent's first turn. herdr's
                # `agent list` carries no session id at all (`herdr.py:104`), so the only
                # writer of the column is `_claim_session`, which needs the agent itself
                # to have run an `sb` command. Until it does, an ordinary `sb start`
                # DELETED its row: the session id went with it, so `restore` had nothing
                # to restore, and `whoami` resolved the still-running agent to HUMAN.
                store.drop_agent(self.db, name)
                return self._top(name, task, model=model, about=about)
            if a["session_id"] and not self._alive_or_unknown(name):
                # The name is free again. A top-level name is a PLACE a human comes back
                # to — `general`, `triage` — and the session that last stood there has
                # ended, so typing it opens a NEW session there rather than resuming the
                # old one. This used to `restore`, which made `sb start --name general`
                # the spelling of "take me back" and left no spelling at all for "give me
                # a fresh general". Those two intents now have one each: this, and `sb
                # restore <name>` for the way back.
                #
                # It reads as dead only when herdr says so. `_alive_or_unknown` fails
                # OPEN, and that direction matters MORE here than it did under restore: a
                # wrong "dead" no longer costs a second pane on the same session, it costs
                # the row itself, and nothing brings that back.
                self._reopen_name(name)
                return self._top(name, task, model=model, about=about)
            elif task:
                # Alive, or a pane we cannot see an agent in yet — a claim somebody made
                # moments ago and is still spawning into. Either way the name is somebody
                # else's; hand it the work rather than spawn a rival.
                self.tell([name], task, me=HUMAN)
            store.log_event(self.db, kind="start", agent=name, created=False)
            self._open_board(name, a["pane_id"])
            self._focus(name)
            return name

        # The tier this top will run on, resolved before its workspace is created — the
        # pane's environment depends on the provider (`_spawn_env`) and a pane's
        # environment is fixed when its shell is launched.
        spec = roles_mod.get(self.roles, MAIN, self.repo).spec(model)

        pane, wsid = None, ""
        try:
            # A top's pane is created HERE rather than by `delegate`'s `_tab_for`, so this
            # is where its environment has to be set — same rule, same reason (see
            # `_spawn_env`): herdr fixes a pane's environment when the pane's shell is
            # launched, and `agent start` cannot add to it afterwards.
            r = self.h.create_workspace(name, cwd=str(self.repo),
                                        env=self._spawn_env(name, spec))
            wsid = ((r.get("workspace") or {}).get("workspace_id")
                    or r.get("workspace_id") or "")
            pane = ((r.get("root_pane") or {}).get("pane_id")
                    or (r.get("pane") or {}).get("pane_id"))
        except HerdrError as e:
            # Fall through to a tab in the current workspace rather than not starting.
            store.log_event(self.db, kind="workspace_create_failed", agent=name,
                            error=str(e))

        first, awaiting = self._first_task("spawn.start_task", task)
        # `is_top=True` is stamped HERE and nowhere else. This is the only path that makes
        # a top orchestrator, so it is the only place that may say so — `delegate` itself
        # never sets it, which is what keeps "only `sb start` creates a top" a fact of the
        # code rather than a convention. Everything downstream (the fork rule, the tree
        # boundary) reads the stamp, so a second writer would be a second definition.
        self.delegate(first, role=MAIN, name=name, model=model, about=about,
                      me=HUMAN, pane=pane,
                      workspace=name, workspace_id=wsid, cwd=str(self.repo),
                      awaiting_task=awaiting, is_top=True)
        store.log_event(self.db, kind="start", agent=name, created=True, workspace=wsid)
        # `delegate` has opened it already; this is the second, idempotent ask that
        # covers a spawn whose split failed there. Read the pane back: when
        # create_workspace failed, `pane` here is None and `delegate` fell back to
        # a tab, whose pane only the row knows.
        row = store.get_agent(self.db, name)
        self._open_board(name, row["pane_id"] if row else pane)
        self._focus(name)
        return name

    def _here(self) -> Optional[str]:
        """The branch this checkout is on — the natural name for a workspace laid over it.

        None on a detached HEAD, where there is no name to infer and the caller must say
        which workspace they mean.
        """
        out = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=str(self.repo), capture_output=True, text=True,
        )
        branch = (out.stdout or "").strip()
        return branch if out.returncode == 0 and branch and branch != "HEAD" else None

    def _next_top_name(self) -> str:
        """The next free top-level name.

        Free means *never used*, not merely not-running — asked of the store, which keeps
        every root ever created, and never of what is live. Reusing a finished
        orchestrator's name would file two unrelated agents, with two unrelated
        histories, under one name.

        And "used" is a question about WORKSPACES, not only about agent rows. This used to
        ask `get_agent` alone, which is blind to the other minter of names: `sb workspace
        new main-3` installs an agent called `main-3-lead`, not `main-3`, so nothing here
        saw the name was taken and the two mints handed one name to two workspaces in two
        different directories. Both tables are asked now.
        """
        if self._name_free(MAIN_NAME):
            return MAIN_NAME
        n = 2
        while not self._name_free(f"{MAIN_NAME}-{n}"):
            n += 1
        return f"{MAIN_NAME}-{n}"

    def _name_free(self, name: str) -> bool:
        """Has this name ever been used — by an agent, or by a workspace of either kind?"""
        return (store.get_agent(self.db, name) is None
                and self._name_held_by(name) is None)

    def _name_held_by(self, name: str) -> Optional[str]:
        """Which kind of workspace already holds this name: `bare`, `worktree`, or None.

        The name is the identity of a workspace, and it is only unique because this asks:
        two places mint into one namespace — the auto-minter behind a bare `sb start`, and
        the fork a top's `sb delegate` makes — and neither used to consult the other.
        A name is one kind of workspace or the other and never both.

        The record first, and the agent rows only for a workspace that predates or escaped
        it. A RETIRED name holds nothing: retirement is a record of end-of-life, not a
        tombstone on the name, and typing it again reopens it.
        """
        row = store.get_workspace(self.db, name)
        if row is not None:
            if row["retired_at"]:
                return None
            return "bare" if row["checkout"] is None else "worktree"
        if store.known_workspace(self.db, name):
            return "bare" if store.workspace_branch(self.db, name) is None else "worktree"
        return None

    def _record_workspace(self, name: str, path: Optional[str], *,
                          branch: Optional[str] = None,
                          base_ref: Optional[str] = None,
                          created_by: Optional[str] = None) -> None:
        """Write down what this workspace IS — on every attach, not just the first.

        A record of where the checkout *is* rather than of where it once was, which is the
        whole reason an attach re-writes it: a row left pointing at a directory that has
        moved (or one that a teardown deleted) makes every later question about the
        workspace start from an answer the code already knows is wrong.

        NULL is a value, not a gap: it says this workspace has no checkout of its own,
        which is what bare means. It is never written over a live worktree workspace's
        path, and reopening a retired name is what typing it again means.

        The workspace's own facts (§2.2) ride the same call because this is the one place
        that has them: `branch` and `base_ref` come off the attach that just resolved or
        forked the worktree, and `created_by` off the spawn that asked for it. Omitting
        them leaves what is recorded (`store.record_workspace`), so the early-return above
        is the only path that writes nothing at all — and it is the path where nothing is
        new.
        """
        row = store.get_workspace(self.db, name)
        if path is None and row is not None and row["checkout"] and not row["retired_at"]:
            return
        if row is not None and row["retired_at"]:
            store.reopen_workspace(self.db, name, path, branch=branch, base_ref=base_ref,
                                   created_by=created_by)
            store.log_event(self.db, kind="workspace_reopen", workspace=name)
        else:
            store.record_workspace(self.db, name, path, branch=branch, base_ref=base_ref,
                                   created_by=created_by)

    def _open_board(self, name: str, pane: Optional[str], *,
                    cwd: Optional[str] = None) -> None:
        """Open the board beside this agent, unless one is up already.

        Every agent, not only an orchestrator: `delegate` calls this, and every spawn
        goes through `delegate`. Called a second time by `_top`, which is safe by
        design — the recorded pane makes it a no-op when the board is already up, and the
        retry is what covers the paths that never reach `delegate` (a restore) or whose
        split failed inside it.

        The pane id is remembered so re-running `sb start` returns you to a
        workspace with one board rather than stacking a new one every time. If we
        cannot ask herdr what is open we do nothing: a missing board is a minor
        annoyance, two boards is a mess someone has to close by hand. It is also what
        `_close_board` closes when the agent is closed — a pane opened here is a pane
        this file has to take away again.

        `cwd` is where the board's shell lands: the main checkout for `sb start`, and the
        workspace's own checkout for a workspace lead or a forked child. A board that
        reads the wrong checkout's `.switchboard` is worse than no board, because it
        looks right.

        The width is not this method's business and there is no flag for it: every board
        pane is `board.BOARD_SHARE` wide, the width `sb start` gives its own. There used
        to be a `top=` parameter here choosing between two constants, and the result was
        one view that came out two sizes depending on which verb had opened it. One
        number, in `board.py`, read by the one call below.

        Never raises. A spawn must not fail because a view would not open.
        """
        if not pane:
            return
        from . import board as board_mod

        key = f"board_pane:{name}"
        try:
            row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            if row and row["value"] in self.h.pane_ids():
                return
        except Exception:
            # Deliberately everything: herdr errors, a missing `meta` table, a locked
            # store. None of them is a reason for `sb start` to fail, and all of them
            # mean the same thing here — we cannot prove a board is absent, so we do
            # not open one.
            return

        try:
            new = board_mod.open_beside(self.h, pane, cwd=cwd or str(self.repo))
        except Exception as e:
            # This method promises `sb start` cannot fail because of the board, and
            # a promise enforced only for the errors we predicted is not one. An
            # adapter without `split_pane` raises AttributeError straight through
            # `open_beside`'s own handlers, which is exactly how this was found.
            store.log_event(self.db, kind="board_open_failed", agent=name, error=str(e))
            return
        if new:
            self.db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
                            (key, new))
            self.db.commit()
            store.log_event(self.db, kind="board_open", agent=name, pane=new)
        else:
            # `open_beside` answers a herdr refusal with None so the spawn survives it.
            # Surviving quietly is a different thing: now that every agent asks for a
            # split, a terminal that starts refusing them is a fact somebody has to be
            # able to find, so it goes in the log rather than nowhere.
            store.log_event(self.db, kind="board_open_failed", agent=name,
                            error="herdr would not split the pane")

    def _close_board(self, name: str, force: bool = False) -> bool:
        """Close the board pane opened beside `name`, and forget it.

        Returns True when there is nothing left to do for this board — closed, already
        gone, or proven not ours — and False when the close was DEFERRED: herdr could not
        say, so the `board_pane:` row is kept and a later sweep should call this again.
        Returning False is not an error; it is the board asking to be retried. The retry
        is `cleanup`'s already-closed branch, which calls this for every ended row and
        finds nothing to do the moment the row is gone; a deferred board is therefore
        retried without the agent row being held open, which is the point. Callers with
        no next sweep to retry into may ignore the return — see `_stop_panes`.

        `force` is `cleanup --force`, and it turns every defer back into the old
        behaviour: drop the row, report True, let the caller finish. That loses the pane
        the same way this method used to, and deliberately — the row it would keep is only
        ever read by a sweep that will never come, because `--force` is documented to end
        the agent `done` whatever herdr did. A board nobody can close must not be able to
        wedge the one command that exists for things that cannot be closed.

        The other half of `_open_board`, and it has to exist for the same reason that
        one records the pane at all: the board is a pane switchboard opened, so it is a
        pane switchboard has to take away. Now that EVERY agent opens with one, a close
        that took only the agent's own pane left an empty tab behind once per agent, and
        a session slowly filled with them.

        Only ever the pane recorded under this agent's own name, and never one another
        live agent is reading: two rows pointing at one pane is not a shape anything
        creates today, but a pane id outliving the pane that had it is, and closing a
        board somebody is still using is not undoable by the person watching it vanish.

        Two guards, and they answer different questions. `_board_is_only_for` asks the
        STORE whether another live agent's board is recorded on the same pane.
        `_close_target` asks HERDR whether anybody is in that pane now — the recycle
        hazard `cleanup` was fixed for, which the store cannot see at all: a board pane id
        is handed straight back out when the pane closes, herdr is machine-global, and the
        agent that inherits it can be a stranger from another clone. A board carries no
        `terminal_id` of its own — nothing records one, and herdr lists agents rather than
        panes — so this is `_close_target`'s no-identity case, which allows only a pane
        herdr says is empty. That catches a board id recycled onto an AGENT's pane, which
        is what herdr can be asked about; a board id recycled onto another board is
        invisible to it, and left unproven rather than claimed.

        Whether a failure drops the meta row turns on what the failure PROVED, and that
        asymmetry is the whole point. A refusal that names somebody else in the pane, or a
        `pane_not_found`, is proof the pane is not ours to close: the row goes, because
        keeping it would have the next `_open_board` — or a `restore` under this same name
        — believe a stranger's pane is our board. A failure that proves nothing — herdr
        unreachable, a close that timed out, any other error — says only that we could not
        find out, and dropping the row there is how a board pane got orphaned for good:
        the row was the only thing pointing at it. So that case KEEPS the row and reports
        the defer, and the pane is closed by whichever sweep next reaches herdr.

        Tolerates a board that is already gone — closed by hand, crashed, never opened —
        because all three are ordinary, and all three are proof enough: the meta row is a
        record of a pane we no longer own, and leaving it would make the next
        `_open_board` for this name believe a board is up.

        Never raises. A close that half-happened is worse than a board left behind — but
        a board left behind with nothing pointing at it is worse than either, which is
        what the deferred return is for.
        """
        key = f"board_pane:{name}"
        try:
            row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        except Exception:
            return True
        pane = row["value"] if row else None
        if not pane:
            return True
        if not self._board_is_only_for(name, pane):
            self._forget_board(key)
            return True
        target, wrong = self._close_target({"pane_id": pane, "terminal_id": None})
        if wrong is not None:
            store.log_event(self.db, kind="board_close_refused", agent=name,
                            pane=pane, error=wrong)
            if wrong == NO_HERDR_ANSWER and not force:
                # Not a refusal about this pane at all — herdr was unreachable, so it
                # told us nothing about who is in it. Keep the row and ask to be retried.
                return False
            self._forget_board(key)
            return True
        try:
            self.h.close_pane(target)
        except HerdrError as e:
            if e.code == "pane_not_found":
                # The pane is already gone. That is this close having happened, not
                # having failed — the reading the agent-pane path gives it too.
                store.log_event(self.db, kind="board_close_gone", agent=name, pane=pane)
            else:
                store.log_event(self.db, kind="board_close_failed", agent=name,
                                pane=pane, error=str(e))
                if not force:
                    return False
        except Exception as e:
            # Anything else — a timeout, an adapter blowing up — says only that we could
            # not find out whether the pane is still there. Keep the row; retry later.
            store.log_event(self.db, kind="board_close_failed", agent=name,
                            pane=pane, error=str(e))
            if not force:
                return False
        else:
            store.log_event(self.db, kind="board_close", agent=name, pane=pane)
        self._forget_board(key)
        return True

    def _board_is_only_for(self, name: str, pane: str) -> bool:
        """Is `pane` this agent's board alone, or is a still-live agent also on it?"""
        try:
            rows = self.db.execute(
                "SELECT key FROM meta WHERE key LIKE 'board_pane:%' AND value=?",
                (pane,)).fetchall()
        except Exception:
            return False        # cannot prove it is ours; leaving a pane is the safe way
        others = [r["key"].split(":", 1)[1] for r in rows
                  if r["key"] != f"board_pane:{name}"]
        return not any(self._is_live(o) for o in others)

    def _is_live(self, name: str) -> bool:
        a = store.get_agent(self.db, name)
        return bool(a and a["state"] in store.LIVE_STATES and not a["ended_at"])

    def _forget_board(self, key: str) -> None:
        try:
            self.db.execute("DELETE FROM meta WHERE key=?", (key,))
            self.db.commit()
        except Exception:
            pass

    def _focus(self, name: str) -> None:
        """`sb start` focuses what it started. Nothing else focuses, and nothing can ask
        for it (DESIGN-TRUTH.md's "Focus as a flag.")."""
        try:
            self.h.focus(name)
        except HerdrError as e:
            store.log_event(self.db, kind="focus_failed", agent=name, error=str(e))

    # -- workspaces ------------------------------------------------------

    def join_workspace(self, name: str) -> dict:
        """Where a child has to be placed to JOIN the existing workspace `name`.

        What `sb delegate --workspace <name>` resolves: the answer is the placement
        keywords `delegate` already takes, so the CLI is `delegate(..., **join)` and no
        second spawn path exists to drift from the first.

        Shared by name — one name is one branch, one worktree, one herdr workspace,
        however many agents work in it. The one difference from a fork is that this never
        CREATES. `--workspace` is what somebody types *because* a fork was refused (the
        branch is already checked out); quietly forking them another one is the single
        outcome they did not ask for. So a name nobody has opened is an error naming the
        one path that opens one, not a new worktree.
        """
        self._refuse_retiring(name)
        if store.known_workspace(self.db, name) \
                and store.workspace_branch(self.db, name) is None:
            # A bare space — a top-level orchestrator's, laid over the main checkout.
            # It has no checkout of its own to share, and asking herdr to open one by
            # this name would fork the branch that `create=False` exists to prevent.
            raise ValueError(
                f"workspace {name!r} is a bare space with no checkout of its own, so "
                f"there is no worktree to join — leave --workspace off to work where "
                f"you are"
            )
        try:
            ws = self._attach_workspace(name, create=False)
        except HerdrError as e:
            raise ValueError(
                f"no workspace called {name!r} to join: --workspace joins one that "
                f"already exists and never forks — a workspace is opened by a "
                f"dispatcher or lead delegating into a fork of that name. Leave --workspace "
                f"off to work where you are ({e.message})"
            ) from e
        store.log_event(self.db, kind="workspace_join", workspace=name,
                        workspace_id=ws["workspace_id"])
        return {"workspace": ws["workspace"], "branch": ws.get("branch"),
                "workspace_id": ws["workspace_id"], "cwd": ws["path"] or None}

    # -- the workspaces themselves, as things rather than as groups of agent rows ------

    def workspace_list(self) -> dict:
        """Every workspace this repo has, from the UNION of three sources.

        `git worktree list`, the `workspaces` table, and the distinct workspace names in
        `agents`. None of the three is a superset of the others, and a listing built on any
        one of them is a listing that lies:

          - only git knows a checkout no agent was ever recorded in — one is on disk right
            now with zero rows, and reporting exactly that orphan is much of the point;
          - only the table knows a workspace with no checkout and no rows, which is every
            retired one;
          - only `agents` knows a workspace that predates or escaped the table.

        And bare workspaces are why "start from git and join the table" is not enough:
        `git worktree list` shows the primary checkout once, so four orchestrators over it
        cannot appear as four things from that side at all.

        Read-only, and deliberately so: it runs the two signals a teardown will later be
        built on — whether anything is live under the checkout, and what ignored content
        would go with it — where being wrong costs a wrong line of text rather than
        somebody's `.env`. Until that command exists this is also what the person pruning
        by hand should be told.
        """
        names: dict[str, set] = {}
        for r in self.db.execute(
            "SELECT DISTINCT workspace FROM agents WHERE workspace IS NOT NULL"
        ).fetchall():
            names.setdefault(r["workspace"], set()).add("agents")
        for row in store.all_workspaces(self.db):
            names.setdefault(row["name"], set()).add("table")
        worktrees = self._worktrees()
        for wt in worktrees:
            # A worktree's workspace name IS its branch name (`_attach_workspace`), so that
            # is what an orphan checkout is filed under; a detached one has only its
            # directory to be known by.
            names.setdefault(wt["branch"] or Path(wt["path"]).name, set()).add("git")

        by_path = {wt["path"]: wt for wt in worktrees}
        merged, existing = self._branch_facts()
        # One scan for the whole listing rather than one per workspace: the answer is a
        # snapshot of the machine, and asking twenty times would be twenty snapshots.
        seen = live.scan()

        out = []
        for name in sorted(names):
            out.append(self._listed_workspace(
                name, sorted(names[name]), by_path, merged, existing, seen))
        return {"workspaces": out, "gap": store.workspace_fill_gap(self.db)}

    def _listed_workspace(self, name, sources, by_path, merged, existing, seen) -> dict:
        """One workspace's row in the listing: where it is, what state it is in, what is in
        the way of it ever going away."""
        row = store.get_workspace(self.db, name)
        checkout = row["checkout"] if row is not None else None
        if row is None:
            # Not in the table: an agent row's own answer, or — for a checkout nobody was
            # ever recorded in — git's. `_recorded_path` answers None for a bare space,
            # which is the same fact the table's NULL states.
            checkout = self._recorded_path(name) or next(
                (p for p, wt in by_path.items()
                 if (wt["branch"] or Path(p).name) == name), None)
        retired = bool(row is not None and row["retired_at"])
        bare = checkout is None and not retired and (
            row is not None or store.known_workspace(self.db, name))

        if retired:
            verdict = "retired"
        elif bare:
            verdict = "bare"                       # no checkout of its own; nothing to lose
        else:
            verdict = store.checkout_verdict(checkout, cwd=self.repo)

        facts = {
            "name": name, "sources": sources, "checkout": checkout, "verdict": verdict,
            "retired_at": row["retired_at"] if row is not None else None,
            "retiring": row["retiring"] if row is not None else None,
            "retiring_at": row["retiring_at"] if row is not None else None,
            "rows": self._row_counts(name),
            # The branch a safe delete would have to get past. `git branch -d` refuses an
            # unmerged one on its own and that refusal is permanent by design, so it is
            # worth seeing before anyone plans a cleanup around it. A bare workspace has no
            # branch of its own — it is laid over somebody else's checkout — so a branch
            # that happens to share its name is not something it left behind.
            "branch": name if name in existing and not bare else None,
            "unmerged": name in existing and not bare and name not in merged,
            "prunable": bool(checkout and (by_path.get(checkout) or {}).get("prunable")),
            "ignored": None, "live": [], "live_verdict": "skipped",
        }
        if verdict == store.CHECKOUT_OK:
            facts["ignored"] = self._ignored_weight(checkout)
            found = None if seen is None else [
                p for p in seen if live.is_under(p.cwd, checkout)]
            # Unknown is not empty, here as everywhere: a scan that could not be made is
            # not the answer "nobody is in there", and this readout is where that
            # distinction gets exercised before a destructive command depends on it.
            facts["live_verdict"] = ("unknown" if found is None
                                     else "live" if found else "clear")
            facts["live"] = [p._asdict() for p in (found or [])]
        return facts

    def _row_counts(self, name: str) -> dict:
        """How many agent rows this workspace has, and how many of them are not finished."""
        r = self.db.execute(
            f"SELECT COUNT(*) AS n, SUM(state NOT IN {FINISHED}) AS busy "
            "FROM agents WHERE workspace=?", (name,)
        ).fetchone()
        return {"total": r["n"], "unfinished": r["busy"] or 0}

    def _worktrees(self) -> list[dict]:
        """What git says is checked out where. Empty when git will not answer.

        `prunable` is git's own word for a registration whose directory is no longer there
        — the state the already-gone path exists for.
        """
        found: list[dict] = []
        for line in (self._git("worktree", "list", "--porcelain") or "").splitlines():
            if line.startswith("worktree "):
                found.append({"path": line[len("worktree "):], "branch": None,
                              "prunable": False})
            elif not found:
                continue
            elif line.startswith("branch refs/heads/"):
                found[-1]["branch"] = line[len("branch refs/heads/"):]
            elif line.startswith("prunable"):
                found[-1]["prunable"] = True
        return found

    def _branch_facts(self) -> tuple[set, set]:
        """(branches already merged into the base, every local branch).

        The first is what `git branch -d` will agree to delete; the difference between the
        two is what stays forever unless somebody decides otherwise by hand.
        """
        # The remote-tracking base when we have it, the local branch of the same name when
        # we do not — a repo with no `origin` has exactly one `main`, and it is that one.
        base = BASE_BRANCH if self._git("rev-parse", "--verify", "--quiet",
                                        f"{BASE_BRANCH}^{{commit}}", check=True) \
            else BASE_BRANCH.partition("/")[2] or BASE_BRANCH

        def names(*args: str) -> set:
            out = self._git("branch", "--format=%(refname:short)", *args) or ""
            return {ln.strip() for ln in out.splitlines() if ln.strip()}

        return names("--merged", base), names()

    def _ignored_weight(self, path: str) -> dict:
        """What is in this checkout that git does not track and would go with it.

        Plain `git status --porcelain` is the wrong question: it does not list ignored
        files, and a worktree removal deletes them anyway — so a real `.env`, a
        `.claude/settings.local.json`, a local override made in a worktree precisely
        because it was never meant to be committed, are all invisible to the obvious check
        and all destroyed.

        Switchboard's own furniture is told apart from the human's rather than shown
        beside it, and it can be because switchboard planted it: the `LINKED_CONFIG`
        symlinks are ours, unlinking one leaves the target standing in the main checkout,
        and a prompt that lists them every time is a prompt people learn to dismiss.
        """
        try:
            out = subprocess.run(
                ["git", "status", "--porcelain", "--ignored"],
                cwd=path, capture_output=True, text=True, timeout=SUBPROCESS_TIMEOUT,
            )
        except (OSError, subprocess.SubprocessError):
            out = None                             # the directory went while we looked
        if out is None or out.returncode != 0:
            # Unknown, and said so rather than counted as nothing: this is one of the two
            # facts a person deciding whether to delete a checkout is deciding on.
            return {"dirty": None, "mine": 0, "unknown": None, "sample": []}
        dirty, mine, unknown = 0, 0, []
        for line in out.stdout.splitlines():
            code, _, entry = line.partition(" ")
            entry = entry.strip().strip('"')
            if code != "!!":
                dirty += 1                         # tracked-dirty or untracked: git sees it
            elif entry.rstrip("/") in LINKED_CONFIG and Path(path, entry).is_symlink():
                mine += 1
            else:
                unknown.append(entry)
        return {"dirty": dirty, "mine": mine, "unknown": len(unknown),
                "sample": unknown[:3]}

    def workspace_close(self, name: str, *, me: Optional[str] = None,
                        resume: bool = False, confirm: bool = False) -> dict:
        """End a workspace's life, and destroy its checkout when it has one.

        The design goal is not "delete the workspace once the records say it is empty" but
        "make sure a person has seen everything that is about to stop existing", and how
        much guarding that takes depends entirely on how much there is to lose. Three
        routes, chosen by what the recorded path resolves to rather than by a flag:

        - **bare** (`_close_bare`) — no checkout of its own, so nothing to destroy;
        - **already gone** (`_close_gone`) — the checkout is not there any more, so nothing
          there can be lost;
        - **a checkout that is still there** (`_close_checkout`) — the destructive one,
          and the only one that carries the gate, the inventory and the ordering.

        The first two are separate paths rather than the third with steps skipped, and
        that is not tidiness — see each of them for the bug the shared version had.

        A name with no row but a checkout git knows about is recorded first
        (`_adopt_orphan`) and then takes whichever of the three routes its path earns.

        An unresolvable path is a refusal and never a fallback: there is no `or self.repo`
        anywhere in this command, because that fallback aims a removal at the human's own
        clone whenever a path is unrecorded.
        """
        me = me or self.whoami()
        gap = store.workspace_fill_gap(self.db)
        if gap:
            raise ValueError(f"cannot close {name!r}: {gap}")
        row = store.get_workspace(self.db, name)
        if row is None:
            row = self._adopt_orphan(name)
        if row is None:
            raise ValueError(
                f"no workspace called {name!r} is recorded, so there is nothing here to "
                f"close — `sb workspace list` shows every one this repo knows about"
            )
        if row["retired_at"] and not row["checkout"]:
            return self._closed(name, None, already=True, kind="retired",
                                worktree="gone")
        if row["retiring"]:
            self._take_over(name, row, me=me, resume=resume)

        checkout = row["checkout"]
        if checkout is None:
            return self._forget_codex_homes(name, self._close_bare(name, me=me))
        verdict = store.checkout_verdict(checkout, cwd=self.repo)
        if verdict == store.CHECKOUT_ABSENT:
            return self._forget_codex_homes(name, self._close_gone(name, checkout, me=me))
        if verdict != store.CHECKOUT_OK:
            raise ValueError(
                f"cannot tell what {name!r}'s recorded checkout is: {checkout} is not a "
                f"worktree of this repo. Unknown is not empty, so nothing is deregistered "
                f"and nothing is deleted."
            )
        return self._forget_codex_homes(
            name, self._close_checkout(name, checkout, me=me, confirm=confirm))

    def _forget_codex_homes(self, workspace: str, result: dict) -> dict:
        """Take the private homes of this workspace's codex agents away with it.

        The place that means "these agents are gone for good", which is the thing
        `sb cleanup` deliberately does not mean — see `codex.forget_home`. (`_release_name`
        is the only other caller, and it says the same thing about one name at a time.) A home holds the
        agent's rollouts and its `AGENTS.md`, so removing it costs the transcript and the
        restore, and that is exactly what closing a workspace already costs: the checkout
        itself is being deleted.

        After the route, never before: a close that was refused must leave everything
        where it was, and a refusal raises rather than returns. Best-effort per agent, for
        `forget_home`'s reason — a teardown that half-happened is worse than a leftover
        directory, and the directory is visible where a half-torn-down agent is not.
        """
        for r in self.db.execute("SELECT name FROM agents WHERE workspace=?",
                                 (workspace,)).fetchall():
            codex_mod.forget_home(r["name"], self.repo)
        return result

    def _adopt_orphan(self, name: str):
        """Record a checkout only git knows about, so it can be closed like any other.

        The `workspaces` table is backfilled from `agents` alone, so a registered checkout
        that never had an agent row in it never gets a row — and that is precisely the
        case `sb workspace list`'s three-source union was built to surface. Listed and
        unclosable is half a feature: the orphan and the already-gone are the cheapest
        real wins in this whole change, and they are cheap because there is nothing in
        them to lose.

        Nothing is trusted that was not checked. Recording the path only gets the name as
        far as the front door; the route is still chosen by re-validating that path, and
        the gate, the inventory and the confirmation all run exactly as they would for a
        workspace that had a row all along — including the primary-checkout refusal, which
        is how `sb workspace close main` typed in the clone still gets nowhere.

        Matched by the same rule the listing files it under: a worktree's workspace name IS
        its branch name, and a detached one has only its directory to be known by.
        """
        found = next((wt for wt in self._worktrees()
                      if (wt["branch"] or Path(wt["path"]).name) == name), None)
        if found is None:
            return None
        store.record_workspace(self.db, name, found["path"])
        store.log_event(self.db, kind="workspace_adopted", workspace=name,
                        checkout=found["path"])
        return store.get_workspace(self.db, name)

    # -- the three routes -------------------------------------------------------------

    def _close_bare(self, name: str, *, me: str) -> dict:
        """Retire a workspace with no checkout of its own: its own rows, its own panes.

        A separate path, and sharing the general one's gate was a real bug rather than an
        untidiness. That gate is scoped to a checkout path, and a bare workspace's path is
        the primary clone — where the human sits, where every other bare orchestrator
        sits, and where the agent running the command usually sits. Shared, it would
        refuse `main-2` because `main-3` is live in a directory nobody is deleting, and
        refuse forever: there is essentially always another orchestrator, namely the one
        that typed the command. A guard protecting a directory from deletion, applied to
        an operation that deletes nothing, refuses the only operation available.

        So the gate here is the one the first draft had, scoped to the case it was right
        for: this workspace's own agent rows, finished. Nothing else. No path gate, no
        live observation, no ignored-content inventory, no confirmation, and no git at
        all — run in the primary checkout that inventory would print the human's own
        `.claude/` as material about to be destroyed, for an operation that could not
        destroy it if it tried.

        Retiring is the entire operation, and it is still worth having: "this orchestrator
        is finished" is a fact worth recording whether or not a directory goes with it.

        It is also the LAST step, after the cascade below it, for the same reason `_finish`
        retires last on the destructive route: the retired stamp is what makes this command
        a no-op ever after (`workspace_close`'s `already` return), so anything stamped
        before the work is finished is work that can never be retried. `_close_empty_spaces`
        swallows a gate's `ValueError` and nothing else, so a Ctrl-C or a locked database
        mid-cascade leaves the loop — and with the stamp written first that left the
        remaining child spaces orphaned permanently, by the one command that was supposed
        to take them. Retired last, the same failure leaves the whole close retryable and
        the mark released, and a second run picks up the spaces the first did not reach.
        """
        busy = [r["name"] for r in self._unfinished_in(name, exclude=me)]
        if busy:
            raise ValueError(
                f"cannot close {name!r}: {_names(busy)} still working in it — close "
                f"{'it' if len(busy) == 1 else 'them'} first (`sb cleanup <name>`)"
            )
        self._claim(name, me)
        try:
            closed = self._stop_panes(name, me=me)
            spaces = self._cascade(name, me=me)
            # The cascade's panes are this command's panes: it closed them.
            closed = list(closed) + spaces.panes
        except BaseException:
            store.release_retiring(self.db, name, me)
            raise
        store.retire_workspace(self.db, name)
        store.log_event(self.db, kind="workspace_retired", workspace=name, bare=True,
                        closed=",".join(closed) or None)
        return self._closed(name, None, kind="bare", worktree="none", closed=closed,
                            spaces=spaces.spaces, spaces_refused=spaces.spaces_refused)

    def _cascade(self, name: str, *, me: str) -> "CleanupResult":
        """Close the spaces this bare workspace's subtree forked. What it will not close:
        a space whose own subtree is still working.

        The live-descendants gate is the one `cleanup` has and this level would otherwise
        lack, and lacking it was a hole rather than a simplification. Every gate below
        here is scoped to the space itself — rows filed under it (`_filed_gate`), a cwd
        or a process inside its checkout (`_records_gate`, `_gate`) — and a live
        GRANDCHILD is in none of those: it sits in its own forked space, under its own
        name. So a finished lead's checkout read as empty and was deleted while its
        subtree was still going.

        Nothing was destroyed that git could see — the inventory gate ran, and `-d` leaves
        an unmerged branch standing — but the space a live agent's parent worked in is not
        this command's to take: `sb restore` has only the recorded checkout to come back
        to, so a human bringing that parent back to answer the child it is still waiting on
        finds nothing there. `cleanup` refuses this shape (`live_descendants`, and the
        invariant in it), and the whole claim of this cascade is that it refuses whatever
        cleanup refuses.

        Held, not skipped: it goes in `spaces_refused` with the gate's own shape of
        reason, so the person who typed the command reads which space stayed and why,
        exactly as they do for a dirty one.
        """
        spaces = CleanupResult()
        candidates = []
        for d in self._forked_under(name):
            if kids := self.live_descendants(d["name"]):
                spaces.spaces_refused.append(
                    (d["workspace"], f"{_names(kids)} still working underneath "
                                     f"{d['name']}, whose space this is"))
            else:
                candidates.append(d)
        self._close_empty_spaces(candidates, spaces, me=me, dry_run=False, named=True)
        return spaces

    def _forked_under(self, name: str) -> list:
        """The rows of this bare workspace's own subtree that FORKED a space of their own.

        A bare workspace is what a top orchestrator gets, and a top is the only thing that
        MINTS spaces: every direct child it delegates to is forked into a worktree
        workspace of its own, named for the child (`_fork_for`). So a dispatcher's subtree
        is never one workspace — it is this bare one plus one per direct child, and rows
        in those carry a different `workspace` value entirely. `_close_bare`'s own gate is
        `WHERE workspace=?` and is deliberately so (see it for the bug sharing the general
        gate was), which is exactly why those forked spaces are structurally invisible to
        it and were left registered forever, to be found much later by a DB-wide
        `sb cleanup` — usually too dirty by then to auto-delete.

        This is the second scope, and it is keyed on PARENTAGE rather than on a workspace
        name, because parentage is the only thing that relates a dispatcher to the spaces
        its children forked. Started from the workspace's own rows rather than from the
        name so that it holds for any bare workspace, not only the one whose top happens
        to share its name.

        Only rows that are their own space's NAMESAKE are returned, and that is the whole
        difference between "the spaces this subtree forked" and "every space anybody in
        this subtree is filed under". A row's `workspace` is not proof its subtree minted
        that space: `sb delegate --workspace <name>` files a child into an EXISTING space
        somebody else opened (`join_workspace`), which is what people type precisely when
        a fork was refused. Keyed on the row's own workspace value, one such join is
        enough for `sb workspace close main-2` to delete a worktree `main-3`'s child
        forked and is still using — silently, by the one command in here that cannot be
        undone, and reaching a linked worktree of the human's own by the same route since
        only the PRIMARY one is refused outright.

        The namesake test is exact rather than a heuristic: `_fork_for` names a forked
        space for the child that forked it, verbatim and with no prefix or suffix, so
        `name == workspace` holds for every space this cascade is meant to reach and for
        nothing else. Nothing intended is lost by it — a grandchild inherits its parent's
        space rather than minting one, and that space is already reached through the
        namesake row that did mint it.

        It decides nothing about deletion, and it is the candidate set only: what is then
        held back is `_cascade`'s live-descendants gate and, below that,
        `_close_empty_spaces`'s and `workspace_close`'s own — a live child's space is not
        empty, so those refuse it and it stays.
        """
        seen, out = set(), []
        for r in self.db.execute("SELECT * FROM agents WHERE workspace=?",
                                 (name,)).fetchall():
            for d in self._descendants(r["name"]):
                if d["name"] not in seen and d["name"] == d["workspace"]:
                    seen.add(d["name"])
                    out.append(d)
        return out

    def _close_gone(self, name: str, checkout: str, *, me: str) -> dict:
        """Close a workspace whose checkout is already gone: deregister it, drop its branch.

        The cheapest real win available, and the safest case rather than an unknown one:
        nothing is at that path, so nothing there can be lost. That is what the second of
        `checkout_verdict`'s three answers is for — *absent* is a resolved answer, and this
        is the path it resolves to. A boolean "is the recorded path still good" would have
        made this refuse on precisely the workspaces it was written for.

        It needs none of the machinery a live checkout needs: no cleanliness check, no
        inventory of what would be destroyed, no confirmation, and no live observation
        either — a directory that is not there has nothing in it. It keeps the two rules
        that do apply. The gate is that no unfinished agent row sits under the path —
        compared component-wise, never as a string prefix, because sibling checkout names
        nest as strings here. And the deregistration NAMES the one path: `git worktree
        prune` is repo-global, and one bare prune deregisters every prunable checkout in
        the repository, including ones other agents are relying on.
        """
        self._records_gate(name, checkout, me=me)
        # Before the deregistration, because git's registry is one of the two things that
        # can name the branch and the deregistration takes the entry out of it.
        branch = self._branch_for(name, checkout)
        self._claim(name, me)
        try:
            removed = self._deregister(checkout)
        except BaseException:
            store.release_retiring(self.db, name, me)
            raise
        return self._finish(name, checkout, removed, kind="gone", branch=branch)

    def _close_checkout(self, name: str, checkout: str, *, me: str,
                        confirm: bool) -> dict:
        """The destructive one: check, then stop, then re-confirm, then delete.

        The workspace's own root pane comes down in the stop step with everything else
        (`_spare_panes`, `_close_spare_panes`). What the check does about it is the only
        thing that changed: an idle shell that exists purely because of a pane this command
        is about to close no longer counts as something running in the directory, so the
        gate stops refusing on the pane it was never asked to keep.

        The ordering is a rule, not an implementation detail. An earlier design read
        "stop, then check", and that closed the workspace's panes BEFORE evaluating the
        gate — so a refusal left the panes closed, the command reporting failure and
        nothing retired: the person loses their panes and gets nothing for them. The gate
        is cheap and read-only, so it goes first and a refusal costs only the message.

        The second evaluation is what actually authorises the destruction. It catches
        whatever arrived while the panes were coming down, and deleting a directory around
        a process still running in it is not an exotic state here. The first evaluation
        does not make it redundant; it makes the cheap answer available before anything
        irreversible has happened.

        The retiring mark is claimed before any of the destruction and released by any
        failure after it, because a mark left behind locks a live workspace's name out of
        itself over a command that did nothing. `except BaseException` and not
        `except ValueError`: a review left a permanent mark through this window three
        ways, none of them a refusal — Ctrl-C while the panes come down, a
        `subprocess.TimeoutExpired` out of `_deregister`, and a `RuntimeError` out of
        `Path.resolve` on a symlink loop. "Only our own refusals release it" was a rule
        about the shape of the exception, and the mark does not care what shape the
        failure had. The release is still owner-conditional and still only clears; it
        never restores an earlier value, so a loser cannot take a winner's mark off it.
        """
        primary = self._primary_checkout()
        if primary is None:
            raise ValueError(
                f"cannot close {name!r}: git would not say where this repository's own "
                f"checkout is, and the one directory this must never be aimed at is that "
                f"one — nothing is deleted"
            )
        if _same_dir(checkout, primary):
            raise ValueError(
                f"cannot close {name!r}: its recorded checkout {checkout} IS this "
                f"repository's primary working tree, which this command never removes. A "
                f"record can legitimately point there — a dispatcher's bare space "
                f"over the main clone records exactly that — so this is a rule of the "
                f"gate rather "
                f"than something git is left to catch after the panes are closed."
            )
        # Named before the gate and closed long after it: the panes in this checkout that
        # nobody is in and no row claims (`_spare_panes`). Their shells are the processes
        # the gate used to refuse on, and this is where it stops counting them — nothing
        # is closed any earlier for it.
        spare = self._spare_panes(name, checkout)
        self._gate(name, checkout, me=me, ignore={p for _, p in spare if p})
        self._inventory_gate(name, checkout, confirm=confirm)
        # Before the deregistration, because git's registry is one of the two things that
        # can name the branch and the deregistration takes the entry out of it.
        branch = self._branch_for(name, checkout)
        self._claim(name, me)
        try:
            closed = self._stop_panes(name, me=me)
            self._close_spare_panes(name, checkout, spare)
            # What authorises the deletion: the panes are down, so this is the answer for
            # the directory as it is about to be destroyed rather than as it was. The
            # settle is the one difference from the first evaluation, and it buys the
            # panes we just closed a bounded moment to actually leave — see `_gate`.
            self._gate(name, checkout, me=me, settle=TEARDOWN_SETTLE)
            removed = self._deregister(checkout)
        except BaseException:
            store.release_retiring(self.db, name, me)
            raise
        return self._finish(name, checkout, removed, kind="worktree", branch=branch,
                            closed=closed)

    def _branch_for(self, name: str, checkout: str) -> Optional[str]:
        """The branch this workspace's checkout is on, or None when nothing names one.

        Asked BEFORE the destruction, by both routes that delete, because git's registry
        is one of the two things that can answer and `_deregister` is about to take the
        entry out of it. Matched by `_resolved`, the same one notion of directory identity
        the deregistration uses — two ways of spelling a path is how the last bug here got
        in.

        What it will not do is fall back to the workspace's own NAME. That fallback read
        as harmless because opening a workspace makes the two strings equal, but they are
        different facts: a workspace with no row carrying a branch would aim `git branch
        -d` at whatever unrelated branch happened to share its name. `-d` bounds the
        damage to a merged branch and the reflog keeps the tip, so it was small — but it
        was a guess, at the one step in this command where a guess is aimed at something
        that is not the thing being closed.

        None is not a refusal. A refusal here would have to fire before the panes come
        down to be worth anything, and the state it fires in — a workspace whose checkout
        git no longer registers and whose rows never carried a branch — is one where
        retiring destroys nothing and refusing strands the name in a row no verb can ever
        retire. That is the failure this branch spent a commit removing. So: delete the
        branch we can name, delete nothing when we cannot, and say which happened.
        """
        recorded = store.workspace_branch(self.db, name)
        if recorded:
            return recorded
        mine = _resolved(checkout)
        found = None if mine is None else next(
            (wt for wt in self._worktrees() if _resolved(wt["path"]) == mine), None)
        return found["branch"] if found else None

    def _finish(self, name: str, checkout: str, removed: str, *, kind: str,
                branch: Optional[str], closed: Sequence[str] = ()) -> dict:
        """The last two steps, shared by both routes that delete something.

        `git branch -d` and never `-D`: an unmerged branch simply stays, which is a far
        cheaper failure than losing commits — and cheaper still than it sounds, since a
        deleted branch's tip survives in the reflog. Then the retired mark, which clears
        the recorded path with it: the command has just deleted that directory, and a row
        left pointing at it starts every later question from a path we know is gone.

        `branch` arrives established rather than being worked out here — see `_branch_for`
        for why it is looked up before anything is destroyed, and why None means no branch
        is deleted rather than a name being guessed at.
        """
        deleted = bool(branch) and self._git("branch", "-d", branch, check=True)
        store.retire_workspace(self.db, name)
        store.log_event(self.db, kind="workspace_retired", workspace=name,
                        checkout=checkout, branch=branch if deleted else None,
                        worktree=removed, closed=",".join(closed) or None)
        return self._closed(name, checkout, kind=kind, worktree=removed, branch=branch,
                            branch_deleted=deleted, closed=closed)

    @staticmethod
    def _closed(name: str, checkout: Optional[str], *, kind: str, worktree: str,
                already: bool = False, branch: Optional[str] = None,
                branch_deleted: bool = False, closed: Sequence[str] = (),
                spaces: Sequence[str] = (),
                spaces_refused: Sequence[tuple] = ()) -> dict:
        """What the caller gets. `kind` is which of the three routes this workspace took.

        `spaces`/`spaces_refused` are the cascade one level down, and they carry
        `cleanup`'s two halves under `cleanup`'s names because they are literally its
        lists: only the bare route fills them, and only ever with what `_cascade` did to
        the spaces this workspace's children forked. Present
        and empty on every other route rather than absent, so a caller reading the answer
        never has to ask whether the key exists before asking what is in it.
        """
        return {"workspace": name, "checkout": checkout, "already": already, "kind": kind,
                "worktree": worktree, "branch": branch, "branch_deleted": branch_deleted,
                "closed": list(closed), "spaces": list(spaces),
                "spaces_refused": [tuple(s) for s in spaces_refused]}

    # -- the gate ---------------------------------------------------------------------

    def _gate(self, name: str, checkout: str, *, me: str, settle: float = 0.0,
              ignore: Collection[int] = (), gone: Collection[str] = ()) -> None:
        """Is anything still in that directory, or still filed under that name? Asked of
        our records AND of the machine.

        Two halves, because each is blind to what the other sees.

        The records half misses a human with an editor open, who has no `agents` row to be
        finished — and the ignored-content inventory and this observation are the two
        places where a person who never appears in the store gets to say no.

        That half is asked twice, of two different sets of rows, because this command acts
        on two different scopes and every step has to be authorised by a check with the
        same reach as the step: the deletion is scoped to the directory and `_records_gate`
        covers it, the pane-closing is scoped to the name and `_filed_gate` covers that.

        The live half is the only signal that can be right about a herdr that has
        RESTARTED. `agent list` has no failure branch at all, so a restarted herdr answers
        *successfully* with a smaller world: every row in the workspace reads `failed`,
        which is finished, and nothing was ever "unknown". An empty success there is not
        weak evidence of an empty workspace, it is no evidence either way — which is why a
        scan that cannot be MADE is a refusal rather than a shrug. Unknown is not empty.

        `settle` is for the second evaluation only, and it is a delay rather than an
        exemption. `close_pane` returning is not the pane's shell having left the process
        table, and that shell's cwd is under the checkout — it is nobody's descendant of
        ours, so no exclusion covers it, and the re-confirmation runs AFTER the panes are
        down, which makes a refusal on it the one refusal that costs the person something.
        Measured rather than assumed (`design/close-review.md`, F4):
        an idle shell and a shell with an ordinary child are already gone when the scan
        lands, so the ordinary success path never hit this; a process that catches the
        hangup and takes half a second to wind down is still there at the first look every
        time, and that is the shape of an agent shutting down cleanly.

        What it does NOT do is exclude those pids. A process still in the directory when
        the wait expires is live, whoever started it, and the deletion is refused on it —
        excluding the panes we closed would delete a directory around a process that is
        demonstrably still in it, which is the one thing this whole gate is for.

        `ignore` is the FIRST evaluation's, and never the re-confirmation's, and it is not
        the same idea wearing a different hat. It carries the shells of panes the caller
        has established it is entitled to close and has not closed yet (`_spare_panes`) —
        idle shells, proved idle by herdr, that exist for no reason but the pane. Counting
        those refused the workspace its own root pane forever (#134). The re-confirmation
        passes nothing, so the same shells have to be really gone before anything is
        deleted; this only stops the cheap answer being "no" on the strength of something
        the expensive one is about to remove.
        """
        self._records_gate(name, checkout, me=me, gone=gone)
        self._filed_gate(name, me=me, gone=gone)
        found = self._live_under(checkout, ignore=ignore)
        if found and settle:
            deadline = time.monotonic() + settle
            while found and time.monotonic() < deadline:
                time.sleep(TEARDOWN_SETTLE_POLL)
                found = self._live_under(checkout, ignore=ignore)
        if found is None:
            raise ValueError(
                f"cannot close {name!r}: this machine could not be asked what is running "
                f"in {checkout}, and unknown is not empty — nothing is closed and nothing "
                f"is deleted"
            )
        if found:
            who = ", ".join(sorted({f"{p.command} ({p.pid})" for p in found})[:5])
            raise ValueError(
                f"cannot close {name!r}: {who} {'is' if len(found) == 1 else 'are'} "
                f"still running in {checkout} — close them first, and note that nothing "
                f"here has to be an agent of ours to count"
            )

    def _records_gate(self, name: str, checkout: str, *, me: str,
                      gone: Collection[str] = ()) -> None:
        busy = [r["name"] for r in self._unfinished_under(checkout, exclude=me)
                if r["name"] not in gone]
        if busy:
            raise ValueError(
                f"cannot close {name!r}: {_names(busy)} still recorded as working under "
                f"{checkout} — close {'it' if len(busy) == 1 else 'them'} first "
                f"(`sb cleanup <name>`)"
            )

    def _filed_gate(self, name: str, *, me: str, gone: Collection[str] = ()) -> None:
        """The rows the STOP step will act on: this workspace's own, by name.

        `_records_gate` is scoped to the checkout because the deletion is, and that is
        right — but `_stop_panes` is scoped to the name, and the two sets are not the same
        set. A row filed under the workspace whose `cwd` is somewhere else is invisible to
        a gate that only looks under the checkout, and `delegate` makes exactly that row:
        a delegate into a named workspace whose recorded path comes back empty is filed
        under the name with its `cwd` in the primary clone. Unchecked, a live agent's pane
        was taken by step 2, no refusal ever saw it, and the row was left reading `working`
        with no pane — drift no sweep reaches, in the destructive window.

        Widened rather than narrowing the stop step, because the alternative leaves that
        agent its pane and still deletes the checkout out from under a row that claims to
        belong to the workspace. This command's posture everywhere else is to refuse and
        say what it found; and the argument that scopes the gate to the path is that one
        `workspace_id` cannot enumerate who is in a directory — a reason for the gate to
        cover MORE than the record's own rows, never less. `_close_bare`, which closes the
        same panes and deletes nothing, has gated on exactly this set all along.
        """
        busy = [r["name"] for r in self._unfinished_in(name, exclude=me)
                if r["name"] not in gone]
        if busy:
            raise ValueError(
                f"cannot close {name!r}: {_names(busy)} still recorded as working in "
                f"{name!r} — close {'it' if len(busy) == 1 else 'them'} first "
                f"(`sb cleanup <name>`), and note that closing this workspace would take "
                f"{'its' if len(busy) == 1 else 'their'} pane wherever "
                f"{'it is' if len(busy) == 1 else 'they are'} working"
            )

    def _inventory_gate(self, name: str, checkout: str, *, confirm: bool) -> None:
        """What is in that directory that git will not miss, and who gets to say goodbye.

        Two tiers, because "refuse if dirty" is a rule nobody keeps in a repo where most
        worktrees are ignored-dirty always. Work git can see — tracked modifications,
        untracked files — is a plain refusal: a person can commit or stash it and ask
        again. Ignored content is classified instead, and it can be because switchboard
        planted its own furniture: unlinking one of its symlinks leaves the target
        standing in the main checkout. Anything else ignored is somebody's belongings, and
        it is shown and confirmed rather than listed every time — a prompt that fires when
        there is nothing to lose is a prompt people learn to answer without reading, which
        spends the one moment of attention this command gets.

        The confirmation echoes what the command line does not already contain. Typing the
        branch name back would not: workspace name IS branch name here, so that asks the
        human to retype the string they typed one argument earlier.
        """
        weight = self._ignored_weight(checkout)
        if weight["dirty"] is None:
            raise ValueError(
                f"cannot close {name!r}: git would not say what is in {checkout}, so "
                f"nothing here can be told from anything else — nothing is deleted"
            )
        if weight["dirty"]:
            raise ValueError(
                f"cannot close {name!r}: {weight['dirty']} file(s) in {checkout} are "
                f"modified or untracked. That is work git can see, so commit or stash it "
                f"and ask again."
            )
        if weight["unknown"] and not confirm:
            more = "" if weight["unknown"] <= len(weight["sample"]) else ", ..."
            raise ValueError(
                f"{checkout} holds {weight['unknown']} ignored file(s) that git will not "
                f"miss and the removal WILL delete: {', '.join(weight['sample'])}{more}. "
                f"Nothing has been touched. `sb workspace close {name} --yes` deletes "
                f"them with the checkout."
            )

    def _unfinished_under(self, path: str, *, exclude: Optional[str] = None) -> list:
        """Agent rows that are not finished and whose cwd sits under `path`.

        Whatever their `workspace_id` — the column is not consulted, because two workspace
        ids can sit over one checkout and enumerating one of them says nothing about who
        else is in the directory.

        `exclude` is the caller's own row, and leaving it in would refuse the most obvious
        way anyone invokes this: an agent told to close the workspace it works in is
        recorded under that checkout and is not finished, because it is running this
        command. Nothing else is excluded.
        """
        return [r for r in self.db.execute(
            f"SELECT * FROM agents WHERE cwd IS NOT NULL AND state NOT IN {FINISHED}"
        ).fetchall() if r["name"] != exclude and live.is_under(r["cwd"], path)]

    def _unfinished_in(self, name: str, *, exclude: Optional[str] = None) -> list:
        """This workspace's OWN rows, by name: the bare path's whole gate, and the half of
        the general one that covers the panes.

        Deliberately not `_unfinished_under` — see `_close_bare` for why a bare workspace
        must never be gated on the directory it was laid over, and `_filed_gate` for why
        the general path needs both and not either.
        """
        return [r for r in self.db.execute(
            f"SELECT * FROM agents WHERE workspace=? AND state NOT IN {FINISHED}",
            (name,),
        ).fetchall() if r["name"] != exclude]

    def _live_under(self, checkout: str,
                    *, ignore: Collection[int] = ()) -> Optional[list]:
        """What is running in that directory that is not us. **None** is "could not tell".

        The caller is excluded and has to be: an agent told to close the workspace it
        works in runs the command from a shell whose cwd is under the checkout, so both
        halves of the gate would otherwise see it and refuse.

        `ignore` is the caller's own additional exclusion, empty everywhere but the first
        of `_gate`'s two evaluations — see there for what may go in it and why the second
        one never gets any.

        Exclusion is by pid on the parsed output rather than by narrowing the scan — a
        `-p` list that matches nothing exits 1 with empty output, which is
        indistinguishable from a real failure, and this is the one gate that must not have
        an ambiguous shape in it (see `live.CWD_SCAN`).

        "Us" is this process, everything above it and everything below it, and the process
        table is read AFTER the scan for the sake of the last of those: `lsof` is our own
        child and reports ITSELF, sitting in our cwd, so a caller standing in the checkout
        would find one live process every time and refuse forever. A pid the process table
        no longer knows has exited, and a process that has exited is not in the directory.
        """
        found = live.processes_in(checkout)
        if not found:
            return found                       # None, or an empty answer nobody is in
        if ignore:
            found = [p for p in found if p.pid not in ignore]
        mine = os.getpid()
        parents = self._parents()
        if parents is None:
            # `ps` would not answer, so the only pids we can prove are ours are the two
            # the kernel hands us directly. Costs a refusal, which is the safe direction.
            return [p for p in found if p.pid not in (mine, os.getppid())]
        ours = _ancestry(mine, parents)
        return [p for p in found if p.pid in parents and p.pid not in ours
                and mine not in _ancestry(p.pid, parents)]

    def _parents(self) -> Optional[dict]:
        """Every process on this machine and its parent, or None if `ps` would not say.

        Strict about the shape for the same reason `live._parse` is: this is half of how
        the caller's own tree stops counting against the gate, and a line it did not
        understand is not a line to skip.
        """
        try:
            out = subprocess.run(["ps", "-Ao", "pid=,ppid="], capture_output=True,
                                 text=True, timeout=SUBPROCESS_TIMEOUT)
        except (OSError, subprocess.SubprocessError):
            return None
        if out.returncode != 0:
            return None
        found = {}
        for line in out.stdout.splitlines():
            parts = line.split()
            if len(parts) != 2:
                return None
            try:
                found[int(parts[0])] = int(parts[1])
            except ValueError:
                return None
        return found or None

    def _primary_checkout(self) -> Optional[str]:
        """This repository's own working tree — the first entry `git worktree list` gives.

        The one directory this command may never be aimed at, and refusing it is a rule of
        the gate rather than something git happens to catch at the end. A record can point
        here without any fallback being involved: `git worktree list` reports the primary
        checkout alongside the linked ones, which is what makes a workspace named for
        the checked-out branch attach to the repo you are standing in, and those rows
        re-validate as a perfectly
        good worktree of this repo. Git does refuse the removal — at the very last step,
        by which time the inventory has listed the human's own `.env` as material about to
        be destroyed and the workspace's panes are closed.
        """
        found = self._worktrees()
        return found[0]["path"] if found else None

    def _worktree_cwd(self) -> str:
        """Which repo a worktree call names — always this repo's PRIMARY checkout.

        NOT `self.repo`: that is `Path.cwd()` taken at `__init__` (see there), i.e.
        wherever the CALLING process happened to be standing. herdr's `create_worktree`
        and `open_worktree` require `--cwd` to name the repo's PRIMARY workspace
        (`herdr.py`'s "By path is the only way to reach a repo's PRIMARY checkout"), and a
        linked worktree is refused outright: `[linked_worktree_source] New and open
        worktree actions start from the repo parent workspace.` So passing `self.repo`
        worked only for a caller standing in the primary checkout — in practice the top
        orchestrator alone — and every lead one level or more down, which sits in a linked
        worktree of its own, could not fork an isolated child at all. That contradicts
        "any agent can get its own worktree for a job, not just the top", and it is the
        only thing this changes: WHERE the worktree is created FROM, never who may have
        one or what it is forked off.

        `_primary_checkout` answers correctly from any worktree of the repo — the primary
        is the first entry `git worktree list` gives, wherever it is run. Falling back to
        `self.repo` when git will not answer at all is the old behaviour, and it is the
        right answer in the case that used to be the only working one.
        """
        return self._primary_checkout() or str(self.repo)

    # -- the retiring mark ------------------------------------------------------------

    def _claim(self, name: str, me: str) -> None:
        """Take the retiring mark, or refuse and say who has it.

        Claimed before any destructive step so a command that dies midway is resumable,
        and claimed by conditional write so two invocations arriving together resolve —
        `claim_retiring`'s `rowcount` is the arbiter, and there is no separate read to
        race against.
        """
        if store.claim_retiring(self.db, name, me):
            return
        held = store.get_workspace(self.db, name)
        if held is None or not held["retiring"]:
            raise ValueError(
                f"{name!r} changed underneath this command before it could claim it — "
                f"nothing was closed and nothing was deleted. Look again with "
                f"`sb workspace list`."
            )
        raise ValueError(
            self._retiring_refusal(name, held, self._owner_gone(held["retiring"])))

    def _refuse_retiring(self, name: Optional[str]) -> None:
        """Nobody walks into a workspace that is being taken apart. -> or raises.

        The whole reason the mark is committed before the first destructive step is that
        this refusal can exist: it is the exclusion `sb workspace close` is built out of,
        and without it the mark is written, read only by the command that wrote it, and
        keeps nobody out. It is still not a lock and there is no lock verb — a workspace
        keeps its non-exclusive posture everywhere else, and this reads one column the
        record carries anyway.

        Refused whether or not the mark's owner is still alive, and that is where this
        parts company with `sb workspace close`. A dead owner means a teardown died
        partway through, which makes the checkout a half-taken-apart one rather than a
        free one; the way back is `--resume` on the command that set the mark, which
        discloses the dead owner and runs the whole teardown again from the start.
        Joining the name is not an escape hatch, it is a way to be standing in the
        wreckage when somebody resumes.

        The refusal says what it found, because a bare one leaves the person unable to
        tell whether to wait, to retry, or to go and look.
        """
        row = store.get_workspace(self.db, name) if name else None
        if row is None or not row["retiring"]:
            return
        who, when = row["retiring"], row["retiring_at"]
        held = f" by {who}" if who else ""
        since = f", claimed {fmt_age(store.now() - when)} ago" if when else ""
        raise ValueError(
            f"workspace {name!r} is being taken apart{held}{since} — nothing joins a "
            f"workspace mid-teardown, because its checkout may be gone by the time you "
            f"get there. `sb workspace close {name}` says where that teardown stands, "
            f"and is the only thing that ends one whose owner died holding it."
        )

    def _take_over(self, name: str, row, *, me: str, resume: bool) -> None:
        """What to do about a retiring mark that is already set. Refuse, or take it over.

        A mark is never stolen and never expires. Only a crash may leave one behind, and
        the way back from a crash is a person: the refusal says who holds the mark and
        when they claimed it, and it offers `--resume` unless the owner is confirmed
        LIVE. That flag repairs nothing — it re-runs the whole command from the beginning,
        because a crashed invocation's own findings are exactly what nobody should
        inherit.

        Not confirmed live, rather than confirmed gone, and the difference is the whole
        bug: an owner nobody can adjudicate is the ordinary case, not the exotic one. A
        human holds no `agents` row, so `_owner_gone` can only ever answer None for one —
        and a human is the likeliest caller of a destructive command. Under
        "unknown reads as live" a mark a human left behind was reachable by no flag, no
        caller and no amount of waiting, with `start --name` and `--workspace` both
        refusing the name as well: a review reproduced that permanent
        brick. What must never happen is a live mark being taken AUTOMATICALLY, and
        `--resume` is the opposite of automatic — it is a person who can see the machine
        saying they know what they are doing. So an unadjudicable owner offers the flag
        and a live one still refuses it.

        Without a way back the three rules that are each right on their own — only a crash
        leaves a mark, `close` refuses a marked workspace, only the owner may clear one —
        compose into a name no verb can ever reach again.
        """
        gone = self._owner_gone(row["retiring"])
        if resume and gone is not False:
            store.release_retiring(self.db, name, row["retiring"])
            store.log_event(self.db, kind="workspace_resumed", workspace=name, agent=me,
                            previous=row["retiring"])
            return
        raise ValueError(self._retiring_refusal(name, row, gone, resume=resume))

    def _retiring_refusal(self, name: str, held, gone: Optional[bool], *,
                          resume: bool = False) -> str:
        """The refusal, which says what it found rather than only that it found something.

        Always the owner and always when they claimed it: whether to wait, to retry or to
        go and look is the reader's decision and those are what it turns on. What differs
        is the third fact and what follows from it — a live owner is the one case with no
        way round it, and both a dead owner and an owner nobody can adjudicate name
        `--resume`, worded so the reader knows which of the two they are being told.
        """
        who, when = held["retiring"], held["retiring_at"]
        since = f"{fmt_age(store.now() - when)} ago" if when else "at some point"
        if gone is False:
            flag = (" `--resume` takes a mark over from an owner who is not confirmed "
                    "live, and never from one who is." if resume else "")
            return (f"{name!r} is already being closed by {who}, claimed {since}, and "
                    f"{who} is still going — one teardown at a time.{flag}")
        state = (f"{who} is confirmed gone — that teardown died partway through" if gone
                 else f"whether {who} is still going cannot be confirmed either way — a "
                      f"human holds no row to be asked about, so a mark a person left "
                      f"behind always lands here")
        return (f"{name!r} is marked as being closed by {who}, claimed {since}, and "
                f"{state}. `sb workspace close {name} --resume` takes the mark over and "
                f"runs the whole command again from the start.")

    def _owner_gone(self, owner: str) -> Optional[bool]:
        """Is the agent holding a retiring mark confirmed gone? **None** is "cannot tell".

        Asked of the trust layer rather than re-derived here: "is this agent really
        finished" is the question that layer exists to make trustworthy, and this is the
        first place the destructive command spends it. A `failed` row is not one absent
        reading any more — it is an absence that lasted — and a `done` row is the agent's
        own word for its end.

        Herdr still gets a veto in the one direction it can be trusted in: a name it lists
        right now is running, whatever our row says. It gets no vote the other way, and a
        herdr that cannot be asked leaves the answer unknown — which is a real third
        answer here rather than a quieter "still going". Only `False`, an owner positively
        confirmed live, closes off `--resume`; see `_take_over` for why treating unknown
        as live bricked the name instead.
        """
        if owner == HUMAN:
            return None                        # a person has no row and no verdict here
        row = store.get_agent(self.db, owner)
        if row is None or row["state"] not in FINISHED:
            return False if row is not None else None
        known = self._agent_states()           # None is "cannot tell", as ever
        return None if known is None else owner not in known

    def _stop_panes(self, name: str, *, me: str) -> list[str]:
        """Close the panes of this workspace's agents, and confirm they are stopped.

        Step 2, and the reason step 3 exists: closing the panes is what the re-confirmation
        is checking the effect of. Every row here is finished — `_filed_gate` is scoped to
        exactly this set of rows and said so, and `_close_bare` asks the same thing of the
        same set before it closes the same panes — so this
        takes away a pane nobody is working in, which costs only the pane: session,
        summary, messages and transcript all survive, and `sb restore` brings the agent
        back.

        A pane herdr no longer has is this close having HAPPENED, not having failed. A
        pane herdr will not close is neither, and it is a refusal: an unconfirmed pane in
        a directory about to be deleted is the whole reason "confirm them stopped" is a
        step rather than a hope. The caller's own pane is never closed, here as in
        `cleanup`.

        The pane is RESOLVED through `_close_target` rather than taken off the row, for
        the reason that method exists: a `pane_id` is not an identity, it is recycled the
        moment a pane closes, and herdr is machine-global — so a finished row can name a
        pane another clone's live agent now holds. `cleanup` learned that first; this is
        the same close under a different verb, and it closes MORE panes per command than
        `cleanup` does, one per row in the workspace.

        A row whose pane cannot be proved its own stops the whole command, in the same
        voice as a pane that would not close and for the same reason: this step exists to
        confirm the panes are stopped, and a pane we may not touch is not confirmed
        stopped. Nothing is deleted. That refusal is not permanent — it lifts when the
        stranger holding the recycled id goes — and `--confirm` does not lift it, because
        `--confirm` is intent and this is identity, exactly as `--force` is in `cleanup`.
        """
        closed = []
        for a in self.db.execute(
            "SELECT * FROM agents WHERE workspace=? AND pane_id IS NOT NULL", (name,)
        ).fetchall():
            if a["name"] == me:
                continue
            target, wrong = self._close_target(a)
            if wrong is not None:
                store.log_event(self.db, kind="cleanup_wrong_pane", agent=a["name"],
                                pane=a["pane_id"], error=wrong)
                raise ValueError(
                    f"cannot close {name!r}: {a['name']}'s recorded pane cannot be "
                    f"confirmed as its own — {wrong}. Nothing here is confirmed stopped, "
                    f"so nothing is deleted"
                )
            try:
                if target:
                    self.h.release_agent(target, a["name"],
                                         store.next_seq(self.db, a["name"]))
                    self.h.close_pane(target)
            except HerdrError as e:
                if e.code != "pane_not_found":
                    store.log_event(self.db, kind="cleanup_failed", agent=a["name"],
                                    error=str(e))
                    raise ValueError(
                        f"cannot close {name!r}: {a['name']}'s pane would not close "
                        f"({e}), so nothing here is confirmed stopped — nothing is "
                        f"deleted"
                    ) from None
                store.log_event(self.db, kind="cleanup_pane_gone", agent=a["name"])
            # The deferred return is deliberately not read here: this path raises on
            # anything it cannot confirm, and there is nothing useful to do with a defer
            # inside a call that is deleting the workspace. It is not dropped on the floor
            # either — the row below ends with no pane and an `ended_at`, which is exactly
            # the shape `cleanup`'s already-closed branch retries, so a `board_pane:` row
            # left here is picked up and closed by the next ordinary sweep. Until one runs,
            # the pane sits there as it did before this change (no regression), and the
            # narrow hazard is the window: if herdr recycles that pane id onto a live pane
            # first, the surviving row makes `_open_board` believe a restored agent under
            # this name already has a board, and the retry could close the stranger in it.
            self._close_board(a["name"])
            # The pane is gone, so the row must stop claiming one — a stale id has every
            # later sweep retrying release/close against a pane that is not there.
            store.update_agent(self.db, a["name"], pane_id=None)
            store.log_event(self.db, kind="cleanup", agent=a["name"], forced=False)
            closed.append(a["name"])
        return closed

    def _spare_panes(self, name: str, checkout: str) -> list[tuple[str, Optional[int]]]:
        """The panes sitting in this checkout that no agent row claims and nobody is in.

        The set teardown never had a name for, and the whole of #134. A workspace's ROOT
        pane is herdr's — `worktree open` and `workspace create` each hand one back — and
        switchboard files an agent row against it only when a spawn moves in. Re-resolve a
        closed workspace by name (`_workspace_id` -> `_attach_workspace(create=False)`), or
        restore into one, and herdr opens a fresh space whose root pane nobody ever sits
        in. `_stop_panes` walks agent rows, so it never saw that pane; the shell in it has
        its cwd in the checkout; and every gate that reads the process table then refused
        the deletion on that shell, for good. Both filed reports are that loop — one
        through `sb workspace close`, one through `sb cleanup` and the sweep, which reach
        the same directory through `_space_ready` and `_close_empty_spaces`.

        Returned rather than closed, with the shell's pid beside each one, because the two
        callers want different halves of the same fact and the rule that decides the set
        must not be written twice. `_close_checkout` closes them, inside the destructive
        window where every other pane is closed. Both it and `_space_ready` first hand the
        pids to `_gate`, which is what stops a gate refusing on a process that exists only
        because of a pane this command is about to take. That is why the ordering survives
        this fix intact: nothing is closed before a check, and the check simply stops
        counting what the close accounts for.

        Three things bound the set, and each answers a different way of not being ours:

        - **its cwd is the checkout that was named** — `cwd` and not `foreground_cwd`,
          because the question is which checkout the pane was MADE in, not where its shell
          has since wandered. A pane made elsewhere that has cd'd in is somebody else's, it
          holds the directory open, and the gate refuses on it;
        - **no agent row claims it** — every row's, not only this workspace's: a pane a row
          claims is that row's business, `_stop_panes` takes this workspace's own, and a
          live stranger's is what `_records_gate` and the gate refuse on;
        - **herdr says nobody is in it** — `_close_target`'s no-identity case, the same
          proof `_close_board` closes a board on. A pane that cannot be proved free is a
          refusal, exactly as it is in `_stop_panes`, and never a skip.

        The caller is excluded by the pane it is SITTING IN (`HERDR_PANE_ID`, injected into
        every pane herdr makes) rather than by name, because the caller here can be the
        human, who has no name to exclude and a pane like anybody else. An agent caller is
        covered twice over — its row claims its pane.

        A pid of None is a pane whose shell we could not prove idle, or could not ask
        about (`Herdr.pane_shell`). It stays in the set — it is still ours to close — but
        nothing is discounted for it, so the gate goes on refusing on whatever is in there
        until it stops. Unknown is not empty, and a herdr that will not list its panes at
        all is a refusal in that same voice.
        """
        try:
            panes = self.h.pane_list()
        except HerdrError as e:
            raise ValueError(
                f"cannot close {name!r}: herdr would not say which panes are open ({e}), "
                f"and unknown is not empty — nothing is closed and nothing is deleted"
            ) from None
        claimed = {r["pane_id"] for r in self.db.execute(
            "SELECT pane_id FROM agents WHERE pane_id IS NOT NULL").fetchall()}
        here = os.environ.get("HERDR_PANE_ID", "")
        spare = []
        for p in panes:
            pane = p["pane_id"]
            if pane == here or pane in claimed:
                continue
            if not live.is_under(p.get("cwd") or "", checkout):
                continue
            target, wrong = self._close_target({"pane_id": pane, "terminal_id": None})
            if wrong is not None:
                store.log_event(self.db, kind="workspace_pane_refused", workspace=name,
                                pane=pane, error=wrong)
                raise ValueError(
                    f"cannot close {name!r}: pane {pane} sits in {checkout} and cannot be "
                    f"confirmed as this workspace's own — {wrong}. Nothing is closed and "
                    f"nothing is deleted"
                )
            spare.append((target or pane, self.h.pane_shell(target or pane)))
        return spare

    def _close_spare_panes(self, name: str, checkout: str,
                           spare: Sequence[tuple[str, Optional[int]]]) -> list[str]:
        """Take the panes `_spare_panes` named. Step 2's other half.

        Beside `_stop_panes` and under the same rules: a pane herdr no longer has is this
        close having HAPPENED, and a pane herdr will not close is a refusal, because an
        unconfirmed pane in a directory about to be deleted is the whole reason confirming
        them stopped is a step rather than a hope.
        """
        closed = []
        for pane, _pid in spare:
            try:
                self.h.close_pane(pane)
            except HerdrError as e:
                if e.code != "pane_not_found":
                    store.log_event(self.db, kind="workspace_pane_failed",
                                    workspace=name, pane=pane, error=str(e))
                    raise ValueError(
                        f"cannot close {name!r}: pane {pane} in {checkout} would not "
                        f"close ({e}), so nothing here is confirmed stopped — nothing is "
                        f"deleted"
                    ) from None
                store.log_event(self.db, kind="workspace_pane_gone", workspace=name,
                                pane=pane)
                continue
            store.log_event(self.db, kind="workspace_pane_closed", workspace=name,
                            pane=pane)
            closed.append(pane)
        return closed

    def _deregister(self, checkout: str) -> str:
        """Take one gone checkout out of git's registry, by name. Never a bare prune.

        Already absent from the registry is success, not an error: a command that died
        halfway through must be resumable, and a directory that is already gone is a
        resumable state.

        The registry is matched by `_resolved`, never by string equality, and git is then
        handed back its OWN string for the entry rather than the recorded path. A recorded
        path that resolves to a registered worktree without being git's spelling of it
        used to match nothing here, which read as "already deregistered" — success — for a
        checkout still on disk and still registered. A path that will not resolve at all
        matches nothing rather than everything: the first entry `git worktree list` gives
        is the primary checkout.

        The removal is the one subprocess in this command that used to run with no `try`
        of its own, and it is the worst place for that: it runs inside the destructive
        window, so a git that would not start or would not finish came out as an `OSError`
        or a `TimeoutExpired` rather than as a refusal — a traceback where the command's
        whole voice is "cannot tell, so nothing is deleted". Nothing is deleted either
        way; what changes is whether the person is told why.
        """
        mine = _resolved(checkout)
        found = None if mine is None else next(
            (wt for wt in self._worktrees() if _resolved(wt["path"]) == mine), None)
        if found is None:
            return "unregistered"
        try:
            out = subprocess.run(
                ["git", "worktree", "remove", found["path"]],
                cwd=str(self.repo), capture_output=True, text=True,
                timeout=SUBPROCESS_TIMEOUT,
            )
        except (OSError, subprocess.SubprocessError) as e:
            raise ValueError(
                f"git would not deregister {checkout}: {e} — the checkout is still there "
                f"and still registered, and nothing else has been deleted"
            ) from None
        if out.returncode != 0:
            raise ValueError(
                f"git would not deregister {checkout}: {(out.stderr or '').strip()}"
            )
        return "removed"

    def _attach_workspace(self, name: str, *, base: str = BASE_BRANCH,
                          create: bool = True) -> dict:
        """Resolve `name` to one herdr workspace over one git worktree.

        Open-or-create, and create-or-open, depending on whether the branch is already
        checked out somewhere — the two orders differ only in which call is expected to
        succeed first, never in the outcome. Whichever wins, both callers of a concurrent
        race end up holding the same workspace id, because the loser's failure is exactly
        "it already exists".

        `create=False` is for callers that only want to LOOK a workspace up. Creating is a
        side effect nobody asks for by accident: `worktree create --branch <name>` forks a
        git branch and a checkout, so a lookup that falls through to it turns a question
        into a commitment (see `_workspace_id`).
        """
        branch = name
        known = self._recorded_path(name) or self._checkout_of(branch)
        steps = ("open", "create") if known else ("create", "open")
        if not create:
            steps = ("open",)

        first: Optional[HerdrError] = None
        for step in steps:
            try:
                if step == "create":
                    # Fetched HERE rather than once at startup: this is the moment the
                    # base is read, and a fork from a base fetched ten minutes ago is a
                    # fork from a stale base.
                    forked_from, fallback = self._fork_base(base)
                    # --cwd names WHICH REPO. Without it herdr uses the focused
                    # workspace's repo, so a worktree asked for from a pane sitting in
                    # another project silently targets that one.
                    #
                    # The lock is taken HERE and not around `_fork_base`: the fetch is a
                    # network call, it is the slowest thing in a fork, and it does not
                    # race (thirty concurrent fetches, no failures). Six spawns therefore
                    # still fetch at the same time and only queue for the git write.
                    with self._fork_lock():
                        r = self._call_adapter("create_worktree", branch, base=forked_from,
                                               cwd=self._worktree_cwd())
                else:
                    r = self._open_worktree(name, path=known, branch=branch)
                    forked_from, fallback = None, None
                facts = self._workspace_facts(name, r or {}, fresh=(step == "create"))
                facts["base"], facts["base_fallback"] = forked_from, fallback
                self._ws_ids[name] = facts["workspace_id"]
                # Every attach, not only the first: this is the one place that knows where
                # the checkout actually is, and a record that is only written at creation
                # is a memory rather than a fact. It is also what reopens a name somebody
                # retired — the attach is what makes it live again.
                # The branch and the base ride along: this call IS the moment a worktree
                # workspace's branch is known first-hand (herdr's own answer, or the name
                # we asked for), and the base is known here and nowhere else — `_fork_base`
                # resolved it a few lines up and a fallback may have resolved it to
                # something else again. Neither is re-derivable afterwards, which is why
                # they are recorded rather than looked up (§2.2).
                self._record_workspace(name, facts["path"] or None,
                                       branch=facts.get("branch"),
                                       base_ref=facts.get("base"))
                return facts
            except HerdrError as e:
                first = first or e
        raise HerdrError(
            "workspace_unavailable",
            f"could not open or create workspace {name!r} (branch {branch}): {first}",
        )

    @contextlib.contextmanager
    def _fork_lock(self):
        """One `worktree create` per repo at a time. The rest of a spawn stays concurrent.

        What races: `git worktree add -b <name> origin/main` creates a branch whose
        upstream it then records in `.git/config`, and that write takes `.git/config.lock`.
        Two spawns issued at the same moment therefore collide on a file created with
        `O_EXCL`, and the loser does not wait — git has no lock timeout for the config file
        (it has `core.filesRefLockTimeout` for refs and `reftable.lockTimeout`, and nothing
        for this), so it fails immediately with `could not lock config file .git/config:
        File exists`, and herdr reports a fork that did not happen. Measured on a clone of
        this repo: twenty rounds of two concurrent adds, twenty losers — and through `sb
        delegate`, two dead spawns out of six. It bites at two.

        The loser is not left half-forked — git makes no checkout — but it DOES leave the
        branch behind, which is why the fix is a queue rather than a retry: a second
        attempt at the same name meets a branch that now exists, and `_fork_for` refuses
        exactly that (`BranchTaken`). Waiting for a turn has no such debris.

        Scope is deliberately one call. Everything a spawn does around it — the fetch, the
        tab, `agent start`, delivering the task — is untouched, so a six-way fan-out still
        overlaps everywhere except the fraction of a second git is writing.

        `flock` on a file under the shared `.git`, so it is per-repo, is seen from every
        worktree, and is released by the kernel if the holder is killed. The wait is
        bounded (`timeouts.fork_lock`) and expiring is NOT a failure: a spawn that cannot
        get its turn proceeds anyway and takes its chances with git, because the thing this
        exists to prevent is a spawn that dies, and a process blocked for ever on a lock
        whose holder wedged is a worse version of that.
        """
        try:
            d = store.store_dir(self.repo)
            d.mkdir(parents=True, exist_ok=True)
            fd = os.open(d / "fork.lock", os.O_CREAT | os.O_RDWR, 0o644)
        except (OSError, RuntimeError):
            # Nowhere to put a lock means no repo to fork in either: let the create run
            # and fail with git's own reason rather than with ours.
            yield
            return
        try:
            t0 = time.time()
            deadline = t0 + FORK_LOCK_WAIT
            queued = False
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.time() >= deadline:
                        store.log_event(self.db, kind="fork_lock_timeout",
                                        waited=int(FORK_LOCK_WAIT),
                                        note="forking anyway rather than waiting longer")
                        break
                    queued = True
                    time.sleep(FORK_LOCK_POLL)
            # Only when it actually waited: this is how a fan-out's queueing cost is read
            # back afterwards, and a row per spawn saying "waited 0 ms" would bury it.
            if queued:
                store.log_event(self.db, kind="fork_queued",
                                waited_ms=int((time.time() - t0) * 1000))
            yield
        finally:
            os.close(fd)                # closing releases the lock

    def _fork_base(self, base: str) -> tuple[str, Optional[str]]:
        """Bring `base` up to date, and say what we ended up forking from.

        When the base is a REMOTE-tracking ref (`origin/main`) it is fetched, because the
        local branch of the same name is however stale the human's last pull left it.
        Fetching it on the spot is the difference between a fork that starts at today's
        main and one that starts wherever this checkout happened to be. A local branch —
        what `_inherited_base` returns for a parent working on one — has no remote to be
        stale against and is used as it stands, which is the point of inheriting it.

        Nothing here is fatal, and that is deliberate: a spawn that dies because a laptop
        is on a train is a worse failure than a fork from a base an hour old. Two
        fallbacks, in order of how much they cost:

          - the fetch failed, but we still have `origin/main` locally: fork from that,
            just older than it could have been;
          - no remote at all, or nothing under that remote to fork from: fork from the
            LOCAL branch (`main`), which in a repo with no remote is the only real one.

        Returns `(what to fork from, what went wrong)` — the second is None on the happy
        path, and is carried into the event log and the workspace result so a stale fork
        is something the caller can see rather than something they discover in a merge.
        """
        # A LOCAL branch wins the read, and is asked first because the name alone cannot
        # be told apart from `remote/ref`: `fix/fork-branch` is one branch, not `ref` in a
        # remote called `fix`. Splitting first sent such a name to a remote that does not
        # exist and forked from `fork-branch` — the wrong branch when it exists, and a
        # silent "no_remote" fallback when it does not. This is the ordinary case now that
        # a child inherits its parent's branch (`_inherited_base`).
        if self._git("show-ref", "--verify", "--quiet", f"refs/heads/{base}", check=True):
            return base, None
        remote, _, ref = base.partition("/")
        if not ref:
            return base, None                    # a plain local branch: nothing to fetch
        if remote not in self._remotes():
            # Not an error and not worth a warning: a repo with no `origin` has exactly
            # one `main`, and it is the local one.
            return ref, "no_remote"

        why = None
        if not self._git("fetch", remote, ref, check=True):
            why = "fetch_failed"
            store.log_event(self.db, kind="fetch_failed", base=base,
                            note="forking from the local copy instead")
        if self._git("rev-parse", "--verify", "--quiet", f"{base}^{{commit}}", check=True):
            return base, why
        # The fetch failed AND we have never had this ref. Nothing remote to fork from.
        store.log_event(self.db, kind="base_fallback", base=base, fallback=ref)
        return ref, "no_remote_base"

    def _remotes(self) -> set[str]:
        out = self._git("remote")
        return {ln.strip() for ln in (out or "").splitlines() if ln.strip()}

    def _git(self, *args: str, check: bool = False):
        """Run git in this repo. Returns its stdout, or "" — never raises.

        `check=True` asks the yes/no form instead: whether it succeeded. Every caller here
        is asking git a question it may legitimately have no answer to (no remote, no such
        ref, not a repo at all), and a timeout because the network hung is one of those
        answers too.
        """
        try:
            out = subprocess.run(
                ["git", *args], cwd=str(self.repo), capture_output=True, text=True,
                timeout=SUBPROCESS_TIMEOUT,
            )
        except (OSError, subprocess.SubprocessError):
            return False if check else ""
        if check:
            return out.returncode == 0
        return out.stdout if out.returncode == 0 else ""

    def _git_at(self, path, *args: str):
        """Run git in a checkout that is NOT necessarily this repo's own directory, and
        hand back the whole result — code, stdout and stderr.

        `_git` answers questions ("is there such a ref?") in `self.repo` and swallows the
        rest; `sb merge` does the opposite on both counts. It works in the CALLER's
        checkout, which is a linked worktree with its own HEAD and its own index, and it
        needs git's own words: a merge that fails says why, and that sentence is the whole
        report to the agent that asked for it.

        Never raises. A git that cannot be run at all comes back as a non-zero code with
        the OS error as its stderr, so every caller has one shape to read.
        """
        try:
            return subprocess.run(
                ["git", *args], cwd=str(path), capture_output=True, text=True,
                timeout=SUBPROCESS_TIMEOUT,
            )
        except (OSError, subprocess.SubprocessError) as e:
            return subprocess.CompletedProcess(args, 1, "", str(e))

    def _open_worktree(self, name: str, *, path: Optional[str], branch: str) -> dict:
        """Attach to a checkout that already exists.

        By path when we know it — that is the only way to reach the repo's *primary*
        checkout, which git will never let a second worktree hold. `label` is what herdr
        shows, so it carries our workspace name rather than whatever the directory is
        called.
        """
        # --cwd is REQUIRED, not optional: herdr resolves --path relative to the repo it
        # names, and without it uses the focused workspace's repo — so any path, primary
        # or linked, comes back "worktree path not found".
        # Label only what we actually opened. herdr RENAMES an already-open workspace to
        # whatever label you pass, so labelling unconditionally clobbers the name the user
        # gave their own workspace — observed: opening `main` renamed "switchboard" to
        # "main". `already_open` tells us which case we are in.
        if path:
            r = self._call_adapter("open_worktree", path=path, cwd=self._worktree_cwd())
        else:
            r = self._call_adapter("open_worktree", branch=branch,
                                   cwd=self._worktree_cwd())
        if r and not r.get("already_open"):
            wsid = (r.get("workspace") or {}).get("workspace_id") or r.get("workspace_id")
            if wsid:
                try:
                    self._call_adapter("rename_workspace", wsid, name)
                except HerdrError as e:
                    store.log_event(self.db, kind="label_failed", workspace=name, error=str(e))
        return r

    def _call_adapter(self, method: str, *args, **kw):
        """Call an M2 method, reporting its absence as a herdr error rather than an
        AttributeError — so a caller that can degrade (see `_top`) gets the chance to."""
        fn = getattr(self.h, method, None)
        if fn is None:
            raise HerdrError(f"no_{method}",
                             f"the herdr adapter has no {method}(); see `herdr worktree`")
        return fn(*args, **kw)

    @staticmethod
    def _workspace_facts(name: str, r: dict, *, fresh: bool) -> dict:
        """Flatten herdr's `{workspace, tab, root_pane, worktree}` into what we need.

        Only `workspace_id` is load-bearing: it is how a child's tab is placed *in* this
        workspace rather than in whichever one the human happens to be looking at.

        The response carries TWO worktree objects under different key names, and they are
        not interchangeable: top-level `worktree` is a `WorktreeInfo`, whose path key is
        `path`; `workspace.worktree` is a `WorkspaceWorktreeInfo`, whose path key is
        `checkout_path`. Read the workspace-scoped one first — it is the checkout this
        workspace actually sits in — and accept either key, because the top-level object is
        always present and would otherwise win an `or` chain while carrying no
        `checkout_path` at all, yielding "".
        """
        ws = r.get("workspace") or {}
        wt = ws.get("worktree") or r.get("worktree") or {}
        path = wt.get("checkout_path") or wt.get("path") or ""
        if not path:
            # An empty path is worse than an error: it silently degrades to the main
            # checkout everywhere downstream — `link_config` symlinks the wrong tree, the
            # lead is *told* it works in the main checkout, and the bad path is recorded,
            # so the next open attaches the workspace to the primary checkout for good.
            raise HerdrError(
                "workspace_no_path",
                f"herdr returned no worktree path for workspace {name!r}; "
                f"got worktree keys {sorted(wt)!r}",
            )
        return {
            "workspace": name,
            # This IS a worktree space, and `branch` is what says so downstream — the name
            # alone cannot, because a bare space has one of those too. herdr's own answer
            # first; the name is what we asked for and what a fork uses verbatim.
            "branch": wt.get("branch") or name,
            "workspace_id": ws.get("workspace_id", ""),
            "path": path,
            "pane_id": (r.get("root_pane") or {}).get("pane_id", ""),
            "fresh": fresh,
        }

    def _alive(self, name: str) -> bool:
        a = store.get_agent(self.db, name)
        if not a or not a["pane_id"]:
            return False
        try:
            return any(x.name == name for x in self.h.list_agents())
        except HerdrError:
            return False

    def _alive_or_unknown(self, name: str) -> bool:
        """`_alive`, except an unreachable herdr answers "still going".

        Asked on one path only: `sb start --name <existing>`, where `_top` found a row
        carrying a session id and is choosing between re-focusing that orchestrator and
        reopening the name as a fresh session. A bare `sb start` never arrives here — it always spawns, under a name
        `_next_top_name` proves was never used, so there is no row to ask about.

        On that path the two mistakes cost very different things, so take the reversible
        one, which is what `design-c.md` asks of an unknown. Guessing alive costs an
        `sb start --name` that only re-focuses, and the human types it again. Guessing dead
        means `_reopen_name`, which DROPS the row and spawns a rival under the name: a live
        agent's own row deleted out from under it, and no command undoes that. The asymmetry
        got wider when this path stopped restoring and started replacing, never narrower.

        No pane is not an unknown — that is our own row, not herdr's answer.

        `_alive` itself is deliberately untouched: `restore` and `workspace` pay a
        different price for doubt, and flipping it is its own landing.
        """
        a = store.get_agent(self.db, name)
        if not a or not a["pane_id"]:
            return False
        known = self._agent_states()      # None is "cannot tell", not "nobody is running"
        return known is None or name in known

    def _recorded_path(self, name: str) -> Optional[str]:
        """Where this workspace's CHECKOUT is, according to our own rows.

        The store is the truth (C7): agent rows carry the workspace name and the cwd they
        ran in, so a workspace is still resolvable after a herdr server restart has
        forgotten every live workspace.

        Only rows that have a branch answer. A bare space records a cwd too — the main
        checkout it was laid over — and taking that as "the workspace's checkout" is how a
        bare name came to look like a worktree: the path is real, it just belongs to
        somebody else's tree. No branch, no checkout of its own, no answer.
        """
        row = self.db.execute(
            "SELECT cwd FROM agents WHERE workspace=? AND cwd IS NOT NULL "
            "AND branch IS NOT NULL ORDER BY created_at LIMIT 1", (name,)
        ).fetchone()
        return row["cwd"] if row else None

    def has_worktree(self, agent: str) -> bool:
        """Does this agent work in a checkout of its own?

        The fork rule's question, and the reason `agents.branch` exists. Read from the
        store, never inferred from the workspace name: the human and an agent we have no
        row for both answer False, which forks rather than assuming somebody else's tree.
        """
        return self.worktree_branch(agent) is not None

    def attach(self, target: str, workspace: str, *,
               me: Optional[str] = None) -> dict:
        """Point an agent at a workspace. The §2.2 attachment, moved.

        A workspace is a RESOURCE an agent is attached to, not a structural consequence of
        being top: `agents.workspace` is a single changeable name reference, and this is
        the one path that changes it after the spawn wrote it.

        The refusals, in the order they are asked:

        1. **No such agent, and no workspace named** — nothing is pointed at nothing.
        2. **THE TOP'S PLACEMENT IS IMMUTABLE** (§2.0). A top lives in a bare space over
           the main checkout, *above* the worktrees, and every fork in the fleet is a fork
           from there. Attaching it would put it INSIDE a worktree and destroy that
           placement without touching a grant, a parent link or the `is_top` stamp — so it
           is refused here, one predicate, exactly as `grant` refuses a top as a target.
        3. **A LIVE AGENT IS REFUSED.** Re-attachment is POINTER-ONLY: it moves the row,
           never a running process's cwd or pane. The store is never allowed to say a
           process is somewhere it is not, so the attachable set is agents that have not
           started — a claimed row, or a finished one being re-placed before `restore`
           opens its next life. Asked of the store's own state (C7: the store is the
           truth), not of herdr: a live row that crashed without reporting still reads
           live, and refusing it is the conservative direction. Moving a live agent's
           checkout, if ever wanted, is a separate design.
        4. **A workspace mid-teardown** — the same refusal a fork gets, for the same
           reason: its checkout may be gone by the time anyone gets there.

        **IT COMMITS ATOMICALLY OR NOT AT ALL.** Attach is two steps — allocate a
        workspace, then point at it — and unlike a grant the first step can fail: opening
        or forking a worktree goes through herdr and raises `ForkFailed`
        (`_fork_for`'s posture, and DESIGN-TRUTH's "A fork that fails refuses"). So the
        allocation happens FIRST and entirely outside the transaction, and the pointer
        moves only once there is somewhere to point: a failure leaves the agent on exactly
        the workspace it was on, with no torn state and no silent fallback into whatever
        checkout `sb` ran in.

        **The pointer and the signal are one transaction** (C4). An agent whose place
        changed and that was never told is the same silent divergence a grant's signal
        exists to prevent, and it is worse here — the agent would go on working in a
        checkout the store no longer says is its. The change arrives as MAIL plus a redraw
        (the gutter is redrawn by the ring), never as state anybody is expected to re-scan.
        """
        me = me or self.whoami()
        if not workspace:
            raise ValueError("attach needs the NAME of a workspace to attach to.")
        row = store.get_agent(self.db, target)
        if row is None:
            raise KeyError(f"no such agent: {target}")
        if bool(_column(row, "is_top")):
            raise ValueError(
                f"{target} is a top dispatcher: its workspace is fixed and is never "
                f"re-attached. A top's bare space sits ABOVE the worktrees — attaching it "
                f"would put the whole fleet's forks inside one — so place the work "
                f"instead, with `sb delegate --workspace {workspace}`.")
        if row["state"] in store.LIVE_STATES and row["ended_at"] is None:
            raise ValueError(
                f"{target} is already running, and an attach moves the POINTER, not the "
                f"process — its pane and its checkout would stay where they are and the "
                f"store would be claiming otherwise. Attach applies to an agent that has "
                f"not started: close it first (`sb cleanup {target}`), attach, then "
                f"`sb restore {target}`.")
        self._refuse_retiring(workspace)
        current = row["workspace"] or None
        # ALLOCATE, THEN POINT. Nothing below the try touches the row.
        if self._name_held_by(workspace) == "bare":
            # A bare space has no worktree to open, and asking herdr for one would be
            # asking it to MAKE one — the trap `_workspace_id` documents.
            facts = {"branch": None, "path": None,
                     "workspace_id": self._workspace_id(workspace)}
        else:
            try:
                facts = self._attach_workspace(workspace, base=self._inherited_base())
            except HerdrError as e:
                store.log_event(self.db, kind="attach_failed", agent=target,
                                workspace=workspace, previous=current, error=str(e))
                raise ForkFailed(workspace, self.repo, e) from None
        branch, path = facts.get("branch"), facts.get("path")
        with store.mutation(self.db):
            store.attach_workspace(self.db, target, workspace, branch=branch,
                                   checkout=path, workspace_id=facts.get("workspace_id"),
                                   commit=False)
            store.log_event(self.db, kind="attach", agent=target, workspace=workspace,
                            previous=current, branch=branch, path=path, by=me,
                            commit=False)
            told = self._mutation_signals(
                [(target, self._say("notify.attached", workspace=workspace, who=me,
                                    where=(f" Its checkout is {path}." if path else
                                           " It has no checkout of its own (bare)."),
                                    branch=(f" You are on branch `{branch}`."
                                            if branch else "")))],
                frm=me)
        # OUTSIDE the transaction: the doorbell is a herdr subprocess (see `grant`).
        self._ring_mutation_signals(told, frm=me)
        return {"agent": target, "workspace": workspace, "previous": current,
                "branch": branch, "path": path, "attached_by": me}

    def is_top(self, agent: str) -> bool:
        """Was this agent created by `sb start`? The stamp, read — never re-derived.

        `agents.is_top`, written by `_top` alone. Rows older than the column were
        backfilled once (`store._backfill_is_top`); a row that somehow still reads 0 when
        it should read 1 is a demoted top, which is why nothing here falls back to
        inferring it from `parent`/`branch` — an inference at read time is exactly the
        coincidence this column replaced.
        """
        if agent == HUMAN:
            return False                # a person is not an agent and holds no row
        row = store.get_agent(self.db, agent)
        return bool(_column(row, "is_top")) if row is not None else False

    def mints_space(self, agent: str) -> bool:
        """Does this caller's spawn get a space and worktree of its own WITHOUT ASKING?
        Precedence rule 2, and the fork rule as it has always been.

        A top does, because that is what a top is for. The human does, and an unknown
        caller does, for the same reason in both cases: neither has a space to lend, and
        the only alternative to forking is spawning into whatever checkout `sb` happened
        to run in — which DESIGN-TRUTH rules out in as many words ("It never falls back to
        Andrew's own checkout").

        Everybody else does not, by default: their spawn is a tab in their own space, and
        so is that spawn's whole subtree — unless it ASKS, which is rule 3 and D2's whole
        addition.

        **IT IS THE STAMP THAT ANSWERS THIS, and D2 is where that stops being a
        distinction without a difference.** B1 routed the question through
        `holds_capability(CAP_FORK)` on the sound ground that the answer was identical:
        `fork` was seeded from `is_top` and from nothing else, so the cap WAS the stamp
        spelled differently. D2 gives `fork` a second, weaker meaning — *may this caller
        ask for an isolated child* (rule 3's gate) — and a `fork` granted to a lead is a
        grant of exactly that. Read through the cap, this rule would swallow the new one:
        the only callers permitted to type `--isolation own` would be the callers whose
        every spawn already forks, rule 3 would be unreachable, and "default `shared`"
        would be true of nobody who could act on it. So the two questions separate here,
        each asked where it belongs: the STRUCTURAL one (no space to lend ⇒ fork anyway)
        of the stamp, and the PERMISSION one (`fork`) at the `own` request site in
        `delegate`.

        The rowless fail-open is unchanged and still load-bearing for the same reason as
        the spawn gate's: `sb start` runs against a store that has not caught up, and a
        caller we hold no row for is a caller with no space to lend.
        """
        if agent == HUMAN:
            return True                 # a person has no worktree to lend
        row = store.get_agent(self.db, agent)
        if row is None:
            return True                 # unknown provenance is not a checkout to spawn into
        return bool(_column(row, "is_top"))

    def isolates(self, me: str, *, inherited: bool, isolation: str, role: str) -> bool:
        """Does this spawn get a worktree of its own? THE FORK RULE, as one ordered
        decision (spec §2.2, three rules in this exact order).

        1. **A NAMED WORKSPACE WINS.** `--workspace <name>`, `sb start`, a workspace
           lead's placement — `inherited` is False, so nothing below is asked, WHOEVER
           the caller is. The caller has already said where this agent goes, and forking
           over that would ignore the instruction.
        1a. **A REVIEWER NEVER GETS RULE 2's FORK.** A reviewer reviews work that already
           exists (`defaults/roles/reviewer.md`: "usually a tab in the author's workspace
           on the author's branch"), so a fresh empty worktree of its own has nothing in
           it to review. Under a top — the one caller rule 2 forks unconditionally — that
           forked a reviewer away from the very changes it was spawned to read, off
           `origin/main` with none of the top's work on it. So a reviewer skips rule 2 and
           joins the caller's checkout. It still honours an explicit named workspace
           (rule 1, above) and an explicit `isolation=own` (rule 3, which this falls
           through to) — only the automatic fork is carved out.
        2. **Otherwise `inherited AND mints_space(caller)` ⇒ own**, exactly as before this
           parameter existed, INCLUDING the `inherited` guard: a caller with no space to
           lend — the top, the human, a caller we hold no row for — forks its child
           whatever the child's role or caps, because the only alternative is spawning
           into whatever checkout `sb` happened to run in.
        3. **Otherwise the explicit `isolation` parameter, default `shared`.**

        Ordered, and not independent conditions: rule 1 answers False before rule 1a is
        asked, rule 1a answers before rule 2 (a top's reviewer joins its checkout, it does
        not fork over it), and rule 2 answers True before rule 3 is asked (a top's ordinary
        spawn forks whether or not `shared` was typed, which is what "kept verbatim" means).

        The `fork` gate for rule 3 is NOT here: it is checked at the request site in
        `delegate`, on the CALLER, and only when `own` was actually asked for — so a
        caller that may not isolate is told so, rather than having its request quietly
        answered False by a predicate.
        """
        if not inherited:                       # (1) a named workspace wins
            return False
        if role == REVIEW_ROLE:                 # (1a) a reviewer joins, never forks by rule 2
            return isolation == ISOLATION_OWN   #      but an explicit `own` still isolates
        if self.mints_space(me):                # (2) kept verbatim, `inherited` guard and all
            return True
        return isolation == ISOLATION_OWN       # (3) the explicit parameter

    def worktree_branch(self, agent: str) -> Optional[str]:
        """The branch of that agent's worktree, or None if it has no worktree."""
        if agent == HUMAN:
            return None
        row = store.get_agent(self.db, agent)
        return (_column(row, "branch") or None) if row is not None else None

    def _checkout_of(self, branch: str) -> Optional[str]:
        """Where this branch is already checked out, if it is.

        `git worktree list` reports the PRIMARY checkout alongside the linked ones, which
        is what makes a workspace named for the branch you are on attach to the repo you
        are standing in rather than fail (git refuses a second checkout of one branch) or
        fork it.
        """
        out = subprocess.run(
            ["git", "worktree", "list", "--porcelain"],
            cwd=str(self.repo), capture_output=True, text=True,
        )
        if out.returncode != 0:
            return None                       # not a git repo; the herdr calls will say so
        path = None
        for line in out.stdout.splitlines():
            if line.startswith("worktree "):
                path = line[len("worktree "):]
            elif line == f"branch refs/heads/{branch}":
                return path
        return None

    def _workspace_of(self, me: str) -> Optional[str]:
        """The workspace this agent is attached to right now — resolved, not spawn-frozen.

        `store.attached_workspace` IS the workspace half of §2.3's resolver (it landed with
        workspace-as-a-resource in §2.2, under that name). Going through it rather than
        re-reading the column here keeps one reader of a pointer that `attach` may move.
        """
        return store.attached_workspace(self.db, me) if me != HUMAN else None

    def _workspace_id(self, name: Optional[str]) -> str:
        """herdr's id for a workspace we already know by name.

        Cached per process because each `sb` invocation is a fresh one; a stale id can
        therefore never outlive the call that fetched it. Failure is not fatal — the child
        still spawns, just not inside the workspace — so it is logged, not raised.

        **Looks, never creates.** This used to fall through to a plain
        `_attach_workspace`, whose create step runs `worktree create --branch <name>` — so
        asking for the id of a space that was never a checkout forked a branch for it.
        A bare space now says so in the store, and is answered from there; an unrecorded
        name gets an open-only attach, which fails harmlessly if there is nothing to open.
        """
        if not name:
            return ""
        if name in self._ws_ids:
            return self._ws_ids[name]

        wsid = ""
        if store.known_workspace(self.db, name) \
                and store.workspace_branch(self.db, name) is None:
            # A bare space: there is no worktree to attach to, and asking herdr for one
            # would be asking it to make one.
            store.log_event(self.db, kind="workspace_bare", workspace=name)
        else:
            try:
                wsid = self._attach_workspace(name, create=False)["workspace_id"]
            except HerdrError as e:
                store.log_event(self.db, kind="workspace_resolve_failed",
                                workspace=name, error=str(e))
        self._ws_ids[name] = wsid
        return wsid

    def _parent_workspace_id(self, me: str, ws: Optional[str]) -> tuple[str, bool]:
        """Where a child of `me` belongs: the herdr workspace the PARENT is in.

        An empty id means "wherever herdr is focused", which is whatever the last --focus
        touched — so a child would land in a stranger's workspace. Four answers, in
        descending order of authority:

        1. what we recorded when the parent was spawned;
        2. what herdr says about the parent's live pane;
        3. `HERDR_WORKSPACE_ID`, injected into every pane — for the human that is the
           terminal they typed in, for an agent it is where it is running;
        4. last, and only last, deriving an id from the workspace NAME.

        The first three are statements of fact about where the parent actually is. The
        fourth resolves the name as a git branch/checkout and asks herdr which workspace
        holds it — a one-to-many lookup with nothing to validate the answer, which is how
        a child of `main` (workspace w7, over the main checkout) landed in w1, the OTHER
        workspace over that same checkout. It stays only as a fallback.

        Which is why the answer comes with a second half: whether it is CONFIRMED. The
        first three tiers are statements of fact and are worth recording; tier 4 is a
        guess, good enough to aim a tab at and never good enough to write down as where
        this agent is — recorded, it would be inherited by every later child as though
        somebody had checked.
        """
        row = store.get_agent(self.db, me) if me != HUMAN else None
        if row is not None and _column(row, "workspace_id"):
            return _column(row, "workspace_id"), True

        if me != HUMAN:
            try:
                live = self.h.get_agent(me)
            except (HerdrError, AttributeError):
                live = None
            if live is not None and getattr(live, "workspace_id", ""):
                return live.workspace_id, True

        env = os.environ.get("HERDR_WORKSPACE_ID", "")
        if env:
            return env, True
        return self._workspace_id(ws), False

    def _spawn_env(self, name: str, spec) -> dict[str, str]:
        """What this agent's pane must be created with in its environment.

        `SB_AGENT` for every agent, whatever the provider. It is the identity signal
        `whoami` and the hooks fall back to, and it is strictly better than the two they
        had: `CLAUDE_CODE_SESSION_ID` is set by one provider only, and `HERDR_PANE_ID`
        names a pane, which is recycled when a pane closes. This names the agent.

        `CODEX_HOME` on top, for a codex spec only — that directory IS the codex spawn
        (`codex.write_home`), and it has to be in the pane's shell before `agent start`
        types `codex` into it.

        A pane is created once and the agent lives in it, so this is not a place to put
        anything that can change during that life.
        """
        env = {"SB_AGENT": name}
        if getattr(spec, "provider", "") == codex_mod.PROVIDER:
            env.update(codex_mod.spawn_env(name, codex_mod.home_path(name, self.repo)))
        return env

    def _tab_for(self, workspace_id: str, cwd, *,
                 env: Optional[dict] = None) -> tuple[str, str]:
        """A child belongs in its parent's workspace, not in whatever tab has focus.

        A RECORDED id, though, outlives the herdr that issued it: ids are handed out per
        herdr run, so a row written before a restart names a workspace that is simply
        gone. That is what killed `sb start` outright — the stored `main` row still said
        `wG`, and `tab create --workspace wG` fails, taking the whole spawn with it.

        Where the tab goes is a preference; that the agent starts is not. A vanished
        workspace therefore degrades to a plain tab rather than an error, and says so in
        the log so the misplacement is explainable.

        Returns the pane AND the id still worth believing — the one it was given, or ""
        once herdr has disowned it. Callers record THAT rather than the value they were
        holding before the call: clearing the id from every row and then letting the
        caller re-plant it on the row it is spawning is how a dead id survived its own
        purge and got inherited all over again.
        """
        if workspace_id and _accepts(self.h.create_tab, "workspace"):
            try:
                return (self.h.create_tab(cwd=str(cwd), workspace=workspace_id, env=env),
                        workspace_id)
            except HerdrError as e:
                if e.code != "workspace_not_found":
                    raise
                # Forget it everywhere, not just here. herdr ids are unique within a run,
                # so an id it disowns is dead for every row holding it — leaving them be
                # would make each later spawn pay the same failed call and go on claiming
                # a placement that has not been true since the restart. Cleared to NULL,
                # they fall through to the live-pane and env tiers, which are facts.
                self.db.execute(
                    "UPDATE agents SET workspace_id=NULL WHERE workspace_id=?",
                    (workspace_id,))
                self.db.commit()
                # And out of this process's own cache, for the same reason: a second
                # lookup of that workspace name would otherwise hand back the id we just
                # watched herdr disown, and pay the failed call again.
                self._ws_ids = {n: i for n, i in self._ws_ids.items() if i != workspace_id}
                store.log_event(self.db, kind="workspace_gone", workspace=workspace_id)
                workspace_id = ""
        return self.h.create_tab(cwd=str(cwd), env=env), workspace_id

    def _ready_pane(self, name: str, pane: str, cwd, *,
                    env: Optional[dict] = None) -> None:
        """Get one command through this pane's shell before `agent start` types into it —
        and, in a checkout that ships its own `sb`, pin that `bin/` on the way past.

        THE PROBLEM THIS SOLVES FIRST — and no longer solves alone. The system prompt now
        goes down as a PATH (`herdr._prompt_flags`), so the line typed here is ~300 bytes
        and this is insurance rather than the mechanism. What follows is why it was
        written, and it is still what a pane that will not answer costs.

        `agent start` types the provider CLI's entire
        command line into the pane's shell, and that line carried the whole system prompt
        as one single-quoted argument — 12KB of it. herdr accepts a pane as "an available
        shell" while zsh is still running its startup files, before the line editor is up;
        until then the tty is in CANONICAL mode, where the line discipline keeps 1024
        bytes (Darwin's MAX_CANON) and drops the rest of the line. The command lands cut
        mid-argument, inside the quote around the prompt, so the shell is left with an
        unterminated quote: a continuation prompt, and then `parse error near ')'` on the
        first parentheses in the protocol text. Nothing about the text is wrong — it is
        the same text that works everywhere else.

        Measured on a fresh non-switchboard repo, `agent start` issued at the earliest
        moment herdr would accept it: 6 of 8 panes truncated at exactly 1024 bytes; 0 of 8
        once this command had been run and confirmed first.

        A command whose output comes back is the whole proof: the shell has finished
        starting, read a line and printed an answer, so the line editor is up and the next
        thing typed is read in raw mode however long it is.

        WHY IT LOOKED REPO-SPECIFIC. This is where the `sb` pin already ran, and the pin
        only ever ran for a checkout with its own `bin/sb`. Switchboard's own worktrees
        were being warmed up by accident; every other repo took the full 12KB into a shell
        that might not be ready, which is why `sb start` in another repo failed in the
        shell before Claude ever ran.

        THE PROBLEM IT ALSO SOLVES. `sb` on PATH is one symlink per machine, pointing into the main
        checkout, and `bin/sb` resolves its own real path to decide what to import. So
        every agent in every worktree ran the main checkout's code, whatever branch it had
        checked out — an agent could not exercise its own work, and a branch's fixes were
        acceptance-tested against a build that did not contain them. Measured, not feared:
        a phase of merged fixes was found to be entirely out of force for this reason.

        THE SHAPE OF THE FIX. Nothing is installed and nothing outside this pane moves.
        The pane's shell is handed its own checkout's `bin/` at the front of PATH, once,
        before `agent start` runs the provider CLI in that same shell — so the agent, and
        every shell it spawns, inherits it. C6: the agent is not told to type `./bin/sb`,
        because an agent told that will type `sb`.

        WHY IT IS CONFIRMED. `pane run` is a write into the dark — herdr accepts the text
        whether or not the shell was at a prompt to take it — and the failure it hides is
        exactly the silent one above. So the command prints where `sb` actually resolved
        and the answer is read back; a pane that will not say costs the spawn (`SbUnpinned`)
        rather than producing an agent quietly running the wrong build.

        The marker cannot be matched off the echoed command line: what is typed contains
        the bin directory, and what comes back is `sb=<bin>/sb`, which the typed line does
        not contain.

        WHERE IT SITS. Before the name is claimed, so the seconds it can cost stay out of
        the window `status.SPAWN_GRACE` covers, and a refusal leaves no row behind.

        A checkout with no `bin/sb` — any other project — still gets the proof, with
        nothing to assert about `sb` and PATH untouched: a pane that will not answer costs
        the spawn (`PaneNotReady`) rather than taking 12KB into a shell that is not
        listening.
        """
        # THE AGENT'S OWN ENVIRONMENT, on the same line and for the same reason the PATH
        # pin is on it. `--env` at pane creation is the authoritative channel and every
        # pane switchboard creates gets it (`_spawn_env`, `_tab_for`); the one pane it
        # cannot reach is the root pane of a FORKED WORKTREE, which herdr hands back
        # ready-made and `worktree create` takes no `--env` for. That pane is reused
        # rather than paid for twice, so the export here is what covers it — and it costs
        # nothing where `--env` already did the job, because it sets the same values.
        #
        # Ahead of the PATH pin in the same command so that a shell which somehow takes
        # only part of the line still leaves the pane unproven rather than half-set: the
        # marker is at the END, and nothing is asserted until it comes back.
        exports = "".join(f"export {k}={shlex.quote(str(v))}; " for k, v in (env or {}).items())
        bin_dir = _own_sb_bin(cwd)
        if bin_dir is not None:
            quoted = shlex.quote(str(bin_dir))
            # `command -v`, not `which`: it is the shell's own resolution, which is the
            # thing being asserted. `"$PATH"` quoted, so a PATH with a space in it
            # survives.
            command = f'{exports}export PATH={quoted}:"$PATH"; echo "sb=$(command -v sb)"'
            marker = f"sb={bin_dir}/sb"
        else:
            # The same proof with nothing to claim. Split across two quoted halves for
            # the same reason the pinned marker is a resolved path: what is typed is
            # echoed back, and a marker present in the typed line would be matched off
            # the echo — which is the pane saying nothing at all. Only the shell's own
            # output joins the halves.
            command = f'{exports}echo "sb-rea""dy={name}"'
            marker = f"sb-ready={name}"
        for attempt in range(PIN_ATTEMPTS):
            try:
                self.h.prompt_pane(pane, command)
                if self.h.wait_output(pane, marker, timeout_ms=PIN_MS):
                    store.log_event(self.db,
                                    kind="sb_pinned" if bin_dir else "pane_ready",
                                    agent=name, pane_id=pane, path=str(bin_dir or ""))
                    return
            except HerdrError as e:
                store.log_event(self.db, kind="sb_pin_error", agent=name,
                                pane_id=pane, error=str(e))
            if attempt + 1 < PIN_ATTEMPTS:
                # The one failure worth retrying is a shell that had not reached its
                # prompt when the text arrived, and waiting is the whole of that fix.
                time.sleep(PIN_BACKOFF)
        if bin_dir is None:
            store.log_event(self.db, kind="pane_not_ready", agent=name, pane_id=pane)
            raise PaneNotReady(name, pane)
        store.log_event(self.db, kind="sb_unpinned", agent=name, pane_id=pane,
                        path=str(bin_dir))
        raise SbUnpinned(name, pane, str(bin_dir))

    # -- spawning --------------------------------------------------------

    @staticmethod
    def _owned_source(path: Path) -> str:
        try:
            path.resolve().relative_to(config.defaults_dir().resolve())
            return "switchboard-owned"
        except ValueError:
            return "external-to-switchboard"

    def _configured_prompt_source(self, dotted: str) -> tuple[str, str]:
        """Effective prompts.toml entry provenance, shipped or repository override."""
        section, _, name = dotted.partition(".")
        path = config.path_for("prompts_file", self.repo)
        if path is not None:
            raw = config.read_toml(path)
            if name in (raw.get(section) or {}):
                return str(path), "external-to-switchboard"
        return f"{config.defaults_dir() / 'prompts.toml'}:{dotted}", "switchboard-owned"

    def _role_prompt_source(self, role: str) -> tuple[str, str]:
        """The layer that supplied this effective role's prompt body.

        Same precedence as `config.roles`: repo markdown, repo TOML, enabled-plugin role,
        shipped role. Provenance is part of effective-instruction observability; inventing
        a `defaults/roles/` path for a prompt actually supplied by a plugin makes the
        manifest point maintainers at a file that does not exist.
        """
        role_dir = config.path_for("roles_dir", self.repo)
        if role_dir is not None:
            path = role_dir / f"{role}.md"
            if path.is_file():
                _, body = config.front_matter(path.read_text())
                if config.flatten(body):
                    return str(path), "external-to-switchboard"
        role_file = config.path_for("roles_file", self.repo)
        if role_file is not None:
            raw = config.read_toml(role_file).get(role) or {}
            if isinstance(raw, dict) and raw.get("prompt"):
                return f"{role_file}:[{role}].prompt", "external-to-switchboard"
        available = plugins_mod.available(self.repo)
        for name in sorted(set(plugins_mod.enabled(self.repo)) & set(available), reverse=True):
            path = available[name] / "roles" / f"{role}.md"
            if path.is_file():
                _, body = config.front_matter(path.read_text())
                if config.flatten(body):
                    return str(path), self._owned_source(path)
        return str(config.defaults_dir() / "roles" / f"{role}.md"), "switchboard-owned"

    def instruction_workspace(self, name: str) -> Path:
        """Read-only workspace checkout resolution for instruction previews."""
        row = store.get_workspace(self.db, name)
        if row is not None and not row["branch"]:
            raise ValueError(
                f"workspace {name!r} is bare and has no checkout to preview")
        path = (row["checkout"] if row is not None else None) or self._recorded_path(name)
        if path is None:
            raise ValueError(
                f"workspace {name!r} has no recorded checkout; omit --workspace for a "
                "generic preview")
        return Path(path)

    def _binding_segments(self, role: str, extra: Sequence[str] = (), *,
                          report: bool = True) -> list[dict]:
        """Resolved bindings with their source names, in prompt delivery order.

        Named for what it does rather than for what the bound things are currently called:
        the vocabulary above it is being reworked, and a spawn resolving its bindings is
        the part that stays true either way.

        Layered, most general first: repo defaults -> the role's own -> the caller's
        `--with`. Each layer appends (see `presets.for_role`).

        Resolved HERE rather than in the CLI, because `delegate` is the one place every
        spawn passes through. While the CLI's `delegate` branch owned this, `sb workspace
        new` and `sb start` reached `delegate` without it and their leads silently got no
        presets at all — not even the repo's every-agent bindings.

        Validated after resolution because THIS is what becomes an agent argument: a preset
        file is flattened to one line on the way out, but a repo's presets.toml can also
        name a preset that no longer flattens cleanly, and that failure should name the
        preset rather than arrive as invalid_agent_argument.

        `extra` is `explicit`: it is exactly the names a caller handed in by hand, which is
        the property the explicit-vs-bound asymmetry is about (§6). A fragment named there
        that will not load is fatal; the same fragment arriving from a binding is skipped
        with a warning, because a repo's `presets.toml` must not be able to stop every
        spawn. Threaded from `extra` rather than from the CLI's `--with` flag, so the rule
        keeps holding for any other caller that reaches delegation with names of its own.
        """
        every, per_role = presets_mod.bindings(self.repo)
        names = presets_mod.for_role(self.repo, role, extra)
        explicit = frozenset(extra)
        origins: dict[str, str] = {}
        for name in every:
            origins.setdefault(name, "global binding")
        for name in per_role.get(role, ()):
            origins.setdefault(name, f"role binding:{role}")
        for name in extra:
            origins.setdefault(name, "explicit --with")
        preset_paths = presets_mod.available(self.repo)
        plugin_paths = plugins_mod.available(self.repo)
        out = []
        for name in names:
            lines = presets_mod.resolve(
                [name], self.repo, explicit=explicit,
                on_event=self._fragment_note() if report else None)
            for line in lines:
                if name.startswith(presets_mod.SIGIL):
                    path = plugin_paths.get(name.removeprefix(presets_mod.SIGIL))
                    source = str(path / "agent.md") if path is not None else name
                    ownership = self._owned_source(path) if path is not None else "external-to-switchboard"
                elif name in preset_paths:
                    path = preset_paths[name]
                    source = str(path)
                    ownership = self._owned_source(path)
                else:
                    source = "literal --with"
                    ownership = "external-to-switchboard"
                out.append({
                    "kind": "binding",
                    "binding": name,
                    "source": source,
                    "condition": origins[name],
                    "ownership": ownership,
                    "included": True,
                    "text": validate.line(
                        line, "preset text", max_len=validate.MAX_PROMPT),
                })
        return out

    # -- the two things a spawn carries that are not prompt text ------------
    #
    # `_binding_segments` above is the end of the STANDING PAYLOAD. Everything below is
    # inventory: what the previewed agent would be ABLE to do, and what it would be TOLD
    # later. Neither is a fragment in `rendered`, and that is exactly why both were
    # missing — the manifest was built around the concatenation and stopped where the
    # concatenation stops. Spec §8 names both ("capability seed and later grants",
    # "relevant guidance and lifecycle state"), and a prompt inventory that lists only the
    # text an agent is handed at second zero describes about half of what reaches it.

    def _preview_capabilities(self, role: str, *, parent: str, name: Optional[str]) -> dict:
        """What the previewed spawn would be able to do, and where each half comes from.

        Read through `seed_for`, so this is THE SEED THE SPAWN WOULD ACTUALLY WRITE rather
        than a second derivation of it. A spawn seeds the child its FULL role template now
        (§2.1) — the spawner's own set no longer narrows it — so the seed and the raw
        template are the same set for a non-top preview, and who the parent is changes it
        only through the `is_top` stamp (`sb start`'s `MAIN`-for-`HUMAN`).

        `top` is DERIVED, because a preview has no stamp to read: `sb start` is the only
        path that stamps one (`_top`) and it always spawns `MAIN` for `HUMAN`, so that
        pair is the top's shape and nothing else is. It is reported as a field rather than
        assumed silently — a reader who thinks the answer is wrong can see which answer
        the seed was computed from.

        LATER GRANTS are real whenever `--name` happens to name an agent this store has. A
        grant is a ROW, not a template property (`sb grant`, irrevocable, provenance and
        all), so the only honest way to preview one is to read the rows of an agent that
        has some; for the ordinary nameless preview there are none, and an empty list says
        that rather than letting the seed pass for the whole story.
        """
        is_top = role == MAIN and parent == HUMAN
        template = roles_mod.template_capabilities(self.roles, role, is_top, self.repo)
        seed = self.seed_for(role, is_top)
        # A STAMPED TOP'S SET IS NOT ITS ROLE FILE'S (§2.0, `roles.TOP_CAPABILITIES`): it is
        # fixed in python, unlayerable, and pointing a reader at `roles/dispatcher.md` for
        # it would send them to edit a file that cannot change the answer.
        role_source, role_owner = (
            ("switchboard.roles.TOP_CAPABILITIES (fixed; not layerable)", "switchboard-owned")
            if is_top else self._role_capability_source(role))
        out = {
            "top": is_top,
            "template": sorted(template),
            "template_source": role_source,
            "template_ownership": role_owner,
            # Who is spawning, kept for context. It no longer narrows the seed — a spawn
            # seeds the full template (§2.1) — so there is no "withheld by spawner" set here.
            "spawner": parent,
            "seed": list(seed),
            "grants": [],
            "held": list(seed),
            "delegable_only": [],
            "live": False,
        }
        # An existing row overrides the whole derivation: what an agent under this name may
        # do NOW is a fact, and a preview standing beside a fact should report the fact. Only
        # an explicitly named agent is looked up — the nameless preview (`name is None`) never
        # reads live rows, so it cannot inherit some unrelated agent's capabilities by accident.
        held = self.held_for(name) if name is not None else None
        if held is not None:
            passable_now = self.passable_for(name) or set()
            out["live"] = True
            out["held"] = sorted(held)
            out["delegable_only"] = sorted(passable_now - held)
            out["grants"] = [
                {"capability": r["cap"], "granted_by": store._value(r, "granted_by"),
                 "held": bool(r["held"]), "reason": store._value(r, "reason")}
                for r in store.capability_rows(self.db, name)
                if store._value(r, "granted_by")
            ]
        return out

    def _role_capability_source(self, role: str) -> tuple[str, str]:
        """Which layer supplied this role's capability bundle.

        Not `_role_prompt_source`: that one follows the PROMPT BODY, and a repo may state a
        role's bundle in `roles.toml` while the prose still comes from a markdown file (or
        the other way round). Same precedence as `config.roles`, asked about the field this
        manifest is actually reporting.
        """
        def states_a_bundle(fields) -> bool:
            # BOTH SPELLINGS, because `config._bundled` accepts both: a repo file still
            # saying `delegate = true` is stating this role's bundle just as much as one
            # naming `capabilities`, and a source read that only saw the modern spelling
            # would credit the shipped file for a bundle the repo actually decided.
            return isinstance(fields, dict) and ("capabilities" in fields
                                                 or "delegate" in fields)

        def front(path: Path) -> dict:
            return config.front_matter(path.read_text())[0] if path.is_file() else {}

        role_dir = config.path_for("roles_dir", self.repo)
        if role_dir is not None and states_a_bundle(front(role_dir / f"{role}.md")):
            return str(role_dir / f"{role}.md"), "external-to-switchboard"
        role_file = config.path_for("roles_file", self.repo)
        if role_file is not None:
            if states_a_bundle(config.read_toml(role_file).get(role)):
                return f"{role_file}:[{role}]", "external-to-switchboard"
        available = plugins_mod.available(self.repo)
        for plug in sorted(set(plugins_mod.enabled(self.repo)) & set(available), reverse=True):
            path = available[plug] / "roles" / f"{role}.md"
            if states_a_bundle(front(path)):
                return str(path), self._owned_source(path)
        return str(config.defaults_dir() / "roles" / f"{role}.md"), "switchboard-owned"

    def _guidance_segments(self, role: str, caps: Collection[str]) -> list[dict]:
        """The ledger rows this agent could ever hear, and which of them fire at turn one.

        THE LEDGER IS NOT IN THE SPAWN PROMPT and that is its whole design (`guidance.py`):
        a rule is bought by the agent the state describes, at the turn it describes it. So
        these are never concatenated into `rendered` — they are a second list, and the
        `included` flag here means "would be delivered on this agent's FIRST turn", not
        "is in the standing payload".

        FOUR KEYS, three of them answerable at spawn-preview time and one not. The manifest
        says which is which per row rather than dropping the rows it cannot decide:

        * `role` — resolvable, and a row keyed on ANOTHER role is left out entirely. It is
          not part of this agent's inventory in any state it can reach.
        * `holds`/`lacks` — resolvable against the capability set this same preview just
          computed, which is the join that makes the two halves of this change one change.
          A row excluded by it is still listed: capabilities GROW (`sb grant`), so
          "excluded by the seed" is a statement about now, not about ever.
        * `command` — the rule fires under one `sb` verb's own output (`cli._state_output`)
          and never at turn start, so it is real but not a first-turn delivery.
        * `when` — DETERMINISTIC over live store facts (children, worktrees, mail) that a
          spawn preview has no agent to ask. Reported turn-conditional with the clauses
          spelled out, rather than guessed at from "a fresh agent has no children".
        """
        mine = set(caps)
        repo_ids = self._repo_guidance_ids()
        shipped = str(config.defaults_dir() / "guidance.toml")
        repo_file = config.path_for("guidance_file", self.repo)
        out = []
        for rule in guidance.ledger(self.repo):
            if rule.role and role not in rule.role:
                continue
            keys = []
            if rule.role:
                keys.append(f"role:{'|'.join(rule.role)}")
            if rule.command:
                keys.append(f"command:{rule.command}")
            keys += [f"holds {c}" for c in rule.holds]
            keys += [f"lacks {c}" for c in rule.lacks]
            keys += [f"{fact} {op} {value}" for fact, op, value in rule.when]
            # NAMED, not just refused. "Excluded" alone sends the reader back to the
            # ledger to work out which key shut the row out — and the answer is the other
            # half of this same manifest, so it costs nothing to say it here. It is read
            # off the set above, which is the LIVE one for an agent that exists and the
            # seed for a preview, so a delegable-only `fork` correctly keeps a row out:
            # the gate asks what the agent HOLDS.
            missing = [c for c in rule.holds if c not in mine]
            blocking = [c for c in rule.lacks if c in mine]
            capable = not missing and not blocking
            if not capable:
                why = ("does not hold " + ", ".join(missing)) if missing else ""
                why += ("; " if why and blocking else "")
                why += ("holds " + ", ".join(blocking)) if blocking else ""
                resolution = f"excluded by this agent's capabilities: {why}"
            elif rule.when:
                resolution = "turn-conditional: live store facts, no agent to ask yet"
            elif rule.command:
                resolution = f"command-conditional: fires under `sb {rule.command}`"
            else:
                resolution = "resolved at spawn: delivered on the first turn"
            local = rule.id in repo_ids
            out.append({
                "kind": "guidance",
                "rule": rule.id,
                "source": (str(repo_file) if local and repo_file is not None
                           else f"{shipped}:{rule.id}"),
                "condition": "; ".join(keys) or "every agent, every turn",
                "ownership": "external-to-switchboard" if local else "switchboard-owned",
                "included": capable and not rule.when and not rule.command,
                "resolution": resolution,
                "channel": ("command output" if rule.command
                            else "turn-start hook (UserPromptSubmit)"),
                "category": rule.category,
                "repeat": rule.repeat,
                "text": f"{guidance.MARK} {rule.text}",
            })
        return out

    def _repo_guidance_ids(self) -> set:
        """Rule ids this repo's own ledger declares — provenance for a JOINED table.

        `guidance.ledger` merges shipped rows with the repo's and a `Rule` carries no
        source field, so the only way to say which file a row came from is to ask the repo
        file which ids it names. Cheap (`config.read_toml` caches on mtime) and it stays
        right for the `"!reset"` case, where the shipped rows are gone and every surviving
        id is the repo's.
        """
        p = config.path_for("guidance_file", self.repo)
        if p is None:
            return set()
        return {raw.get("id") for raw in (config.read_toml(p).get("rule") or [])
                if isinstance(raw, dict) and raw.get("id")}

    def _lifecycle_segments(self, *, is_top: bool, task: Optional[str]) -> list[dict]:
        """The messages this agent gets LATER — every `[notify]` doorbell, plus the
        placeholder task a spawn with no work hands over.

        These are the other half of "what actually reaches an agent" and they reach it the
        way a message does: tagged (`broker.tag`, `guidance.MARK`'s sibling promise),
        one at a time, at a moment the spawn cannot know. So the text is shown WITH ITS
        PLACEHOLDERS UNFILLED — `{who}`, `{cap}` — because filling them would mean
        inventing a granter and a capability, and an inspection tool that invents its
        inputs is worse than one that says it cannot resolve them.

        The KEYS come from the effective `prompts.toml` rather than a list in this file, so
        a repo that adds a doorbell sees it here; the CONDITIONS come from
        `LIFECYCLE_PROMPTS` at the top of this module, which is the one half that cannot be
        derived — when a message is sent is a fact about the code that sends it, not about
        the file holding its wording. A key that table has never heard of is still listed,
        as a repository-added notification, rather than dropped.

        The two task placeholders ARE resolvable, and this is the only place the manifest
        says which one a taskless spawn would get: `sb start` hands over `start_task`, a
        `sb delegate` with no task hands over `delegate_task`, and a spawn that carries a
        task gets neither (`_first_task`).
        """
        effective = config.prompts(self.repo)
        out = []
        for key, when in LIFECYCLE_PROMPTS:
            section, _, entry = key.partition(".")
            table = effective.get(section) or {}
            if entry not in table:
                continue                      # a repo reset it away; nothing is delivered
            source, ownership = self._configured_prompt_source(key)
            included = (task is None and key == ("spawn.start_task" if is_top
                                                 else "spawn.delegate_task"))
            out.append({
                "kind": "lifecycle", "prompt": key,
                "source": source, "condition": when, "ownership": ownership,
                "included": included,
                "resolution": ("resolved at spawn: this spawn's first message" if included
                               else "turn-conditional: sent when the event happens"),
                "channel": ("first user message" if key.startswith("spawn.")
                            else "tagged message (`[sb: from ...]`)"),
                "text": table[entry],
            })
        seen = {k for k, _ in LIFECYCLE_PROMPTS}
        for entry, text in sorted((effective.get("notify") or {}).items()):
            if f"notify.{entry}" in seen:
                continue
            source, ownership = self._configured_prompt_source(f"notify.{entry}")
            out.append({
                "kind": "lifecycle", "prompt": f"notify.{entry}",
                "source": source, "condition": "sent by a repository-added notification",
                "ownership": ownership, "included": False,
                "resolution": "turn-conditional: switchboard ships no sender for this key",
                "channel": "tagged message (`[sb: from ...]`)", "text": text,
            })
        return out

    def effective_instructions(
        self, *, role: str = DEFAULT_ROLE, name: Optional[str] = None, parent: str = HUMAN,
        model: Optional[str] = None, as_prompt: Optional[str] = None,
        with_: Sequence[str] = (), workspace: Optional[str] = None,
        path: Optional[Path] = None, task: Optional[str] = None,
        untitled: bool = False, owns_task: bool = False, direct: bool = False,
        _report_bindings: bool = False,
    ) -> dict:
        """Render the real spawn instruction assembly without creating an agent.

        This is development observability, not a second composition path: ``delegate``
        consumes these same ordered segments. External provider/account instructions are
        named as boundaries because switchboard cannot inspect their contents.

        THREE LISTS, and they are three because what reaches an agent arrives on three
        different channels (spec §8). `segments` is the standing payload and the only one
        `rendered` is built from — that identity is what makes this a preview of the real
        assembly rather than a description of it. `capabilities` is what the spawn would
        make the agent ABLE to do, which is not text at all and so had nowhere to go in a
        list of fragments. `just_in_time` is what it would be TOLD later: ledger rows
        resolved at the turn they apply to, and the lifecycle messages sent when their
        event happens. Neither of the last two is concatenated into anything, and
        `included` on a `just_in_time` row means "delivered on this agent's first turn",
        not "in the standing prompt" — a row's `resolution` says which of the two it is
        and why.
        """
        requested_role = role
        # `name is None` is the ordinary nameless preview: show a placeholder identity but do
        # NOT read a live agent's rows for it. Only an explicitly given name previews a real
        # agent's held capabilities — otherwise a bare `sb instructions --role X` would leak
        # the caps of whatever agent happened to be named after the old default placeholder.
        display_name = name if name is not None else "preview"
        resolved_role = roles_mod.get(self.roles, role, self.repo)
        role = resolved_role.name
        spec = resolved_role.spec(model)
        where = Path(path or self.repo)
        identity_source, identity_owner = self._configured_prompt_source("spawn.identity")
        roles_source, roles_owner = self._configured_prompt_source("spawn.roles")
        workspace_source, workspace_owner = self._configured_prompt_source("spawn.workspace")
        menu_source, menu_owner = self._configured_prompt_source("spawn.operator_menu")
        role_source, role_owner = self._role_prompt_source(role)
        protocol_path = config.path_for("protocol_file", self.repo)
        protocol_source = str(protocol_path) if self._protocol_override and protocol_path \
            else str(config.defaults_dir() / "protocol.md")
        protocol_owner = "external-to-switchboard" if self._protocol_override \
            else "switchboard-owned"

        segments = [
            {"kind": "protocol", "source": protocol_source,
             "condition": "always", "ownership": protocol_owner,
             "included": True, "text": self._protocol()},
            {"kind": "identity", "source": identity_source,
             "condition": "always", "ownership": identity_owner,
             "included": True,
             "text": self._say("spawn.identity", name=display_name, role=role, parent=parent)},
            {"kind": "role-vocabulary", "source": roles_source,
             "condition": "always", "ownership": roles_owner,
             "included": True,
             "text": self._say("spawn.roles", roles=", ".join(sorted(set(self.roles) - {MAIN})))},
        ]
        segments.append({
            "kind": "workspace", "source": workspace_source,
            "condition": "workspace is present", "ownership": workspace_owner,
            "included": bool(workspace),
            "text": (self._say("spawn.workspace", workspace=workspace, path=where)
                     if workspace else ""),
        })
        untitled_source, untitled_owner = self._configured_prompt_source("spawn.untitled_task")
        segments.append({
            "kind": "untitled-task", "source": untitled_source,
            "condition": "the agent's task has no title", "ownership": untitled_owner,
            "included": untitled,
            "text": self._say("spawn.untitled_task") if untitled else "",
        })
        owner_source, owner_owner = self._configured_prompt_source("spawn.task_title")
        segments.append({
            "kind": "task-title", "source": owner_source,
            "condition": "the agent owns its task", "ownership": owner_owner,
            "included": owns_task,
            "text": self._say("spawn.task_title") if owns_task else "",
        })
        skills, menu = self._operator_menu() if role == MAIN else ([], "")
        segments.append({
            "kind": "operator-menu", "source": menu_source,
            "condition": "dispatcher role and non-empty operator registry",
            "ownership": menu_owner, "included": bool(skills),
            "text": self._say("spawn.operator_menu", menu=menu) if skills else "",
        })
        prompt = as_prompt if as_prompt is not None else resolved_role.prompt
        segments.append({
            "kind": "ad-hoc-prompt" if as_prompt is not None else "role-prompt",
            # Named in the label, so an agent reading an instruction it wants to argue with
            # can say which role's file it came out of. `--as` carries no role: the prompt
            # is the caller's own text and naming a role beside it would credit a file that
            # contributed nothing.
            **({} if as_prompt is not None else {"role": role}),
            "source": "literal --as" if as_prompt is not None else role_source,
            "condition": "non-empty prompt",
            "ownership": ("external-to-switchboard" if as_prompt is not None else role_owner),
            "included": bool(prompt), "text": prompt or "",
        })
        # A researcher spawned by the top dispatcher was spawned on the person's own
        # instruction and is read directly, so it is nudged to report in its own chat and
        # `sb ask human` rather than write a notes file and `done` back up the tree. Placed AFTER
        # the role prompt on purpose: researcher.md unconditionally tells every researcher to
        # write that file and name its path, so the nudge has to be the LAST word and to say
        # out loud that it relaxes the rule just given, rather than contradicting it silently
        # from above (a fix over `spawn.researcher_direct`'s original pre-role position).
        # `is_top(parent)` reads the spawner's stamp on the live path; on a nameless preview
        # the parent defaults to HUMAN, which is not top, so the segment shows as a
        # not-included conditional boundary there.
        direct_source, direct_owner = self._configured_prompt_source("spawn.researcher_direct")
        direct = role == RESEARCHER_ROLE and (direct or self.is_top(parent))
        segments.append({
            "kind": "researcher-direct", "role": role, "source": direct_source,
            "condition": "researcher role started by the top dispatcher or by `sb new`",
            "ownership": direct_owner, "included": direct,
            "text": self._say("spawn.researcher_direct") if direct else "",
        })
        segments.extend(self._binding_segments(role, with_, report=_report_bindings))
        # The writing rules, LAST and unconditional. Last because nothing may read as an
        # override of it: a role prompt or a preset that happens to be chatty about how to
        # phrase something sits above it, not after it. Unconditional because the skill it
        # comes from says "Must always apply" and disables its own model invocation, so
        # there is no state to condition on and no turn to wait for — see the entry on
        # `spawn.unslop` in defaults/prompts.toml for why it is not a preset or a guidance
        # row.
        unslop_source, unslop_owner = self._configured_prompt_source("spawn.unslop")
        segments.append({
            "kind": "unslop", "source": unslop_source,
            "condition": "always", "ownership": unslop_owner,
            "included": True, "text": self._say("spawn.unslop"),
        })

        # The labels come FIRST because the concatenation is built out of them (INV-62,
        # `labelled_segments`). Numbering the rows after joining them was fine while the
        # join threw the structure away; it is not while the join is what carries it.
        labels = config.prompts(self.repo).get(SEGMENT_LABELS) or {}
        for order, segment in enumerate(segments, 1):
            segment["order"] = order
            segment["characters"] = len(segment["text"])
            segment["label"] = segment_label(segment, labels)
            segment["flattening"] = "single-line fragment, delivered under its own heading"
        active = labelled_segments(segments)
        if spec.provider == codex_mod.PROVIDER:
            delivery = ("private CODEX_HOME/AGENTS.md; one `## ` heading per segment, "
                        "blank line between them")
            rendered = codex_mod.render_instructions(active)
        else:
            delivery = ("--append-system-prompt-file; one `## ` heading per segment, "
                        "blank line between them")
            rendered = herdr_mod.render_instructions(active)
        capabilities = self._preview_capabilities(role, parent=parent, name=name)
        just_in_time = (self._guidance_segments(role, capabilities["held"])
                        + self._lifecycle_segments(is_top=capabilities["top"], task=task))
        for order, segment in enumerate(just_in_time, 1):
            segment["order"] = order
            segment["characters"] = len(segment["text"])
            # NOT the standing prompt's flattening note. These are already one line each —
            # `config.flatten` runs at load for both ledger rows and prompt entries — and
            # they are never joined to anything, so saying "before provider assembly"
            # here would describe an assembly they do not go through.
            segment["flattening"] = ("already one line; delivered on its own, "
                                     "never concatenated")
        return {
            "resolved": {"role": role, "requested_role": requested_role,
                         "tier": spec.tier, "provider": spec.provider,
                         "model": spec.model, "effort": spec.effort},
            "delivery": {"standing_instructions": delivery,
                         "initial_task": "separate first user message",
                         "just_in_time": "turn-start hook, command output, or a tagged "
                                         "message — never part of the standing prompt",
                         "characters": len(rendered)},
            "segments": segments,
            "capabilities": capabilities,
            "just_in_time": just_in_time,
            "rendered": rendered,
            "task": task,
            "external_boundaries": [
                {"source": "provider and account system instructions",
                 "ownership": "external-to-switchboard", "inspectable": False},
                {"source": "provider repository-instruction discovery outside this payload",
                 "ownership": "external-to-switchboard", "inspectable": False},
                {"source": "separately delivered initial task",
                 "ownership": "external-to-standing-prompt", "inspectable": task is not None},
                {"source": "later conversation history",
                 "ownership": "external-to-standing-prompt", "inspectable": False},
            ],
        }

    def _fragment_note(self) -> Callable[..., None]:
        """What `presets.resolve` does with a fragment it dropped or cut.

        Everything is logged; only the skip is printed. A skipped fragment means an agent
        was spawned without an instruction somebody's `presets.toml` says it should have
        had, and the one line naming the plugin is the only signal that happened — the
        spawn itself succeeds, which is the whole point of skipping. A truncation is a
        note for whoever edits `agent.md` next, and printing it on every spawn would train
        the reader to ignore both.
        """
        def note(*, kind: str, plugin: str, **payload) -> None:
            store.log_event(self.db, kind=kind, plugin=plugin, **payload)
            if kind == "fragment_skipped":
                print(f"sb: {payload['reason']} — skipped, so this agent is spawning "
                      f"without it", file=sys.stderr)
        return note

    def _fork_for(self, name: str, *, parent: str, base: Optional[str] = None) -> dict:
        """Give this child a worktree of its own. The branch is the agent's NAME.

        No prefix and no suffix: the name is already unique (`agents.name` is the primary
        key), already legal as a branch, and already short. Anything else would be a
        second identity for the same agent, and two names for one thing is how a workspace
        stops being findable by the one everybody uses.

        An existing branch of that name is REFUSED, not attached to — see `BranchTaken`.

        What it forks FROM is the parent's own branch — see `_inherited_base`, and the
        note the parent gets when that branch has uncommitted work the fork leaves behind.

        EVERY other failure refuses the spawn too, and this used to be the opposite: a
        herdr with no `worktree create`, a repo that is not a repo, a disk that is full
        all returned None, and the child spawned in its parent's space with only a
        `fork_failed` row to say a fork had been wanted. For a child of a top-level
        orchestrator that space is the human's own checkout, so the degraded outcome was
        an agent writing where somebody else's uncommitted work lives — which is not a
        smaller version of what was asked for, and is exactly as unrecoverable as reusing
        a branch. The caller is told instead; see `ForkFailed`, and DESIGN-TRUTH's "A fork
        that fails refuses the spawn and tells the parent."
        """
        # THE TWO GUARDS `sb workspace new` USED TO HOLD, and its deletion moved here.
        # Neither is covered by the branch check below: that refuses because a BRANCH
        # exists, which is a different fact from either of these.
        #
        # A workspace mid-teardown is not somewhere to fork into — its checkout may be
        # gone by the time the child gets there.
        self._refuse_retiring(name)
        if self._name_held_by(name) == "bare":
            # One name is one workspace (`_name_held_by`). Forking under a name a
            # top-level orchestrator already holds over the main checkout would give one
            # record two checkouts — the confusion `agents.branch` exists to end.
            raise ValueError(
                f"the name {name!r} already belongs to a dispatcher's space "
                f"over the main checkout, which has no checkout of its own — one name is "
                f"one workspace. Spawn this agent under another name."
            )
        if self._branch_exists(name):
            raise BranchTaken(name)
        inherited = base is None and self._inherited_base() != BASE_BRANCH
        base = base or self._inherited_base()
        # Asked BEFORE the fork, because that is when it is still true, and only when the
        # answer means something: a fork from `origin/main` was never going to carry this
        # checkout's edits and nobody thought it would.
        dirty = self._uncommitted() if inherited else 0
        try:
            ws = self._attach_workspace(name, base=base)
        except HerdrError as e:
            store.log_event(self.db, kind="fork_failed", agent=name, parent=parent,
                            error=str(e))
            raise ForkFailed(name, self.repo, e) from None
        # WHO MINTED IT, recorded once. `_attach_workspace` cannot know: it is reached by
        # a lookup and by a fork alike, and only the fork has a parent to name.
        #
        # THIS WRITE IS ALSO THE WORKTREE COUNT (D4, spec §2.2). Grouping it by
        # `created_by` is the whole of "open-worktree count per lead"
        # (`store.open_worktree_counts`), which is why no counter and no new column were
        # added for it: the fact was already being recorded here.
        #
        # A worktree count is surfaced by status and the guidance ledger owns its soft
        # threshold. There is deliberately nothing here to count, compare or refuse: a
        # 20-way fan-out still forks twenty times, which is the specified behaviour.
        store.record_workspace(self.db, ws["workspace"], ws["path"] or None,
                               branch=ws.get("branch"), base_ref=ws.get("base"),
                               created_by=parent)
        store.log_event(self.db, kind="fork", agent=name, parent=parent,
                        workspace=ws["workspace"], branch=ws.get("branch"),
                        path=ws["path"], base=ws.get("base"),
                        base_fallback=ws.get("base_fallback"),
                        inherited=inherited, dirty=dirty)
        if inherited:
            # The parent is the only one who can act on this, and it is reading stderr
            # right now — the same channel a skipped fragment uses. Silence here is how a
            # parent comes to believe a child can see work the child has never had.
            print(f"sb: {name} forked from {base!r} — your branch, not {BASE_BRANCH}",
                  file=sys.stderr)
            if dirty:
                print(f"sb: {dirty} uncommitted file(s) in your checkout did NOT go with "
                      f"it — a fork carries commits, not a working tree. Commit and "
                      f"respawn if {name} needs them", file=sys.stderr)
        return ws                # `delegate` links this worktree's config on its way past

    def _inherited_base(self) -> str:
        """What a delegated child forks FROM: the branch this checkout is on.

        A fork used to start at `origin/main` unconditionally, so an orchestrator working
        on a branch got children that had never seen that branch — which made a change to
        fleet behaviour untestable by the fleet doing it, since every agent it spawned ran
        the old code. A child now starts from its parent's work.

        The parent's branch is read from the CHECKOUT (`_here`), not from a row: this runs
        in the parent's cwd, and the fork only happens at all when the parent has no
        worktree of its own — so the branch it is standing on is the only record of what
        it is working on. There is nothing to pass and nothing to remember (C6).

        Two cases fall back to `BASE_BRANCH`, and neither is an exception to the rule:

          - the checkout is on `main` already, where inheriting means `origin/main` —
            except we take the REMOTE one, freshly fetched, rather than however stale the
            local `main` is. A top orchestrator starting fresh work therefore forks from
            today's main exactly as it always has, which is what DESIGN-TRUTH's "A
            workspace forks from `origin/main` by default." describes.
          - a detached HEAD, which has no branch to inherit and nothing to name.

        Nothing overrides this any more: the `--base` flag went when `sb workspace new`
        did, and the two rules above are the whole answer to what a fork starts from.
        """
        here = self._here()
        if here is None:                          # detached: no branch to inherit
            return BASE_BRANCH
        local_base = BASE_BRANCH.partition("/")[2] or BASE_BRANCH
        return BASE_BRANCH if here in (BASE_BRANCH, local_base) else here

    def _uncommitted(self) -> int:
        """Tracked files in THIS checkout with changes a fork cannot carry.

        Inheriting a branch is not inheriting a working tree: `git worktree add` starts at
        a COMMIT, so anything merely saved here stays here. Counting rather than listing,
        because the number is the whole decision — commit first, or spawn anyway.

        Tracked files only. Untracked ones do not travel either, but a checkout with stray
        scratch files in it is the normal state of a checkout, and a warning that fires on
        every spawn is a warning nobody reads (C6 again, from the other side).
        """
        out = self._git("status", "--porcelain", "--untracked-files=no")
        return len([ln for ln in (out or "").splitlines() if ln.strip()])

    def _branch_exists(self, branch: str) -> bool:
        """Is there already a branch of this name?

        Local heads only, and on purpose: a remote-tracking `origin/<name>` is not a
        branch in this repo, and `git worktree add` would fork a fresh local branch from
        the base regardless — refusing on it would block a name whose only claim is that
        somebody once pushed it.

        A repo git cannot answer for answers False, which lets the fork proceed to herdr
        and fail there with a message about the real problem.
        """
        return bool(self._git(
            "show-ref", "--verify", "--quiet", f"refs/heads/{branch}", check=True))

    def delegate(
        self,
        task: Optional[str] = None,     # omitted = spawn now, task arrives by message
        *,
        role: str = DEFAULT_ROLE,
        as_prompt: Optional[str] = None,
        name: Optional[str] = None,      # the FINAL name, verbatim — internal callers only
        topic: Optional[str] = None,     # what this agent is FOR; composed into the name
        model: Optional[str] = None,
        with_: Sequence[str] = (),      # NAMES to bind (or literal lines) — see below
        me: Optional[str] = None,
        workspace: Optional[str] = None,
        branch: Optional[str] = None,
        workspace_id: Optional[str] = None,     # "" is "there is none", not "work it out"
        cwd: Optional[str] = None,
        pane: Optional[str] = None,
        isolation: str = ISOLATION_SHARED,      # own|shared — see `isolates`
        handoff: Optional[str] = None,  # what the receiver needs to know; rides the task
        emit_guidance: bool = True,             # prose output; false for JSON callers
        awaiting_task: bool = False,    # `task` is a placeholder; nobody has asked yet
        is_top: bool = False,           # `sb start` only — see `_top`
        about: Optional[str] = None,    # `--about`: the job in one line, for `sb web`
        join_task: Optional[str] = None,    # `--task`: the task to join, else a new one
        stage: Optional[str] = None,        # `--stage`: for the branch the helper works on
        needs_stage: bool = False,          # refuse an agent with its own branch that gave none
        base: Optional[str] = None,         # what its worktree forks from, else the caller's branch
        request: Optional[tuple] = None,    # `sb new`: (request id, job number, the person's text)
    ) -> str:
        me = me or self.whoami()
        self.require_capability(me, CAP_SPAWN)
        self._plan_stage(me, stage, must=needs_stage)
        self.landing = stages.Landing()
        stage = stage and stages.parse(stage)
        # THE MEMORY GATE, before anything is created — a refusal here leaves no pane, no
        # worktree and no row behind (`capacity`). A top is a human's `sb start`; not gated.
        if not is_top:
            refused = capacity_mod.refusal(self.repo)
            if refused:
                store.log_event(self.db, kind="spawn_refused_memory", agent=me)
                raise ValueError(refused)
        # A TASKLESS SPAWN IS AN IDLING CHILD, not a refusal (#145). A parent that is about
        # to be handed the real context — the human said "spawn it, I will tell it" — has
        # only a topic to type, and while `task` was required it typed the topic AS the
        # task; the child then read a bare topic label as an instruction and started
        # executing it before the context arrived. So the placeholder path `sb start`
        # already had is opened to `delegate` too: the child spawns holding an instruction
        # to wait, and `awaiting_task` keeps that row out of STALLED until the first
        # message clears it (`store.put_message`).
        #
        # Guarded on `task` being empty rather than applied unconditionally, because
        # `_top` computes its own placeholder and passes `awaiting_task=True` alongside a
        # non-empty `task` — running `_first_task` over that would answer False and undo it.
        if not (task and task.strip()):
            task, awaiting_task = self._first_task("spawn.delegate_task", None)
        # THE HANDOFF RIDES THE ASSIGNMENT, never the standing prompt (§11 layer 3, and
        # #327's separation): what the receiving agent needs to know is about THIS job, and
        # the standing payload is what is true from turn one. So it is joined to the first
        # user message — including to the taskless spawn's placeholder, where a child
        # waiting for its real instruction can still be told what it is walking into.
        if handoff and handoff.strip():
            task = with_handoff(task, handoff)
        if isolation not in ISOLATIONS:
            raise ValueError(
                f"isolation is {' or '.join(ISOLATIONS)}, not {isolation!r}: `own` gives "
                f"this child a worktree and branch of its own, `shared` (the default) "
                f"spawns it in your own checkout.")
        # THE `own` GATE, at the request site and nowhere else. On the CALLER: the
        # question is whether the agent doing the asking may mint a space at all, which is
        # what `fork` means once D2 has split it off the stamp (`mints_space`, `isolates`).
        # Asked before precedence rather than
        # inside `isolates`, so that a caller who may not isolate hears a refusal instead
        # of having its request silently answered by a predicate — including on the paths
        # where rule 1 or rule 2 would have decided anyway.
        if isolation == ISOLATION_OWN:
            self.require_capability(me, CAP_FORK)
        r = roles_mod.get(self.roles, role, self.repo)
        # What was TYPED is not necessarily what this agent is: a retired name resolves
        # through `[vocabulary] role_aliases` to the role that replaced it, and `r.name` is
        # the answer. Taken here, once, so the identity fragment, the generated name, the
        # preset bindings and the stored row all agree with the prompt the agent actually
        # got — an agent told it is an `orchestrator`, given a lead's prompt and filed as
        # neither is three answers to one question.
        role = r.name
        in_task = None if is_top else self._task_to_join(me, join_task)
        if me == HUMAN and not (name or topic or about):
            topic = UNTITLED
        name = name or self._compose_name(role, topic)
        self.delivery_note = None       # this spawn's caveat, not the last one's

        # A CODEX TIER IS STICKY DOWN THE TREE. A DeepSeek agent that delegates without
        # repeating `--model deepseek` would otherwise hand its child the CHILD ROLE's own
        # tier — an ordinary Claude agent underneath an agent that is meant to have none,
        # and the whole subtree off DeepSeek from the first spawn down.
        #
        # Scoped to `codex_provider` tiers, deliberately. A claude tier says which model to
        # think with, and that is the spawning caller's business, not its children's; a
        # codex tier says which HARNESS the agent runs on and which provider answers it,
        # which is what a caller means for its whole subtree when it asks for it.
        # `codex_provider` being set is the only bit in the data model that tells those two
        # apart, so it is the bit this reads — never the string "deepseek", so a second
        # codex-provider tier inherits without touching this. It is read together with
        # `provider`, because `codex_provider` is accepted on any tier and ignored off
        # codex: a hand-written `provider = "claude"` tier that also sets it is a claude
        # tier, and must not go sticky on the strength of a key nothing reads.
        #
        # `agents.tier` is the caller's own `--model` override, the same column and the
        # same read `restore` does, and the child records what it inherited (`tier=model`
        # at the claim below) — which is what carries the pin past the first generation.
        if model is None:
            mine = _column(store.get_agent(self.db, me), "tier")
            if mine:
                mine_spec = r.stored_spec(mine)
                if mine_spec.provider == codex_mod.PROVIDER and mine_spec.codex_provider:
                    model = mine

        # RESOLVED BEFORE ANY PANE EXISTS, which is earlier than it looks like it needs to
        # be and is the whole of the pane-environment problem. herdr fixes a pane's
        # environment when its shell is launched and `agent start` has no `--env` at all,
        # so a codex agent's `CODEX_HOME` has to be decided before the fork below, not at
        # the spawn call at the end. An unwired provider still raises at `cli_args()`
        # rather than here, which is where the message can still say what is wrong.
        spec = r.spec(model)
        if model is not None:
            model = spec.tier
        env = self._spawn_env(name, spec)

        # A child inherits its parent's workspace unless told otherwise, so a whole
        # delegation subtree stays inside one worktree without anyone passing it down.
        inherited = workspace is None
        ws = self._workspace_of(me) if inherited else workspace
        # The parent's branch comes with the parent's workspace, and only with it: an
        # agent placed in a workspace by NAME is told which branch that is (or told
        # nothing, and is bare). Reading the branch off the name instead would hand a bare
        # space the checkout of a worktree space that shares its name — which is the
        # confusion `agents.branch` exists to end.
        if branch is None and inherited:
            branch = self.worktree_branch(me)

        # THE FORK RULE, now three ordered rules and living in `isolates` — a named
        # workspace, else the caller's own space-minting, else what this spawn ASKED for.
        # A new space and worktree are still forked whenever the CALLER IS A TOP, and an
        # inheriting spawn that asks for nothing is still a tab in the caller's own space,
        # and so is that spawn's whole subtree. What is new is only that `isolation=own`
        # can reach the same fork from a caller that is not a top (#163-B) — a `fork`-
        # holding lead may now mint an isolated child, which is the whole unblock.
        # Role-agnostic as before: a researcher that only reads gets its own tree when
        # a top spawns it, because "it will not write" is a claim about the future, and the
        # one bare space in the model — the top's, over the human's main checkout — is the
        # one place a wrong claim costs somebody's uncommitted work.
        #
        # It used to read `not self.has_worktree(me)` — worktree POSSESSION — and that is
        # the phase-5 bug. The two facts coincide for the agents that happen to exist (a
        # top is bare, everyone else forked), which is the only reason it looked right; but
        # `branch IS NULL` also means "deliberately bare read-only task", and such an agent
        # is not a top and must not mint a space. Proved live: a non-root worktree-less row
        # delegated and its child forked a whole new space, exactly as a top's would.
        # `mints_space` reads the `is_top` STAMP instead, which is written by `_top` and by
        # nothing else.
        #
        # The human answers True and so forks, which is the same rule and not an exception
        # to it — a child of a person is a child of somebody with no tree to lend, and the
        # alternative is a spawn in the person's own checkout. So does a caller we have no
        # row for, for the same reason: unknown provenance is not permission to write into
        # whatever directory `sb` was run in.
        #
        # Only on the INHERITED path. A caller that named a workspace — `sb start`, a
        # workspace lead, `sb delegate --workspace <name>` — has already said where this
        # agent goes, and forking over that would ignore the instruction.
        #
        # A fork that fails RAISES (`ForkFailed`) rather than returning nothing, so there
        # is no path from here to "spawned in the parent's checkout after all" — and that
        # path now has a wider audience, because a non-top asking for `own` reaches it too.
        #
        # The shared write fan-out nudge is delivered through the guidance ledger after
        # this child is claimed and seeded, immediately before the provider spawn. This
        # placement keeps the warning JIT without putting a second warning mechanism in
        # the fork rule. Nothing caps or refuses a fan-out either way (spec §2.2).
        if isolation == ISOLATION_OWN and not inherited:
            # Rule 1 already decided, and it decided the other way. Said out loud on the
            # channel the fork notes use, because a request that was silently outranked is
            # how a caller comes to believe a child is isolated when it is sharing.
            print(f"sb: --isolation own ignored for {name}: it was placed in workspace "
                  f"{ws!r} by name, and a named workspace wins", file=sys.stderr)
        if self.isolates(me, inherited=inherited, isolation=isolation, role=role):
            forked = self._fork_for(name, parent=me, base=base)
            ws, branch = forked["workspace"], forked["branch"]
            workspace_id = workspace_id or forked["workspace_id"]
            cwd = cwd or forked["path"]
            # A freshly forked workspace already has an idle shell; spending a tab on top
            # of it leaves an empty pane behind forever.
            #
            pane = pane or forked["pane_id"]

        if cwd:
            where = Path(cwd)
        elif ws:
            where = Path(self._recorded_path(ws) or self.repo)
        else:
            where = self.repo

        # The development renderer and the live spawn consume one assembly path. This is
        # what keeps an audit of the former from becoming a plausible reconstruction of
        # the latter. Only included segments reach the provider; inactive conditional
        # boundaries remain visible in the renderer.
        manifest = self.effective_instructions(
            role=role, name=name, parent=me, model=model, as_prompt=as_prompt,
            with_=with_, workspace=ws, path=where, task=task,
            untitled=not (is_top or (in_task["title"] if in_task else about)),
            owns_task=not is_top and not (in_task and tasks.of_agent(self.db, me)),
            direct=request is not None,
            _report_bindings=True)
        prompts = labelled_segments(manifest["segments"])

        self.link_config(where)     # a worktree must see repo-local config (roles.toml)
        # `confirmed` is what decides whether this id gets WRITTEN DOWN below. A caller
        # that named one is stating a fact (it just opened that workspace); a derived one
        # is only a fact for the first three tiers.
        if workspace_id is None:
            wsid, confirmed = self._parent_workspace_id(me, ws)
        else:
            wsid, confirmed = workspace_id, True
        if not pane:
            pane, wsid = self._tab_for(wsid, where, env=env)

        # Before the claim, so a pane that will not answer costs no row and no name, and
        # so the wait stays outside the window `status.SPAWN_GRACE` covers.
        self._ready_pane(name, pane, where, env=env)

        task_id = in_task["id"] if in_task else None
        if not in_task and not is_top:
            task_id = tasks.create(self.db, title=about, by=me)

        # Claim the name BEFORE herdr is asked to start anything. `agents.name` is a
        # PRIMARY KEY, and that index is the only arbiter two concurrent spawners share —
        # so the insert has to come first and be the thing that decides who wins. Doing it
        # afterwards (spawn, then record) is what raced: both openers spawned, both wrote,
        # and one of them lost with a bare IntegrityError out of the middle of a spawn.
        #
        # `state='working'` with no session id yet: the row is a claim, and it is filled in
        # below. `pane_id` is set from the start so the claim can be told apart from a husk
        # — a row with neither pane nor session is a dead run's leftovers and is safe to
        # replace, whereas this one belongs to a spawn that is happening right now.
        claim = dict(
            name=name, role=role, parent=(None if me == HUMAN else me), task=task,
            cwd=str(where), workspace=ws, branch=branch,
            # Recorded, not re-derived later: this is the id its own children inherit —
            # which is exactly why only a confirmed one goes down. A guess written here
            # is indistinguishable from a fact by every reader after it.
            workspace_id=(wsid if confirmed else None) or None,
            pane_id=pane, awaiting_task=awaiting_task, is_top=is_top,
            # The TIER NAME the caller gave, recorded with the claim rather than derived
            # again later: `restore` has only the row to work from, and re-resolving the
            # tier from `role` alone is what silently dropped this override on the agent's
            # second life. NULL when no `--model` was given, which is the row saying "no
            # override" rather than saying nothing.
            tier=model,
            about=about,
            task_id=task_id,
            request_id=request and request[0], request_job=request and request[1],
        )
        claimed = store.claim_agent(self.db, **claim)
        if not claimed and self._spawn_husk(name):
            # THE NAME-REUSE CARVE-OUT. The one row that may hold this name and not be
            # somebody is the husk a previous spawn's failure left below — evidence, not
            # an owner, and `claim_agent`'s `INSERT OR IGNORE` cannot tell the two apart.
            # Drop it and claim again, the same replacement `_top` makes for a husk of
            # its own. Check-then-act, so two spawners can both find the
            # husk — but the second claim is still the arbiter, and the loser is refused
            # below exactly as before.
            self._release_name(name)
            claimed = store.claim_agent(self.db, **claim)
        if not claimed:
            if task_id and not in_task:
                tasks.discard(self.db, task_id)
            raise AgentNameTaken(name)

        # SEED THE CAPABILITY SET, from the role and the stamp this claim just wrote. After
        # the claim rather than inside it, because the claim is the arbiter two concurrent
        # spawners share and it stays one statement; a spawn that dies in between leaves a
        # row whose seed is NULL, and that row reads exactly as every row written before
        # this existed does — derived from the same two facts, same answer.
        # A spawn seeds the child its full role template (§2.1) — the spawner's own set no
        # longer narrows it — so the seed is a plain template read. The result is still
        # PERSISTED on the row because `restore` reseeds from it: a NULL there would derive,
        # and a legacy row narrowed before this change must come back as it was written, not
        # re-widened to the current template.
        store.seed_capabilities(self.db, name, self.seed_for(role, is_top))

        # A SHARED WRITE FAN-OUT IS A JIT GUIDANCE MOMENT. The child is claimed and seeded
        # before the provider is started, so the existing ledger fact can see the candidate
        # alongside any earlier shared writers. Ask through guidance.deliver rather than
        # inventing a warning path; the command footer below shares its cursor, so a rule
        # said here is not repeated after the spawn. `--isolation own` is an explicit choice
        # that must suppress this nudge even when older shared writers remain live.
        if emit_guidance and isolation != ISOLATION_OWN:
            try:
                if CAP_WRITE_TRACKED in store.held_capabilities(self.db, name):
                    nudge = guidance.deliver(self.db, me, command="delegate", repo=self.repo)
                    if nudge:
                        print(nudge)
            except Exception:                         # noqa: BLE001 — guidance never gates spawn
                pass

        # `model` is a TIER name (`sb delegate --model strong`), not a model id, and it
        # only overrides which tier — the table still decides what that tier means.
        #
        # The SPEC goes down beside the flags rather than instead of them. For claude the
        # flags are still the whole of it; for codex there are no flags to speak of — the
        # model, the effort, the sandbox, the hooks and the protocol text all travel in a
        # private per-agent directory instead, and the adapter needs the spec itself to
        # know which of the two it is building (`Herdr._codex_args`). `cwd` for the same
        # branch: a codex home pre-seeds directory trust for the exact checkout the agent
        # will stand in.
        try:
            agent = self.h.start_agent(
                name, pane, prompts=prompts, spec=spec,
                model_args=spec.cli_args(), cwd=Path(where),
            )
        except Exception as e:
            # Leave a HUSK, not nothing. Deleting the row gave the name back and threw
            # the attempt away with it: herdr spent real effort over `SPAWN_ATTEMPTS`
            # tries and failed loudly, and afterwards nothing on the board, in the store
            # or in the log said this agent had ever been asked for — which is no answer
            # at all for a caller who backgrounded the spawn and came looking later.
            #
            # `failed` with no pane and no session is the shape `_top`
            # already read as "a dead run's leftovers, safe to replace", and the claim
            # above carves the same rule out for this name — so the name is no more held
            # against a later attempt than it was, and the failure survives as a fact.
            store.update_agent(self.db, name, pane_id=None)
            store.set_state(self.db, name, GONE_STATE)
            if task_id and not in_task:
                tasks.discard(self.db, task_id)
            store.log_event(self.db, kind="spawn_failed", agent=name, parent=me,
                            role=role, pane_id=pane, error=str(e))
            raise
        store.update_agent(self.db, name, session_id=agent.session_id or None,
                           terminal_id=agent.terminal_id, pane_id=agent.pane_id or pane)
        # The spawn is real now — and it may have taken long enough (a retried `agent
        # start`) that a `status.collect` in the gap reaped the claim out from under it.
        # Say so unconditionally rather than checking first: `working, not ended` is what
        # this row is, whoever wrote what to it while we were waiting on herdr.
        store.mark_spawned(self.db, name)
        # The spawn as it happened, for the history view and for metrics derived later:
        # the parent/child edge, role, tier, what bound to it, where it runs, the task in
        # full, and the session id that locates its transcript (which is never copied).
        if request and request[2]:
            store.log_event(self.db, kind=stages.YOU_ASKED, task_id=task_id, text=request[2])
        store.log_event(self.db, kind="delegate", agent=name, parent=me, role=role,
                        task_id=task_id, about=about,
                        workspace=ws, tier=model, branch=branch, cwd=str(where),
                        isolation=isolation, with_=list(with_) or None,
                        custom_prompt=bool(as_prompt), task=task,
                        handoff=handoff or None,
                        awaiting_task=bool(awaiting_task), stages=True,
                        session_id=agent.session_id or None)
        if task_id:
            tasks.joined(self.db, name)
        if handoff and handoff.strip():
            store.log_event(self.db, kind="handoff", agent=me, to=name, body=handoff.strip(),
                            via="delegate")
        # EVERY agent opens with the tree beside it, not just the top-level
        # orchestrator `sb start` makes: `delegate` is the one place every spawn
        # passes through, so this is the one place the board can be opened without
        # a second path to drift from the first. Split before the task is delivered,
        # so the agent's first draw is already at its final width — the same width
        # `sb start`'s board gets, because there is only one.
        #
        # The pane herdr actually put the agent in, not the one we asked for — the
        # same value the row above was updated with.
        self._open_board(name, agent.pane_id or pane, cwd=str(where))
        # THE SPAWN IS NOT DONE UNTIL THE TASK IS IN. `agent start` retries and raises
        # loudly, but the first task used to go down as a bare `agent prompt` — one
        # unverified call that can paste without submitting or never arrive, after which
        # `delegate` returned the name as if all of it had worked. That is how a fan-out
        # reports six agents and starts two, and it cost this project roughly eight agents
        # in one session. `deliver` re-sends until the task is confirmed to have landed.
        #
        # And the proof it is confirmed BY is the child's own transcript, not anything
        # herdr says about it: a Claude Code still showing its workspace trust dialog eats
        # the prompt and changes state anyway, which passed the previous confirmation for
        # three of four agents in one cold fan-out. `where`, not the row's cwd — the row
        # has only just been written and this is the same value that went into it.
        # The clock the except path's transcript check reads from. Taken here, before the
        # first send, because `deliver`'s own `sent` is private to it and this is within
        # a hair of it — well inside `task_arrived`'s clock slop.
        sent = time.time()
        try:
            # The proof is the child's own record of the text, whichever provider wrote
            # it. Without the codex branch a codex task that landed on the first send
            # cannot be confirmed at all, so it is re-sent the full three times and done
            # three times over — found by the spike, and idempotent only by luck that
            # time.
            self.h.deliver(
                name, task,
                proof=lambda since: self._task_arrived(name, str(where), task, since),
            )
        except HerdrError as e:
            # UNCONFIRMED IS NOT FAILED. The proof is the child's own transcript and the
            # child flushes it when it feels like it — 35 s late, measured, under the load
            # a six-way fan-out makes. So this exception says one thing only: no send could
            # be confirmed. It does not say the agent has nothing, and treating the two as
            # the same is how a spawn came to stamp `failed` over a row one second after
            # the agent wrote `done` into it, and to tell its caller to respawn the work
            # and force-close the pane.
            #
            # So ask the questions that CAN separate them, all cheap and all about what
            # the agent has actually done: is the task in its transcript, has it reported
            # anything, is it running a turn. Any one of them is an agent that took
            # something — a spawn's pane has nothing else to be doing — and this stays a
            # caveat on a returned name rather than a success, because what it says is
            # that no SEND could be confirmed in time, which is still true.
            alive = self._took_a_turn(name, task=task, cwd=str(where), since=sent)
            if alive:
                self._capture_session_id(name, cwd=str(where), task=task, since=sent)
                store.log_event(self.db, kind="task_unconfirmed", agent=name, parent=me,
                                role=role, pane_id=agent.pane_id or pane, alive=alive,
                                error=str(e))
                self.delivery_note = (
                    f"{name}'s delivery was not confirmed — {e.message}. But {alive}, so "
                    f"it most likely took the task and nothing has been closed or "
                    f"respawned. Check with `sb inspect {name}` before you act as though "
                    f"it did or did not: a second agent on the same work costs as much as "
                    f"none"
                )
                self._save_spawn_stage(me, name, stage, where)
                return name
            # Nothing to show for it: not running, nothing reported. A started agent with
            # no task is not a success, so it is not recorded as one.
            # `failed` and NOT a husk — the pane and the session stay on the row, because
            # something is genuinely sitting in that pane and whoever reads this needs to
            # be able to look at it, close it, or restore it. The husk carve-out above
            # tests for neither being present, so this row is never silently replaced.
            store.set_state(self.db, name, GONE_STATE)
            store.log_event(self.db, kind="task_undelivered", agent=name, parent=me,
                            role=role, pane_id=agent.pane_id or pane, error=str(e))
            raise TaskUndelivered(name, e) from None
        self._capture_session_id(name, cwd=str(where), task=task, since=sent)
        self._save_spawn_stage(me, name, stage, where)
        return name

    # -- stages ------------------------------------------------------------

    def _plan_stage(self, me: str, stage: Optional[str], *, must: bool = True,
                    links: Sequence[str] = (), tid: Optional[str] = None) -> stages.Landing:
        """What this command's `--stage` will set. Refuses before anything is written."""
        return stages.plan(self.db, me, stage=stage, cwd=self.repo, must=must, links=links,
                           tid=tid)

    def _save_spawn_stage(self, me: str, child: str, stage: Optional[str], where) -> None:
        """Save the stage named with a spawn on the child's branch, once it has started."""
        if not stage:
            return
        self.landing = stages.plan(self.db, child, stage=stage, cwd=where)
        if self.landing.stage:
            with store.mutation(self.db):
                store.log_event(self.db, kind=stages.SPAWNED, agent=me, commit=False,
                                task_id=tasks.of_agent(self.db, child), spawned=child,
                                **stages.save(self.db, self.landing))
            self._post_comments(self.landing.prs)

    def _post_comments(self, urls: Sequence[str]) -> None:
        """Bring pull request comments up to date. What could not be done joins the notes."""
        self.landing.notes += pr_comment.push(self.db, urls, self.repo)

    def update(self, text: str, *, more: Optional[str] = None, stage: Optional[str] = None,
               me: Optional[str] = None) -> stages.Landing:
        """`sb update`: one entry on the timeline. Nobody is told and nothing waits."""
        self.landing = stages.update(self.db, me or self.whoami(), text, more=more,
                                     stage=stage, cwd=self.repo)
        self._post_comments(self.landing.prs)
        return self.landing

    # -- the return path: folding a finished child's branch back in ------

    def merge(self, child: str, *, me: Optional[str] = None) -> dict:
        """Fold ONE finished child's branch into the CALLER's own branch (§2.2).

        THE MISSING HALF OF `isolation=own`. A fork gives a child a worktree and a branch;
        until this verb there was no way back off that branch except pushing it and opening
        a pull request by hand, which put a human gate in the middle of a lead's own
        working loop.

        **Incremental, one child at a time.** Merge the three that have finished now and
        the fourth later, against the result. There is deliberately no batch form: batching
        made assembly wait for the last child, and the "collect everything, open one PR"
        shape it replaced is what §9.3's declined partition-by-disjoint-files existed to
        make safe. One branch is ever being applied, so there is no set to partition and no
        order to choose.

        **ASSEMBLY, NOT LANDING.** It writes to exactly one branch — the caller's own,
        already checked out in the caller's own workspace, so there is no scratch clone —
        and it never pushes, never touches `main`, and opens no pull request. Landing the
        assembled branch is the second act, it happens once, and it is a pull request like any
        other. That is also why this sits OUTSIDE the merge gate and bypasses nothing: a
        verb that reaches no push and no PR reaches nothing gated. One PR at the end
        survives for free — every child folds into the same branch, so that branch still
        lands as one change.

        **The side-effect class is checked on the CHILD, not the caller.** This is the
        sb-mediated chokepoint for that class (§2.1), and the question it asks is whether
        the agent that PRODUCED the branch was allowed to produce it. Per-child rather than
        per-batch, which is strictly the better shape: one refused child no longer refuses
        everybody else's work along with it.

        **WHICH capabilities is data.** `write-tracked` is the shipped INSTANCE, not the
        rule: what is required here is whatever `[capabilities.side_effects]` declares at
        the `merge` boundary, so a deploy repo that mints `deploy = ["merge"]` in its own
        settings file is enforced by this same call, with subtree-scoped grants and the same
        fail-closed grant path, and no structural change anywhere. Priced as substrate
        generality and NOT as a security control: there is no filesystem chokepoint in sb,
        so this is post-hoc on the sanctioned path — an agent with its own `git` can push a
        branch by hand, and the shipped protocol tells it to.

        **A real conflict spawns ONE integrator**, for that one merge, and the merge is left
        in progress for it to finish in this checkout. At most one integrator is ever
        resolving into the branch because at most one branch is ever being applied, so "who
        reconciles two integrators that both touched the lockfile?" has no shape to arise
        in. The caller carries on with the next child once the integrator is done — against
        the resolved result.
        """
        me = me or self.whoami()
        row = store.get_agent(self.db, child)
        if row is None:
            raise ValueError(
                f"no agent named {child!r} — `sb merge` names the CHILD whose branch you "
                f"are folding in, and `sb status` lists yours.")
        branch = self.worktree_branch(child)
        if not branch:
            # A `shared` child worked in the caller's own checkout, on the caller's own
            # branch: its work is already here, and there is nothing to fold. Said as a
            # fact rather than raised as a fault — this is the DEFAULT isolation, so it is
            # the answer most children have, and it is not a mistake to have asked.
            raise ValueError(
                f"{child} has no branch of its own — it worked in your checkout "
                f"(isolation `shared`), so its tracked work is already on your branch and "
                f"there is nothing to merge. Only an `--isolation own` child has a branch "
                f"to fold back.")
        # THE CHILD'S CAPABILITIES, not the caller's. Re-worded, because
        # `_capability_refusal` speaks about the agent it was asked about and the agent
        # being refused here is not the one reading the message.
        #
        # THE CLASS, NOT THE ONE STRING (E4). What is required here is whatever this repo
        # declares at the `merge` boundary — `write-tracked` as shipped, plus a `deploy` or
        # a `publish` a repo minted for itself. Same call, same message shape, same log
        # event: generalizing this cost a loop, which is the claim §2.1 makes about the
        # substrate being more general than the instance built on it.
        for cap in self.side_effect_capabilities(BOUNDARY_MERGE):
            try:
                self.require_capability(child, cap)
            except ValueError as e:
                store.log_event(self.db, kind="merge_refused", agent=me, child=child,
                                branch=branch, reason=cap)
                raise ValueError(
                    f"{child} does not hold `{cap}`, so its branch is not work sb will "
                    f"fold in: {e} Grant it and re-run if that was wrong, or take what you "
                    f"need from {branch!r} by hand.") from None

        where, into = self._merge_into(me)
        if into == branch:
            raise ValueError(
                f"{child} is on your own branch {into!r} — nothing to merge into itself.")
        blockers = self._merge_blockers(where)
        if blockers:
            # NO STASH, and that is the point of the refusal rather than an omission. A
            # lead's non-isolated children share this very checkout (DESIGN-TRUTH:
            # "Children share a lead's worktree by default"), so what is uncommitted in it is
            # very likely not the caller's, and
            # stash-and-pop would be taking somebody else's work sideways through a merge.
            # Names the files, because "commit first" is only actionable if you can see
            # what you would be committing.
            store.log_event(self.db, kind="merge_refused", agent=me, child=child,
                            branch=branch, reason="dirty", files=blockers[:20])
            raise ValueError(
                f"your checkout has uncommitted changes, so nothing will be merged into "
                f"{into!r} on top of them:\n  "
                + "\n  ".join(blockers[:20])
                + (f"\n  ... and {len(blockers) - 20} more" if len(blockers) > 20 else "")
                + f"\nCommit them (or discard them) and run `sb merge {child}` again. sb "
                  f"does NOT stash: your other children share this checkout, and their "
                  f"work is not yours to move.")

        before = (self._git_at(where, "rev-parse", "HEAD").stdout or "").strip()
        proc = self._git_at(where, "merge", "--no-edit", "-m",
                            f"sb merge {child} ({branch}) into {into}", branch)
        conflicts = self._conflicted(where)
        if proc.returncode == 0:
            after = (self._git_at(where, "rev-parse", "HEAD").stdout or "").strip()
            status = "merged" if after != before else "up-to-date"
            store.log_event(self.db, kind="merge", agent=me, child=child, branch=branch,
                            into=into, status=status, commit=after)
            return {"child": child, "branch": branch, "into": into, "path": str(where),
                    "status": status, "conflicts": [], "integrator": None}
        if not conflicts:
            # Not a conflict — an unrelated history, a would-be-overwritten untracked file,
            # a broken repo. Nothing here can be resolved by reading a `<<<<<<<`, so no
            # integrator is spawned for it; the checkout is put back the way it was found
            # and git's own sentence is the report.
            self._git_at(where, "merge", "--abort")
            store.log_event(self.db, kind="merge_failed", agent=me, child=child,
                            branch=branch, into=into, error=(proc.stderr or "").strip())
            raise ValueError(
                f"git refused to merge {branch!r} into {into!r} and this is not a "
                f"conflict, so there is nothing for an integrator to resolve — your "
                f"checkout is unchanged:\n{(proc.stderr or proc.stdout or '').strip()}")

        # A REAL CONFLICT: one integrator, for this one merge. The merge is deliberately
        # left IN PROGRESS in this checkout — that is the state the resolution happens in,
        # and aborting it first would throw away the very thing the integrator is for.
        try:
            integrator = self.delegate(
                self._integrator_task(child, branch, into, where, conflicts),
                role=DEFAULT_ROLE, topic=f"merge {child}", me=me,
                emit_guidance=False)
        except Exception as e:
            # We could not spawn, so nobody is coming to finish it: leave no half-merged
            # checkout behind for the next command to trip over.
            self._git_at(where, "merge", "--abort")
            store.log_event(self.db, kind="merge_conflict", agent=me, child=child,
                            branch=branch, into=into, files=conflicts[:20],
                            integrator=None, error=str(e))
            raise ValueError(
                f"merging {branch!r} into {into!r} conflicted in "
                f"{', '.join(conflicts[:20])} and the integrator could not be spawned "
                f"({e}) — the merge has been aborted and your checkout is unchanged.") \
                from None
        store.log_event(self.db, kind="merge_conflict", agent=me, child=child,
                        branch=branch, into=into, files=conflicts[:20],
                        integrator=integrator)
        return {"child": child, "branch": branch, "into": into, "path": str(where),
                "status": "conflict", "conflicts": conflicts, "integrator": integrator}

    def _merge_into(self, me: str) -> tuple:
        """(the caller's checkout, the caller's branch) — or a refusal.

        `sb merge` writes to ONE branch and it is the caller's own, so a caller that has no
        branch of its own has nowhere to put the work and is told so instead of having a
        branch chosen for it. That refusal is also what keeps the verb off `main`: the two
        callers with no branch are the human, standing in the primary checkout, and a top
        orchestrator, whose bare space is laid over that same checkout.

        The store says which branch, and the checkout is asked to CONFIRM it: a row that
        disagrees with HEAD means somebody has moved the checkout under us, and merging into
        whatever is checked out there would write to a branch nobody named.
        """
        into = self.worktree_branch(me)
        if not into:
            raise ValueError(
                "you have no branch of your own to merge into — `sb merge` folds a child's "
                "work into the CALLER's branch, and never into main. Run it from the "
                "workspace whose branch should carry the change (a lead in its own "
                "worktree), not from a bare space over the main checkout.")
        local_base = BASE_BRANCH.partition("/")[2] or BASE_BRANCH
        if into in (BASE_BRANCH, local_base):
            # Belt and braces: a workspace CAN be named for the base branch (opening `main`
            # attaches the primary checkout rather than forking it), and that is the one way
            # a row's own branch is main.
            raise ValueError(
                f"your checkout is on {into!r} and `sb merge` never writes to the base "
                f"branch — assembling work happens on a branch of your own, and landing it "
                f"is the separate, gated step.")
        row = store.get_agent(self.db, me)
        where = Path(_column(row, "cwd") or "") if row is not None else Path("")
        if not str(where):
            where = Path(self._recorded_path(self._workspace_of(me)) or self.repo)
        head = (self._git_at(where, "rev-parse", "--abbrev-ref", "HEAD").stdout or "").strip()
        if head == "HEAD":                       # detached: no branch name to compare
            head = ""
        if head != into:
            raise ValueError(
                f"your row says you are on {into!r} but {where} is on "
                f"{head or 'a detached HEAD'} — nothing was merged. Whatever moved that "
                f"checkout has to be sorted out first; sb will not pick the branch for you.")
        return where, into

    def _merge_blockers(self, where) -> list:
        """What is uncommitted in the caller's checkout, as git prints it.

        TRACKED files only (`--untracked-files=no`), matching `_uncommitted`: a checkout
        with stray scratch files in it is the normal state of a checkout, and a refusal
        that fires on every merge is a refusal nobody can act on. Untracked files that a
        merge would genuinely overwrite are refused by git itself, and that refusal is
        reported verbatim.
        """
        out = self._git_at(where, "status", "--porcelain", "--untracked-files=no")
        return [ln.rstrip() for ln in (out.stdout or "").splitlines() if ln.strip()]

    def _conflicted(self, where) -> list:
        """The files git has left with conflict markers — the test for a REAL conflict.

        A non-zero `git merge` is not the same question: it also covers unrelated
        histories, a dirty index and a repo that is not there, none of which an integrator
        can resolve by reading the file.
        """
        out = self._git_at(where, "diff", "--name-only", "--diff-filter=U")
        return sorted({ln.strip() for ln in (out.stdout or "").splitlines() if ln.strip()})

    def _integrator_task(self, child: str, branch: str, into: str, where,
                         conflicts: list) -> str:
        """What the one integrator is told. It is a merge that is ALREADY IN PROGRESS in a
        checkout it is being spawned into, so the task says where the state is, what is
        conflicted, and the two things it must not do — because a resolution that pushes or
        opens a PR turns assembly into landing and steps around the gate this verb is
        careful to leave standing.
        """
        listed = "\n".join(f"  {f}" for f in conflicts[:40])
        more = f"\n  ... and {len(conflicts) - 40} more" if len(conflicts) > 40 else ""
        return (
            f"Resolve a merge conflict. `git merge {branch}` (the branch of the finished "
            f"agent {child}) into {into} is IN PROGRESS, unfinished, in {where} — that is "
            f"the checkout you are in. Conflicted files:\n{listed}{more}\n"
            f"Resolve each one on its merits, keeping both sides' intent; `git add` them "
            f"and commit the merge. If it genuinely cannot be resolved, `git merge --abort` "
            f"and say so in your summary — do not invent a resolution. Do NOT push, do NOT "
            f"open a pull request, and do not touch any branch other than {into}: this is "
            f"assembly on your parent's own branch, and landing it is a separate step that "
            f"is not yours.")

    def _capture_session_id(self, name: str, *, cwd: str, task: Optional[str],
                            since: float) -> None:
        """Record the session the delivery proof just found, before the agent runs `sb`.

        `session_id` has exactly one writer that fires in practice — `_claim_session`,
        off the agent's OWN first `sb` command. herdr's `agent start` reply carries none
        on the installed version, so between spawn and that first command the row has no
        session at all, and an agent that never runs one (killed, interrupted, or simply
        never needing to report) has none for its whole life. `sb restore` cannot bring
        back an agent it cannot name a session for: two were permanently lost that way in
        the 2026-08-16 outage, one of them a root dispatcher.

        The window closes here because `deliver` has just proved the task landed by
        finding it in the child's transcript — the id is already in hand, and until now
        it was thrown away. Not a new guess: content-matching is the only signal that
        tells siblings apart, since `delegate` shares one cwd between a parent and all
        its children.

        Best effort, and deliberately so. This runs after the spawn has already
        succeeded; a scan that comes back empty or a store that refuses the write leaves
        the row exactly as it was before — no worse than every spawn before this — and
        must not turn a live agent into a raised exception on its caller.
        """
        if not task:
            return
        try:
            a = store.get_agent(self.db, name)
            if a is None or a["session_id"]:
                return           # herdr answered after all, or the agent beat us to it
            # The codex answer to the same question, and a different scan because there is
            # no shared bucket to disambiguate: a codex agent's rollouts are in a home
            # nobody else writes to, so the newest one under it IS this agent's — no
            # content match needed, and none possible, since the task text reaches the
            # rollout only after the turn has begun.
            #
            # The FALLBACK, not the main route: the hook payload carries the id from the
            # first turn onwards and `hooks._claim_session` records it there. This covers
            # the spawn whose hooks never fired at all, which for codex is a real case —
            # an untrusted hook is skipped silently.
            sid = (codex_mod.newest_session_id(name, self.repo, since=since - 5.0)
                   if codex_mod.is_codex_agent(name, self.repo)
                   else output.matched_transcript(cwd, task, since=since))
            if not sid:
                return
            store.update_agent(self.db, name, session_id=sid)
            store.log_event(self.db, kind="session_captured", agent=name, session_id=sid)
        except Exception:
            return

    def _task_arrived(self, name: str, cwd: Optional[str], text: str,
                      since: Optional[float]) -> bool:
        """Is `text` in this agent's OWN transcript, written since `since`?

        One question, two record shapes, and the reason it is a method rather than a call
        each site makes for itself. Claude Code's transcript is found from the agent's
        CWD; a codex agent's rollouts live in its private CODEX_HOME, which is found from
        its NAME. Three places ask this — the spawn's proof, the interrupt's proof, and
        `_took_a_turn` — and only the first was given the codex branch, so for the other
        two a codex agent got a proof that can only ever answer no. That is worse than no
        proof at all: `deliver` re-sends until confirmed, so an interrupt that landed on
        the first send is typed three times and then raised as `Undeliverable` anyway.
        """
        if codex_mod.is_codex_agent(name, self.repo):
            return codex_mod.task_arrived(name, text, since=since, cwd=self.repo)
        return bool(cwd) and since is not None and output.task_arrived(
            cwd, text, since=since)

    def _took_a_turn(self, name: str, *, task: Optional[str] = None,
                     cwd: Optional[str] = None,
                     since: Optional[float] = None) -> Optional[str]:
        """Has this freshly spawned agent done anything at all? -> why we think so.

        The question that separates a lost task from an unflushed transcript, and it is
        asked of the agent's own actions rather than of any clock. A spawn's pane has one
        thing in it and nothing to do but the task it was sent, so:

        - the task text in the child's own transcript, written since the send, is the
          agent having taken the words themselves. Asked FIRST because it is the
          strongest of the three and the same evidence `deliver`'s own proof trusts —
          the delivery deadline expiring means only that nobody was looking at the
          moment it landed. Measured in the incident this exists for: the proof hit
          disk at 00:16:32.619Z and the spawn gave up at 00:16:33.475Z, 0.9 s later,
          over an agent that was working.
        - a row that says `done` was written BY THE AGENT, through `sb` — it
          cannot have reported an end it never ran to. This is the case that mattered
          most: the row that was overwritten with `failed` had a `done` on it, one second
          old, with a summary of the work.
        - herdr reporting `working` is a turn in flight. It does not prove the text
          arrived (a startup dialog can move an agent without it), which is exactly why
          the caller keeps this as a caveat rather than a confirmation.

        `failed` is deliberately NOT in the second list: `status._record_gone` writes it
        for an agent that vanished, so it is a verdict about the agent, not a report from
        it. None means none of them holds — nobody is doing that work as far as we can
        tell.
        """
        if task and since is not None and self._task_arrived(name, cwd, task, since):
            return "the task is in its own transcript, it just landed late"
        a = store.get_agent(self.db, name)
        if a is not None and a["state"] in FINISHED:
            return f"it has since reported {a['state']} itself"
        # Asked of herdr directly and not through `_agent_states`, whose one-probe-per-
        # process cache may have been filled before this agent existed.
        try:
            live = self.h.get_agent(name)
        except HerdrError:
            live = None                  # a herdr that cannot answer proves nothing
        if live is not None and live.state == WORKING:
            return "herdr reports it is running a turn"
        return None

    def _spawn_husk(self, name: str) -> bool:
        """Is the row under this name the leftovers of a spawn that failed?

        `failed`, no pane, no session — what `delegate`'s except path writes, and the
        same shape `_top` replaces. Every other row under a name is somebody: a claim
        mid-spawn carries a pane, an agent that ran carries a session,
        and a `failed` row with either of those is a real agent `status` reaped, whose
        pane may still be open and whose session `sb restore` can still bring back.
        """
        a = store.get_agent(self.db, name)
        return (a is not None and a["state"] == GONE_STATE
                and not a["pane_id"] and not a["session_id"])

    def _task_to_join(self, me: str, join: Optional[str]) -> Optional[sqlite3.Row]:
        """The task a spawn by `me` goes into, or None when it starts one of its own."""
        if tasks.chooses(self.db, me):
            return tasks.resolve(self.db, join) if join else None
        if join:
            tasks.require_choice(self.db, me, "choose the task an agent works in")
        mine = tasks.ensure(self.db, me)
        return tasks.resolve(self.db, mine) if mine else None

    def _spawned_before(self, name: str) -> bool:
        """Is this name a branch, or one an earlier spawn used? Either would collide."""
        return self._branch_exists(name) or self.db.execute(
            "SELECT 1 FROM events WHERE agent=? AND kind IN ('delegate', 'fork') LIMIT 1",
            (name,)).fetchone() is not None

    def _compose_name(self, role: str, topic: Optional[str], *, fresh: bool = False) -> str:
        """`<role>-<topic>`: what it is, and what it is for, in the one string.

        THE NAME IS THE WHOLE OF AN AGENT'S IDENTITY ON THE BOARD — it is also its
        workspace and its git branch (`_fork_for`) — so it carries both halves or a person
        reading the board has to go and ask. The role half is on every agent, including one
        whose parent named it well: a board of `sb-setup-skill` and `triage-bugs` says what
        the jobs are and never says which of them may spawn, which model tier it costs, or
        what to expect of its report.

        A TOPICLESS SPAWN IS REFUSED rather than numbered. `<role>-<n>` used to be the
        fallback and it is what this change exists to end: `worker-69` is a row nobody can
        read, and 247 of the store's first 717 agents were named that way. Auto-slugging
        the task text was the alternative and it is worse than it looks — the first three
        words of a task are `read-only-deep`, which is a name that has stopped being a
        number without starting to mean anything. So the parent is asked, once, and the
        prompts are written so it rarely gets that far (`defaults/protocol.md`).

        Truncation cuts the TOPIC and never the prefix: `slug_name` truncates the tail, and
        the two halves are slugged together so the 32 characters herdr allows are spent on
        one name rather than budgeted twice.
        """
        if not (topic and topic.strip()):
            raise ValueError(
                "every agent is named for what it is FOR: pass `--name <two or three "
                "words for the subject>`, and it becomes `" + role + "-<that>`. "
                "The name is also the workspace and the branch, so it is what everyone "
                "reads this job by — name the subject, not the approach."
            )
        stem = validate.slug_name(f"{role}-{topic}", reserve=len("-99"))
        # herdr's OWN names too, not just this store's. The store is per-clone; herdr
        # enforces names machine-wide across every clone on the box. A fresh clone's store
        # is empty, so a bare stem looked free here while herdr already held it from another
        # clone — and `Herdr._start` does not retry `agent_name_taken` (it is the one error
        # a retry only repeats), so the composed name spawned straight into a dead `failed`
        # row and only a manual respawn, seeing that row, picked a `-2`. Consulting herdr
        # here picks the suffix on the first try instead. Reported 2026-08-25 on the eval
        # runner, whose fixed case-topic names collide on every pass from a clone.
        herdr_names = self._herdr_names()
        taken = lambda n: (store.get_agent(self.db, n) is not None or n in herdr_names
                           or ((fresh or topic == UNTITLED) and self._spawned_before(n)))
        if not taken(stem):
            return stem
        # A collision is a second job on the same subject, so the number counts THOSE and
        # starts at 2 — it reads as "the second triage", where the old global counter read
        # as nothing at all.
        n = 2
        while taken(f"{stem}-{n}"):
            n += 1
        return f"{stem}-{n}"

    def _herdr_names(self) -> set[str]:
        """The names herdr enforces machine-wide right now — the OTHER namespace this
        clone's store cannot see.

        Best-effort: an unreachable herdr returns the empty set, leaving the old
        store-only check rather than blocking a spawn on a herdr that cannot answer. A
        herdr-held name that appears between here and the spawn still surfaces as
        `agent_name_taken` there; this only removes the case that was hitting on every pass.
        """
        try:
            return {a.name for a in self.h.list_agents()}
        except HerdrError:
            return set()

    # -- messaging -------------------------------------------------------

    def tell(
        self, targets: Iterable[str], message: str, *, me: Optional[str] = None,
        kind: str = "tell", needs_reply: bool = False, no_reply: bool = False,
        mode: str = NORMAL, handoff: bool = False,
    ) -> list[int]:
        """Send and return, always. Reply flags change what the recipient READS.

        It records that the sender is waiting for an answer, so the recipient's `sb inbox`
        tells it to reply at some point. It does not make the sender wait, poll or block —
        DESIGN-TRUTH: "There is `tell` only. No agent ever waits on another agent."
        Which is why this is a flag on a fire-and-forget verb rather than a verb that
        waits. There used to be one of those, `sb ask`, and it is gone for exactly that
        reason.

        `mode` chooses WHEN the doorbell rings — see `TELL_MODES`. The sender returns
        immediately in both: even *interrupt*, which is the only one that changes what
        the recipient is doing, is over the moment the keypress and the text are on the
        wire. NORMAL is the next-turn mode; old *next-turn* and *when-idle* spellings are
        normalized to it for compatibility:
        the message a busy agent is sent now reaches it at its next tool-call boundary
        instead of sitting until its entire turn has ended, which measured five and a half
        minutes the last time it was timed.
        """
        mode = normalize_tell_mode(mode)
        me = me or self.whoami()
        if handoff:
            message = with_handoff("", message).strip()
        ids = []
        for who in targets:
            t = self._resolve(who, me)
            if t == HUMAN:
                # The human has no mailbox, so this row would be written and never read by
                # anybody. Refusing is the honest answer: a person is reached by STOPPING,
                # which puts you in `sb status --needs-me` until they deal with you.
                raise ValueError(
                    "the human has no mailbox — a message to them would never be read. "
                    "Use `sb ask human \"<question>\"` if you need an answer, or `sb done "
                    "\"<summary>\" --verified ... --not-done ...` to report what you did."
                )
            # A name nothing knows is a typo, and it is refused HERE — the "whatever
            # handled an unknown name" that `same_tree` assumes exists downstream of it,
            # and which for `tell` never did. Unrefused, the typo wrote a durable row
            # addressed to nobody and then rang a doorbell for it: `_ring` -> `h.prompt`,
            # a herdr subprocess for an agent herdr has never heard of, and the row left
            # undelivered for `flush_pending` to re-ring on every `sb` command anybody
            # runs, for ever. Same words and same shape as `grant`'s refusal, because it
            # is the same mistake.
            if store.get_agent(self.db, t) is None:
                raise KeyError(f"no such agent: {t}")
            # The tree boundary. Checked after `_resolve`, so `parent` cannot smuggle a
            # name past it, and before anything is written: a refused message must leave
            # no row, or the recipient's tree gains a message from outside it that only
            # the store remembers.
            self.require_same_tree(me, t)
            if mode == INTERRUPT:
                # Its own path from the first line: the text travels INLINE rather than
                # behind a doorbell, so the row it writes holds the cancel wrapper and is
                # marked read on delivery. Nothing below this branch applies to it.
                mid = self._interrupt(t, message, me=me, needs_reply=needs_reply,
                                      no_reply=no_reply)
            else:
                mid = store.put_message(
                    self.db, from_agent=me, to_agent=t, kind=kind, body=message,
                    needs_reply=needs_reply, no_reply=no_reply,
                )
                # The human's own mail is treated as an ANSWER by the doorbell: it is never
                # held back to be coalesced with a burst (see `_ring`). It does NOT resolve an
                # open Question — only `sb answer`/`sb resolve` do that.
                self.ring_mail(t, by=me, answer=(me == HUMAN), mode=mode)
            ids.append(mid)
            if handoff:
                store.log_event(self.db, kind="handoff", agent=me, to=t, message=mid,
                                body=message, via="tell")
        return ids

    def inbox(self, *, me: Optional[str] = None, peek: bool = False) -> list:
        """All unread at once — a per-message loop would cost a turn each (C0).

        Reading marks messages read, so polling with `inbox` consumes them. Use
        `peek=True` to look without consuming.

        Mail already in this agent's transcript is not handed back, and neither is mail
        pasted less than `RING_SETTLE` ago: the second is either about to arrive or will be
        replaced by an inbox notice.

        For agents only. The human is not a mailbox holder — nothing is ever addressed to
        them — so `sb inbox` typed by a person is answered by the CLI with where to look
        instead (`sb status --needs-me`), rather than by an empty list here.
        """
        me = me or self.whoami()
        self._collect_landed(me)
        with store.mutation(self.db):
            in_flight = self._in_flight(me)
            rows = [m for m in store.unread_for(self.db, me, mark=False)
                    if m["id"] not in in_flight]
            if not peek:
                self.db.executemany("UPDATE messages SET read_at=? WHERE id=?",
                                    [(store.now(), m["id"]) for m in rows])
        return rows

    def _still_going(self, row) -> bool:
        """Is this child still going — asked of the LIVE reading, not of the stored word.

        THE WHOLE OF THE WAITING FIX, and it is one sentence: `sb tell` to a child that has
        reported `done` wakes it and it works again, but nothing writes that down until the
        child itself runs an `sb` command (`_revive`, deliberately lazy). Between the poke
        and that command the row still says `done` with an `ended_at` on it, and a cohort
        built from those two columns refuses the one child that is demonstrably working —
        so the parent that was told to `sb waiting --all` had no legal way to end its turn
        at all. `sb status` had already stopped believing the stored word for exactly this
        case (`status.display_state`); this is the same reading, from the same function, so
        the two cannot say different things about one row.

        Cheap in the common case: a row that is `working` and unended answers
        without asking herdr anything. Only a terminal row costs the probe, and
        `_agent_states` is cached per `sb` process.

        `pane_id` is required before herdr's list is consulted, the guard `_alive` makes:
        `cleanup` clears the pane id in the same breath it closes the pane, and herdr's own
        reaper can lag that by minutes, so a closed row must not be read back as alive off a
        stale listing.

        NOT the identity guard `status.collect` runs — herdr's `agent list` is
        machine-global and a name can belong to another checkout's fleet. Two coincidences
        are needed to be wrong here rather than one (our own `turn` stuck at `working` AND a
        stranger wearing the name), and the cost is a wait that the 30-minute expiry ping
        clears, so the cheaper reading is taken deliberately.
        """
        if row["state"] not in FINISHED and row["ended_at"] is None:
            return True
        states = self._agent_states()
        alive = None if states is None else (
            bool(row["pane_id"]) and row["name"] in states)
        return working_again(row["state"], _column(row, "turn"), alive)

    def waiting(self, *, mode: str = "background", cohort: Iterable[str] = (),
                me: Optional[str] = None) -> dict:
        """Record an intentional end-of-turn wait without blocking a person.

        A background wait has no Switchboard wake condition: the provider or background
        task will produce the next turn. ``any`` and ``all`` snapshot live direct children
        now, so an old result or an unrelated agent cannot satisfy a later wait.

        LIVE children, and `_still_going` is what that word means: a child that reported
        `done` and has since been told something is working again, and is waitable, however
        stale its row still reads. See that method for why the stored word is not the
        answer.
        """
        me = me or self.whoami()
        if me == HUMAN or store.get_agent(self.db, me) is None:
            raise ValueError("`sb waiting` is for an agent ending its own turn")
        if mode not in ("background", "any", "all"):
            raise ValueError(f"no such wait mode: {mode}")
        members: list[str] = []
        resumed: list[str] = []
        if mode != "background":
            requested = list(cohort)
            if requested:
                members = [self._resolve(name, me) for name in requested]
            else:
                members = [r["name"] for r in store.children_of(self.db, me)
                           if self._still_going(r)]
            if not members:
                raise ValueError(f"`sb waiting --{mode}` needs at least one live child")
            if len(set(members)) != len(members):
                raise ValueError("a waiting cohort cannot name the same child twice")
            for name in members:
                child = store.get_agent(self.db, name)
                if child is None or child["parent"] != me:
                    raise ValueError(f"{name} is not a direct child of {me}")
                if not self._still_going(child):
                    raise ValueError(f"{name} is already finished; declare a live cohort")
                # Which members passed on the LIVE reading rather than on the stored word.
                # `set_wait` re-checks the cohort under its own write lock and cannot ask
                # herdr from there, so it is told which names it must not judge by the two
                # columns that are, for these, known to be stale.
                if child["state"] in FINISHED or child["ended_at"] is not None:
                    resumed.append(name)
        elif list(cohort):
            raise ValueError("plain `sb waiting` takes no cohort; use --any or --all")
        store.set_wait(self.db, me, mode, members, resumed=resumed)
        store.log_event(self.db, kind="waiting", agent=me, mode=mode, cohort=members,
                        resumed=resumed or None)
        return {"mode": mode, "cohort": members}

    def _wait_ready(self, who: str, mine: Sequence[sqlite3.Row]) -> tuple[bool, Optional[dict]]:
        """Whether pending mail causally satisfies this agent's explicit wait.

        `--all` needs every member finished, and "finished" is `_still_going`'s question
        read the other way round, for `waiting`'s reason: a member that reported `done`,
        was told something and is working again has a stale terminal row, and counting it
        as finished wakes the parent while that child is still going.

        A CAUSAL RESULT SETTLES IT FIRST, and that ordering is load-bearing rather than an
        optimisation. A child's `done` reaches here from inside `done` itself, before its
        `Stop` hook has written `turn=idle`, so the live reading still says "working" for
        the second or two in between — and the member that just reported would not count
        towards its own cohort. Its result is the strongest evidence there is that it
        finished, so it is believed, and `_still_going` is only asked about the members
        that have said nothing.
        """
        wait = store.wait_for(self.db, who)
        if wait is None:
            return True, None
        causal = [m for m in mine if m["id"] > wait["after_id"]]
        # A direct instruction supersedes every kind of wait, but the intent is cleared
            # only after the prompt actually lands. While an explicit delivery hold is still held,
        # the stop hook must continue to recognize the turn as intentionally waiting.
        if any(m["kind"] in ("ask", "tell", "request") for m in causal):
            return True, wait
        if wait["mode"] == "background":
            return any(m["kind"] != SIGNAL for m in causal), wait
        cohort = set(wait["cohort"])
        results = {m["from_agent"] for m in causal
                   if m["kind"] in ("done", "failed") and m["from_agent"] in cohort}
        if wait["mode"] == "any":
            return bool(results), wait
        terminal = set()
        for name in cohort:
            row = store.get_agent(self.db, name)
            if row is None:
                continue
            if name in results or not self._still_going(row):
                terminal.add(name)
        return bool(cohort) and terminal == cohort and bool(results), wait

    def wake_expired_waits(self, names: Iterable[str]) -> list[str]:
        """Nudge each still-expired explicit wait once, then retire that declaration.

        This is deliberately narrower than the removed general stalled-agent reconciler:
        only an agent that chose `sb waiting` enters this path. Rechecking the timestamp
        closes the collector-snapshot race, and conditional clearing cannot erase a newer
        declaration made while the prompt was in flight. A failed prompt leaves the wait
        intact for a later reconciler pass; a successful queue makes an unobserved failure
        visible as an ordinary stall rather than silently renewing it.
        """
        woken = []
        for who in names:
            wait = store.wait_for(self.db, who)
            started = wait.get("started_at") if wait else None
            if started is None or store.now() - started <= WAIT_EXCUSE_GRACE:
                continue
            text = f"{tag('sb')} {self._say('notify.wait_expired')}"
            try:
                self.h.prompt(who, text)
            except HerdrError as e:
                store.log_event(self.db, kind="wait_expiry_ping_failed", agent=who,
                                error=str(e))
                continue
            if store.clear_wait(self.db, who, expected_started_at=started):
                store.log_event(self.db, kind="wait_expiry_pinged", agent=who,
                                mode=wait["mode"], cohort=wait["cohort"])
                woken.append(who)
        return woken

    def tag_for(self, senders: str | Sequence[str], to: str) -> str:
        """`tag`, with the task named beside every sender that works in another one."""
        names = dict.fromkeys([senders] if isinstance(senders, str) else senders)
        return tag(", ".join(n + tasks.elsewhere(self.db, n, to) for n in names))

    def _inline_mail(self, mine: Sequence[sqlite3.Row]) -> Optional[str]:
        """The whole of `mine` as one prompt, or None if it needs an inbox notice."""
        if any(m["kind"] not in ("ask", "tell", "done", "failed") for m in mine):
            return None
        lines = []
        for m in mine:
            line = f"{self.tag_for(m['from_agent'], m['to_agent'])} {m['body']}"
            if _column(m, "needs_reply"):
                line += " " + self._say("notify.needs_reply", who=m["from_agent"])
            if _column(m, "no_reply"):
                line += " " + self._say("notify.no_reply")
            lines.append(line)
        try:
            return validate.text("\n".join(lines), "inline mail", max_len=INLINE_MAIL_MAX)
        except validate.Invalid:
            return None

    def apply_preset(self, name: str, *, me: Optional[str] = None) -> int:
        """Paste a preset into the caller's own session — `sb presets <name> --apply`.

        DESIGN-TRUTH: "Picking a preset should inject a prompt: sb pastes it in", the same
        path as any other message. So it IS a message: a row in the store, the
        `[sb: from <name>]` tag, and `_ring` putting it in the pane. Printing the text
        instead would have been the easy version and a different thing — command output is
        something an agent read, a message is something it was told, and only the second one
        is durable, visible in `sb inspect`, and framed as an instruction.

        Sender and recipient are both the caller, which is the one shape no other verb
        produces. Checked rather than assumed, since `tell` has no path to it: the messages
        table has no constraint either column would violate, `unread_for` is a plain
        `to_agent=?` scan and so would hand the text back a second time through `sb inbox` —
        which is why the row is marked collected the moment delivery is confirmed, exactly
        as `_interrupt` does for the same reason. The one live side effect is
        `put_message`'s `awaiting_task=0`: an agent that applied a preset while still
        holding its placeholder task would be recorded as having been given work. That is
        arguably true — it has been given something — and the case is nearly unreachable,
        since an agent with no task yet has nothing to pick a procedure for.

        NEXT_TURN, not INTERRUPT: applying a procedure is not changing course, and the
        caller is mid-turn running this very command. The text lands at the next tool-call
        boundary, which is where the agent will read it before deciding what to do next.
        No confirmation step — Andrew's ruling ("no. autonomous. i trust agents have enough
        reasoning to invoke it where appropriate").

        Raises `KeyError` for an unknown preset, so the CLI can name the alternatives the
        same way the read path already does.
        """
        me = me or self.whoami()
        # The name is resolved BEFORE the caller is, so that a typo is reported as a typo
        # whoever typed it. The other order sent a human who misspelled a preset to `sb
        # presets <misspelling>`, which fails too.
        path, _ = presets_mod.text(self.repo, name)
        if me == HUMAN:
            # A person has no session sb can paste into. `sb presets <name>` already prints
            # it for them, which is the whole of what applying would mean here.
            raise ValueError(
                "`--apply` pastes a preset into an AGENT's own session; you have none. "
                f"`sb presets {name}` prints it."
            )
        # `flatten`, not the prose `text()` returned: the same copy a spawn is born with.
        line = validate.line(presets_mod.flatten(path.read_text()), f"preset '{name}'",
                             max_len=validate.MAX_PROMPT)
        body = f"{tag(me)} {self._say('notify.preset', name=name, text=line)}"
        mid = store.put_message(self.db, from_agent=me, to_agent=me, kind="tell", body=body)
        # `only`: the text IS the message, so it is sent as it stands and never repeated the
        # way an inbox notice is.
        if self._ring(me, body, mode=NEXT_TURN, only=mid):
            store.mark_collected(self.db, mid)
        # A ring that did not land leaves the row undelivered and unread on purpose: it is
        # then an ordinary queued message, re-rung by `flush_pending`, and the caller reads
        # it out of `sb inbox` instead. Marking it collected regardless would file a
        # procedure as applied that nobody ever saw.
        store.log_event(self.db, kind="preset_applied", agent=me, preset=name)
        return mid

    # -- status ----------------------------------------------------------

    def _side_effect_flags(self, me: str) -> list[str]:
        """The side-effect caps to FLAG at this agent's `done` — declared at the `done`
        boundary, not held, and with tracked work actually standing behind them.

        A FLAG, NEVER A REFUSAL, and that asymmetry with `sb merge` is the design. A report
        that can fail is one an agent starts inventing ways around (the worry
        `hooks.BLOCK_REASON` already carries), and refusing `done` would leave an agent with
        no legal move at the exact moment it has finished. So this says, early and to the
        agent that can still do something about it, what `sb merge` would refuse later.

        ATTRIBUTION NEEDS ISOLATION (§2.1), and that is why a branchless agent is never
        flagged rather than being flagged silently-wrongly. A `shared` child writes into its
        LEAD's checkout on the LEAD's branch: those writes are not distinguishable from the
        lead's own, no `sb merge` is ever run for that child, and nothing here can honestly
        attribute them. The honest reach of the whole class, stated once: stronger than a
        norm for an agent that was actually isolated and uses the sanctioned path, and no
        stronger than today for anyone else.

        EVIDENCE, not suspicion. An isolated researcher that wrote nothing tracked has done
        nothing to flag, and a flag it gets anyway is one it learns to ignore. So the branch
        is asked whether it carries tracked work at all — uncommitted tracked changes, or
        commits its base does not have.

        NEVER RAISES. Every part of this is best-effort around a report that has to go
        through: no git, no checkout, an unreadable settings table or a workspace row that
        has gone all answer "nothing to flag".
        """
        caps = [c for c in self.side_effect_capabilities(BOUNDARY_DONE)
                if not self.holds_capability(me, c)]
        if not caps or not self._has_tracked_work(me):
            return []
        return caps

    def _has_tracked_work(self, me: str) -> bool:
        """Does this agent's OWN branch carry tracked work? False for anyone without one.

        Two questions, either of which is a yes: is anything tracked uncommitted in its
        checkout (`_merge_blockers`, the same tracked-only reading `sb merge` refuses on),
        and does its branch hold commits its base does not. The base comes off the workspace
        row the fork recorded (`workspaces.base_ref`) and falls back to the repo's base
        branch, because a row written before that column was filled is not a reason to go
        silent.
        """
        branch = self.worktree_branch(me)
        if not branch:
            return False
        row = store.get_agent(self.db, me)
        where = Path(_column(row, "cwd") or "") if row is not None else Path("")
        if not str(where):
            where = Path(self._recorded_path(self._workspace_of(me)) or self.repo)
        if not Path(where).is_dir():
            return False
        if self._merge_blockers(where):
            return True
        ws = store.get_workspace(self.db, self._workspace_of(me) or "")
        recorded = _column(ws, "base_ref") if ws is not None else ""
        # Three candidates, first one git can resolve wins. The recorded base is the true
        # answer where a fork wrote one; `origin/main` covers a row that predates the
        # column; the LOCAL base name covers a checkout with no remote at all, which is
        # every test repo and some real ones — the same fallback `_merge_into` makes.
        for base in (recorded, BASE_BRANCH, BASE_BRANCH.partition("/")[2]):
            if not base:
                continue
            out = self._git_at(where, "rev-list", "--count", f"{base}..HEAD")
            if out.returncode != 0:
                continue
            try:
                return int((out.stdout or "").strip() or 0) > 0
            except ValueError:
                return False
        return False

    def done(self, summary: str, *, me: Optional[str] = None,
             preserve_children: bool = False, stage: Optional[str] = None) -> list[str]:
        """Report finished. The summary goes to the parent, if there is one.

        A ROOT agent has no parent and the human has no mailbox, so its summary is not
        mail — it is a record. The event log carries it, and that is what the readouts
        show: `sb status` puts it on the done row, `sb inspect` prints it in full, `sb
        log` has it. Nothing is lost by not addressing anybody; a row in a mailbox nobody
        reads was only ever a second copy of this. What WAS lost is that nothing announced
        it: a record on a board is only seen by someone already looking at the board, and
        the top of a tree finishing is the one event in a run that ends the run. So a root
        `done` notifies, the same way a human-targeted Question does — see the `_surface`
        call below.

        **Finishing costs the agent nothing it needs to be reached by.** This used to
        report `idle` to herdr, which is not an annotation but a replacement: it evicts the
        name `agent start` registered, permanently, so `sb tell <name>` after a `done`
        could never land again (`Herdr.report_state` carries the measurement; the old
        `block` had the same call removed for the same reason). That made the ordinary next move after
        a report — a follow-up question to the agent still holding the whole context —
        impossible, and the only remaining move was spawning a fresh agent and re-teaching
        it everything. Nothing needed the report: herdr's own detector reads the pane as
        idle the moment the turn ends, which is the entire content of what we were paying
        the name binding to tell it, and `done` is a state herdr has no word for anyway —
        our store is where it lives and where every readout reads it from.

        **Reporting done with children still working stays legal**, and the returned list
        of their names is the whole change here. Refusing it would be a protocol change —
        a parent that delegated and then hit its own end would have no legal move, and
        the one it would reach for is closing its children, which ends work nobody asked
        to end. It is also not where the harm is: `cleanup` is what closes the pane, and
        `cleanup` now refuses (see `live_descendants`), so a done parent with live
        children stays reachable and still collects their summaries.

        So it is surfaced, not blocked: the names come back for the CLI to print, and
        `done_with_live_children` goes in the log.

        **A REPEAT IS RECORDED, NOT RE-DELIVERED.** A second `sb done` used to write a
        second `[done]` message and ring the parent again, and because `sb status` reads
        the LAST `done` event, the second summary — in the wild, a content-free "as I
        said" — replaced the real one on the board. A parent then could not tell "my child
        has not finished" from "my child finished and then said something else". So a
        repeat logs `done_repeated` instead: the text is kept, nothing is mailed, nothing
        rings, and the FIRST summary stays what the board and the parent's mailbox show.

        The guard stands on the EVENT LOG, not on the state column, and that is the whole
        of `_reported_done_and_stayed_there`. Reading `state == 'done'` made this guard a
        passenger of `_revive`: on a session with no hooks `_revive` fails open and puts the
        row back to `working` first, so the guard never saw it and both reports went out —
        bug 4 fixed only where the gate happened to hold. A `done` event with no turn
        boundary after it is durable, is written by this method itself, and says the same
        thing wherever the hooks are.

        Recorded rather than refused, deliberately. Nothing guarantees a second summary is
        junk — only that the observed one was — so it must not be dropped, and it must be
        findable in `sb log`/`sb inspect`. And a `done` that fails loudly invites exactly
        what `hooks.BLOCK_REASON` already worries about: an agent that believes it will be
        nagged forever starts inventing reports to escape. The caller is told plainly what
        happened (`done_repeat`, read by the CLI) and its command still succeeds.

        A genuine second `done` — a follow-up question, answered, then finished again — is
        NOT this case: a real turn boundary passed, so `_revive` put the row back to
        `working` on the way in, and the full path below runs unchanged.

        **A RESTORE REPLAY IS RECORDED THE SAME WAY, and the guard above cannot see it**
        (#148). A restored agent poked with new work acts out the finished report its
        resumed context ends with, before it has read the mail it was restored for — and
        every signal the repeat guard reads (a turn ended, then another began) says that is
        new work. `_replayed_done_after_restore` asks the second question: same words, a
        restore since, and still the first turn back. It logs `done_replayed`, mails
        nothing, rings nobody, and — unlike a repeat — leaves the row `working`, because
        the work it was handed has not been done.

        **THE `done` BOUNDARY OF THE SIDE-EFFECT CLASS (§2.1, E4), and it FLAGS.** An
        isolated agent that has tracked work on its branch and does not hold the capability
        this repo declares over it (`write-tracked` as shipped) is told so — in `done_flags`
        for the CLI and in the log — and its report goes through untouched. The refusal
        lives at the other boundary, `sb merge`, where there is a caller who can act on it;
        here there is only an agent that has finished, and a `done` that could fail is one
        agents learn to route around. A `shared` child is never flagged: its writes are on
        its lead's branch and nothing can honestly attribute them (`_side_effect_flags`).

        **`preserve_children` IS PROMOTE (§2.3, F2) — the only topology op there is.** The
        agent reports done and, in the SAME transaction, re-homes its live children onto
        its own parent. They rise one level, the promoter drops out of the chain, and the
        canonical case is a researcher that discovers the job needs a lead: it spawns one
        below itself with an ordinary `sb delegate`, hands its findings over as the brief,
        and finishes with `sb done --preserve-children`. End state
        `dispatcher -> lead -> workers`, with no lingering proxy row in the reporting chain.

        **One flag on the verb that already exists, not an `sb handoff <lead>`.** The spawn
        half IS `sb delegate`, unchanged — role, name, brief, isolation, workspace, model —
        and a combined verb would have to re-expose all of it or quietly drop most of it.
        The handoff half is not a new message either: the `done` summary above IS the
        handoff to the parent, the text it already reads and acts on.

        **NO CAPABILITY, and no topology capability string exists at all.** It re-homes
        YOUR OWN children onto YOUR OWN parent, and those children were already that parent's
        descendants — `_descendants` is a transitive parent walk — so its `cleanup` scope
        and its ancestry already reached them. Only the DIRECT pointer changes; nothing
        enters anybody's authority that was not already inside it, and nobody loses a right
        against their will (the promoter gives up its own reporting line, deliberately, as
        part of finishing; the grandparent only gains). That is the exact inversion of the
        earlier topology primitive this replaced and retired, which TOOK close-and-report
        authority over a non-consenting third party and had to carry a capability plus an
        ancestry walk for it. Both authorities keyed off `parent` are pure parent walks
        with no second source of truth — `cleanup` scopes on `_descendants`, `done` mails
        the resolved parent — so moving a row UP the same walk can only shrink who may
        close it and shorten the path its `done` takes.

        **ONE STRUCTURAL REFUSAL: the top may not promote.** Not a capability check — a
        predicate. The top is the tree's fixed anchor with `parent IS NULL` by
        construction, and promoting it would set its children's parent to NULL and unhook
        the fleet from the row `store.live_tops` and `_root_of` resolve against. A
        PARENTLESS NON-TOP promoter is legal and needs no special case: its children simply
        inherit `parent IS NULL` and their `done` takes the same root branch its own would.

        **It does not close the promoter, and it does not fight the live-descendants gate —
        it EMPTIES it.** `cleanup`'s scope is strictly below the caller, so no agent closes
        its own row and promote does not change that. What changes is that the promoter has
        no live descendants left, so `live_descendants` stops holding it back and the
        parent's ordinary sweep takes the row. That gate is exactly what makes a
        done-with-live-children agent linger today.

        **Two parties are signalled, not three** (§2.1, C4): each re-homed child, because
        "You report to '{parent}'" is baked into its spawn prompt once and is now stale, and
        the grandparent, because it gains direct children — new `done` mail and an
        immediately larger `cleanup` scope. Nobody else: there is no third "old parent", the
        old parent IS the promoter and it needs no signal about its own call. The
        grandparent's costs nothing extra — it rides in on the `done` message it is already
        receiving in the same transaction, and where the grandparent is the human there is
        no mailbox at all and the promote is named in the line `_surface` already sends.
        """
        me = me or self.whoami()
        if me == HUMAN:
            raise ValueError("`sb done` is for agents")
        a = store.get_agent(self.db, me)
        self.landing = self._plan_stage(me, stage)
        self.promoted = []
        repeat = self._reported_done_and_stayed_there(me)
        # THE RESTORE REPLAY (#148), and it is a SECOND question, not a widening of the
        # first: the repeat guard has just said "a turn boundary passed, so this is new
        # work", which for a resumed session is exactly the wrong reading of the one turn
        # that carries the old report back. See `_replayed_done_after_restore` for the
        # three conditions. Both flags mean the same thing to everything below — the report
        # is RECORDED and not delivered — and they differ only in what the caller is told.
        replay = not repeat and self._replayed_done_after_restore(me, summary)
        # RESOLVED HERE, not taken off `a` — the row read at the top of this call may
        # predate a re-parent, and `done` must mail whoever this agent reports to NOW
        # (§2.3, raw reader 3). Read ONCE and reused below: the mail, the ring and the
        # holdback are one decision about one parent, and re-reading per use could split
        # them across a change. It is also the destination a promote moves the children to,
        # so promoter and children come out of ONE read of the column.
        parent = self.current_parent(me) if a else None
        told: list[str] = []
        if preserve_children:
            # THE ONE REFUSAL, and it is a predicate rather than a capability check — see
            # the docstring. Raised before anything is written.
            self._refuse_top_promote(me)
            # ONE TRANSACTION over the topology write, the `done` row it rides on, the
            # state write and every signal (§2.3, C4). `store.mutation` takes the write
            # lock up front, so no concurrent `sb` can land between the move and the
            # message telling the agents it moved.
            with store.mutation(self.db):
                self.promoted = self._promote(me, parent)
                heir = stages.ready(self.db) and stages.hand_over(self.db, me, self.promoted)
                if heir and self.landing.stage == stages.DONE:
                    self.landing = stages.Landing(notes=[
                        f"{heir} still works on this branch, so its stage did not change"])
                told = self._promote_signals(
                    me, parent, self.promoted,
                    rides_on_done=bool(parent) and not repeat and not replay)
                self._record_done(me, summary, parent, repeat=repeat, replay=replay,
                                  promoted=self.promoted, commit=False)
        else:
            # The result row and terminal child state are one causal event. A cohort wait
            # takes the same write lock while snapshotting live children and its message
            # watermark; without this transaction it can land between these statements,
            # include the child as live, exclude its just-written result as old, and wait
            # forever for a second completion that will never come.
            with store.mutation(self.db):
                self._record_done(me, summary, parent, repeat=repeat, replay=replay,
                                  promoted=[], commit=False)
        # OUTSIDE the transaction, and it has to be: the doorbell is a herdr subprocess
        # (see `store.mutation` and `grant`). The signals are already durable — this only
        # says "now", and it is held, so a promote of ten children is one doorbell each and
        # not a storm (A1).
        self._ring_mutation_signals(told, frm=me)
        if repeat or replay:
            self.done_repeat = repeat
            self.done_replay = replay
            if repeat:
                self._post_comments(self.landing.prs)
            return self.live_descendants(me)
        # THE `done` BOUNDARY OF THE SIDE-EFFECT CLASS (E4). After the report is recorded
        # and mailed, never before and never instead: this flags, and a flag that could
        # cost a report would be a refusal wearing another word. Wrapped because it reaches
        # git and a settings table, and neither is allowed to end a `done`.
        try:
            self.done_flags = self._side_effect_flags(me)
        except Exception as e:                                    # noqa: BLE001
            store.log_event(self.db, kind="side_effect_flag_error", agent=me, error=str(e))
            self.done_flags = []
        for cap in self.done_flags:
            store.log_event(self.db, kind="side_effect_unheld", agent=me, capability=cap,
                            branch=self.worktree_branch(me) or "")
        still_working = self.live_descendants(me)
        if still_working:
            store.log_event(self.db, kind="done_with_live_children", agent=me,
                            children=",".join(still_working))
        if parent:
            # The parent's turn ended while this ran; the poke is what restarts it, so a
            # lazy parent never has to poll (C4, C10).
            #
            # WHEN IDLE, explicitly and not by default —
            # DESIGN-TRUTH: "It always uses the **when idle** delivery mode" for `done`.
            # A parent that is mid-turn is already working; a child finishing is not news
            # worth reaching it before its own next boundary, and a fan-out of five would
            # otherwise poke it five times in one turn.
            #
            # HELD WHEN A BURST IS POSSIBLE, and this is the ring the holdback exists
            # for. Five children finishing inside a second used to ring an idle parent
            # five times; held, the ring is owed to `flush_pending`, which sends one
            # bounded inline payload or one inbox notice naming all five. The summaries are
            # untouched either way — they are in the mailbox above, and `sb inbox` reads
            # them whatever the doorbell did.
            self._ring(parent, f"{self.tag_for(me, parent)} {self._say('notify.child_done')}",
                       mode=WHEN_IDLE, hold=self._burst_possible(parent))
        else:
            # No parent to poke, and the human has no mailbox — so the notification IS the
            # delivery, not a copy of one. A root reporting done is the end of the run, and
            # before this it was indistinguishable on the board from any other row: nothing
            # rang, nothing entered NEEDS YOU, and the only way to learn a run had finished
            # was to already be watching. Dismissing it loses nothing, the same way it
            # loses nothing for a Question: the summary is durable in the event log and on the
            # done row, and this only says "now".
            # WHERE THE GRANDPARENT IS THE HUMAN, this line IS the promote signal — there
            # is no mailbox to put one in, and a person who is told only "done" would not
            # learn that some agents now report straight to them (§2.3, obj. 27).
            handed = (f" — handed up to you: {', '.join(self.promoted)}"
                      if self.promoted else "")
            self._surface(me, f"done — {summary}{handed}")
        self._post_comments([*self.landing.prs, *self._unsummarised])
        return still_working

    def _refuse_top_promote(self, me: str) -> None:
        """The one refusal a promote has, and it is STRUCTURAL — not a capability check.

        Promote needs no capability at all (see `done`), so this is not a gate with a
        string behind it: it is the same shape as "the top is never a grant target", one
        predicate in the generic layer. The top has `parent IS NULL` by construction and is
        the tree's fixed anchor, so promoting it would set its children's parent to NULL
        and unhook the fleet from the row `store.live_tops` (`parent IS NULL AND is_top=1`)
        and `_root_of` resolve against — a second rootless island, and no `sb start` to
        anchor it.

        Read off the `is_top` STAMP, deliberately, and not off `parent IS NULL`: a parent-
        less NON-top agent is the human-spawned case, which is legal and does the right
        thing (its children inherit `parent IS NULL` and surface to the human). Inferring
        the top from a null parent would refuse exactly that agent.
        """
        if self.is_top(me):
            raise ValueError(
                "the top dispatcher cannot promote: it has no parent to hand your children "
                "up to, and giving them none would cut the fleet loose from the root every "
                "readout resolves against. Report with a plain `sb done` — your children "
                "keep reporting to you and nothing closes your pane while they run.")

    def _promote(self, me: str, parent: Optional[str]) -> list[str]:
        """The topology half: move every live child of `me` onto `parent`. -> their names.

        INSIDE the caller's `store.mutation` and nowhere else. The read and the `UPDATE`
        share one predicate (`store.live_children_of`, `store.promote_children`) and one
        write lock, which is what makes the set that is signalled exactly the set that
        moved. The write itself is a SINGLE statement — see `store.promote_children` for
        why a torn intermediate has no shape to take.

        A promoter with no live children is a no-op that still reports done, not an error:
        "hand up whatever is still running" is a true statement about nothing, and refusing
        it would make the flag something an agent has to check before it may use.
        """
        moved = [c["name"] for c in store.live_children_of(self.db, me)]
        store.promote_children(self.db, promoter=me, new_parent=parent, commit=False)
        store.log_event(self.db, kind="promote", agent=me, children=",".join(moved),
                        to=parent or "", commit=False)
        return moved

    def _promote_signals(self, me: str, parent: Optional[str], moved: Sequence[str], *,
                         rides_on_done: bool) -> list[str]:
        """TWO PARTIES, not three (§2.1, C4) — every re-homed child, and the grandparent.

        Each child because *"You report to '{parent}'"* is baked into its spawn prompt
        exactly once (`spawn.identity`, applied at `broker.py:4687`) and is now stale;
        an agent that believes it still reports to a closed proxy is the silent divergence
        the signal rule exists to prevent. The plumbing follows on its own — `sb tell
        parent` resolves live — but the agent's BELIEF does not.

        The grandparent because it gains direct children: new `done` mail and an
        immediately larger `cleanup` scope. Without it, a person who reads the board and
        then tells that lead to `cleanup` closes agents they never saw.

        NOBODY ELSE. There is no third "old parent" to tell: the old parent IS the
        promoter, the agent performing the act, and it needs no news of its own call. So a
        promote is `1 + N` messages for N children, in one call.

        `rides_on_done` is how the grandparent's costs nothing extra: where a `done` mail
        is going out in this same transaction, the promote is one more line on it
        (`_record_done`) rather than a second doorbell, and only the children are written
        here. A repeat `done` mails nothing, so the grandparent gets its own signal row
        instead — the count is `1 + N` either way. A ROOT promoter has no grandparent to
        mail at all; `done`'s `_surface` line carries it (obj. 27).
        """
        told = [(who, self._say("notify.promoted_child", who=me,
                                parent=(f"'{parent}'" if parent else
                                        "the human who started this run (there is no "
                                        "agent above you now)")))
                for who in moved]
        if moved and parent and not rides_on_done:
            told.append((parent, self._say("notify.promoted_to_you", who=me,
                                           children=", ".join(moved))))
        return self._mutation_signals(told, frm=me)

    def _promote_clause(self, me: str, moved: Sequence[str]) -> str:
        """The promote, as one line ON the `done` it rides in on. Empty when nothing moved.

        The grandparent's signal (§2.3), and this is why it costs nothing extra: that agent
        is already being handed this summary in this same transaction, so the news that it
        now has N more direct children is one more line of a message it will read anyway
        rather than a second mailbox row and a second doorbell.
        """
        if not moved:
            return ""
        return "\n" + self._say("notify.promoted_to_you", who=me,
                                children=", ".join(moved))

    def _record_done(self, me: str, summary: str, parent: Optional[str], *,
                     repeat: bool, promoted: Sequence[str], commit: bool,
                     replay: bool = False) -> None:
        """The `done` rows themselves: the mail, the state write, the event.

        Lifted out of `done` for ONE reason — a promote has to put these in the same
        transaction as its topology write, and `commit=False` is how they join it. The
        ordinary path passes `commit=True` and the sequence of writes is byte-for-byte what
        it was before.

        The REPEAT branch is the same one it always was: the report stands, only its
        delivery is skipped, and the state is re-asserted rather than assumed because on a
        no-hooks session `_revive` has just failed open and put this row back to `working`.
        """
        if replay:
            # NO STATE WRITE, and that is the one place this parts company with a repeat
            # (#148). A repeat re-asserts `done` because the row really is done; a replay
            # arrives at an agent that has been restored and handed NEW work, and writing
            # `done` there would put the same lie the parent was told onto the board and
            # let the `Stop` gate wave the turn through with the new work untouched. The
            # row is `working`, because it is.
            store.log_event(self.db, kind="done_replayed", agent=me,
                            summary=summary[:EVENT_CLIP], commit=commit)
            return
        landed = stages.save(self.db, self.landing)
        if repeat:
            store.set_state(self.db, me, "done", commit=commit)
            store.log_event(self.db, kind="done_repeated", agent=me,
                            summary=summary[:EVENT_CLIP], commit=commit, **landed)
            return
        self._unsummarised = stages.finished(self.db, me)
        if parent:
            store.put_message(self.db, from_agent=me, to_agent=parent, kind="done",
                              body=f"[done] {summary}{self._promote_clause(me, promoted)}",
                              commit=commit)
        store.set_state(self.db, me, "done", commit=commit)
        # NOTHING is reported to herdr here, and that silence is what keeps a finished
        # agent addressable — see the docstring for the measurement.
        store.log_event(self.db, kind="done", agent=me, summary=summary[:EVENT_CLIP],
                        task_id=tasks.of_agent(self.db, me),
                        # The displayed summary remains clipped, but guidance needs a
                        # durable count for multiline and parentless reports. This is
                        # metadata only: the report body and its existing delivery path
                        # stay untouched.
                        summary_words=len(summary.split()),
                        # The report in full (a root agent's has no mail row to hold it)
                        # and the session id that locates the transcript behind it.
                        text=summary, session_id=_column(store.get_agent(self.db, me),
                                                         "session_id"),
                        commit=commit, **landed)

    def _burst_possible(self, parent: str) -> bool:
        """Could this parent be about to hear from a sibling too?

        The one question the idle-ring holdback turns on (`RING_HOLDBACK`). Coalescing is
        only ever worth a moment's latency where there is something to coalesce WITH, and
        for a `done` that is a fan-out: the caller's row is already `done` by the time
        this is asked, so a live sibling here is another summary that may land in the next
        breath — hold, and let `flush_pending` send one doorbell naming all of them.

        A parent with no other live child cannot have a burst, so nothing is held and its
        doorbell rings on the spot exactly as it always has. That is objective-level
        deliberate: single-child notification is the common case and the one people have
        a feel for, and buying it a five-second wait to fix a five-child pile-up would be
        paying everywhere for a problem that happens in one shape.

        The second half is what makes the LAST child of a burst behave like the rest of
        it. It has no live sibling left — by then they have all reported — so the first
        test alone would ring immediately and name only itself, and the four held
        doorbells behind it would still be owed. An open holdback (`RING_HELD_BACK` inside
        the window) says a burst is already in flight, so that last one joins it and the
        single ring that follows names every child in the pile.
        """
        live = any(c["state"] not in FINISHED
                   for c in store.children_of(self.db, parent))
        return live or self._holdback_open(parent)

    def self_close(self, summary: Optional[str] = None, *, me: Optional[str] = None,
                   stage: Optional[str] = None) -> dict:
        """Close the caller's OWN pane, from any state. The one close an agent runs on itself.

        `sb cleanup` refuses `me` outright — "an agent cannot close its own pane" — because
        every close there is one agent reaching into ANOTHER's, and a caller closing the
        pane it is mid-command in would strand the loop that is doing the closing. This is
        the inside version: run it in the agent's own bash (so `whoami` resolves the caller
        to that agent, by pane id or `SB_AGENT`), and it does the same teardown `cleanup`
        does — board, prompt file, unreadable mail, the `done` row — then closes its own
        pane LAST, as the final act. Everything durable is written before that close,
        because the pane hosts the process running this and nothing after the close is
        guaranteed to run. The pane close itself is handed back to the caller as `target`
        so the CLI can print its confirmation while it still has a pane to print into; see
        `close_own_pane`.

        **Works whatever the state** — working, idle, or already done. It lifts no
        gate about a stranger, because there is no stranger: the caller IS the agent, and
        asking to end yourself is the confirmation, the way naming an agent is for
        `cleanup --force`. This is the whole of "close it, whatever it is doing".

        **Summary optional, and it alone decides whether the parent hears** (Andrew's call,
        2026-09-08):
          - WITH a summary — the parent gets a `[done]` message and its `sb waiting` cohort
            resolves, exactly as `sb done` delivers it; a root with no parent surfaces the
            end of its run to the human. Then the pane closes.
          - WITHOUT one — a SILENT close. Nothing is mailed up and nothing rings; the
            parent is not told. This is the kill-switch shape, a person ending a stuck
            agent from its own bash. A parent part-way through `sb waiting --all` on this
            child is NOT woken by a silent close — there is no result to wake on — and that
            is the accepted cost of closing without a summary.

        **Refused while a descendant is still live.** Closing this pane with children still
        working below would leave a dead parent over live agents — the exact shape
        `live_descendants` guards, and the one whose `done` mail then rings a pane that is
        gone. The caller closes or waits on them first; a parent takes the whole subtree
        with `sb cleanup <name> --force`. Not liftable from here: self-close ends YOURSELF,
        and a force that reached down into non-consenting children is a different authority
        that belongs to the parent's verb, not this one.

        **It runs `done`'s repeat/replay guards but NOT its side-effect flag, deliberately.**
        The repeat/replay guards are load-bearing — without them a self-close after a `done`
        mails the parent a second, stale summary — so they are here. The E4 tracked-write
        flag (`_side_effect_flags`) is not: its actual enforcement is at `sb merge`, which is
        untouched, and the one shape self-close adds over `done` is the summary-LESS kill,
        which has no report to hang a flag on — so flagging only the summary path would be
        the inconsistency, not the fix. An agent that self-closes over unmerged tracked work
        it cannot attribute still meets that refusal where it bites, at the merge.
        """
        me = me or self.whoami()
        if me == HUMAN:
            raise ValueError(
                "`sb close` closes an agent's OWN pane — run it in that agent's bash. "
                "To close another agent from here, `sb cleanup <name>` (or --force for "
                "one that is genuinely stuck).")
        a = store.get_agent(self.db, me)
        if a is None:
            raise ValueError(f"no such agent: {me}")
        self.landing = self._plan_stage(me, stage if summary is not None else None,
                                        must=summary is not None)
        live = self.live_descendants(me)
        if live:
            raise ValueError(
                "still working underneath you: " + ", ".join(live)
                + ". Close or wait on them first — or, from your parent, "
                  "`sb cleanup <you> --force`, which takes the whole subtree leaves-first.")

        # The pane to close, resolved by identity BEFORE any write nulls the row's pane id
        # (`_close_target` reads `a["pane_id"]`). Held back and returned, not closed here.
        #
        # `wrong` REFUSES THE WHOLE CLOSE, before a single write — the same fail-closed rule
        # every other caller of `_close_target` keeps (`cleanup`, `_stop_panes`,
        # `_close_board`). A `wrong` means the pane cannot be proven to be this row's — herdr
        # is unreachable, or a recycled id now holds a stranger — and going on would be worse
        # here than in `cleanup`: it would mark this agent `done`, clear its mail and tell its
        # parent the work finished while the caller's own pane and process keep running,
        # unreachable (`pane_id` nulled) and untracked. So nothing is torn down; the caller
        # retries once herdr answers, or a parent closes the row by name.
        target, wrong = self._close_target(a)
        if wrong is not None:
            raise ValueError(f"cannot close this pane safely: {wrong}. Nothing was changed.")

        # THE REPORT, when there is one. Same rows `sb done` writes — the `[done]` mail, the
        # state, the event — so the parent's mailbox and its cohort wait see an ordinary
        # completion. A summary-less close writes none of this: no mail, no ring, silent.
        #
        # AND THE SAME TWO GUARDS `done` runs, for the same reason: a summary that repeats an
        # already-reported `done`, or replays one a restore carried back, must NOT be mailed a
        # second time — it would overwrite the board's last-done summary and re-ring the
        # parent (see `done`, "A REPEAT IS RECORDED, NOT RE-DELIVERED"). The close still
        # happens either way; only the delivery is suppressed. `_record_done` records the
        # repeat/replay in the log and skips the mail; the ring/surface below is gated to
        # match, so a duplicate self-close closes the pane silently rather than lying upward.
        reported = False
        if summary is not None:
            parent = self.current_parent(me)
            repeat = self._reported_done_and_stayed_there(me)
            replay = not repeat and self._replayed_done_after_restore(me, summary)
            with store.mutation(self.db):
                self._record_done(me, summary, parent, repeat=repeat, replay=replay,
                                  promoted=[], commit=False)
            # OUTSIDE the transaction — the doorbell is a herdr subprocess (see `done`).
            if not repeat and not replay:
                if parent:
                    self._ring(parent, f"{self.tag_for(me, parent)} "
                                       f"{self._say('notify.child_done')}",
                               mode=WHEN_IDLE, hold=self._burst_possible(parent))
                    reported = True
                else:
                    # A root self-closing with a summary is the end of its run, and the human
                    # has no mailbox — the notification IS the delivery, as it is for a root
                    # `done` and for a Question. The summary is durable in the log regardless.
                    self._surface(me, f"done — {summary}")

        # THE TEARDOWN, every write of it before the pane goes. Mirrors `cleanup`'s
        # bookkeeping; the one difference that matters is order — there the pane closes
        # mid-loop, here it must be the last thing that happens. `force=True` on the board
        # for the same reason `cleanup --force` passes it: a board this cannot close is a
        # pane we are already accepting the loss of.
        self._close_board(me, force=True)
        herdr_mod.forget_prompt_file(me, self.repo)
        store.set_state(self.db, me, "done")
        # The row must stop claiming a pane before the close, not after: if the process
        # dies at `close_pane` this null has already landed, so no later sweep retries a
        # release against a dead pane (the stale-id trap `cleanup` documents).
        store.update_agent(self.db, me, pane_id=None)
        # The pane this inbox was reachable through is about to go, so clear what nobody
        # could open afterwards — the same call `cleanup` makes for the same reason.
        self._clear_unreadable_mail(me)
        # And its open Questions, the same as any other close: a self-close removes the
        # pane exactly as `cleanup` does, so a question it asked can no longer be delivered
        # back to it and one asked OF it can no longer be answered by it. Without this, an
        # agent that self-closed (`done --close`) with another still waiting on it left
        # that asker stranded — the dangling row this whole change removes, reached by the
        # one close path `cleanup` is not. See `_drop_questions`.
        self._drop_questions(me, by=me)
        store.log_event(self.db, kind="self_closed", agent=me, reported=reported,
                        summary=(summary[:EVENT_CLIP] if summary else None))
        if summary is not None:
            self._post_comments([*self.landing.prs, *self._unsummarised])
        # NOT `_close_empty_spaces`: the caller is standing in its own workspace, which that
        # helper skips by design (you cannot delete the checkout you are running in). The
        # space is reclaimed later by a parent's `sb cleanup` or the sweep, as it always is.
        #
        # `target` may be None here only for a row that had no pane to begin with (already
        # paneless) — the `wrong` case was refused above, so what comes back is always a
        # pane safe to close, or nothing to close.
        return {"agent": me, "reported": reported, "summary": summary, "target": target}

    def close_own_pane(self, target: Optional[str], *, me: str) -> None:
        """The last act of a self-close: release the name and close the caller's own pane.

        Split from `self_close` so the CLI can print its confirmation while there is still
        a pane to print it into — this kills the process the pane hosts, so it must run
        after the emit and after every durable write. `target` is `self_close`'s already
        identity-checked pane (a `wrong` one was refused there, before any write), so there
        is no ownership decision left here. A `pane_not_found` is this close having already
        happened (a human closed the tab by hand), not a failure; anything else is swallowed
        too, because the row is already `done` with no pane id and a later sweep reconciles a
        pane that outlived its row.
        """
        if not target:
            return
        try:
            self.h.release_agent(target, me, store.next_seq(self.db, me))
            self.h.close_pane(target)
        except HerdrError as e:
            store.log_event(self.db, kind="self_close_pane_gone"
                            if e.code == "pane_not_found" else "self_close_failed",
                            agent=me, error=str(e))

    # -- questions --------------------------------------------------------

    def ask(self, target: str, body: str, *, parts: Optional[dict] = None,
            me: Optional[str] = None, task: Optional[str] = None,
            stage: Optional[str] = None) -> dict:
        """Record a durable Question and return. -> `{"id", "asker", "target"}`.

        THE VERB THAT REPLACED `sb block`. The fault of block was never the stopping —
        that part was right and every prompt still says it — it was that "waiting on a
        person" lived in the agent's `state` column, so there could be exactly one of them
        per agent, it could not say who was being asked, and answering it was a state
        change rather than a thing with a record. A Question is durable, has an id, names
        both ends, and is what `waiting on human` is now DERIVED from
        (`status._derived_row`) rather than declared by.

        `target` is `human`, `parent`, or an agent name. `parent` is resolved here, at the
        moment it is typed, and the RESOLVED name is what is stored: moving this agent
        under a new parent later must not silently repoint an open question at somebody who
        never saw it.

        WHAT HAPPENS NEXT DEPENDS ON THE TARGET, and only on that.

        - **human** — there is no human mailbox, so nothing is sent. The question surfaces
          exactly where a block did: the desktop notification below, `sb status
          --needs-me`, and the board's NEEDS YOU column, all of them driven off the open
          row (`store.open_questions_by_asker`). The asker then ends its turn, and
          nothing forces it to: the Stop gate is gone, and an agent that keeps working
          with a question open is simply working with a question open.
        - **an agent** — messaging stays point-to-point (#325: "no shared Task chat by
          default"), so the question is delivered as an ordinary message with `needs_reply`
          set, and the durable row is what makes it visible on both rows afterwards. The
          message body carries the question's id because the answer verb needs one and the
          recipient has nowhere else to read it; that is the one place a delivered body is
          not verbatim what the sender typed.

        There is no refusal here for a second open question and no single-waiter gate. That
        gate belonged to a one-per-agent state column; a question has an id, so two of them
        are two rows a person can answer separately, which is what the column could never
        represent.
        """
        me = me or self.whoami()
        if me == HUMAN:
            # A person asks an agent by telling it — they have no row to be woken on and
            # no mailbox for the answer to come back to, so a Question from them would be
            # a record nothing could ever close.
            raise ValueError("`sb ask` is for agents — to ask an agent something, "
                             "`sb tell <agent> \"...\" --needs-reply`")
        who = self._resolve(target, me)
        if who != HUMAN:
            if store.get_agent(self.db, who) is None:
                raise KeyError(f"no such agent: {who}")
            # The tree boundary, exactly as `tell` applies it and before anything is
            # written: a question is a message plus a row, and neither may cross it.
            self.require_same_tree(me, who)
        else:
            # A question that RESOLVED to the human obeys the human cap whatever the literal
            # target was, and this is the only place the true target is known. `cli._validate`
            # caps a literal `human` with `validate.reason`, but `parent` from a ROOT agent
            # resolves here to HUMAN carrying an agent-message's 40k cap — which is exactly
            # the C6 hole (a whole report flattened onto a board row) the question cap exists
            # to close. So the cap is enforced off the resolved target, not the typed word;
            # a non-root agent's `parent` resolves to a real agent above and keeps the long
            # cap. Idempotent on the literal-`human` path (already reason-checked in the CLI).
            body = validate.reason(body, "question")
            validate.human_question(parts)
        named = tasks.resolve(self.db, task)["id"] if task else None
        self.landing = self._plan_stage(
            me, stage, must=who == HUMAN, tid=named if tasks.chooses(self.db, me) else None,
            links=[x["target"] for x in (parts or {}).get("links") or []]
            if who == HUMAN else ())
        if tasks.chooses(self.db, me):
            tid = named
        else:
            tid = tasks.ensure(self.db, me)
            if named not in (None, tid):
                tasks.require_choice(self.db, me, "ask about another task")
        with store.mutation(self.db):
            qid = store.create_question(self.db, asker=me, target=who, body=body, commit=False,
                                        target_literal=target, parts=parts, task_id=tid)
            if tid:
                tasks.reopen(self.db, tid, commit=False)
            store.log_event(self.db, kind="question_asked", agent=me, question=qid, task_id=tid,
                            target=who, why=body[:EVENT_CLIP], text=body, commit=False,
                            **stages.save(self.db, self.landing))
        if who == HUMAN:
            # The same surfacing `block` used, and nothing else: a dismissed notification
            # loses nothing, because the open row is what both readouts are driven from.
            self._surface(me, body)
        else:
            # NOT `needs_reply`. That flag exists to make the recipient's inbox say
            # "answer this with `sb tell`", which is the one thing that does NOT close a
            # Question — the line would be telling them to do the wrong thing. The body
            # carries the right verb and the row carries the obligation: the asker's own
            # idle turn is explained by the open question itself (`status.collect`).
            store.put_message(self.db, from_agent=me, to_agent=who, kind="tell",
                              body=self._question_line(qid, body))
            self._ring(who, f"{self.tag_for(me, who)} {self._say('notify.mail')}", mode=NORMAL)
        self._post_comments(self.landing.prs)
        return {"id": qid, "asker": me, "target": who}

    def _question_line(self, qid: int, body: str) -> str:
        """The question as the TARGET AGENT reads it, with the id on it.

        The id is here and not left to a readout because the verb that answers takes one
        (`sb answer <id>`), and a recipient handed only the text would have to go looking
        for the row that carries it.
        """
        return f'{body}  [question {qid} — answer with: sb answer {qid} "<text>"]'

    def answer(self, qid: int, text: str, *, me: Optional[str] = None) -> dict:
        """Answer an open Question: record it, resolve it, and wake the asker.

        Both halves matter and both used to be one thing. `block` was answered by a `sb
        tell` from the human, which meant an ordinary message could clear it by accident
        and nothing anywhere recorded WHAT the answer had been. Here the text is stored on
        the row and delivered as a message, and a bare `sb tell` resolves nothing at all.

        The wake is the same doorbell path an answer to a block took: `answer=True` on the
        ring, which is what keeps it out of the coalescing holdback — the asker is stopped
        waiting for exactly this, and holding it back to bundle it with a burst of
        somebody else's mail is the one case that must never happen.

        An asker whose row has gone still resolves the question; there is simply nobody to
        deliver to. That is the "if its asker is gone, it's dropped" rule arriving from the
        other end.
        """
        me = me or self.whoami()
        q = self._open_question(qid)
        if me != HUMAN and me != q["target"]:
            raise ValueError(
                f"question {qid} was asked of {q['target']}, not you — "
                f"`sb escalate {qid}` re-asks the human, and `sb tell` says something "
                f"without resolving anything")
        self.record_answer(q, text, by=me)
        self._deliver_answer(q, f"answer to {self.asked(q)}: {text}", by=me)
        return {"id": qid, "asker": q["asker"], "answered_by": me}

    def record_answer(self, q, text: str, *, by: str, commit: bool = True) -> None:
        """Close an open Question with this answer. Delivering it is the caller's."""
        store.end_question(self.db, q["id"], state=store.Q_RESOLVED, answer=text, by=by,
                           commit=commit)
        store.log_event(self.db, kind="question_answered", agent=q["asker"],
                        question=q["id"], task_id=q["task_id"],
                        by=by, text=text, commit=commit)

    @staticmethod
    def asked(q) -> str:
        """`question 7 ("which day?")`, as the message that answers it names it."""
        body = " ".join(q["body"].split())[:EVENT_CLIP]
        return f'question {q["id"]} ("{body}")'

    def ring_mail(self, who: str, *, by: str, answer: bool, mode: str = NORMAL) -> None:
        """Ring `who` for mail from `by` that is already in the store."""
        self._ring(who, f"{self.tag_for(by, who)} {self._say('notify.mail')}", mode=mode,
                   answer=answer)

    def resolve_question(self, qid: int, *, me: Optional[str] = None) -> dict:
        """Close an open Question with no answer text, and wake the asker.

        For the answer that happened somewhere else — a person typed it into the agent's
        pane, the decision was taken in a meeting, the thing the asker wanted to know
        stopped mattering. The row records who ended it and when; `answer` stays NULL,
        which is a real outcome and not a gap.
        """
        me = me or self.whoami()
        q = self._open_question(qid)
        if me not in (HUMAN, q["target"], q["asker"]):
            raise ValueError(f"question {qid} is between {q['asker']} and {q['target']}")
        store.end_question(self.db, qid, state=store.Q_RESOLVED, by=me)
        store.log_event(self.db, kind="question_resolved", agent=q["asker"],
                        question=qid, task_id=q["task_id"],
                        by=me)
        if me != q["asker"]:
            self._deliver_answer(q, None, by=me)
        return {"id": qid, "asker": q["asker"], "resolved_by": me}

    def withdraw(self, qid: int, *, me: Optional[str] = None) -> dict:
        """The ASKER retracts its own still-open question. Nobody is woken.

        Its own verb rather than a flag on `resolve`, because it records a different fact:
        `resolved` says somebody dealt with it and `withdrawn` says it was never dealt
        with, and a readout that could not tell those apart would be counting answers
        nobody gave.
        """
        me = me or self.whoami()
        q = self._open_question(qid)
        if me not in (HUMAN, q["asker"]):
            raise ValueError(f"question {qid} is {q['asker']}'s to withdraw")
        store.end_question(self.db, qid, state=store.Q_WITHDRAWN, by=me)
        store.log_event(self.db, kind="question_withdrawn", agent=q["asker"],
                        question=qid, task_id=q["task_id"], by=me)
        return {"id": qid, "asker": q["asker"], "withdrawn_by": me}

    def escalate(self, qid: int, *, me: Optional[str] = None) -> dict:
        """Re-ask the human. The whole of escalation (#325), and deliberately the minimum.

        The row keeps its id, its asker and its text and its target becomes the human, so
        the question a person answers is the question that was asked. Nothing is re-asked
        of the original target and nothing is chained: escalation-as-retargeting is out of
        scope in as many words, and this is what is left when it is taken out.
        """
        me = me or self.whoami()
        q = self._open_question(qid)
        if me not in (HUMAN, q["asker"], q["target"]):
            raise ValueError(f"question {qid} is between {q['asker']} and {q['target']}")
        if q["target"] == HUMAN:
            raise ValueError(f"question {qid} is already the human's")
        store.escalate_question(self.db, qid)
        store.log_event(self.db, kind="question_escalated", agent=q["asker"],
                        question=qid, task_id=q["task_id"], by=me, was=q["target"],
                        why=q["body"][:EVENT_CLIP])
        self._surface(q["asker"], q["body"])
        return {"id": qid, "asker": q["asker"], "target": HUMAN}

    def _asking_human(self, who: str) -> bool:
        """Does this agent have a question open to a PERSON? The readouts' own predicate.

        Read from the Question rows rather than from any state, because there is no state
        to read: asking does not stop an agent and does not mark its row (#325).
        `status.AgentStatus.blocked` is the same fact computed over the whole fleet at
        once, and the two must not come apart — this one exists for the single-row callers
        (`cleanup`) that have no snapshot in hand.
        """
        return bool(store.open_questions(self.db, asker=who, target=HUMAN))

    def _open_question(self, qid: int):
        """The open Question with this id, or a refusal naming what is wrong with it."""
        q = store.get_question(self.db, qid)
        if q is None:
            raise KeyError(f"no such question: {qid}")
        if q["state"] != store.Q_OPEN:
            raise ValueError(f"question {qid} is already {q['state']}")
        return q

    def _deliver_answer(self, q, text: Optional[str], *, by: str) -> None:
        """Put the answer in the asker's mailbox and ring for it. Never raises on a gone row."""
        asker = q["asker"]
        if newtask.is_request(asker):
            if text:
                newtask.launch(self.repo, ["new", f"--request={newtask.bare(asker)}", "--go-on"])
            return
        if store.get_agent(self.db, asker) is None:
            return
        body = (text if text
                else f"question {q['id']} resolved with no answer text: {q['body']}")
        store.put_message(self.db, from_agent=by, to_agent=asker, kind="tell", body=body)
        self.ring_mail(asker, by=by, answer=True)

    def _open_work(self, who: str) -> list[str]:
        """What holds an agent back from cleanup (#331): the Questions it asked."""
        return [f"question {q['id']}" for q in store.open_questions(self.db, asker=who)]

    def _drop_questions(self, who: str, *, by: str) -> None:
        """A closing agent's open Questions end with it — no separate `sb withdraw` first.

        Called from the one place a pane is actually removed (`cleanup`'s close block,
        beside `_clear_unreadable_mail`), so it covers every path that closes an agent
        holding a question: `--force`, the turn switchboard gave up on, and a finished
        agent swept normally. It is NOT gated on `--force`: the trigger is the close, not
        the flag, and a question left open on a row whose agent is gone is the dangling
        row this removes — the `sb cleanup` → `sb withdraw` → clean pipeline the whole
        change exists to collapse.

        Two directions, two outcomes, because the fact each records is different:

        - **Questions this agent ASKED** end `withdrawn`, and nobody is woken — the asker
          is the agent going away. That is the state the manual `sb withdraw` wrote, and
          `withdrawn` (never dealt with) is the honest one: a close is not an answer.
        - **Questions asked OF this agent** end `resolved` with no answer, and the asker
          IS woken — otherwise closing one agent silently strands another that was
          waiting on it, the same dangling row from the other end. `resolved` and not
          `withdrawn` because the asker reads its own row, and `withdrawn` there would
          read as it having retracted a question it never did. The delivered note is the
          mirror of `_deliver_answer`'s "asker is gone" drop, arriving from this side.

        The human-cap / one-waiter invariant is untouched: this only ENDS open questions
        and never opens one, so it cannot put a second waiter on any target — the human
        included.
        """
        for q in store.open_questions(self.db, asker=who):
            store.end_question(self.db, q["id"], state=store.Q_WITHDRAWN, by=by)
            store.log_event(self.db, kind="question_dropped", agent=who,
                            question=q["id"], direction="asked", by=by,
                            target=q["target"])
        for q in store.open_questions(self.db, target=who):
            store.end_question(self.db, q["id"], state=store.Q_RESOLVED, by=by)
            store.log_event(self.db, kind="question_dropped", agent=q["asker"],
                            question=q["id"], direction="asked_of", by=by, closed=who)
            self._deliver_answer(
                q, f"the agent you asked ({who}) was closed before it answered "
                   f"question {q['id']}: {q['body']}", by=by)

    def drop_task_questions(self, task, *, by: str) -> None:
        """Withdraw what is still open about a task being closed, and tell whoever asked."""
        for q in store.open_questions(self.db):
            if q["task_id"] != task["id"]:
                continue
            store.end_question(self.db, q["id"], state=store.Q_WITHDRAWN, by=by)
            store.log_event(self.db, kind="question_withdrawn", agent=q["asker"],
                            question=q["id"], task_id=task["id"], by=by)
            if q["asker"] != by:
                self._deliver_answer(
                    q, f"task {tasks.label(task)} was closed, so your question {q['id']} "
                       f"was withdrawn: {q['body']}", by=by)

    # `sb status` is deliberately NOT here. It is a join of the store against herdr — what
    # an agent was told to be, against what its pane is doing — and belongs to neither, so
    # it lives in status.py and the CLI calls it directly. This module once carried a
    # `status()` that returned store rows alone, which is exactly the readout that reports
    # a stalled agent as busy for the rest of the day.

    # -- lifecycle -------------------------------------------------------

    def cleanup(self, names: Sequence[str] = (), *,
                force: bool = False, dry_run: bool = False,
                me: Optional[str] = None,
                without: Collection[str] = (),
                keep: Collection[str] = ()) -> "CleanupResult":
        """Close agents. With no names, every finished one in the caller's scope.

        `without` is for a dry run: panes the caller will have closed by then. A workspace
        with a pane of `keep` in it stays.

        Safe to be aggressive: closing costs only the pane. Session, summary, messages
        and the on-disk transcript all survive, and `sb restore` brings the agent back.

        Four gates, and which of them a caller may lift is the whole design:

        - **finished, and no unread mail it could still read.** A sweep never lifts these.
          Closing an agent mid-turn would strand whatever it was doing, and taking away
          the pane while a message sits unread loses somebody the answer they are blocked
          on. Mail for an agent that has finished AND lost its name binding is the one
          exception, because it is not mail anybody is going to read either way — see the
          gate itself.

          "Finished" means the agent said so, OR switchboard gave up on its turn edge:
          `status._forget_turn` fired for it and no turn has been taken since — and it
          has a session id, because a row `restore` cannot bring back is the one close
          that costs more than the pane, and turn edges are written for agents that never
          ran `sb` and so have no session id at all. Refusing
          that row forever is how a crashed session came to sit at `working` for six and
          a half hours holding mail. One bar, the same named or swept — see `given_up_on`
          for why it is that one and not `stalled`, which is also true of every agent
          that ended a turn one second ago. The mail gate is NOT lifted with it: mail is
          cleared by the close and by nothing else, so such a row holding mail is still
          refused, and still needs `--force`.
        - **an end nobody reported is re-checked against herdr.** `done` is the agent's
          own word; `failed` is `status._record_gone`'s inference from one `agent list`,
          and that call can be taken mid-spawn or against a herdr that hiccupped. So for
          a `failed` row we ask again, and a sweep never lifts it either.
        - **everything.** `force` lifts all of it, and is only legal for agents named
          outright — it is the escape hatch for an agent that is genuinely stuck (its
          state never advanced, its name was lost by herdr, it holds mail it can never
          read) and that no sweep can therefore ever reach. Naming it IS the confirmation.

        - **live descendants**, lifted by `force` and by nothing else. See
          `live_descendants` for the invariant. This gate was once documented as liftable
          by nothing at all, on the argument that live children are facts about agents you
          did NOT name and no flag about this agent gets to decide their fate. What that
          argument left the operator with was issue #53: a row the board plainly draws,
          refused by name, refused under `--force`, with the only way out being to work
          out for yourself which descendant is holding it and close the subtree by hand.
          `--force` does that by hand-work for you now — it takes the whole subtree, leaves
          first, then the row you named — so the invariant is never broken at any point in
          the sweep, which is the same reason closing from the leaves up was always the
          answer. The argument survives where it is still true: a SWEEP still never lifts
          this, and `--force` is illegal on a sweep, so nothing closes an unnamed subtree
          on its own judgement.

          Named agents get a refusal before anything is closed, rather than a skip: you
          asked for this agent by name, so silence would be a lie. A sweep skips it the
          way it skips every other gate, and logs `cleanup_held` so the log can answer
          "why is that one still here".

        Every gate that holds a candidate back records its reason on the returned
        `CleanupResult.refused`, and logs `cleanup_refused`. A gate firing in silence is
        the bug this closes: `closed: (nothing)` told you the outcome and never the rule,
        and the only remaining move was `--force`, which lifts all it can at once.

        Nothing writes `agents.cleanup` any more — the column and the gate below stay so
        that a row written before the flags went keeps behaving exactly as it did (see
        DESIGN-TRUTH.md's "`--keep`, `--ephemeral`, `--include-kept`, `--leave-children`").
        For every agent spawned since, it is `close` and the gate never fires.
        """
        me = me or self.whoami()
        under: dict[str, list[str]] = {}      # named row → the subtree --force takes with it
        if me == HUMAN:
            scope = self.db.execute("SELECT * FROM agents").fetchall()
        else:
            # An agent may only clean up its OWN subtree — never a sibling's agents.
            scope = self._descendants(me)
        by_name = {a["name"]: a for a in scope}

        if names:
            missing = [n for n in names if n not in by_name]
            if missing:
                raise KeyError("not yours to clean up, or no such agent: "
                               + ", ".join(missing))
            candidates = [by_name[n] for n in names]
            if force:
                candidates, under = self._leaves_up(candidates)
        else:
            if force:
                raise ValueError("--force needs the name of the agent to close: "
                                 "it lifts every safety gate, so it is never a sweep")
            candidates = scope

        # Computed for every candidate up front, so a named agent is refused before
        # anything at all has been closed: half a `sb cleanup a b` is worse than none.
        # Not computed under force at all: `_leaves_up` has already put every one of those
        # live children in `candidates` ahead of their parent, so by the time the parent is
        # reached the answer would be "none" anyway — and asking now, before any of them
        # have been closed, would hold back the very sweep that empties it.
        held = {} if force else {
            a["name"]: kids for a in candidates
            if a["name"] != me and (kids := self.live_descendants(a["name"]))
        }
        if held and names:
            raise ValueError(
                "still working underneath: "
                + "; ".join(f"{p} → {', '.join(kids)}" for p, kids in held.items())
                + ". Close them first: the subtree closes from the leaves up — or "
                  "--force, which does that same walk for you."
            )

        closed = CleanupResult(terminals=list(without))

        def refuse(a, reason: str, *, log: bool = True, expected: bool = False) -> None:
            """Say why this candidate stays. The one exit every gate now takes.

            A dry run reads and never writes, so it records the reason and logs nothing —
            the same rule the live-descendants gate already followed. That gate keeps its
            own `cleanup_held` event rather than logging twice; only its reason comes
            through here.

            `expected` is a claim about a SWEEP's readout and nothing else: it says this
            refusal is the sweep doing its job rather than a row held back. Every refusal
            is recorded and reported either way — see `CleanupResult.expected`.
            """
            closed.refused.append((a["name"], reason))
            if expected:
                closed.expected.add(a["name"])
            if log and not dry_run:
                store.log_event(self.db, kind="cleanup_refused", agent=a["name"],
                                reason=reason[:EVENT_CLIP])

        forgotten: list = []                   # one element once read; [] until then
        unrestorable: set = set()              # over the bar, with no session to come back to

        def given_up_on(a) -> bool:
            """Is this the row whose turn edge switchboard itself gave up on?

            The exemption gate 4a is built on, and the verdict is ONE thing, the same for
            a sweep and for an agent named outright: `status._forget_turn` has fired for
            this row, and it has not taken a turn since. One guard sits on top of it and
            is not part of the verdict at all — a row with no session id, which `restore`
            cannot bring back, is refused however sure we are (see below).

            NOT `status.stalled`, which is the predicate this gate first shipped with and
            was wrong to. `stalled` is `idle and no excuse`, with no idle-duration term in
            it anywhere — the 45-minute debounce lives only on the path where the turn
            edge is STUCK at `working`. The ordinary end of a turn (the `Stop` hook
            writing `turn='idle'`) makes it true at zero seconds, so a child that ran
            `sb tell --needs-reply` and ended its turn to wait for the answer is `stalled`
            while it waits, and a bare sweep — which leads are told to run constantly —
            closed its pane. Nor `turn_doubted`, which is a SINGLE herdr reading past 30
            minutes: its own docstring is that one disagreement must never move a row, and
            a live agent goes 139 minutes without an `sb` call at p99.9.

            `_forget_turn` is the debounced verdict underneath both: `turn_doubted` held
            continuously across the whole `turn_doubt_grace`, every reading in between
            agreeing, with any one disagreeing reading resetting the clock to nothing. It
            is switchboard saying, on its own evidence, that it no longer believes this
            row's turn edge. That is the row the filed incident is about — `turn_forgotten`
            fired at 14:01, `state` sat at `working` until a human forced it at 19:05 —
            and it is the only row this lifts the gate for. Everything below the bar is
            `--force`, which the refusal now names.

            Three reads, in cost order, and no `status.collect` at all:

            - `state` must be RUNNING. A `blocked` row is stopped waiting on a PERSON, and
              a sweep must never take that; it is also the one state gate 4a reports as
              unexpected, which would be a strange thing to then close.
            - `turn` must still be NULL. `_forget_turn` writes NULL, and the only writers
              of anything else are the two hooks at the edges of a turn — so a non-NULL
              edge is the agent having come back, and the verdict is spent. NULL alone is
              NOT the test (it is also every row no hook ever fired for), which is why the
              event has to be there too.
            - `turn_forgotten` in the log, read out of the append-only log rather than a
              new column to migrate onto every existing store. Bounded the same way, and
              a row whose verdict has fallen off the end of that window is simply refused — the failure is a refusal, and
              `--force` is still there.

            Then one live re-check: `_busy`. The three reads above are the store's memory
            of a decision taken up to a whole `turn_doubt_grace` ago, and the act here is
            destructive rather than a prompt: `_ring` re-asks `_busy` before something as
            small as a doorbell, for the smaller version of this reason. With `turn` NULL
            `_busy` is herdr's own reading of the pane, so an agent that came back without
            its hooks writing is still seen. It fails open on an unreachable herdr, so it
            is a veto and not a guarantee.

            Deliberately NOT also gated on herdr having been reachable at all
            (`Snapshot.herdr_error`): the verdict this reads was itself produced from
            herdr, sustained across the full window, and `_sustained` resets on any
            reading that does not flag the row — so a herdr outage cannot accumulate
            toward it. The gate has evidence behind it that `live_descendants`, which is
            store-only for exactly that argument, does not.

            Last, and NOT part of the verdict: a row with no `session_id` is refused. The
            promise this whole gate rests on is `cleanup`'s own — closing costs only the
            pane, because `restore` brings the agent back — and `restore` refuses a row
            with no session id outright. The store learns one from the agent's FIRST `sb`
            call, and until then `hooks._agent_row` resolves the caller by
            `HERDR_PANE_ID` instead, so turn edges — and verdicts about them — are
            written for agents that have never run `sb` at all. Verified live: such a row
            reached `session_id=None`, `turn=None`, `turn_forgotten` in the log, a bare
            sweep took it, and `sb restore` then refused it. It is also the class this
            verdict has the thinnest evidence behind, having never heard from the agent
            itself. `--force` on a named row is still the way through, as everywhere else
            on this gate.
            """
            if a["state"] not in RUNNING or _column(a, "turn"):
                return False
            if not forgotten:
                forgotten.append(self._turns_forgotten())
            if a["name"] not in forgotten[0] or self._busy(a["name"]):
                return False
            if not a["session_id"]:
                unrestorable.add(a["name"])   # for the refusal; see above
                return False
            return True

        for a in candidates:
            if a["name"] == me:
                # Named, this is somebody asking to close the pane they are typing in.
                refuse(a, "that is you — an agent cannot close its own pane")
                continue
            if a["ended_at"] and not a["pane_id"]:
                if not dry_run:
                    # The retry half of a deferred board close, and the ONLY place it can
                    # live. A defer keeps the `board_pane:` row but ends the agent row
                    # honestly — `done`, no pane — because holding the row open instead
                    # would hold a `pane_id` pointing at a pane this sweep already closed,
                    # and a pane id herdr had handed back out. `_close_target` would then
                    # read the stranger who inherited it as a recycled-id mismatch and
                    # refuse the row before ever reaching the board, forever, with
                    # `--force` the only exit. So the row leaves cleanly and the board
                    # comes back to be closed HERE, where there is no pane id left to be
                    # recycled under it. A no-op once the meta row is gone, which it is
                    # for every row that ever closed cleanly — so every sweep may call it,
                    # and each one is another attempt until the board is down.
                    #
                    # `force=force` discards a pending retry rather than deferring it
                    # again, and that is meant: `--force` is documented as the exit that
                    # always ends the row `done` and accepts losing the pane, and a board
                    # it cannot close is precisely a pane it is accepting the loss of.
                    # Deferring here would give a row that is already closed a second way
                    # to survive `--force`, which is the wedge this whole rework removed.
                    self._close_board(a["name"], force=force)
                if set(under.get(a["name"], ())) & set(closed):
                    # `--force` on a row that was already closed, and whose subtree was
                    # still holding it on the board — issue #53's exact repro. The subtree
                    # has just gone, leaves first, which is the whole of what the operator
                    # asked for and got. Refusing "already closed" now would be reporting a
                    # gate against a command that did its job.
                    continue
                # Nothing was held back — this row was closed before the sweep started.
                # But a closed row is not necessarily an absent one: the board draws a
                # subtree while ANY of it still has a pane, so a descendant that reported
                # an end and still holds its pane keeps this row on the board with
                # `already closed` as the only account of it. That reads as the store and
                # the board contradicting each other, and the way out — close the
                # descendant — is exactly what the bare refusal fails to name. So name it.
                # See `pane_holding_descendants`.
                still = self.pane_holding_descendants(a["name"])
                refuse(a, "already closed" + (
                    "" if not still else
                    " — still drawn on the board because these below it still hold a "
                    "pane: " + ", ".join(still)
                    + ". Close them, leaves up, and this row goes with them"
                    + (" — or --force this row, which takes them for you."
                       if names and not force else ".")),
                    expected=True)
                continue
            if a["name"] in held:
                if not dry_run:               # a dry run reads; it never writes
                    store.log_event(self.db, kind="cleanup_held", agent=a["name"],
                                    live_children=",".join(held[a["name"]]))
                refuse(a, "still working underneath: " + ", ".join(held[a["name"]]),
                       log=False)
                continue                      # the invariant; see the docstring
            gave_up = False        # per candidate; only ever asked of an unfinished row
            if not force:
                gave_up = a["state"] not in FINISHED and given_up_on(a)
                if a["name"] in unrestorable:
                    # Over the bar and refused anyway, which is the one refusal here that
                    # would otherwise read as the stall not having been noticed. Say what
                    # actually holds it: no session id, so this is the one close that is
                    # not free. Never `expected` — a sweep is FOR skipping rows that are
                    # merely still working, and this is not one of those: nothing in the
                    # fleet will ever move it, so the person sweeping is the only one who
                    # can, and they learn nothing from a line they never see.
                    refuse(a, "its turn edge was given up on, but it never ran sb — no "
                              "session id, so sb restore could not bring it back"
                              + (". --force closes it anyway" if names else ""))
                    continue
                if a["state"] not in FINISHED and not gave_up:
                    # only finished agents, or ones switchboard has given up on
                    #
                    # A row nothing has reported the end of used to sit here forever: the
                    # 45-minute repair clears the stuck turn edge but never touches
                    # `state`, so a crashed session read `working` to this gate for the
                    # rest of the day and `--force` — which this refusal did not mention —
                    # was the only way out. `given_up_on` is the exemption; the wording is
                    # the rest of it.
                    #
                    # An agent with an open question for a PERSON is the one row in here a
                    # sweep must still say out loud. An agent that is merely working will
                    # finish on its own and the next sweep takes it; one that is waiting on
                    # an answer is waiting on the person most likely to be the one who just
                    # ran `sb cleanup` and is about to walk away believing the fleet is
                    # idle. It used to be the `blocked` state that carried this; the state
                    # is gone (#325) and the fact it stood for is read off the Question.
                    #
                    # `--force` is named only where it would be taken: it is illegal on a
                    # sweep (see above), so promising it to a sweep would be pointing at a
                    # command that answers with a refusal of its own.
                    asking = self._asking_human(a["name"])
                    refuse(a, ("waiting on an answer from a person, not finished — it has "
                               "not reported an end" if asking else
                               f"{a['state']}, not finished — it has not reported an end")
                              + (". --force closes it anyway" if names else ""),
                           expected=not asking)
                    continue
                if a["state"] == GONE_STATE and not self._end_still_holds(a["name"]):
                    refuse(a, f"recorded {GONE_STATE}, but herdr still has its pane — "
                              f"nobody reported this end")
                    continue
                if (store.unread_for(self.db, a["name"], mark=False)
                        and not self._finished_and_unreachable(a["name"])):
                    # Unread mail it could still read holds the row, as it always has.
                    # Mail for an agent whose turn ended and whose name no longer binds is
                    # a different thing: nothing announces it, nothing reads it, and
                    # holding the row open does not make it any more readable — it only
                    # jams that row forever, closable by neither a sweep nor `--force`
                    # having been meant. Closing loses nothing; the message survives, and
                    # `sb restore` brings back an inbox that still holds it.
                    #
                    # A row we gave up on reaches this gate now that the one above lets it
                    # through, and it is the gate that holds it: mail is cleared by the
                    # close (`_clear_unreadable_mail`, below) and by nothing else, so
                    # there is no path where the mail goes and the row stays. Saying only
                    # "unread mail it could still read" about a row whose turn edge we
                    # threw away reads as the stall not having been noticed at all, so say
                    # which gate this is — and what lifting it costs, since nothing is
                    # lost: the message survives and `sb restore` brings back the inbox.
                    refuse(a, "unread mail it could still read" if not gave_up else
                              "unread mail, and giving up on its turn does not lift that "
                              "gate — only closing the row clears the mail"
                              + (". --force closes it: the message survives in its inbox"
                                 if names else ""))
                    continue
                if work := self._open_work(a["name"]):
                    refuse(a, "still owns open work: " + ", ".join(work)
                              + (". --force closes it anyway" if names else ""))
                    continue
                # A row written before `--keep` was removed. Nothing writes this any
                # more, so this only ever fires for an agent that predates the removal —
                # and for that one it holds exactly as it always did. Naming the agent is
                # still the instruction to close it.
                if a["cleanup"] != "close" and not names:
                    refuse(a, f"{a['name']} was spawned to be kept — name it to close it")
                    continue
            # Below `--force` and above the dry run, and both are the point. This is not a
            # policy gate about whether the operator meant it — every gate above is — it is
            # the check that the thing about to be destroyed is the thing they named, and
            # `--force` overrides intent, not identity. A dry run must report it for the
            # same reason: it is asked what a real run would do, and a real run would
            # refuse. See `_pane_still_theirs`.
            target, wrong = self._close_target(a)
            if wrong is not None:
                refuse(a, wrong)
                continue
            if dry_run:
                closed.append(a["name"]); continue
            if force and a["state"] == WORKING:
                # Force cannot tell stuck from busy — every gate above is skipped, so an
                # agent mid-turn is closed exactly like a wedged one and the only trace
                # was `cleanup(forced=True)`, which says nothing about what was taken
                # away. Say it, in the shape `cleanup_held` already uses for "why is that
                # one still here". Nothing is sent first and nothing is refused: this is
                # the escape hatch, and naming the agent is the confirmation.
                store.log_event(self.db, kind="cleanup_forced_live", agent=a["name"],
                                state=a["state"])
            if gave_up:
                # The other way a row that never reported an end gets closed, and the one
                # nobody typed `--force` for. `cleanup_forced_live` says a person overrode
                # the gate; this says the gate opened by itself, on a turn edge we had
                # already thrown away — otherwise the only trace of a sweep taking a
                # `working` row is a `cleanup` event that looks exactly like closing a
                # finished one.
                store.log_event(self.db, kind="cleanup_given_up", agent=a["name"],
                                state=a["state"], named=bool(names))
            try:
                if target:
                    # `target`, not `a["pane_id"]`: the pane herdr says this agent's
                    # terminal is in right now, which is the recorded one except where the
                    # recorded one has gone stale. See `_close_target`.
                    self.h.release_agent(target, a["name"], store.next_seq(self.db, a["name"]))
                    self.h.close_pane(target)
            except HerdrError as e:
                if e.code == "pane_not_found":
                    # The pane is already gone — a human closed it by hand, or herdr lost
                    # it. That is this close having happened, not having failed, and
                    # treating it as a failure left `pane_id` set on the row so every
                    # later sweep repeated the same doomed call, forever.
                    store.log_event(self.db, kind="cleanup_pane_gone", agent=a["name"])
                else:
                    store.log_event(self.db, kind="cleanup_failed", agent=a["name"],
                                    error=str(e))
                    if not force:
                        refuse(a, f"herdr could not close its pane: {e}", log=False)
                        continue
                    # Under force we fall straight on into the bookkeeping below and mark
                    # this row `done` with no pane, having just failed to close its pane.
                    # That is deliberate — `--force` is documented as the override that
                    # always ends done, and making the commit conditional would leave
                    # somebody's genuinely stuck agent still stuck after a herdr blip —
                    # but committing it silently is the row asserting a pane is gone that
                    # nobody confirmed is gone. So say so, by name, and carry the pane id
                    # into the event: the next line discards the only reference to it, and
                    # a still-live pane is then unreachable through the store forever.
                    store.log_event(self.db, kind="cleanup_forced_unconfirmed",
                                    agent=a["name"], pane_id=target, error=str(e))
                    print(f"sb: {a['name']}: pane {target} could not be closed "
                          f"({e}) — forcing it done anyway, so the pane may still be "
                          f"open with nothing left pointing at it", file=sys.stderr)
            # The board went up beside this agent, so it comes down with it — otherwise
            # closing an agent leaves an empty tab behind, once per agent. After the
            # skip above, so a close we abandoned leaves the board with its live pane.
            # A defer here is NOT a reason to hold this row back. The agent's own pane is
            # closed and its row ends `done` with no pane, exactly as it always did; only
            # the `board_pane:` row survives, and the already-closed branch above retries
            # it every later sweep. Refusing instead would leave a `pane_id` on the row
            # pointing at a pane that is gone and whose id herdr can hand out again —
            # see there. `force=force` so `--force` drops the board rather than deferring.
            self._close_board(a["name"], force=force)
            # Same rule for the file its system prompt was read from: it is this agent's
            # state, written by the spawn, so it goes when the pane does rather than
            # accumulating one file per agent ever spawned. After the skip above too — a
            # close that did not happen leaves a live agent's prompt where it is.
            herdr_mod.forget_prompt_file(a["name"], self.repo)
            # And NOT the codex equivalent, which is a whole private home directory. It
            # holds this agent's rollouts and its `AGENTS.md`, which are its transcript and
            # — since a resumed codex session re-reads that file every turn rather than
            # carrying a system prompt — its protocol. Closing is contractually allowed to
            # cost the pane and nothing else, so it stays. See `codex.forget_home`.
            store.set_state(self.db, a["name"], "done")
            # The pane is gone, so the row must stop claiming one: the "already gone"
            # guard above is `ended_at and not pane_id`, and a stale id defeated it — a
            # second sweep then retried release/close against a dead pane every time.
            store.update_agent(self.db, a["name"], pane_id=None)
            # The pane this agent's inbox was reachable through has just gone, so whatever
            # is still sitting in it is now mail nobody can ever open. Cleared HERE and not
            # left to the next flush because the flush chases `unseen()`, and mail that was
            # already stamped un-announceable is not in it: that backlog would sit unread
            # for the life of the store, holding a closed agent in NEEDS YOU with no
            # command left that could clear it. Nothing is read, deleted or hidden — see
            # `_clear_unreadable_mail`.
            self._clear_unreadable_mail(a["name"])
            # The pane is gone, so an open Question on this row is a question nobody can
            # ask or answer any more: one it ASKED can never be delivered back to it, and
            # one asked OF it can never be answered by it. Ended here, beside the mail and
            # for the same reason — the close is what makes both unreadable — so closing an
            # agent that holds a question no longer needs a separate `sb withdraw` first.
            # See `_drop_questions`.
            self._drop_questions(a["name"], by=me)
            store.log_event(self.db, kind="cleanup", agent=a["name"], forced=force)
            # This close just created the shape the board draws as a dead parent over
            # live children: the row's pane is gone and a descendant's is not, so the
            # subtree stays drawn with nothing left in it that anybody is typing into.
            # The gate above is `live_descendants`, which is state-only by design — a
            # descendant that reported `done` and has not been cleaned up yet does not
            # hold it, and must not (a stale-open pane would jam its parent forever). So
            # this is not a gate and closes nothing: it is the same fact the `already
            # closed` refusal spells out, said at the moment it is created rather than
            # the next time somebody trips over it. Asked AFTER the close, which costs
            # nothing — closing this pane does not touch a descendant's — and is what
            # makes `--force` silent here: `_leaves_up` closed the subtree first, so the
            # set is empty by the time the parent is reached, correctly.
            if still := self.pane_holding_descendants(a["name"]):
                store.log_event(self.db, kind="cleanup_still_drawn", agent=a["name"],
                                descendants=",".join(still))
                print(f"sb: closed {a['name']} — still drawn on the board because these "
                      f"below it still hold a pane: {', '.join(still)}. Close them and "
                      f"the row goes with them.", file=sys.stderr)
            closed.append(a["name"])
        # One event per row the operator actually typed, naming what went with it. The
        # per-descendant `cleanup` events say each pane closed and `cleanup_forced_live`
        # says which were mid-turn; neither says "these came down because somebody forced
        # their parent", and that is the question the log gets asked after a subtree
        # disappears. Written from `closed` rather than from `under`, so it lists what was
        # taken and not what was aimed at.
        done_now = set(closed)
        for named, kids in under.items():
            if not dry_run and (taken := [k for k in kids if k in done_now]):
                store.log_event(self.db, kind="cleanup_forced_subtree", agent=named,
                                descendants=",".join(taken))
        self._close_empty_spaces(candidates, closed, me=me, dry_run=dry_run, keep=keep)
        return closed

    def _leaves_up(self, named: list) -> tuple[list, dict[str, list[str]]]:
        """What `--force <name>` closes: the subtree under it, deepest first, then it.

        The live-descendants gate is lifted by ordering and not by exemption. Every gate in
        `cleanup` is checked per row as the loop reaches it, so putting a parent's
        descendants ahead of it means that by the time the parent is considered they are
        closed, `live_descendants` is empty, and the invariant in it was true at every
        single step — which is exactly what "close the subtree from the leaves up" always
        asked the operator to do by hand. Nothing here decides to close anything; it
        decides the order in which `cleanup` asks.

        Reverse breadth-first is enough for "deepest first": `_descendants` yields by
        increasing depth, and every descendant of a row is deeper than it, so reversing
        puts each row after everything beneath it. A cycle in `parent` would not terminate
        `_descendants` in the first place, so this inherits whatever that does.

        Rows that are already closed — ended, no pane — are left out unless the operator
        typed them: there is nothing to take, and including them would turn one `--force`
        into a page of `already closed` about rows nobody mentioned. A row the operator DID
        name stays in whatever state it is in, because it still owes them an answer.

        Returns the candidates in order, and a map from each named row to the descendants
        added under it — which is what the caller reports and logs against.
        """
        out: list = []
        seen: set[str] = set()
        under: dict[str, list[str]] = {}
        for a in named:
            kids: list[str] = []
            for d in list(reversed(self._descendants(a["name"]))) + [a]:
                mine = d["name"] != a["name"]
                if mine and d["ended_at"] and not d["pane_id"]:
                    continue                        # nothing left to take; see above
                if mine:
                    kids.append(d["name"])
                if d["name"] in seen:
                    continue                        # named twice, or two named rows overlap
                seen.add(d["name"])
                out.append(d)
            under[a["name"]] = kids
        return out, under

    # -- the space, once the agents in it are gone --------------------------------------

    def _close_empty_spaces(self, candidates: Sequence, closed: "CleanupResult", *,
                            me: str, dry_run: bool, named: bool = False,
                            keep: Collection[str] = ()) -> None:
        """The second half of cleanup: close the space too, once nothing is left in it.

        > **Cleanup closes the agents, closes the tab, and closes the entire space and
        > deletes the worktree if everything else is closed too.** (DESIGN-TRUTH.md)

        The code had only the first two halves, and had never once had the third: not one
        workspace in this repo's history carried `retired_at`, because `workspace_close`'s
        only caller in the package was the CLI verb a person types by hand. This is the
        missing trigger, and deliberately nothing else — every gate, every inventory and
        every deletion below it is `workspace_close`'s, unchanged, because a second
        implementation of "is it safe to delete this directory" is the one thing this
        change must not add.

        Which spaces are looked at: the ones the candidate agents worked in. That is the
        caller's own scope already — an agent may only clean up its own subtree, so it can
        only ever reach spaces its own descendants opened — and for the human sweeping the
        whole fleet it is every space with a row, which is exactly the accumulation this
        closes.

        Three kinds of space are skipped in silence rather than refused, because none of
        them is news: one already retired, a **bare** one (no checkout of its own, so the
        close would delete nothing and would retire an orchestrator's space out from under
        a sweep aimed at agents), and **the space the caller is standing in**. That last
        one is a rule this level has to keep on its own: `workspace_close`'s gates
        deliberately excuse the caller — its row, its process tree — so that an agent told
        to close its own workspace can, and a sweep inheriting that excusal would delete
        the directory it is running in. Asked for by name that is a legitimate command;
        arrived at by a sweep it is never what anybody meant.

        A refusal from a gate is recorded and never raised: the agents are already closed
        by the time this runs, and a space that will not close is not a reason to fail the
        cleanup that did.

        `named` is the caller saying a PERSON asked about these spaces by name, and the
        only thing it changes is whether standing in one is worth a line. Silence about
        that is right for a sweep — "you are working in it" is the sweep's own posture,
        every half hour, about a space nobody mentioned. It is wrong for `sb workspace
        close <dispatcher>`: a human tidying a subtree up from inside one of its
        worktrees is the ordinary place to be standing, and the answer they got was
        indistinguishable from "that dispatcher had no forked spaces at all" — with the
        dispatcher retired by then, so the re-run says `already` and the space is orphaned
        for good, silently. The other silent skips stay silent under `named` too: nothing
        recorded, already retired, or nothing there to delete is not news on any route.
        """
        seen, said = [], set()
        my_names, my_dirs = self._my_spaces(me)
        for a in candidates:
            w = a["workspace"]
            if not w or w in seen or w in said:
                continue
            if w in my_names:
                # Deduped like `seen` and for the same reason: one space is one line,
                # however many candidate rows are filed under it.
                said.add(w)
                if named:
                    closed.spaces_refused.append(
                        (w, "it is the workspace you are working in, and a close never "
                            "takes the space it is being run from"))
                continue
            seen.append(w)
        for name in seen:
            row = store.get_workspace(self.db, name)
            if row is None or row["retired_at"] or row["checkout"] is None:
                continue                       # unrecorded, done already, or nothing to delete
            if any(live.is_under(d, row["checkout"]) for d in my_dirs):
                # The caller's own directory under another name. Reported rather than
                # skipped when a person named this close — see `named`.
                if named:
                    closed.spaces_refused.append(
                        (name, f"you are standing in {row['checkout']}, and a close never "
                               f"deletes the directory it is being run from"))
                continue
            why = self._space_ready(name, row, me=me, closing=closed if dry_run else None,
                                    keep=keep)
            if why is None and not dry_run:
                try:
                    # The nested close's own panes are this command's too: it closed them,
                    # so a report that counts only the caller's workspace names one pane
                    # and takes two off the board.
                    closed.panes.extend(self.workspace_close(name, me=me)["closed"])
                except ValueError as e:        # whatever arrived while we were looking
                    why = str(e)
            if why is None:
                closed.spaces.append(name)
                continue
            closed.spaces_refused.append((name, why))
            if not dry_run:
                store.log_event(self.db, kind="cleanup_space_held", workspace=name,
                                reason=why[:EVENT_CLIP])

    def _my_spaces(self, me: str) -> tuple[set, set]:
        """What the caller must never sweep away: its own workspace, and its own directory.

        Both, and by two different keys, because either alone misses a real case. The name
        misses an agent working in a checkout recorded under a different workspace name —
        two names over one directory is a shape `workspace list` exists to show. The
        directory misses the human, who has no row at all: `os.getcwd()` is the only thing
        that says where `sb cleanup` was typed, and a human standing in a worktree whose
        agents have all finished would otherwise have it deleted underneath them.
        """
        names, dirs = set(), set()
        try:
            dirs.add(os.getcwd())
        except OSError:                        # our own cwd was deleted under us
            pass
        row = store.get_agent(self.db, me) if me != HUMAN else None
        if row is not None:
            if row["workspace"]:
                names.add(row["workspace"])
            if row["cwd"]:
                dirs.add(row["cwd"])
        return names, dirs

    def _space_ready(self, name: str, row, *, me: str,
                     closing: Optional["CleanupResult"] = None,
                     keep: Collection[str] = ()) -> Optional[str]:
        """None if this space would close unattended, else the gate's own reason it stays.

        `workspace_close`'s own checks, run read-only and in the cheap-first order a sweep
        needs: the records and the git status before the process scan, because the scan is
        an `lsof` per space and most spaces are held back by something a query already
        knows. It is not a second gate — every one of these runs again inside the close
        that follows, which is what actually authorises the deletion; this only decides
        whether to spend the destructive command on it at all, and gives a dry run
        something true to print.

        `confirm=False` throughout, which is the policy decision this fix makes explicit:
        **a sweep never answers a question that was put to a person.** Ignored content
        nobody has looked at holds the space for `sb workspace close <name> --yes`. Work
        git can see holds it too. What a clean, committed, *unmerged* branch does NOT do
        is hold it — DESIGN-TRUTH is explicit that aggressive cleanup destroys `sb
        restore` and that this is accepted, and `_finish` deletes the branch with `-d`,
        so an unmerged branch simply stays behind with every commit on it.

        `closing` is a dry run's result so far. The agents in it, and whatever runs in their
        panes, count as already gone, and the idle terminals that would go are added to it.
        """
        checkout = row["checkout"]
        gone = set(closing or ())
        verdict = store.checkout_verdict(checkout, cwd=self.repo)
        if verdict == store.CHECKOUT_ABSENT:
            # Nothing is there, so nothing there can be lost: the records are the only
            # thing that can hold it back.
            try:
                self._records_gate(name, checkout, me=me, gone=gone)
            except ValueError as e:
                return str(e)
            return None
        if verdict != store.CHECKOUT_OK:
            return (f"{checkout} is not a worktree of this repo, and unknown is not "
                    f"empty")
        primary = self._primary_checkout()
        if primary is None:
            return "git would not say where this repository's own checkout is"
        if _same_dir(checkout, primary):
            return "its checkout IS this repository's primary working tree"
        try:
            self._records_gate(name, checkout, me=me, gone=gone)
            self._filed_gate(name, me=me, gone=gone)
            self._inventory_gate(name, checkout, confirm=False)
            # The close this is deciding whether to spend WILL take these panes, so a
            # sweep that counted their idle shells would hold every space back on the
            # strength of the one thing the close removes — which is exactly how
            # `sb cleanup` came to close the agents and leave the spaces (#134).
            taken = {p for n in gone for p in self._restore_pane_targets(
                store.get_agent(self.db, n))} | set(
                    () if closing is None else closing.terminals)
            spare = [(pane, pid) for pane, pid in self._spare_panes(name, checkout)
                     if pane not in taken]
            for pane, pid in spare:
                if pane in keep:
                    return "a terminal there stays, because another open task uses it"
                running = None if pid else terminals.running_in(self.h, pane)
                if running and terminals.BOARD not in running:
                    return f"{running} is still running in a terminal there"
            self._gate(name, checkout, me=me, gone=gone,
                       ignore={p for _, p in spare if p} | self._running_in(taken))
        except ValueError as e:
            return str(e)
        if closing is not None:
            closing.terminals.extend(pane for pane, _ in spare)
        return None

    def _running_in(self, panes: Collection[str]) -> set[int]:
        """Every process in these panes: each one's shell and everything below it."""
        shells = set()
        for pane in panes:
            try:
                shells.add(self.h.pane_process(pane).get("shell_pid"))
            except HerdrError:
                continue
        parents = self._parents() or {} if shells else {}
        return {pid for pid in parents if _ancestry(pid, parents) & shells}

    # -- the automatic sweep -------------------------------------------------------------

    def sweep(self, *, dry_run: bool = False, now: Optional[float] = None) -> dict:
        """Close every workspace that has nothing left to lose. Runs unattended.

        The trigger is `sb board`, twice an hour on the system clock — see
        `switchboard/sweep.py`, which holds the schedule, the lock that keeps twenty
        boards to one sweep, and every rule below that is not a gate. **No board running
        means no sweep**, which is the accepted cost of not having a daemon.

        This is the acting half, and it acts through exactly one command: every deletion
        below is `workspace_close`'s, with its gates, its inventory, its process scan and
        its ordering unchanged. Nothing here deletes anything itself, for the reason
        `_close_empty_spaces` gives — a second implementation of "is it safe to delete
        this directory" is the one thing this must not add. What this adds is the
        POLICY that decides which safe deletions are also WANTED ones:

          live agent > dirty tree > unpushed code > too young > delete

        read cheapest-first and stopping at the first thing that holds. The first two are
        the gate's own answers, taken from the listing rather than re-asked, so the whole
        machine is scanned once for a sweep rather than once per space.

        Two kinds of row are candidates, because a stale workspace has two shapes and the
        first version of this only had one. A checkout that is THERE takes the policy
        above. A checkout that is ABSENT — the row and its branch outlived the directory —
        takes `_sweepable_gone`, which is the records gate and nothing else, because every
        question the policy asks is a question about a directory. 92 of the 277 rows in
        the 2026-08-16 census were absent, none of them was reachable by anything
        automatic, and each one was a `sb workspace close <name>` somebody typed by hand
        (#77).

        A **bare** space stays out, and that is a choice rather than an oversight: it is an
        orchestrator laid over somebody else's checkout, so closing it deletes nothing and
        retires a dispatcher's space out from under a sweep aimed at agents — the
        exemption `_close_empty_spaces` already keeps, and this keeps it too.

        A **retired** row is not a candidate for closing either, because it is already
        closed. It is a candidate for being DELETED, which is a separate pass at the end:
        see `_forget_retired`, and note that it takes the workspace's agent rows with it
        because deleting the row alone resurrects the name as `absent`.

        A refusal is never raised. A sweep looks at the whole fleet, most of it is held
        back by something ordinary, and one space that will not close is not a reason to
        abandon the ones that will. Everything held is returned with the reason it was
        held, which is the half of this a person actually reads: the three worktrees in
        the census holding unpushed code are meant to show up here every half hour until
        somebody deals with them.
        """
        now = time.time() if now is None else now
        me = self.whoami()
        out: dict = {"swept": [], "held": [], "forgotten": [], "dry_run": dry_run,
                     "at": int(now), "looked": 0}
        gap = store.workspace_fill_gap(self.db)
        if gap:
            # The same refusal `workspace_close` opens with, made once instead of per
            # space: with the store mid-rebuild nothing here can be trusted to name what
            # it is about to delete.
            out["stopped"] = gap
            return out
        git = sweep_mod.reader(self.repo)
        try:
            base = sweep_mod.base_ref(git)
        except sweep_mod.Unknown as e:
            out["stopped"] = str(e)
            return out
        # The one directory this must never be aimed at, established once and before
        # anything is looked at rather than per space: not knowing where it is disqualifies
        # the whole sweep, exactly as it refuses a single `workspace_close`.
        primary = self._primary_checkout()
        if primary is None:
            out["stopped"] = ("git would not say where this repository's own checkout is")
            return out
        my_names, my_dirs = self._my_spaces(me)
        for w in self.workspace_list()["workspaces"]:
            name, checkout = w["name"], w["checkout"]
            if w["verdict"] not in (store.CHECKOUT_OK, store.CHECKOUT_ABSENT):
                continue                       # bare, retired, unreadable
            if _same_dir(checkout, primary):
                continue                       # the repository's own working tree
            if name in my_names or any(live.is_under(d, checkout) for d in my_dirs):
                continue                       # never the space the sweep is standing in
            out["looked"] += 1
            if w["verdict"] == store.CHECKOUT_ABSENT:
                why, facts = self._sweepable_gone(w, me=me)
            else:
                why, facts = self._sweepable(w, git=git, base=base, me=me, now=now)
            if why is None and not dry_run:
                try:
                    self.workspace_close(name, me=me,
                                         confirm=not sweep_mod.IGNORED_HOLDS)
                except ValueError as e:        # whatever arrived while we were looking
                    why = str(e)
            if why is None:
                out["swept"].append(name)
            else:
                out["held"].append({"name": name, "reason": why, **facts})
        # Last, and after the loop rather than inside it: a row this sweep just retired is
        # a row this sweep may forget, and doing it in one pass at the end means the tick
        # that deletes a worktree also takes its bookkeeping, instead of leaving it for a
        # tick half an hour later.
        out["forgotten"] = self._forget_retired(me=me, dry_run=dry_run)
        if not dry_run:
            store.log_event(self.db, kind="sweep", swept=",".join(out["swept"]) or None,
                            looked=out["looked"], held=len(out["held"]),
                            forgotten=len(out["forgotten"]))
        return out

    def _forget_retired(self, *, me: str, dry_run: bool) -> list[str]:
        """Delete the retired rows, and the agent rows that would resurrect them.

        The third of #77's open questions, decided by Andrew on 2026-08-25: retired rows
        are deleted outright rather than filtered out of the listing. Retirement was
        designed as a record of end-of-life and not a tombstone, and for a workspace
        somebody reopens that is right — but nothing had ever deleted a `workspaces` row,
        so "not a tombstone" and "permanent" had become the same thing. 111 of the 277
        rows in the census were retired and no command could remove one.

        **The agent rows go with the workspace row, and that pairing is the whole of why
        this is correct.** `workspace_list` is a UNION of three sources and the retired row
        is what SUPPRESSES the `agents`-derived reading of the same name; deleting it
        alone brings the name straight back as `absent`, pointing at the deleted checkout,
        and the sweep then holds it every tick on "no workspace called 'x' is recorded".
        Measured in an isolated clone before this was written, which is also why the
        deletion lives here and not in `store.forget_workspace`.

        What that costs, stated plainly: `sb restore` for those agents, and their rows in
        `sb inspect`. The bar it clears is that a RETIRED workspace's checkout is already
        deleted, so there was nowhere for `sb restore` to put one back even before this.
        Mail and events are untouched — history, not state, and a forgotten agent's message
        to a live one belongs to the live one's record.

        Three gates, and the last two are the ones a shorter version would have missed:

        - the workspace is retired, which is what says its life is over;
        - every agent row filed under it is FINISHED. An unfinished row is a live claim,
          and a retired workspace holding one is drift for a person to look at, not
          something to delete underneath them;
        - no unfinished agent ANYWHERE names one of them as its parent. A lead in a
          retired workspace can have a child still working in a different one, and
          deleting the lead's row would leave that child's `parent` pointing at nothing —
          `sb done` and `sb tell parent` route through exactly that column.
        """
        forgotten = []
        for row in store.all_workspaces(self.db):
            name = row["name"]
            if not row["retired_at"]:
                continue
            if self._unfinished_in(name, exclude=me):
                continue                       # a live claim on a workspace that ended
            kin = [r["name"] for r in self.db.execute(
                "SELECT name FROM agents WHERE workspace=?", (name,)).fetchall()]
            if me in kin:
                # The caller's own row, which the gate above excuses the way every gate in
                # this command excuses it — so without this the excusal would carry
                # straight through into deleting the row of the agent doing the sweeping.
                continue
            if kin and self._has_unfinished_child(kin):
                continue                       # a child of theirs is still working
            forgotten.append(name)
            if dry_run:
                continue
            for agent in kin:
                store.drop_agent(self.db, agent)
            store.forget_workspace(self.db, name)
            store.log_event(self.db, kind="workspace_forgotten", workspace=name,
                            closed=",".join(kin) or None)
        return forgotten

    def _has_unfinished_child(self, parents: Sequence[str]) -> bool:
        """Is any agent still working under one of these, from outside the set itself?

        `_forget_retired`'s third gate. Scoped to UNFINISHED children because that is what
        the `parent` column is load-bearing for — routing `sb done` and `sb tell parent` —
        and a finished child never routes anywhere again. `NOT IN parents` because the set
        is being deleted whole: one member's row naming another's is not a reason to keep
        either.
        """
        marks = ",".join("?" * len(parents))
        return self.db.execute(
            f"SELECT 1 FROM agents WHERE parent IN ({marks}) AND name NOT IN ({marks}) "
            f"AND state NOT IN {FINISHED} LIMIT 1",
            (*parents, *parents),
        ).fetchone() is not None

    def _sweepable_gone(self, w: dict, *, me: str) -> tuple[Optional[str], dict]:
        """None if this already-gone checkout's row may be tidied away, else what holds it.

        `_space_ready`'s absent branch, said in the sweep's own two-value shape. Nothing
        is at that path, so nothing there can be lost, and every question `_sweepable`
        asks is a question about a directory: what is live in it, what is dirty in it,
        what its ignored files weigh. Asked of a path that is not there they do not answer
        "empty", they answer "unknown" — which is why routing an absent row through
        `_sweepable` would have held every one of them forever on "git would not say what
        is in it".

        The records gate is the one rule that still applies, for `_close_gone`'s reason:
        an unfinished agent row under that path is a claim that somebody is still working
        there, and a deleted directory does not retract it.

        The branch is deliberately not asked about. `_finish` deletes it with `git branch
        -d`, which refuses an unmerged one, so the commits on a branch nothing merged
        survive this untouched — the same bargain `sweep` documents for a worktree it
        deletes, and the reason an absent row needs no landing check of its own.
        """
        name, checkout = w["name"], w["checkout"]
        facts: dict = {"checkout": checkout, "branch": w["branch"], "gone": True}
        try:
            self._records_gate(name, checkout, me=me)
        except ValueError as e:
            return str(e), facts
        return None, facts

    def _sweepable(self, w: dict, *, git, base: str, me: str,
                   now: float) -> tuple[Optional[str], dict]:
        """None if this worktree may go, else the first thing that holds it — and why.

        Order is cheapest-first and, where it is not, safest-first. The two facts that
        come out of the listing (what is live in the directory, what git can see in it)
        are free by the time this runs, so they are asked before any per-space git call.

        Every unknown holds. A scan that could not be made, a git that would not answer, a
        checkout whose branch nothing can name: none of those is evidence that there is
        nothing to lose, and this is the one loop in switchboard that acts on its own
        conclusions with nobody watching.
        """
        name, checkout = w["name"], w["checkout"]
        facts: dict = {"checkout": checkout, "branch": w["branch"]}
        if w["live_verdict"] == "unknown":
            return ("this machine could not be asked what is running in it, and unknown "
                    "is not empty"), facts
        if w["live_verdict"] == "live":
            who = ", ".join(sorted({p["command"] for p in w["live"]})[:3])
            return f"{who} still running in it", facts
        try:
            self._records_gate(name, checkout, me=me)
            self._filed_gate(name, me=me)
        except ValueError as e:
            return str(e), facts
        weight = w["ignored"] or {}
        if weight.get("dirty") is None:
            return "git would not say what is in it", facts
        if weight["dirty"]:
            # Named rather than counted with the ignored files, because this is the one
            # thing in a worktree that exists nowhere else, and a sweep's report is where
            # it has to be visible: `sb workspace list` shows only an ignored count, and
            # six dirty trees sat behind it unnoticed in the 2026-08-16 census.
            facts["dirty"] = weight["dirty"]
            return (f"{weight['dirty']} file(s) in it are modified or untracked — work "
                    f"git can see, and the one thing with no copy anywhere"), facts
        if sweep_mod.IGNORED_HOLDS and weight.get("unknown"):
            return (f"{weight['unknown']} ignored file(s) nobody has looked at "
                    f"(`sb workspace close {name} --yes`)"), facts
        branch = self._branch_for(name, checkout) or w["branch"]
        if not branch:
            return "nothing names the branch it is on", facts
        facts["branch"] = branch
        try:
            tip = sweep_mod.tip_of(git, branch)
            left = sweep_mod.stranded(git, tip, base)
            facts["stranded"] = len(left)
            if left:
                paths = sorted(sweep_mod.paths_of(git, left))
                facts["docs_only"] = sweep_mod.docs_only(paths)
                if not facts["docs_only"]:
                    shown = ", ".join(paths[:3]) + ("..." if len(paths) > 3 else "")
                    return (f"{len(left)} commit(s) on {branch} are on no remote and in "
                            f"no history but this one, and they are not docs: {shown}"), facts
            last_commit = sweep_mod.last_commit_at(git, tip)
        except sweep_mod.Unknown as e:
            return str(e), facts
        facts["landed"] = not facts.get("stranded")
        recent = sweep_mod.too_recent(last_commit, self._last_activity(name), now)
        return (recent, facts) if recent else (None, facts)

    def _last_activity(self, workspace: str) -> int:
        """When anything last happened in this workspace, epoch seconds. 0 if nothing did.

        Its agents' own rows and their events, which is every trace an agent leaves in the
        store: spawned, ended, and every `sb` command in between. 0 is a checkout the
        store has no rows for at all — git knows it and nothing else ever did — and it
        reads as ancient, which leaves the commit clock deciding on its own.
        """
        r = self.db.execute(
            "SELECT MAX(t) AS last FROM ("
            "  SELECT MAX(created_at) AS t FROM agents WHERE workspace=?"
            "  UNION ALL SELECT MAX(ended_at) FROM agents WHERE workspace=?"
            "  UNION ALL SELECT MAX(created_at) FROM events WHERE agent IN ("
            "    SELECT name FROM agents WHERE workspace=?))",
            (workspace, workspace, workspace)).fetchone()
        return int(r["last"] or 0)

    def live_descendants(self, name: str) -> list[str]:
        """Descendants of `name` whose work is still going. The invariant's one predicate.

        > **INVARIANT: an agent whose pane is closed has no descendant whose pane is
        > still working.**

        Before this it was true by luck: `children_of` existed in exactly one place, to
        scope a sweep to the caller's subtree, and nothing anywhere asked "does this
        agent have live children?" before ending it. Everything that closes a pane on
        purpose asks here now, so the invariant holds by construction rather than by
        nobody having tried yet.

        Why it matters is not tidiness: a child of a closed parent reports with `sb
        done`, which writes the summary to the parent and rings it. The parent has no
        pane, so the ring fails (`ring_failed`) and the summary sits unread in the store
        forever, which is precisely the "the board looks fine and something is silently
        not happening" class.

        **The STORE only, deliberately not herdr.** An agent missing from `agent list`
        looks identical
        whether it died or herdr hiccupped, and a hiccup that read as "no live children"
        would wave through exactly the close this exists to stop. A row that says
        `working` when the pane is long dead costs a refusal, which the human undoes by
        closing that row; the other way round costs live work.

        A row is born `working`, so a child mid-spawn counts as live. That is the safe
        direction: it is also the child that would be hardest to notice missing.

        **What this cannot cover, and nothing can: a parent's pane that simply dies** — a
        crash, a closed tab, a herdr restart (route A1). There is no caller there to
        refuse, so the invariant is a property of what switchboard *does*, not of what
        the world does to it. What the model says about that shape is: it is not a state
        anything here creates, it is already recorded when it bites (`ring_failed` on the
        child's `done`), and it is nameable — this method, asked of the dead parent,
        answers it. The board draws it as an ordinary archived row with its live children
        under it, which is the honest picture and not a special case.
        """
        return [a["name"] for a in self._descendants(name)
                if a["state"] in store.LIVE_STATES and not a["ended_at"]]

    def pane_holding_descendants(self, name: str) -> list[str]:
        """Descendants that still hold a pane — why a closed row is still on the board.

        The wider question than `live_descendants`, and a different one: that predicate is
        "still working" and gates a close; this is "still drawn" and gates nothing. A
        descendant that has reported `done` and not yet been closed is dead to the first
        and alive to the second, and that gap is the whole of the disagreement an operator
        sees when `sb cleanup` says `already closed` about a row `sb status` lists.

        Two callers, both after the fact and neither a gate: the `already closed` refusal,
        which explains a disagreement somebody has already tripped over, and the close
        itself (`cleanup_still_drawn`), which says the same thing at the moment it is
        created so the shape is countable instead of only reconstructable.

        THE STORE ONLY, for the same reason `live_descendants` is — an absence from
        `agent list` reads identically whether the pane went or herdr hiccupped. The risk
        is the opposite way round here, though: this decides nothing, so a stale
        `pane_id` costs one over-helpful sentence and never a close that should not have
        happened. `pane_id` is switchboard's own record of a pane it opened and has not
        closed (the close path clears it), which is as close to "what the board is
        drawing" as anything the store can answer.
        """
        return [a["name"] for a in self._descendants(name) if a["pane_id"]]

    def _descendants(self, name: str) -> list:
        """Every row beneath this one, by a walk down `parent`.

        THE ONE READER THAT IS NOT A SINGLE STATEMENT (§2.3, raw reader 4), and so the one
        that needs `read_snapshot`. The walk asks `children_of` once per level; a
        re-parent committing between two of those questions could move a row out of a
        branch already visited (it vanishes from the answer) or into one not yet visited
        (it appears twice) — a subtree assembled from two different trees, which `cleanup`
        would then act on. Inside one snapshot the whole walk sees the pre-state or the
        post-state and never a mix.

        The walk itself is UNCHANGED — same order, same rows, same cycle behaviour (a
        cycle in `parent` does not terminate here; `_leaves_up` says so too).
        """
        out, frontier = [], [name]
        with store.read_snapshot(self.db):
            while frontier:
                kids = store.children_of(self.db, frontier.pop())
                out.extend(kids)
                frontier.extend(k["name"] for k in kids)
        return out

    def _restore_pane_targets(self, a) -> set:
        """The panes a restore is entitled to close: this agent's own, and its board's.

        Both are ids WE recorded — `agents.pane_id` from the spawn, and the
        `board_pane:<name>` meta row `_open_board` writes — so a pane that is not one of
        them is nobody's business of ours, however much it looks like a leftover.

        The board pane is in here for a second reason beyond tidiness: `_open_board` skips
        opening one when the recorded id is still in `pane_ids()`, so a surviving board
        pane left standing would cost the restored agent the board half of its pair — the
        two-pane layout is the thing this whole path is trying to come back into.

        Never raises. A meta table that will not read is one fewer pane to close, which is
        the direction that leaves a shell behind rather than taking somebody's terminal.
        """
        panes = {a["pane_id"]} if a["pane_id"] else set()
        try:
            row = self.db.execute("SELECT value FROM meta WHERE key=?",
                                  (f"board_pane:{a['name']}",)).fetchone()
        except Exception:                      # noqa: BLE001 — a missing/locked meta table
            return panes
        if row and row["value"]:
            panes.add(row["value"])
        return panes

    def _close_restore_panes(self, a, workspace_id: str, cwd: str) -> None:
        """Close the dead shells a restore has just replaced — ONLY this agent's own.

        Pane ids survive a herdr restart, and that is the fact this is built on. Measured
        against an isolated instance on herdr 0.8.2 (`kill -9` the server, restart it
        against the same session): every pane came back with the id and the workspace id
        it had, sitting in the cwd it had, and only `terminal_id` was new. So the two ids
        we recorded before the crash still name the two panes this agent left behind, and
        the cleanup can be aimed at them by name rather than swept over a directory.

        That is the whole difference from the version this replaces, and it is a safety
        one rather than a tidiness one. Aiming by workspace-and-cwd closed EVERY idle
        shell in the checkout, which on a shared workspace is also where an unrelated
        closed agent's leftover sits — and where a human's own idle terminal sits. That
        was a documented limitation while a person typed `sb restore --sweep` and watched
        it; it is not one worth keeping now that a herdr restart runs this by itself
        (`collector.run_auto_restore`).

        The other three checks stay exactly as they were, and each still refuses on its
        own: the pane must be in the workspace this restore is landing in, its cwd must be
        the agent's checkout, and `pane_shell` must prove it is an idle shell. Together
        with the recorded id they are what stands between this and a pane id that herdr
        handed to somebody else — ids are reused, so a recorded id is an aim, never a
        proof.

        Closing nothing is an accepted outcome. A pane created after herdr's last session
        snapshot does not come back at all, and one whose id did not survive is one we
        cannot attribute; both leave an empty shell on screen, which is a mess somebody
        can close and not a loss.

        The capability check keeps older adapters usable.  In particular, the broker's
        test fake does not model pane listing or process inspection; teaching it those
        behaviours would make a fake claim to exercise the real restart path.
        """
        pane_list = getattr(self.h, "pane_list", None)
        pane_shell = getattr(self.h, "pane_shell", None)
        if not workspace_id or not callable(pane_list) or not callable(pane_shell):
            return
        targets = self._restore_pane_targets(a)
        if not targets:
            return
        name = a["name"]
        target_cwd = _resolved(str(cwd))
        if target_cwd is None:
            return
        for entry in pane_list():
            pane = entry["pane_id"]
            if pane not in targets:
                continue
            if entry.get("workspace_id") != workspace_id:
                continue
            pane_cwd = entry.get("cwd")
            if not pane_cwd or _resolved(pane_cwd) != target_cwd:
                continue
            if pane_shell(pane) is None:
                continue
            try:
                self.h.close_pane(pane)
            except HerdrError as e:
                kind = ("restore_stale_pane_gone" if e.code == "pane_not_found"
                        else "restore_stale_pane_close_failed")
                store.log_event(self.db, kind=kind, agent=name, pane=pane,
                                error=str(e))
                continue
            store.log_event(self.db, kind="restore_stale_pane_closed", agent=name,
                            pane=pane)

    def _restore_tab(self, a, wsid: str, where, *, env: Optional[dict] = None) -> str:
        """The pane a restore comes back into — in the space it came from, by NAME once the
        recorded id has died with the herdr that issued it.

        This is the one caller for which "the placement is a preference" was quietly
        costing the whole point of the command. herdr ids are handed out per run
        (`_tab_for`), so after a restart EVERY recorded `workspace_id` is dead: `_tab_for`
        gets `workspace_not_found`, purges the id from every row holding it, and falls
        through to a bare tab wherever herdr happens to have focus. For an ordinary spawn
        that is the right trade. For a restore it is not — the agent is being brought back
        *into the space it came from*, that space's NAME is on the row, and
        `_workspace_id` is exactly the live by-name lookup that turns it into a fresh id.
        The existing fallback on `restore`'s resolution line never reaches this: it only
        fires when the recorded id was empty to begin with, which after a spawn it never
        is. So this is the second step of a two-step call rather than a change to
        `_tab_for`, which `delegate` and the workspace spawn also use.

        The bare tab from the first attempt is CLOSED before the retry. It is ours, and a
        restore that leaves one empty shell behind per dead workspace is the orphan the
        rest of this path already goes out of its way not to create.

        Degrading is still allowed at the end of it: if the name resolves to nothing (the
        space itself is gone, not just its id), the bare tab stands, exactly as it does
        today. And the name-resolved id is NOT recorded on the row — resolving a workspace
        NAME is one-to-many with nothing to validate the answer (`_parent_workspace_id`
        tier 4), good enough to aim a tab at and never good enough to write down as where
        this agent is.
        """
        # CREATE FIRST, THEN CLOSE, and that order is load-bearing: a workspace whose
        # last pane closes is destroyed by herdr, so closing this agent's pair before
        # making its new tab empties the very space the restore is aiming at. Measured on
        # herdr 0.8.2 with a real agent: both panes closed, then `tab create --workspace
        # w6A` came back `workspace_not_found`, the id was purged from every row holding
        # it and the agent came back in a bare tab — the placement this whole method
        # exists to keep. Creating first leaves the space occupied throughout, and it is
        # the safer order for the cleanup too: the new pane is live when the old ids are
        # matched, so herdr cannot have handed one of them to it.
        pane, landed = self._tab_for(wsid, where, env=env)
        if not wsid or landed or not a["workspace"]:
            # Nothing was recorded, or what was recorded still works: no second guess.
            self._close_restore_panes(a, landed or wsid, str(where))
            return pane
        byname = self._workspace_id(a["workspace"])
        if not byname or byname == wsid:
            return pane
        try:
            self.h.close_pane(pane)
        except HerdrError as e:
            store.log_event(self.db, kind="orphan_pane", agent=a["name"], error=str(e))
        pane, landed = self._tab_for(byname, where, env=env)
        # The same cleanup against the new run's id, and after the tab for the same
        # reason as above.
        self._close_restore_panes(a, byname, str(where))
        store.log_event(self.db, kind="restore_workspace_reresolved", agent=a["name"],
                        workspace=a["workspace"], was=wsid, now=landed or "")
        return pane

    def restore(self, name: str, *, workspace: Optional[dict] = None,
                me: Optional[str] = None) -> str:
        """Bring a closed agent back with its full context.

        Verified: `--resume` in a fresh pane restores the conversation and replays the
        transcript, so closing really is free.
        """
        # The tree boundary, before the row is even looked up: whether a name outside the
        # caller's tree exists is itself something the caller may not learn. `me=None`
        # means an internal caller (`_top`), which has already resolved who
        # it is acting for and is not crossing anything.
        if me is not None:
            self.require_same_tree(me, name)
        if store.get_agent(self.db, name) is None:
            raise KeyError(f"no such agent: {name}")
        with self._restore_lock(name):
            self._forget_agent_caches()
            return self._restore(name, workspace=workspace)

    @contextlib.contextmanager
    def _restore_lock(self, name: str):
        """One restore of an agent at a time, across every `sb` using this store. The kernel
        lets go if the holder dies."""
        d = Path(self.db.execute("PRAGMA database_list").fetchone()["file"]).parent / "restoring"
        d.mkdir(exist_ok=True)
        with (d / f"{name}.lock").open("w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            yield

    def _restore(self, name: str, *, workspace: Optional[dict]) -> str:
        a = store.get_agent(self.db, name)
        if not a["session_id"]:
            raise ValueError(f"{name} has no session id; nothing to restore")
        if self._alive(name):
            # Checked BEFORE a tab is made. herdr refuses `agent start` under a name it is
            # already running, all three attempts, and the tab created ahead of that was
            # left behind — one orphan empty pane per attempt to restore something that
            # never went away.
            # THE WORD "running" IS ABOUT THE PANE, and the message says so because the
            # three liveness readouts reading as though they disagreed is a thing Andrew
            # filed. `sb status` answers about the TURN, `sb waiting` about whether a
            # child's result is still to come, and this one about whether there is a
            # session to bring back — so a `done` row with its pane still open truthfully
            # gets `done`, a waitable cohort seat and `already running`, all at once.
            # Naming which question this is costs a clause and stops the reader having to
            # work it out from three commands.
            raise ValueError(
                f"{name} is already running — nothing to restore. Its pane is still open, "
                f"whatever its STATE column says: a terminal word there is a report about "
                f"the task, not a missing session. "
                f"To reach it: sb inspect {name}, or sb tell {name} \"...\""
            )
        # And never back into a workspace that is being taken apart. Restoring is the
        # third door into one — the agent comes back into the checkout it was recorded
        # in, which is the directory the teardown is about to remove — and a door that
        # only the spawn paths guard is not guarded.
        self._refuse_retiring(a["workspace"])
        # Come back into the workspace it belongs to, not into whichever one has focus.
        ws = workspace or {}
        # What we recorded when it was spawned, before the ambiguous name lookup: a
        # workspace NAME resolves to a checkout, and one checkout can be open in several
        # workspaces, so deriving it would bring the agent back somewhere else.
        wsid = (ws.get("workspace_id") or _column(a, "workspace_id")
                or self._workspace_id(a["workspace"]))
        where = ws.get("path") or a["cwd"] or str(self.repo)
        # A worktree that has been deleted is the end of this agent, and saying so is the
        # whole of the fix: herdr silently substitutes `$HOME` for a `--cwd` that does not
        # exist, so restoring into a removed checkout reported `restored <name>` and put a
        # live agent in Andrew's home directory with none of its context and every
        # intention of writing there. DESIGN-TRUTH is explicit that restore is gone once
        # the worktree is — the push is the recovery path for the work — so this refuses
        # and names the branch the work is still on.
        #
        # Checked here rather than in `_tab_for`, which `delegate` and the workspace spawn
        # also call: this is the one caller whose directory was recorded long ago and can
        # have been removed since.
        if not Path(where).is_dir():
            branch = store.agent_branch(self.db, name)
            raise ValueError(
                f"{name} cannot be restored: its checkout is gone ({where}). "
                + (f"Its work is on branch {branch} — that branch is the recovery path, "
                   f"not restore."
                   if branch else
                   "No branch was recorded for it, so there is nothing to bring back.")
            )
        # The corrected id is deliberately dropped: restore rewrites pane and state, never
        # `workspace_id`, so a row `_tab_for` just cleared keeps the NULL it was given.
        # Same tier it was spawned on, resolved BEFORE the tab exists — a restored codex
        # agent needs `CODEX_HOME` in its new pane's environment exactly as a fresh one
        # does, and a pane's environment is fixed when its shell launches. The old spec
        # line lived below the spawn's `start_agent` call; it has moved up rather than
        # been duplicated.
        #
        # The role is what we recorded, and the tier table is what turns that back into a
        # spawn — without this a restored agent silently comes back on the provider CLI's
        # default model, which is the one thing "restored with its full context" must not
        # quietly mean.
        #
        # `tier` is the caller's `--model` override, if there was one, and it wins over the
        # role's own tier for the same reason: restore brings back the SAME agent, not a
        # fresh one of its role. Empty (no override, or a row predating the column) falls
        # through to the role's tier, which is exactly what this line did before.
        spec = roles_mod.get_or_fallback(self.roles, a["role"], self.repo).stored_spec(
            _column(a, "tier") or None)
        pane = self._restore_tab(a, wsid, where, env=self._spawn_env(name, spec))
        # A restored agent gets the same proof a fresh one does — its pane is just as new,
        # and it comes back into the same checkout it would otherwise come back on the
        # installed build for. The tab is ours, so a refusal closes it rather than leaving
        # an empty shell behind, exactly as a failed `agent start` does below.
        try:
            self._ready_pane(name, pane, where, env=self._spawn_env(name, spec))
        except PaneUnusable:
            try:
                self.h.close_pane(pane)
            except HerdrError as e:
                store.log_event(self.db, kind="orphan_pane", agent=name, error=str(e))
            raise
        # NO `prompts` on this path, for either provider, and that is deliberate rather
        # than an omission: `--resume` brings a Claude session back whole, system prompt
        # included, and a codex home's `AGENTS.md` is still on disk from the spawn and is
        # re-read every turn. `codex.write_home` leaves it alone when it is handed none.
        try:
            agent = self.h.start_agent(name, pane, resume=a["session_id"], spec=spec,
                                       model_args=spec.cli_args(), cwd=Path(where))
        except Exception:
            # The tab is ours; a failed restore must not leave an empty shell behind.
            try:
                self.h.close_pane(pane)
            except HerdrError as e:
                store.log_event(self.db, kind="orphan_pane", agent=name, error=str(e))
            raise
        store.update_agent(self.db, name, pane_id=agent.pane_id or pane,
                           terminal_id=agent.terminal_id)
        # A restored agent comes back into the same two panes a spawned one opens in.
        # `delegate` is the one place every SPAWN passes through, and restore is not a
        # spawn — it makes its own tab and starts its own agent — so the split it never
        # asked for was the whole of the difference: `sb restore` handed back a single
        # full-width pane with no board beside it, and only an agent restored under a
        # top-level name got one, from `_top`'s second call.
        #
        # `where`, not the repo root, for `_open_board`'s own reason: the board must read
        # the checkout this agent actually lives in. `where` is the directory restore has
        # just proven exists, several lines above.
        #
        # The pane herdr actually put the agent in, not the one we asked for — the same
        # value the row above was updated with, and the same choice `delegate` makes.
        self._open_board(name, agent.pane_id or pane, cwd=where)
        # An agent whose last word was a report comes back as it left, finished, and is
        # working again from its next `sb` command like any other (`_revive`). Set to
        # working, it would be drawn as stuck. Every other one is brought back to life.
        # `turn` is CLEARED rather than set, and it is the one place that clears it. A
        # resumed session is a new session in a new pane that has been given nothing yet,
        # so whatever edge the old one last recorded says nothing about this one — and if
        # the old one died mid-turn, the word left behind is `working`, which would come
        # back with it and hold the restored agent's mail forever. NULL is the honest
        # reading: no edge observed, so `status` and `_busy` fall back to herdr until the
        # first prompt fires `UserPromptSubmit`.
        # `absent_since` goes with them, and it is not tidiness. Since wave 4 that stamp
        # is KEPT rather than cleared for a restorable absence (`status._confirmed_gone`),
        # so it is the record of a session that is gone — and this agent's is not any more.
        # Left behind, the next sweep would still read it as a recorded crash and report
        # `already running` about a row it should not have considered at all.
        self.db.execute(
            "UPDATE agents SET turn=NULL, absent_since=NULL" + (
                "" if self._left_finished(a) else ", ended_at=NULL, state='working'")
            + " WHERE name=?", (name,))
        self.db.commit()
        # WHAT IT WAS HOLDING IS NEWS AGAIN (§9: "Messages and answers held for a
        # non-live agent are delivered on restore"). Its unread mail never went anywhere —
        # `sb inbox` has always handed it over — but everything written while the pane was
        # gone had `delivered_at` stamped so the doorbell would stop chasing a pane that
        # was not there (`flush_pending`, `_clear_unreadable_mail`). Left stamped, a
        # restored agent would have to think to run `sb inbox`; un-stamping it puts the
        # backlog back in `unseen()`, so the next `flush_pending` announces it into the
        # pane that now exists. Unread only: a message it already read is not news.
        self._collect_landed(name)
        held = store.reannounce_for(self.db, name)
        tid = tasks.ensure(self.db, name)
        store.log_event(self.db, kind="restore", agent=name, task_id=tid, held=held or None)
        if tid:
            tasks.reopen(self.db, tid)
        self._reseed_on_restore(a)
        return name

    def _left_finished(self, a) -> bool:
        """Did this agent report done, rather than have its row ended by a close?"""
        last = self.db.execute(
            "SELECT kind FROM events WHERE agent=? AND kind IN ('done','revived','delegate') "
            "ORDER BY id DESC LIMIT 1", (a["name"],)).fetchone()
        return a["state"] == "done" and last is not None and last["kind"] == "done"

    def _reseed_on_restore(self, a) -> None:
        """A restored agent comes back on its STORED SEED, with its grants dropped.

        Two rules, and the second is the subtler one.

        **Grants do not rehydrate.** `cleanup` ends the grant lifetime and `restore` starts
        a fresh one (§2.1). Bringing them back would make a right that has no revoke and no
        expiry effectively permanent, and remove the blast-radius bound that makes grants
        cheap to give.

        **The seed, never the raw role template.** A spawn seeds the full template now
        (§2.1), so for a row spawned since that change the stored seed and the template are
        the same set. It still reads the STORED seed rather than the template because a
        LEGACY row — one narrowed by the old ∩-rule before this change — legitimately holds
        less than its template, and reseeding it from `roles` would silently widen it past a
        ceiling with no grant recorded and no granter in the log. `agents.seed_capabilities`
        is written once at spawn and never mutated precisely so this read is possible.

        **It is not a silent narrowing.** The count of dropped grants goes to the operator
        (`restore_note`, printed by the CLI) AND to the agent, as mail it reads on its first
        turn back — anything still needed is one `sb grant` away, and neither party can act
        on a set that changed without being told. The agent's copy travels as a MESSAGE
        rather than as an inline prompt: it is durable, it survives a doorbell that does not
        ring, and it arrives through the same inbox everything else does.

        A NULL seed is a row from before the substrate and has no capability rows either;
        there is nothing to reseed from and nothing to report, and deriving a seed for it
        here would be the substrate inventing a set for a row it never wrote.
        """
        self.restore_note = None
        name = a["name"]
        try:
            seed = a["seed_capabilities"]
        except (IndexError, KeyError, TypeError):
            seed = None
        if seed is None:
            return
        caps = sorted(seed.split())
        dropped = store.reseed_capabilities(self.db, name, caps)
        if not dropped:
            return
        self.restore_note = (
            f"resumed with seed caps ({', '.join(caps) or 'none'}); "
            f"{dropped} prior grant(s) not carried over")
        store.put_message(self.db, from_agent=HUMAN, to_agent=name, kind="tell",
                          body=f"[sb] You were restored, so you are back on the capabilities "
                               f"you were spawned with ({', '.join(caps) or 'none'}) and "
                               f"{dropped} capability grant(s) you held before are gone — "
                               f"grants end when an agent is closed and are not brought back. "
                               f"If you still need one, ask for it: "
                               f"sb tell parent \"...\".")

    def restore_sweep(self, *, dry_run: bool = False, me: Optional[str] = None,
                      auto: bool = False,
                      after_restart: bool = False) -> "RestoreSweepResult":
        """Bring back everything a herdr restart just took out, in one call.

        The whole command is a scope, a selection and an order; every agent it restores
        goes through `restore` unchanged, one at a time, with `restore`'s own gates.

        **Scope, and the thing to say out loud about it.** `me == HUMAN` sees the whole
        store; an agent sees `_descendants(me)` and nothing else — the same split
        `cleanup` already makes, and NOT a lifting of `require_same_tree`. That matters
        more here than anywhere: a crash cohort is by construction spread across whatever
        trees existed at that moment, because a herdr restart does not respect tree
        boundaries. So a sweep run from inside an agent systematically under-recovers — it
        gets its own subtree back and leaves its siblings' trees for somebody else to
        notice. That is correct and it is deliberate ("there was a crash" is not a reason
        to let an agent reach into a tree it was never given), and it is why the CLI's own
        help says plainly that this only brings back *everything* when a human runs it.
        The inner `restore` is therefore called with `me=None`: the boundary was enforced
        once, by construction, in the query that built the scope.

        **Selection: durable state, not recency.** §9 is explicit that restore works from
        durable Task/Agent state rather than "heuristics such as how recently an agent was
        used", so the cohort is every row in scope whose session is gone and that nobody
        closed — however old. See `_crash_cohort`, which also says what the ten-minute
        window that used to bound this dropped, and why nothing that restored before stops
        restoring.

        **Order.** Parents before children, so a restored child's mail has a live pane to
        land in. Independent trees are independent and may fall in any order.

        **Idempotency.** Second run is a no-op: every row it already brought back is now
        running and is skipped by name. Nothing about that is new machinery — `restore`
        refuses a live agent on its own — but the sweep classifies it up front so the
        second run reports `already running` rather than a list of failures.

        **`auto` is the label on the event AND the one gate a person's sweep does not
        get.** The collector runs this command by itself once a death has been confirmed
        (`collector.run_auto_restore`), but a confirmed death is not yet a restart: a pane
        closed by hand looks identical to `_crash_cohort`. So the automatic half acts only
        on a cohort that is restart-SHAPED — several agents down together, `_looks_like_restart`
        — and restores nothing otherwise, while a person typing `sb restore --sweep` is
        trusted to mean it and reaches the same scope, cohort, order and refusals with no
        such gate. What the flag also buys is that `sb log` can tell a fleet that came back
        on its own from one somebody asked for, the first question about a restore nobody
        remembers ordering.

        **`after_restart` picks the agents herdr's last stop took out**, the ones that had
        reported done included (`_restart_cohort`).

        **One herdr check, at the top, and never read as an empty cohort.** A herdr that
        cannot be asked fails identically for every candidate, so it refuses the whole
        sweep once instead of N identical per-row errors. `_agent_states()` returning None
        is "we cannot tell", which is the one answer this command must never round down to
        "nothing to restore" — that reads as reassurance in exactly the moment it is
        false. A dry run refuses on it too: its classification is a liveness question, and
        an answer nobody could ask is not a preview of anything.
        """
        me = me or self.whoami()
        live_now = self._agent_states()
        if live_now is None:
            raise ValueError(
                "herdr cannot be reached, so nothing can be restored and nothing can be "
                "checked — this is NOT 'nothing to restore'. Start herdr and run it "
                "again; the agents are still in the store either way."
            )
        if me == HUMAN:
            scope = self.db.execute("SELECT * FROM agents").fetchall()
        else:
            scope = self._descendants(me)

        out = RestoreSweepResult()
        # `debounced` is the automatic half's extra bar and the whole of what separates the
        # two cohorts: `auto` acts only on a crash the COLLECTOR recorded, a typed sweep
        # also on one herdr's list shows directly — the whole-machine crash case, where the
        # collector died before it could mark anything.
        cohort = self._restart_cohort(scope, live_now) if after_restart \
            else self._crash_cohort(scope, live_now, debounced=auto)
        if auto and not self._looks_like_restart(cohort):
            # The automatic half declines a cohort that is not restart-shaped and restores
            # NOTHING — see `_looks_like_restart` and `[restore] auto`. Logged so a fleet
            # that did not come back on its own is a recorded decision, not silence: the
            # question after a restart nobody remembers is "did it try", and this answers
            # it. A human's sweep never reaches here; `auto` is the whole gate.
            store.log_event(self.db, kind="restore_sweep", dry_run=dry_run, by=me,
                            auto=auto, restored=[], skipped=[], unrestorable=[],
                            failed=[], declined="not a fleet-wide restart",
                            cohort=[a["name"] for a in cohort])
            return out
        for a in cohort:
            name = a["name"]
            if not a["session_id"]:
                # Excluded from the attempt and never from the report. A row that silently
                # does not appear reads exactly like a row that came back.
                branch = store.agent_branch(self.db, name)
                out.unrestorable.append((name, "no session id recorded — " + (
                    f"restore cannot bring it back; its work is on branch {branch}"
                    if branch else
                    "restore cannot bring it back, and no branch was recorded either")))
                continue
            if name in live_now:
                out.skipped.append((name, "already running"))
                continue
            if dry_run:
                # The one refusal a preview can see for itself, and the one it most has
                # to: a crash cohort is exactly where checkouts have been removed, and a
                # dry run that lists a row as "would restore" when nothing can restore it
                # is a preview of the wrong command. `restore` still owns the
                # authoritative refusal and its wording — this only declines to promise.
                where = a["cwd"] or str(self.repo)
                if not Path(where).is_dir():
                    branch = store.agent_branch(self.db, name)
                    out.failed.append((name, f"its checkout is gone ({where})" + (
                        f"; its work is on branch {branch}" if branch else "")))
                    continue
                out.append(name)
                continue
            try:
                self.restore(name, me=None)
            except Exception as e:                # noqa: BLE001 — one row, not the batch
                # Per row, always. A deleted checkout, a workspace mid-teardown, a
                # transcript Claude Code cannot resume: each is one name's bad news and
                # none of them is a reason to abandon the rest of the cohort.
                out.failed.append((name, str(e)))
                store.log_event(self.db, kind="restore_sweep_failed", agent=name,
                                error=str(e))
                continue
            out.append(name)
        if after_restart and dry_run:
            return out                     # `sb web` asks this every few seconds
        store.log_event(self.db, kind="restore_sweep", dry_run=dry_run, by=me,
                        auto=auto,
                        restored=list(out), skipped=[n for n, _ in out.skipped],
                        unrestorable=[n for n, _ in out.unrestorable],
                        failed=[n for n, _ in out.failed])
        return out

    def _crash_cohort(self, scope, live_now, *, debounced: bool = False) -> list:
        """The rows a sweep offers to bring back, parents first. See `restore_sweep`.

        ENUMERATED FROM DURABLE STATE, not from a recency window. §9: "Restore operates
        from durable Task/Agent state, not heuristics such as how recently an agent was
        used: an agent belonging to an open Task is eligible however old it is." So the
        cohort is every row in scope whose runtime session is gone and that NOBODY CLOSED
        — `status.is_closed`, the durable proxy for "belongs to an open Task" until the
        first-class Task object lands (#332/#333). An agent that went down before
        breakfast comes back exactly like one that went down a minute ago.

        WHAT THIS DROPPED, said plainly because it is a behaviour change: the old cohort
        was a union of rows still inside their absence debounce, rows confirmed `failed`
        within `SWEEP_RECENT`, and (typed only) rows the store thought alive that herdr no
        longer listed. Every one of those is a SUBSET of this, so nothing that used to
        restore stops restoring; what is added is everything the ten-minute window used to
        drop on the floor.

        THE TWO ROWS THAT ARE HERE AND CANNOT COME BACK are here on purpose. A row with no
        session id, and one whose checkout was removed, are `not restorable` in
        `status.liveness`'s terms — but a row that silently does not appear reads exactly
        like a row that came back, so they stay in the cohort and `restore_sweep` NAMES
        them in `unrestorable`/`failed` instead.

        A ROW HERDR STILL LISTS is kept only when the store carries a recorded crash for it
        (`absent_since`, or a `failed` state). That is the hiccup case — `_record_gone`'s
        inference from one `agent list` that came back short — and the sweep has to report
        `already running` about it rather than drop it, which it can only do if it is here.
        An ordinary live agent is not in the cohort at all and is never resumed into a
        second pane.

        `debounced` is the automatic half's two extra bars (`restore_sweep(auto=True)`).
        The row must carry the COLLECTOR's own recorded crash rather than one live reading
        — a whole-machine crash kills the collector before it writes either, so those rows
        are invisible to `auto` and wait for a typed sweep, deliberately, since "herdr does
        not list it" on a single reading is exactly what the automatic half must never
        resume on. And that crash must be RECENT (`AUTO_RESTORE_RECENT`), which is the one
        place the window §9 removed still applies and the constant says why.
        """
        picked = []
        for a in scope:
            if is_closed(a):
                continue
            recorded = bool(_column(a, "absent_since")) or a["state"] == GONE_STATE
            if debounced and not recorded:
                continue
            if debounced:
                # The automatic half's own recency bound — see `AUTO_RESTORE_RECENT` for
                # why it is here and not on the typed path. A row whose crash cannot be
                # placed on the clock at all is dropped rather than treated as now, the
                # same choice `_looks_like_restart` makes about the same value.
                when = self._crash_time(a)
                if when is None or store.now() - when > AUTO_RESTORE_RECENT:
                    continue
            if a["name"] in live_now and not recorded:
                continue
            picked.append(a)
        return self._parents_first(picked)

    def _restart_cohort(self, scope, live_now) -> list:
        """Every agent whose pane was open when herdr last stopped, parents first.

        Its pane came back as a new, empty shell, or it did not come back at all and nobody had
        seen the agent missing before. A finished agent has only the first as evidence,
        because nothing records when its pane was closed by hand.
        """
        boot = self.h.started_at()
        if boot is None:
            return []
        panes = {p["pane_id"]: p for p in self.h.pane_list()}
        since = {r["agent"] for r in self.db.execute(
            "SELECT DISTINCT agent FROM events WHERE kind IN ('delegate','restore','start','fork') "
            "AND created_at>?", (int(boot),))}
        picked = []
        for a in scope:
            if not a["pane_id"] or a["name"] in live_now or a["name"] in since \
                    or (a["state"] == "failed" and (a["ended_at"] or 0) < int(boot)):
                continue
            pane = panes.get(a["pane_id"])
            if pane is None:
                absent = _column(a, "absent_since")
                if not is_closed(a) and (not absent or absent >= int(boot)):
                    picked.append(a)
            elif pane["terminal_id"] != a["terminal_id"] \
                    and _same_dir(pane.get("cwd") or "", a["cwd"] or str(self.repo)) \
                    and self.h.pane_shell(a["pane_id"]) is not None:
                picked.append(a)
        return self._parents_first(picked)

    def _crash_time(self, a) -> Optional[float]:
        """When this cohort member actually went missing, on ONE clock — or None.

        A cohort is racing the collector (see `_crash_cohort`), so its members carry the
        crash moment in two different columns on two different clocks, and telling a
        simultaneous event from a coincidence needs them on one. A row with no `ended_at`
        has `absent_since` — the moment herdr first stopped listing it, which IS the crash
        instant. A row that was written off has that cleared and an `ended_at` set at
        CONFIRMATION, about a `gone_confirm_grace` later; subtracting the grace puts it back
        beside the others, so a fleet whose deaths are half confirmed and half still
        debouncing still reads as the one instant it was.

        Since wave 4 the first branch covers more than a mid-debounce row: a RESTORABLE
        absence is never written off and KEEPS its `absent_since` (`status._confirmed_gone`,
        §9), so that column is now the durable record of when the session went away rather
        than a counter that resets. This reads it the same way either way.
        """
        absent = _column(a, "absent_since")
        if a["ended_at"] is None:
            return float(absent) if absent else None
        return float(a["ended_at"]) - GONE_CONFIRM_GRACE

    def _looks_like_restart(self, cohort) -> bool:
        """Whether this crash cohort is a fleet-wide restart rather than a lone death.

        The narrowing the automatic sweep needs and a human's does not (`restore_sweep`,
        `RESTART_MIN_COHORT`). True when some `RESTART_WINDOW`-long span holds at least
        `RESTART_MIN_COHORT` of the cohort's crash moments — a burst of deaths at one
        instant, which is what a restart is and what a single pane closing can never be.

        Rows whose crash moment cannot be placed on the clock (`_crash_time` is None) are
        left out of the count rather than treated as now: a row that cannot prove it went
        down with the others is not evidence of a restart.
        """
        times = sorted(t for t in (self._crash_time(a) for a in cohort) if t is not None)
        if len(times) < RESTART_MIN_COHORT:
            return False
        for i in range(len(times) - RESTART_MIN_COHORT + 1):
            if times[i + RESTART_MIN_COHORT - 1] - times[i] <= RESTART_WINDOW:
                return True
        return False

    def _parents_first(self, rows) -> list:
        """Root-first, so a restored child's mail has somewhere live to land.

        Depth from the same parent pointers `_root_of` walks, and cycle-safe for the same
        reason — the store has held a loop before. Ties break on `created_at` so the order
        is stable and reads the way the fleet was built.
        """
        parentage = self._parentage()

        def depth(name: str) -> int:
            seen, cur, d = {name}, name, 0
            while True:
                parent = parentage.get(cur, (None, False))[0]
                if not parent or parent in seen:
                    return d
                seen.add(parent)
                cur, d = parent, d + 1

        return sorted(rows, key=lambda a: (depth(a["name"]), a["created_at"] or 0,
                                           a["name"]))

    def _interrupt(self, name: str, text: str, *, me: Optional[str] = None,
                   stop: bool = True, needs_reply: bool = False,
                   no_reply: bool = False) -> int:
        """Change course mid-flight — `tell(..., mode=INTERRUPT)`'s implementation.

        Private, and no longer a verb of its own: interrupting is a delivery mode of
        `tell` (DESIGN-TRUTH.md's rejected list). It stays a separate method because it
        shares nothing with the other two modes below the first line — the doorbell
        may fall back to a mailbox notice and is allowed to wait, this cancels the turn
        with `esc` and puts the instruction itself on the wire, because a queued interrupt
        is not an interrupt: the work you are trying to stop would finish first.

        The message still goes in the store, and once delivery is confirmed it is marked
        read — and delivery here means PROVED, by the agent's own transcript, not by
        `agent prompt` having returned (`_ring`'s interrupt mode, `_deliver_interrupt`):
        the instruction is durable and shows up in `sb inspect` alongside everything
        else the agent was told, and having travelled inline there is nothing left to
        announce. Marked only THEN, though — marking it up front made a failed interrupt
        indistinguishable from one the agent had already read, which is the worst possible
        record of "this never arrived". If it does not arrive it stays queued, and
        `Undeliverable` tells the caller so.
        """
        me = me or self.whoami()
        if self._finished_and_unreachable(name):
            # Refused outright, before the `esc` and before the row is written. There is no
            # turn here to change course: the agent reported done and its name no longer
            # binds. Saying so plainly beats the `Undeliverable` this used to raise, which
            # dressed an ordinary "it already finished" up as a herdr failure — and it
            # leaves no half-sent interrupt behind for `sb inspect` to show.
            raise ValueError(
                f"{name} has already finished — there is no turn to interrupt. "
                f"Use `sb tell {name} \"...\"` to leave it a message, or "
                f"`sb restore {name}` to bring it back first."
            )
        # Always lands now — deferring an interrupt would defeat it entirely.
        if stop:
            try:
                self.h.send_keys(name, "esc")
                time.sleep(INTERRUPT_SETTLE)   # let the cancel land before the new one
            except HerdrError as e:
                store.log_event(self.db, kind="interrupt_stop_failed", agent=name, error=str(e))
        body = f"{self.tag_for(me, name)} {self._say('notify.interrupt', text=text)}"
        delivery = body
        if no_reply:
            delivery += " " + self._say("notify.no_reply")
        mid = store.put_message(self.db, from_agent=me, to_agent=name, kind="tell", body=body,
                                needs_reply=needs_reply, no_reply=no_reply)
        # Raises Undeliverable if it cannot land — deliberately not caught here. The store
        # row survives it, undelivered, which is exactly the state a queued `tell` is in.
        if self._ring(name, delivery, mode=INTERRUPT, only=mid):
            store.mark_collected(self.db, mid)
        store.log_event(self.db, kind="interrupt", agent=name, stopped=stop, text=text[:EVENT_CLIP])
        return mid

    # -- internals -------------------------------------------------------

    def _agent_states(self) -> Optional[dict]:
        """Every agent herdr knows and what it is doing, or None if it could not be asked.

        One probe per `sb` process, failure included — each invocation is short, so a
        stale answer cannot outlive the call that fetched it, and re-asking a herdr that
        is down once per lookup would only spend the same failure again.

        None is emphatically NOT "nobody is running": it is "we cannot tell". Callers
        that would otherwise conclude an agent is dead must fail open on it.
        """
        if self._alive_cache is None and not self._alive_unknown:
            try:
                self._fill_agent_caches(self.h.list_agents())
            except HerdrError:
                self._alive_unknown = True
        return self._alive_cache

    def _forget_agent_caches(self) -> None:
        """Throw away everything one `agent list` filled, so the next ask re-reads herdr.

        The caches are per-`sb`-process by design — see `_agent_states` — so in production
        the next command starts with them empty and nothing has to call this. The callers
        that do are the ones where a single process must see herdr change under it: a
        refusal that IS the news, and the flush that runs after panes have gone.
        """
        self._alive_cache = None
        self._bound_cache = set()
        self._pane_cache = {}
        self._alive_unknown = False

    def _fill_agent_caches(self, listed) -> None:
        """Both views of one `agent list`: who is there, and whose NAME herdr will answer to.

        One call fills both because they are one answer read two ways, and asking twice
        would spend a subprocess to get a version of the same list that could disagree
        with itself.
        """
        self._alive_cache = {a.name: a.state for a in listed}
        self._bound_cache = {a.name for a in listed if a.bound}
        # Last one wins if herdr ever reports two agents in one pane; it cannot today, and
        # either of them disagreeing with our row is a refusal, so which one is kept only
        # changes the name in the message.
        self._pane_cache = {a.pane_id: a for a in listed if a.pane_id}

    def _name_bound(self, who: str) -> Optional[bool]:
        """Does herdr still ANSWER TO this name? None if herdr could not be asked.

        Not the same question as "is this agent in `agent list`", and the difference is
        the whole of this: `sb done` evicts the name binding, and the pane is then listed
        under a row with no `name` field at all, which
        `Agent.from_json` fills in from `agent` — so membership in `_agent_states()` is
        true for exactly the agents whose names have been lost.
        """
        if self._agent_states() is None:
            return None
        return who in self._bound_cache

    def _end_still_holds(self, name: str) -> bool:
        """Does herdr STILL agree that this agent's turn ended?

        Only ever asked about a row whose end was inferred rather than reported —
        `GONE_STATE`, written by `status._record_gone` and, for a spawn that exhausted
        herdr's retries, by `delegate`'s own except path. That row is a cached
        observation of a single `agent list`, and the readout that took it may have been
        looking during the agent's own spawn, or running old code with a shorter grace, or
        racing another reader. Re-taking it here is the whole protection: `cleanup` is the
        one caller that acts on the row irreversibly.

        Fails CLOSED, and this is the one place in the file that does. `_agent_states()`
        returns None for "cannot tell", and `_busy`/`running_tops` read that as "carry
        on" because the cost of their doubt is a doorbell or a name in a list that has
        already finished — both a line of noise, and neither irreversible. Here the
        costs are reversed: a wrong close takes a live agent's pane, and for a row that
        never reached a session id it takes the work with it — `restore` needs a session
        id, so there is nothing to come back to. A wrong SKIP costs one `--force <name>`.
        """
        states = self._agent_states()
        return states is not None and name not in states

    def _close_target(self, a) -> tuple[Optional[str], Optional[str]]:
        """Which pane this row's close may take — `(pane, reason it may take none)`.

        The other half of the ghost-name problem (`notes/ghost-sessions-name-vs-identity.md`).
        The board stopped matching a row to a stranger by name; the CLOSE never had that
        guard at all. It took `a["pane_id"]` on trust, and a pane id is NOT an identity:
        herdr documents `terminal_id` as the stable handle, a `pane_id` moves with its
        pane, and ids are RECYCLED the moment a pane closes
        (`test_session_id_wins_over_a_recycled_pane`). So a row whose agent died can go on
        naming a pane somebody else's agent now holds — a stranger from another clone
        driving the same machine-global herdr, quite possibly under the same name. That is
        how this arrived: a `--force` that nearly took another clone's live `worker-1`.

        So the target is RESOLVED, not merely trusted, and resolved by the identity the
        board now uses. Never by name: asking herdr "where is worker-1" is the one question
        with two answers, while "where is term_6591c642…" has one.

        Fails CLOSED, for `_end_still_holds`'s reasons and one more — since `--force` takes
        live descendants with the row, a wrong close now takes a stranger's whole subtree,
        and no part of that is undoable. A wrong refusal costs one retry.

        Every close in this file comes through here: `cleanup`, `_stop_panes` (which is
        `sb workspace close` taking a whole workspace's panes at once), and `_close_board`
        (a pane with no identity of its own, so the last case below). One resolution
        rather than three checks — a second mechanism would be a second thing to keep
        right, and the two paths that had no check at all are exactly how that goes.
        Neither `--force` nor `--confirm` lifts it: those are intent, this is identity.

        The cases, in the order they are asked:

        - **herdr cannot be asked** → refuse. Nothing can be resolved, and the close would
          most likely fail at `pane close` anyway — but under `--force` that failure is
          committed rather than raised, so it must not get that far.
        - **we hold a `terminal_id` and herdr still lists it** → close THAT agent's pane,
          whatever pane id it is sitting in now. This is the fix: a pane that moved is
          followed rather than lost, and a pane id that was recycled under us is not
          followed anywhere.
        - **we hold one and herdr does not list it** → the agent is gone. Its recorded pane
          may be taken; if anybody is in it, refuse, and if nobody is, close it — that is
          the ordinary "already closed by hand" path, which still lands on the
          `pane_not_found` handler.
        - **we hold none** (the 4-in-463 rows older than the column, and a row mid-spawn) →
          allow only an empty pane. A blank id is NOT agreement here, unlike
          `status.collect`'s guard, which fires on disagreement only: that one is a readout
          and errs toward drawing a row, this one is irreversible. A mid-spawn row is a
          retry once its spawn writes an id.
        """
        pane = a["pane_id"]
        if not pane:
            return None, None                # nothing to close; the caller skips herdr
        if self._agent_states() is None:
            return None, NO_HERDR_ANSWER
        mine = _column(a, "terminal_id")
        if mine:
            live = next((x for x in self._pane_cache.values()
                         if x.terminal_id == mine), None)
            if live is not None:
                return live.pane_id, None
        here = self._pane_cache.get(pane)
        if here is None:
            return pane, None                # nobody there; nobody's to take
        who = here.name or "an agent"
        if not mine or not here.terminal_id:
            return None, (
                f"pane {pane} holds {who}, and there is no terminal id on "
                f"{'that agent' if mine else 'this row'} to prove it is the same one — "
                f"refusing rather than closing a stranger's pane")
        return None, (
            f"pane {pane} is now {who}'s ({here.terminal_id}), not this row's ({mine}) — "
            f"its own pane is gone and the id was recycled under it")

    def _finished_and_unreachable(self, who: str) -> bool:
        """Has this agent ended its turn for good, with no pane left to ring?

        A finished agent is NOT unreachable by virtue of being finished, and the version of
        this that said so was reading our own damage as a fact about Claude Code. What
        stopped a done agent answering to its name was the `pane report-agent` that `done`
        itself made; with that call gone, a `done` agent whose pane is still open answers
        to its name and takes a doorbell like anyone else — measured on herdr 0.8.0 from an
        isolated clone: agent reports done, `agent get <name>` still resolves, `sb tell`
        lands, the agent wakes and reports again. So this stays a NAME question. What it
        catches now is a row that kept its `pane_id` after the pane or the process went
        away: still a perfectly good-looking target, so every doorbell aimed at it fails
        and `flush_pending` re-aims it on every `sb` command anybody runs, forever.

        Two ways to be sure, and both are needed. A row with no `pane_id` has nothing to
        ring by construction — `cleanup` cleared it, or it never got one. A row that still
        holds a pane id is only unreachable if herdr, asked and answering, no longer
        answers to the name: unknown is NOT gone (`_name_bound` returns None for "cannot
        tell"), and reading a herdr outage as death would silence the doorbell for a whole
        live fleet.

        That positive answer is also what makes this safe against `_revive`. An agent that
        reports done and then runs `sb` again is mid-turn while it does so, so herdr knows
        the name, and the guard does not fire on the one row that is about to come back.

        THE NAME AND NOT THE LIST, and this is what the first version got wrong. It asked
        `_agent_states()` for membership, and the evicted pane is still listed — as
        `{"agent": "<name>"}`, which `Agent.from_json` turns back into that same name. So
        the guard written to stop the loop read the fallback as proof the binding was
        intact, never fired once, and the loop it names in its own first paragraph ran
        every ten seconds for as long as the row existed. `_name_bound` asks the question
        this paragraph asks.
        """
        a = store.get_agent(self.db, who)
        if a is None or a["state"] not in FINISHED:
            return False
        if not a["pane_id"]:
            return True
        return self._name_bound(who) is False

    def _awaiting_restore(self, who: str) -> bool:
        """Is this agent's session CONFIRMED gone while the agent is still ours to restore?

        The doorbell's reading of `status.liveness`'s `restorable` (§9), narrowed to the one
        thing the doorbell needs to know: there is no pane to ring, and this is not a row
        anybody closed, so the mail waits for `sb restore` rather than being written off.
        Asked only AFTER `_finished_and_unreachable`, which owns every row that ended — so
        what reaches here is a `working` or `blocked` row whose pane went away under it.

        **CONFIRMED, and that word is the whole safety of this.** One `agent list` that
        comes back short is a hiccup — a herdr restart mid-answer, a machine under load —
        and the store's own history has three agents marked failed in one night's startups
        because something believed a single short reading (`status.GONE_CONFIRM_GRACE`).
        Acting on one reading here costs something subtler and worse than a false death: it
        stamps a LIVE agent's pending mail `delivered_at`, which takes it out of
        `store.unseen()` for good, so the doorbell never rings for that backlog again and
        the agent is never told. So this asks the debounce, not the reading: `absent_since`
        set and older than `GONE_CONFIRM_GRACE` is the same bar `status._confirmed_gone`
        clears before it will believe an absence, and wave 4 made that column durable for a
        restorable row precisely so it can be read here.

        `_name_bound` is asked as well and last: the stamp must not land on an agent that is
        absent in the record and listed again right now, and a name herdr answers to is the
        one thing that settles that. None is "herdr could not be asked", which is never this.
        It is `_name_bound` and not membership of `_agent_states()` for
        `_finished_and_unreachable`'s reason: an evicted pane is still listed under its own
        name.

        The two row guards below are cheap and both matter. `is_closed` keeps `done` and
        cleaned-up rows out; they are the other method's. A row with no `pane_id` never had
        a pane to lose — which is also every claim mid-spawn, since `delegate` writes the
        row before herdr is called. The spawn window needs no guard of its own here: the
        only writer of `absent_since` is `status.collect`'s reap path, which stamps it for
        rows `gone` was true of, and `gone` already excludes `spawning`.
        """
        a = store.get_agent(self.db, who)
        if a is None or not a["pane_id"] or is_closed(a):
            return False
        absent = _column(a, "absent_since")
        if not absent or (store.now() - float(absent)) < GONE_CONFIRM_GRACE:
            return False
        return self._name_bound(who) is False

    def _busy(self, who: str) -> bool:
        """Is this agent mid-turn right now?

        OUR signal first (`agents.turn`, written by the hooks in `hooks.py` at the two
        edges of a turn), herdr's screen reading only where we have none. This is the
        the explicit holdback path uses this answer. Normal tell delivery no longer waits
        on it. When herdr's busy detector went dark for every Claude pane on the machine,
        that inverted — held mail was delivered into turns that were still running.

        Unknown still reads as not busy, and only the *unknown* case does: the doorbell
        this gates is held back for a busy agent, and holding it back on a hunch is how
        mail sits forever with nothing on screen.
        """
        # `_column` flattens a missing column AND a NULL one to "", which is the same
        # thing here: no edge has ever been recorded for this row, so fall through.
        turn = _column(store.get_agent(self.db, who), "turn")
        if turn:
            return turn == store.TURN_WORKING
        return (self._agent_states() or {}).get(who) == WORKING

    def flush_pending(self, *, refresh: bool = False) -> list[str]:
        """Ring the doorbell for anyone who has mail they cannot know about, and is idle.

        Called at the start of every `sb` command (see `cli.main`), so a deferred message
        lands as soon as anything at all touches the store — which, in a live session, is
        constantly. The store query is free when
        there is nothing pending; only then do we ask herdr.

        `store.unseen`, NOT `store.undelivered`: the doorbell exists to tell an agent
        something it does not already know, and an agent that read its inbox proactively
        already knows. Ringing on un-announced alone burns that agent a turn to find an
        empty inbox — and it used to be worse than a wasted turn: `_ring` unblocked before
        every delivery, so a stale doorbell put an agent that had stopped to ask a person
        back to `working` with its question never surfaced. Only the human's answer clears
        a block now. `status._undelivered_counts` reads the same pair, so what the
        board calls outstanding and what this chases can never drift apart.

        `refresh` discards the per-process view of who is busy. `sb` invocations are short
        enough that the cache cannot go stale inside one, but a blocked `ask` holds the
        same process open for up to fifteen minutes, and there the whole point is to
        notice that the target has since finished its turn.

        This is the stand-in for an events daemon. When one exists it replaces this
        trigger, not the model: deferred-then-delivered stays exactly the same.

        It is now also where the IDLE-path holdback lands — `_burst_still_arriving`, and
        `_ring`'s `hold`. A burst of sibling `done`s used to ring an idle parent once each;
        the ring is instead owed to this loop, which was already the one place that rings
        ONCE for a whole backlog and names every sender in it. Nothing new fires it: the
        opportunistic drain at the top of every `sb` command is the trigger, and the
        collector's own `sb flush` on its tick is the backstop when the fleet is quiet.

        **The honest limit of that**, unchanged in kind from before the collector existed:
        on a quiet, unwatched fleet — no board panel open, the collector exited on
        `panel.collector_idle_exit` — nothing runs `sb` and the doorbell waits for the
        next command anybody happens to run. That is a LATE doorbell and never a lost one.
        The messages are committed whole before any of this, `sb inbox` reads them
        regardless, and no summary is ever collapsed or dropped to make a ring smaller.

        It is also where the backlog for agents that will never read again gets cleared —
        see `_clear_unreadable_mail`. Those rows are already in this work list, so the
        sweep is this loop rather than a migration: it costs nothing when there is none,
        and it happens once per message rather than on every command like the ring it
        replaces.

        And it is where doorbells ALREADY RUNG get checked — `_confirm_rings`, a second
        pass that runs whether or not anything was pending for the first. That is the whole
        reason the confirmation lives here rather than in `tell`: a ring whose Enter the
        terminal dropped needs somebody to notice, most rings are not a `tell` at all, and
        the only thing that already looks at every mailbox without being on anybody's
        critical path is this method.
        """
        if refresh:
            self._forget_agent_caches()
        # The human is excluded because they are not an agent and have no doorbell. Nothing
        # is addressed to them any more, but a store written before the human mailbox was
        # removed still holds rows that would otherwise be retried on every command.
        pending = store.unseen(self.db, exclude=(HUMAN,))
        rung = []
        for who in dict.fromkeys(m["to_agent"] for m in pending):
            mine = [m for m in pending if m["to_agent"] == who]
            if self._finished_and_unreachable(who):
                self._clear_unreadable_mail(who, mine)
                continue
            # AND THE ROW THAT IS NOT FINISHED AND HAS NO PANE EITHER — a CONFIRMED
            # restorable absence (§9). Its mail is neither ringable nor written off: there
            # is nothing to ring, and the agent is coming back to read it. Confirmed and
            # not merely absent on this reading, because the cost of being wrong here is a
            # live agent whose doorbell never rings again — see `_awaiting_restore`.
            # Stamping `delivered_at`
            # and nothing else is exactly that statement — it leaves the mail unread,
            # owed, and counted, while taking it out of `unseen()` so `flush_pending` and
            # the collector's doorbell stop chasing a ring that cannot happen (the retry
            # loop `_clear_unreadable_mail` documents, measured at 21 failed rings in 71
            # seconds). `restore` un-stamps it, so the backlog is announced for real the
            # moment there is a pane to announce it into.
            if self._awaiting_restore(who):
                for m in mine:
                    store.mark_unannounceable(self.db, m["id"])
                continue
            if self._busy(who):
                continue
            # The human's own mail is an ANSWER: it is never held back behind a burst,
            # because the agent it is going to is most likely stopped waiting for exactly
            # it. Everything else takes the ordinary holdback below.
            answer = any(m["from_agent"] == HUMAN for m in mine)
            if not answer and self._burst_still_arriving(who, mine):
                continue
            # One doorbell for the whole backlog, so it names every sender waiting in it —
            # `[sb: from parent, w3]`. Not one ring per sender: that is the per-message
            # loop C0 exists to prevent, and the payload is in the inbox either way.
            if self._ring(who, f"{self.tag_for([m['from_agent'] for m in mine], who)} "
                               f"{self._say('notify.mail')}", answer=answer):
                rung.append(who)
        self._confirm_rings(skip=rung)
        return rung

    def _burst_still_arriving(self, who: str, mine: Sequence[sqlite3.Row]) -> bool:
        """Is this a fan-out that has not finished landing yet?

        The other half of the idle-ring holdback (`RING_HOLDBACK`, and `_ring`'s `hold`).
        `_ring` leaves a held doorbell owed to this drain; this decides when to send it,
        and sending it once is the entire fix — the loop below already rings ONE doorbell
        for a whole backlog and names every sender in it, so a burst that waits here
        arrives as one ring rather than five.

        **The BUSY path is not this and must not become it.** Mail deferred because the
        recipient was mid-turn is already coalesced, by the same loop, for free: nothing
        rings until the turn ends and then one ring names every sender that piled up. So
        the question here is not "how old is this mail" but "was a ring HELD BACK on the
        idle path, and how long ago" — `RING_HELD_BACK`, written by `_ring` and by nothing
        else. A backlog that never took that branch is not held for a moment.

        A quiet period and NOT a deadline, with no ceiling on it: each further `done` in
        the burst takes the same branch in `_ring` and writes another row, which restarts
        the wait. A hard-deadline expiry is the extra this unit declined (§9.2), so there
        is none — one plain comparison, made by the drain that was going to run anyway at
        the top of every `sb` command anyone runs, and the collector's `sb flush` behind
        it. Nothing is scheduled and nothing wakes up to fire a held ring.

        Three ways OUT of the hold, all structural:

        - **Anything outside the held class rings now.** One `tell` in the backlog and the
          whole thing goes immediately: direct mail was written to this agent on purpose,
          and this must not become a new latency on it. (The human's answer is out one
          step earlier still, at the caller — see `answer`.)
        - **`block` is not in this work list at all.** It writes no message row; it goes
          to `_surface`, straight to a person.
        - **`--interrupt` never reaches this method.** It is delivered by `_ring` on the
          spot with `mode=INTERRUPT`, and every ring this drain sends is NORMAL.

        None of the three is a `kind` a filter has to remember to exclude, which is the
        property that keeps this safe to extend: a new coalescing ring joins
        `HELD_RING_KINDS` and passes `hold=True`, and everything else keeps ringing the
        moment it lands.
        """
        if not mine or any(m["kind"] not in HELD_RING_KINDS for m in mine):
            return False
        return self._holdback_open(who)

    def _holdback_open(self, who: str) -> bool:
        """Was a doorbell for this agent held back on the idle path, recently enough that
        the burst behind it may still be arriving?

        `RING_HELD_BACK` is written by `_ring` and by nothing else, so this asks about the
        held ring itself rather than about the age of the mail — which is what keeps the
        BUSY path out of it. Mail deferred because the recipient was mid-turn is already
        coalesced for free by `flush_pending`'s one-ring-per-backlog loop, has no
        `RING_HELD_BACK` row, and is held here for not one moment.
        """
        row = self.db.execute(
            "SELECT MAX(created_at) AS t FROM events WHERE agent=? AND kind=?",
            (who, RING_HELD_BACK)).fetchone()
        held_at = row["t"] if row else None
        return held_at is not None and store.now() - held_at < RING_HOLDBACK

    def _confirm_rings(self, *, skip: Sequence[str] = ()) -> None:
        """Did the doorbells we rang actually get SUBMITTED — and send again the ones that
        did not.

        The repair for the failure `sb tell` could not see. `agent prompt` types the text
        into the pane and presses Enter inside herdr, out of this repo's reach; when the
        machine is loaded the paste can land and the Enter be dropped, and every layer above
        reports success — `Herdr.prompt` returns clean, `_ring` marks the message delivered,
        `sb tell` tells the sender it arrived. The text then sits unsubmitted in the
        recipient's box for ever, and the message is stranded with nobody aware. Andrew hit
        exactly this: "when my computer was lagging, it inserted prompts via tell but the
        enter didn't go through."

        OFF EVERYBODY'S TURN, which is the whole shape of it. Next-turn delivery waits for
        nothing and cancels nothing under the NORMAL §7 delivery mode,
        and it still does not: routing the doorbell through `Herdr.deliver` instead was
        measured at three to six minutes per `tell`, ending in a false failure, because that
        proof cannot see a submission to a busy agent at all until its turn ends. And the
        confirmation has to cover EVERY doorbell, not just `tell`'s:
        most rings come from `flush_pending` itself and from `done`'s poke to a parent, and
        `flush_pending` is on the critical path of every `sb` command any agent runs. So the
        confirmer is the one thing already looking that nobody is waiting on.

        **The proof is the target's own transcript** (`output.submitted_since`), read from
        its own session file rather than its cwd — several agents share one cwd under
        `delegate`, and a sibling's turn must not confirm our doorbell. Not the prompt box:
        Claude Code renders the previous input as a ghost suggestion in an EMPTY box, so a
        capture cannot tell a stuck paste from a clean send, and the doorbell's own text is
        what the ghost says right after a successful one.

        **The repair is a RE-SEND, never an Enter.** `Herdr._rescue` presses Enter on
        whatever is in the box without looking, which is the right trade for an interrupt —
        its text is the message, so a second `prompt` would duplicate it — and the wrong one
        here. Repairable rings are inbox notices; inline mail is never
        repeated and falls back to such a notice if its send cannot be proved. Re-sending a notice
        costs one inbox visit; a blind Enter can submit a human's half-typed text or answer
        a modal dialog (`herdr.py:648-655` records a live `agent start` returning
        `interactive_ready` over a workspace-trust prompt).

        It stays free when nothing is outstanding, which is the property `flush_pending` is
        allowed on every command for: one store query, then a transcript tail per agent with
        a ring in flight, and **herdr is asked nothing at all** unless there is a repair to
        make. A repair additionally takes the store's write lock for two statements
        (`_claim_repair`) — only ever on the path that was about to shell out to herdr
        anyway, never on the common one.

        **The cap is enforced by the claim, not by the read.** Everything this loop decides
        before `_claim_repair` is read without holding anything, so under concurrency it is
        already stale — see there for the four-way race it cost.

        `skip` is the names this pass has just rung. `RING_SETTLE` already excludes them —
        a ring made a moment ago is far too young to judge — but the re-entrancy is worth
        refusing outright rather than by arithmetic: `flush_pending` is itself a `_ring`
        caller, and confirming and re-ringing the same agent in one pass is a loop.
        """
        # "We rang, and they still have not read it" — the exact set worth asking about.
        # Mail already read needs no confirmation whatever happened to the keystroke, and
        # mail never rung has no ring to confirm.
        outstanding = self.db.execute(
            "SELECT DISTINCT to_agent FROM messages "
            "WHERE read_at IS NULL AND delivered_at IS NOT NULL"
        ).fetchall()
        now = store.now()
        for row in outstanding:
            who = row["to_agent"]
            if who == HUMAN or who in skip:
                continue
            self._collect_landed(who, open_only=True)
            # Aged from the LAST thing we did about each ring, not from the first. Every
            # `sb` command any agent runs comes through here, and in a live fleet that is
            # constantly: gating on the original send meant the moment a ring went unproved,
            # the next two commands repaired it back to back — measured live, both repairs
            # inside the same second, the second one sent before the first could possibly
            # have been taken. Each attempt gets its own window to show up in.
            due = [r for r in self._rings(who)
                   if not r["closed"] and now - r["last"] >= RING_SETTLE]
            if not due:
                continue
            a = store.get_agent(self.db, who)
            path = store.transcript_path(a) if a is not None else None
            for ring in due:
                if ring["inline_ids"]:
                    self._fallback_inline(
                        who, ring,
                        reason="no_transcript" if path is None else "payload_unconfirmed")
                else:
                    self._confirm_notice(who, ring, path, now)

    def _confirm_notice(self, who: str, ring: dict, path: Optional[Path], now: int) -> None:
        """Close one inbox notice as arrived or given up on, or send it again."""
        if path is None:
            # No session file to read, so there is no evidence either way — and "we
            # cannot see" is not "it did not arrive". Re-sending on blindness would be a
            # standing tax on every message to such an agent rather than a repair.
            store.log_event(self.db, kind="ring_unconfirmed", agent=who, ring=ring["id"],
                            reason="no_transcript", repairs=ring["tries"])
            return
        if output.submitted_since(path, ring["text"], since=ring["at"]):
            store.log_event(self.db, kind="ring_confirmed", agent=who, ring=ring["id"],
                            after=now - ring["at"], repairs=ring["tries"])
            return
        if ring["tries"] >= RING_REPAIRS:
            # The message keeps its place in the store and in that agent's `sb inbox`, and
            # this is the line that says nobody could prove it was ever announced.
            store.log_event(self.db, kind="ring_unconfirmed", agent=who, ring=ring["id"],
                            reason="exhausted", repairs=ring["tries"])
            return
        # Everything above this line was read without holding anything, so all of it is
        # advisory by the time we act on it. The slot is taken here or not at all.
        attempt = self._claim_repair(who, ring, now)
        if attempt is None:
            return
        try:
            self.h.prompt(who, ring["text"])
        except HerdrError as e:
            store.log_event(self.db, kind="ring_repair_failed", agent=who,
                            attempt=attempt, error=str(e))

    def _collect_landed(self, who: str, *, open_only: bool = False) -> None:
        """Mark read every inline message the recipient's transcript shows it already has.

        Unlike a fallback this needs no settle window, since a record is proof at any age.
        `open_only` leaves out payloads already replaced by a notice.
        """
        rings = [r for r in self._rings(who)
                 if r["inline_ids"] and not (open_only and r["closed"])]
        if not rings:
            return
        a = store.get_agent(self.db, who)
        path = store.transcript_path(a) if a is not None else None
        for ring in rings:
            if output.submitted_since(path, ring["text"], since=ring["at"]):
                store.mark_messages_collected(self.db, ring["inline_ids"])
                store.log_event(self.db, kind="ring_confirmed", agent=who, ring=ring["id"],
                                after=store.now() - ring["at"], repairs=ring["tries"])

    def _in_flight(self, who: str) -> set[int]:
        """Messages pasted too recently to judge, for an agent whose transcript we can read."""
        a = store.get_agent(self.db, who)
        if a is None or store.transcript_path(a) is None:
            return set()
        return {i for r in self._rings(who)
                if not r["closed"] and store.now() - r["at"] < RING_SETTLE
                for i in r["inline_ids"]}

    def _fallback_inline(self, who: str, ring: dict, *, reason: str) -> bool:
        """Replace an unproved inline payload with a repairable inbox doorbell."""
        rows = [store.get_message(self.db, mid) for mid in ring["inline_ids"]]
        senders = [row["from_agent"] for row in rows if row is not None] or ["switchboard"]
        text = f"{self.tag_for(senders, who)} {self._say('notify.mail')}"
        if not self._claim_inline_fallback(who, ring, reason=reason, text=text):
            return False
        try:
            # Next-turn is safe for a mailbox notice and preserves the original tell's
            # non-blocking behavior. Unlike the payload, this may be repaired verbatim.
            self.h.prompt(who, text)
        except HerdrError as e:
            store.log_event(self.db, kind="ring_fallback_failed", agent=who,
                            error=str(e), reason=reason)
        return True

    def _claim_inline_fallback(self, who: str, ring: dict, *,
                               reason: str, text: str) -> bool:
        """Atomically close the payload cycle and open its repairable fallback.

        False when there is nothing to send: another process closed this ring, or an unread
        inbox notice already covers its messages.
        """
        claimed = False
        self.db.execute("BEGIN IMMEDIATE")
        try:
            holes = ",".join("?" * len(RING_CLOSED))
            settled = self.db.execute(
                f"SELECT 1 FROM events WHERE agent=? AND id>? "
                f"AND kind IN ({holes}) AND json_extract(payload,'$.ring')=? LIMIT 1",
                (who, ring["id"], *RING_CLOSED, ring["id"]),
            ).fetchone()
            unread = [i for i in ring["inline_ids"]
                      if store.get_message(self.db, i)["read_at"] is None]
            if settled is None and unread:
                self.db.execute(
                    "INSERT INTO events (agent, kind, payload, created_at) VALUES (?,?,?,?)",
                    (who, RING_FALLBACK_CLAIM,
                     json.dumps({"reason": reason, "ring": ring["id"]}), store.now()),
                )
                notice = self._notice_outstanding(who)
                if notice is not None:
                    store.log_event(self.db, kind=RING_COVERED, agent=who, ids=unread,
                                    ring=notice["id"], commit=False)
                else:
                    # Durable before the external prompt: if this process exits after its
                    # claim, the ordinary capped repair path still sees an open doorbell.
                    store.log_event(self.db, kind=RING_OPEN, agent=who, text=text,
                                    inline_ids=[], notice_ids=unread,
                                    commit=False)
                    claimed = True
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise
        return claimed

    def _claim_repair(self, who: str, ring: dict, now: int) -> Optional[int]:
        """Take the next repair slot for this ring, or None if there is not one to take.

        The claim is written BEFORE the send, inside one write transaction, and it is what
        `RING_REPAIRS` actually counts. Reading a count and then sending does not cap
        anything across processes, and this is not theoretical — qa-12 reproduced it: four
        concurrent `_confirm_rings`, each on its own connection to one store, all read
        `tries=0`, all believed they were repair number one, and all four sent. The cap held
        only for a single serialized stream of `sb` commands, and `flush_pending` runs at
        the head of every `sb` command every agent in the fleet runs. It is a resonance, not
        a corner: the load that makes an Enter drop is the load that puts many commands
        inside one race window.

        `BEGIN IMMEDIATE` rather than an `fcntl` lock file (`_fork_lock`'s answer to the
        same shape of problem) because the contended thing here IS the store, and SQLite
        already serializes writers to it. Taking the write lock up front is what makes the
        count and the insert one indivisible step — a plain `SELECT` would run outside the
        transaction pysqlite starts for the `INSERT`, which is exactly the gap being closed.
        Nothing slow happens inside: no herdr call, no file read, two statements.

        Re-checked inside the lock, not trusted from `_rings`: the count of attempts,
        and that nothing has closed the ring since. `ring["tries"]` is the stale read that
        got us here and is used for nothing but deciding whether to try.
        """
        claimed: Optional[int] = None
        self.db.execute("BEGIN IMMEDIATE")
        try:
            holes = ",".join("?" * len(RING_CLOSED))
            settled = self.db.execute(
                f"SELECT 1 FROM events WHERE agent=? AND id>? AND kind IN ({holes}) "
                f"AND json_extract(payload,'$.ring')=? LIMIT 1",
                (who, ring["id"], *RING_CLOSED, ring["id"]),
            ).fetchone()
            n = self.db.execute(
                "SELECT COUNT(*) n FROM events WHERE agent=? AND id>? AND kind=? "
                "AND json_extract(payload,'$.ring')=?",
                (who, ring["id"], RING_TRY, ring["id"]),
            ).fetchone()["n"]
            if settled is None and n < RING_REPAIRS:
                claimed = n + 1
                self.db.execute(
                    "INSERT INTO events (agent, kind, payload, created_at) VALUES (?,?,?,?)",
                    (who, RING_TRY,
                     json.dumps({"attempt": claimed, "after": now - ring["at"],
                                 "ring": ring["id"]}), now),
                )
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise
        return claimed

    def _rings(self, who: str) -> list[dict]:
        """Every ring still carrying mail this agent has not read, oldest first.

        Read back out of the event log rather than off a column, for the reason
        `unreachable` reads `ring_failed` there: it is an observation about one send, not a
        state of the agent, and `delivered_at` already means "we rang" to fifteen tests,
        `sb tell`'s own report, `status._undelivered_counts` and the collector.

        A ring is inline (`inline_ids`, its text is the messages) or an inbox notice
        (`notice_ids`, including mail added to it later by `RING_COVERED`). Each is judged
        on its own, so a second message never hides whether the first one arrived. A message
        sent twice belongs to its newest ring.

        `at` is when the ring went out, and is what the proof is dated from. `last` is when
        we last did anything about it, send or repair, and is what the settle window is
        measured against. `tries` is advisory: `_claim_repair` recounts it under the lock.
        """
        unread = {r["id"]: r["created_at"] for r in self.db.execute(
            "SELECT id, created_at FROM messages WHERE to_agent=? AND read_at IS NULL "
            "AND delivered_at IS NOT NULL", (who,))}
        if not unread:
            return []
        since = min(unread.values())
        covering = self.db.execute(
            "SELECT MIN(n.created_at) t FROM events c "
            "JOIN events n ON n.id=json_extract(c.payload,'$.ring') "
            "WHERE c.agent=? AND c.created_at>=? AND c.kind=?",
            (who, since, RING_COVERED)).fetchone()["t"]
        if covering is not None:
            since = min(since, covering)
        kinds = (RING_OPEN, RING_TRY, RING_COVERED, *RING_CLOSED)
        rings: dict[int, dict] = {}
        for r in self.db.execute(
                f"SELECT id, kind, payload, created_at FROM events WHERE agent=? "
                f"AND created_at>=? AND kind IN ({','.join('?' * len(kinds))}) ORDER BY id",
                (who, since, *kinds)):
            payload = json.loads(r["payload"]) if r["payload"] else {}
            if r["kind"] == RING_OPEN:
                ring = {"id": r["id"], "at": r["created_at"], "last": r["created_at"],
                        "tries": 0, "closed": None, "reason": None,
                        "text": payload.get("text") or "",
                        "inline_ids": list(payload.get("inline_ids") or ()),
                        "notice_ids": list(payload.get("notice_ids") or ())}
                carried = {*ring["inline_ids"], *ring["notice_ids"]}
                for older in rings.values():
                    for key in ("inline_ids", "notice_ids"):
                        if older["closed"] != RING_FALLBACK_CLAIM:
                            older[key] = [i for i in older[key] if i not in carried]
                rings[r["id"]] = ring
            elif payload.get("ring") in rings:
                ring = rings[payload["ring"]]
                if r["kind"] == RING_COVERED:
                    ring["notice_ids"] += payload["ids"]
                elif r["kind"] == RING_TRY:
                    ring["tries"] += 1
                    ring["last"] = r["created_at"]
                else:
                    ring["closed"] = r["kind"]
                    ring["reason"] = payload.get("reason")
        return [r for r in rings.values()
                if any(i in unread for i in (*r["inline_ids"], *r["notice_ids"]))]

    def _notice_outstanding(self, who: str) -> Optional[dict]:
        """The notice telling this agent to run `sb inbox` for mail it has still not read.

        None for a notice given up on, since the agent may never have seen it, and for one
        that arrived and was followed by the end of the turn: that agent is idle and only a
        new prompt will wake it.
        """
        a = store.get_agent(self.db, who)
        busy = a is not None and a["turn"] == store.TURN_WORKING
        for r in reversed(self._rings(who)):
            if r["notice_ids"] and (r["closed"] is None or (
                    r["closed"] == "ring_confirmed" and busy
                    and store.now() - r["at"] < NOTICE_COVERS)):
                return r
        return None

    def _claim_ring(self, who: str, text: str, only: Optional[int]) -> Optional[dict]:
        """Take this agent's unannounced mail for one send, or None if there is none to send.

        Several `sb` processes reach the same mail at once: the sender's own ring, and the
        `flush_pending` every other command runs. Stamping the rows before the prompt, in
        one write transaction, is what makes exactly one of them paste it. The `ring_sent`
        row goes in with the stamp so that a process that dies before its prompt leaves an
        open ring, which `_confirm_rings` then replaces with a notice.

        Mail whose notice the transcript shows never arrived joins the send, so that it is
        announced again.
        """
        with store.mutation(self.db):
            mine = [m for m in store.unseen_for(self.db, who) if only in (None, m["id"])]
            if not mine:
                return None
            if only is None:
                store.release_delivery(self.db, [
                    i for r in self._rings(who) if r["reason"] == "exhausted"
                    for i in r["notice_ids"]])
                mine = store.unseen_for(self.db, who)
            ids = [int(m["id"]) for m in mine]
            inline = text if only is not None else self._inline_mail(mine)
            notice = self._notice_outstanding(who) if inline is None else None
            store.mark_delivered(self.db, who, ids, commit=False)
            if notice is not None:
                store.log_event(self.db, kind=RING_COVERED, agent=who, ids=ids,
                                ring=notice["id"], commit=False)
                return None
            text = inline or text
            ring = store.log_event(self.db, kind=RING_OPEN, agent=who, text=text,
                                   inline_ids=ids if inline else [],
                                   notice_ids=[] if inline else ids, commit=False)
        return {"id": ring, "text": text, "ids": ids}

    def _release_ring(self, who: str, ring: dict) -> None:
        """Give back the mail of a ring whose prompt failed, so the next drain sends it."""
        with store.mutation(self.db):
            covered = [i for r in self._rings(who) if r["id"] == ring["id"]
                       for i in r["notice_ids"]]
            store.release_delivery(self.db, {*ring["ids"], *covered})
            self.db.execute("DELETE FROM events WHERE id=?", (ring["id"],))

    def _pane_still_listed(self, who: str) -> bool:
        """Does herdr still have a pane for this agent — under any name, bound or not?

        Deliberately NOT `_name_bound`'s question. An evicted pane is still listed, as
        `{"agent": "<name>"}` with no name field, so this is true for exactly the agents
        whose binding is gone and whose pane a person could still put a turn into. That is
        the pair `_clear_unreadable_mail` has to tell apart: a mailbox that can still be
        opened by hand, and one that cannot be opened by anybody ever again.

        `_end_still_holds` reads the same `agent list` and comes out the other way up. It
        is asked about a row whose end was INFERRED, to decide whether closing it is safe;
        this is asked about a row whose mail is about to be written off. Same reading, two
        questions, and each says which it is.

        Unknown reads as STILL THERE, and that direction is the whole safety of it: a
        herdr that cannot be answered proves nothing, and reading an outage as "the pane is
        gone" would write off a live fleet's mail on one failed subprocess. The cost of the
        doubt is a row that stays in NEEDS YOU until the next command asks again.
        """
        states = self._agent_states()
        return states is None or who in states

    def _clear_unreadable_mail(self, who: str, messages: Optional[Sequence] = None) -> None:
        """Stop chasing mail for an agent that has finished and cannot be rung again.

        The doorbell is never going to ring for these (`_ring` guards it), and left alone
        they are worse than merely undelivered: `store.unread_for` keeps reporting them, so
        `cleanup`'s "unread mail would be lost" gate refuses to close the row — for mail
        nobody can ever read. That row is then closable by neither a sweep nor
        `cleanup`'s `pane_not_found` branch, which it never reaches: the unread gate
        `continue`s before any close is attempted. Marking the mail here, and lifting that
        gate for exactly these rows, is what lets them sweep normally again.

        Nothing is destroyed, and nothing is marked read. The message keeps its body, its
        sender, its place in the log and its place in that agent's inbox: `sb inspect
        <agent>` still lists it, and `sb restore` brings back an agent whose own `sb inbox`
        still hands it over. What it loses is its claim on a PERSON — see
        `store.mark_undeliverable`.

        WHICH ROWS ARE STILL READABLE is the whole judgement here, and it is made on the
        PANE, not on the `pane_id` column. A row that has finished still carries the id of
        the pane it ran in long after that pane is gone (only `cleanup` clears it), so
        reading the column as "there is still an inbox someone could open" wrote off
        nothing at all for the case that actually clogs the queue: an agent that died, its
        pane closed with it, its mail unread forever with nothing that could ever move it
        (`2026-08-09-233230`). `_pane_still_listed` asks herdr, and answers "still there"
        whenever it cannot tell, so an outage never writes anybody's mail off.

        A pane herdr STILL has is treated gently, and the difference is what is claimed
        about it rather than what is stored. A person can put a turn back into that pane,
        and `done` is explicit that a done parent with live children stays reachable and
        still collects their summaries — so its own `sb inbox` is a live route and the mail
        is still genuinely owed to somebody. What it does lose is the pretence that it is
        still waiting to be announced: `mark_unannounceable` stamps `delivered_at`, which
        is what takes it out of `unseen()` and so out of both triggers. Without that the
        ring is skipped and nothing else changes — the rows stay un-announced forever,
        `flush_pending` re-derives them on every `sb` command, and the collector's doorbell
        spawns an `sb flush` every ten seconds for the life of the row (measured at 21
        failed rings in 71 seconds). Skipping a ring stops the herdr call; only this stops
        the retry.

        The written-off branch deliberately IGNORES `messages` and re-derives the whole
        unread backlog. Everything the callers can pass comes from `unseen()`, and mail
        that went through the gentle branch first is no longer in it — which is exactly the
        backlog that had to be cleared, sitting there un-clearable because the one sweep
        that could see it had already stopped looking.

        `messages` may be omitted, and then it is exactly this agent's share of `unseen`.
        `flush_pending` passes the slice it already has; `_ring` and `cleanup` have none.
        """
        a = store.get_agent(self.db, who)
        if a and a["pane_id"] and self._pane_still_listed(who):
            if messages is None:
                messages = [m for m in store.unseen(self.db) if m["to_agent"] == who]
            for m in messages:
                store.mark_unannounceable(self.db, m["id"])
                store.log_event(self.db, kind="mail_unannounced", agent=who,
                                sender=m["from_agent"], body=m["body"][:EVENT_CLIP])
            return
        for m in store.unread_for(self.db, who, mark=False):
            # Already written off by an earlier sweep. Skipped rather than re-stamped, so
            # this stays idempotent: `undeliverable_at` is not a form of read, so these
            # rows keep coming back from `unread_for` for as long as they exist, and a
            # second pass would otherwise log the same message again on every command.
            if "undeliverable_at" in m.keys() and m["undeliverable_at"] is not None:
                continue
            store.mark_undeliverable(self.db, m["id"])
            store.log_event(self.db, kind="mail_cleared", agent=who,
                            sender=m["from_agent"], body=m["body"][:EVENT_CLIP])

    def _mutation_signals(self, told: Sequence[tuple[str, str]], *, frm: str) -> list[str]:
        """One message per affected party, written INSIDE the caller's mutation (§2.1, C4).

        The rule this implements is generic and this is the whole of the mechanism: every
        state mutation tells the agents it affects, one `put_message` each, in the
        mutation's OWN transaction. `grant` is the caller wired here; D1's workspace
        re-attach (tells the agent) and F2's promote (tells each re-homed child AND the
        grandparent) are the same call with a different list. A mutation that committed
        without its signal is exactly the silent divergence the rule exists to prevent —
        an agent whose rights or place changed and that was never told — so the rows go
        down together or not at all (`store.mutation`).

        `told` is `(recipient, body)` pairs, so a mutation affecting several parties says
        a DIFFERENT thing to each: a promote does not tell a re-homed child what it tells
        the grandparent. Returns the recipients, which is what the ring needs afterwards.

        **It writes rows and rings nothing.** The doorbell is a herdr subprocess and
        cannot be in the transaction — see `store.mutation`'s note and
        `_ring_mutation_signals`, which the caller runs once the commit has happened.
        """
        for who, body in told:
            store.put_message(self.db, from_agent=frm, to_agent=who, kind=SIGNAL,
                              body=body, commit=False)
        return [who for who, _ in told]

    def _ring_mutation_signals(self, who: Sequence[str], *, frm: str) -> None:
        """The doorbell for signals ALREADY COMMITTED — after the transaction, never in it.

        `hold=True`: a mutation ring is in the held class (`HELD_RING_KINDS`) and rides
        A1's idle-ring holdback, which is the §2.4 rule stated for this channel — a
        promote of ten children pinging eleven parties, or several grants landing in one
        breath, is #168 on a different wire. What coalesces is the DOORBELL; every signal
        is whole in the mailbox and `sb inbox` reads them all.

        Held UNCONDITIONALLY, where `done` asks `_burst_possible` first. The reason is
        that `done`'s question — is a sibling still live to report? — has no counterpart
        here: nothing in the store says whether a second grant is being typed, and a
        capability change is not something the recipient is spinning turn-by-turn waiting
        on, so the few seconds a held doorbell costs buys the burst case for a latency
        nobody is watching. The wait is the ordinary one: the next `sb` command anybody in
        the fleet runs fires it, the collector's `sb flush` is the backstop, and on a
        quiet unwatched fleet it is a LATE doorbell and never a lost one — the message is
        committed whole and `sb inbox` has it regardless.

        The carve-outs are untouched and this path cannot reintroduce a hold on either:
        `block` writes no message row at all, and `--interrupt` is `mode=INTERRUPT`, which
        never reaches the explicit holdback. Both stay exempt by
        shape, not by a filter this method would have to remember.
        """
        for target in who:
            self._ring(target, f"{self.tag_for(frm, target)} {self._say('notify.mail')}",
                       mode=WHEN_IDLE, hold=True)

    def _ring(self, who: str, text: str, *, mode: str = NORMAL,
              answer: bool = False, only: Optional[int] = None, hold: bool = False) -> bool:
        """Deliver pending mail inline when safe, or ring its durable inbox.

        `mode` is the delivery mode of the `tell` behind it (see `TELL_MODES`). NORMAL
        rings a busy target immediately; `agent prompt` queues rather than interleaves —
        three 90-second single tool calls, none cut short, text delivered at the boundary
        after each — so this is not a stealth interrupt: the in-flight tool call finishes
        and the text is waiting when it does.
        *interrupt* rings anyway too, and its caller has already sent `esc`. It is also
          the one mode whose send is CONFIRMED rather than fired and hoped for — see
          `_deliver_interrupt` — because it is the one mode whose text is the message.

        THERE IS NO BLOCKED HOLDBACK ANY MORE (#325). An agent with an open Question is an
        ordinary idle agent — `state` never changed for it — so unrelated mail rings it
        exactly as it would ring anyone else; the open row is what still shows on `sb
        status --needs-me`, and nothing here can bury it, because nothing here touches it.
        `answer=True` remains the flag `answer`/`resolve_question` ring with: it is what
        keeps the answer itself out of the coalescing holdback below, so a question's own
        answer is never bundled away behind an unrelated sibling burst.

        `hold=True` says this ring belongs to the HELD RING CLASS (`HELD_RING_KINDS`):
        a child finishing or dying, and later the mutation rings. Those arrive in bursts —
        a fan-out of five reporting `done` inside a second — and five separate prompts cost
        five turns. A held ring is never sent from here; it is left owed to
        `flush_pending`, which already rings once for a whole backlog and names every sender
        in one inline payload when it fits, or one inbox notice when it does not, and which
        waits out the rest of the burst first (`RING_HOLDBACK`). It only ever affects the
        *idle* path: the busy path was already a hold, and its behaviour is unchanged.

        There is no fallback when `agent prompt` fails. There used to be one — type the
        text into the agent's pane with `pane run` — and it was a shell: any backtick or
        `$(` in an agent-authored interrupt ran as a command in that pane (confirmed live).
        It was never a recovery path either, only a lookalike: a lost name binding is a
        `pane report-agent` we made (`Herdr.report_state`), and an agent whose TUI is not
        there to read a prompt is not there to read typed-in text either.

        So a failed ring is a failed ring. For the doorbell that costs nothing — the
        message is already durable with `delivered_at` NULL, and `flush_pending` re-rings
        it from `undelivered()` on the next `sb` command anyone runs. An INTERRUPT ring has
        no such retry worth waiting for, because "later" is precisely what it was refusing,
        so that one raises instead of quietly returning False. A failed *next-turn* ring is
        an ordinary failed doorbell: the row stays undelivered and is retried.

        The mail is claimed before the prompt (`_claim_ring`), so a False return also means
        another process is already delivering it, or an unread inbox notice covers it.
        `agent prompt` cannot say whether the text was ever submitted (`Herdr.prompt`), so
        the claim's `ring_sent` row is what `_confirm_rings` checks later.

        `only=<message id>` says `text` already IS that one message: send it as it stands
        and leave the rest of the mailbox alone. An interrupt and an applied preset do this.
        """
        mode = normalize_tell_mode(mode)
        force = mode == INTERRUPT
        if who == HUMAN:
            return False
        pending = store.unseen_for(self.db, who)
        wait_ready, wait = self._wait_ready(who, pending)
        if not force and not answer and wait is not None and not wait_ready:
            store.log_event(self.db, kind="ring_held", agent=who,
                            reason="waiting", mode=wait["mode"])
            return False
        # A satisfied cohort wait is itself the coalescing boundary. In particular,
        # ``--any`` wakes for the first declared result and ``--all`` wakes for the last;
        # neither should then pay the generic sibling-burst holdback too.
        if wait is not None and wait_ready:
            hold = False
        if self._finished_and_unreachable(who):
            # Nobody is there to hear it: the turn ended and the name no longer binds, so
            # the call can only fail. The guard lives HERE and not at `tell`/`interrupt`
            # because `flush_pending` reaches this method through neither — it re-derives
            # its own work list — and a write-time guard would leave every message already
            # on disk being re-attempted on every `sb` command anyone runs, forever.
            #
            # The message itself survives — body, sender, its place in the log, and, while
            # the pane is still there, its place in that agent's inbox. What it gives up is
            # its claim on an announcement that can never be made: left un-announced it is
            # re-derived by `flush_pending` on every `sb` command and by the collector's
            # doorbell every ten seconds, forever. Skipping the ring alone was the shape of
            # the loop, not the fix for it.
            store.log_event(self.db, kind="ring_skipped", agent=who, reason="finished")
            if not force:
                self._clear_unreadable_mail(who)
            if force:
                # `interrupt` refuses this in plainer words before it gets here, so this
                # is the backstop for any future forced ring: force must never quietly
                # return False, because "later" is exactly what it was refusing.
                raise Undeliverable(who, HerdrError(
                    "agent_finished", "it reported done and holds no live pane"))
            return False
        if hold and not answer:
            # The explicit coalescing holdback. Ordinary NORMAL mail is never held merely
            # because the recipient is mid-turn; `agent prompt` queues it at the boundary.
            #
            # An idle recipient used to be rung here and now, individually — which is
            # correct for one child and wrong for five, because five prompts spend five
            # turns even when their durable results can be delivered together. So a ring
            # in the held class does not ring from here at all: it is owed to the same opportunistic
            # drain that already coalesces a backlog into one doorbell naming every
            # sender (`flush_pending`), and that drain decides when the burst is over
            # (`RING_HOLDBACK`). Returning False is exactly what leaves it owed — the
            # message stays unseen and undelivered, which is the drain's work list.
            #
            # `answer` is out, structurally: it is the reply to a question the asker is
            # sitting on, and holding it back to coalesce with an unrelated burst would
            # delay an answer that is already the whole of what it was waiting for.
            # INTERRUPT never arrives here either — it is not an explicit holdback.
            store.log_event(self.db, kind=RING_HELD_BACK, agent=who)
            return False
        if only is None:
            self._collect_landed(who)
        ring = self._claim_ring(who, text, only)
        if ring is None:
            return False
        try:
            if mode == INTERRUPT:
                self._deliver_interrupt(who, ring["text"])
            else:
                self.h.prompt(who, ring["text"])
        except HerdrError as e:
            # A timeout is the one failure that may still have pasted the text. Its ring
            # stays open and is judged from the transcript like any other.
            if force or e.code != "timeout":
                self._release_ring(who, ring)
            store.log_event(self.db, kind="ring_failed", agent=who, error=str(e),
                            reason=("name_binding_lost" if self._binding_lost(who, e)
                                    else None))
            if force:
                raise Undeliverable(who, e) from e
            return False
        if wait is not None and wait_ready:
            store.clear_wait(self.db, who)
            store.log_event(self.db, kind="waiting_woke", agent=who,
                            mode=wait["mode"], cohort=wait["cohort"])
        return True

    def _deliver_interrupt(self, who: str, text: str) -> None:
        """Put an interrupt's text in the pane, CONFIRMED — or raise `HerdrError`.

        The one mode that must prove its payload before returning is the one a bare
        `agent prompt` cannot be trusted with. `prompt` returns nothing worth reading and
        has two observed silent failures — pasted but never submitted, or never arrived at all —
        and the case this exists for is the loudest of them: a Claude Code sitting on its
        first-run auto-mode dialog eats the text whole and changes state anyway, so the
        interrupt is thrown away while the send reports success. Ordinary mail can afford
        asynchronous proof because it stays durable: a failed inline proof falls back to
        an inbox notice, and a failed notice is re-rung from the store. An interrupt cannot:
        its text IS the immediate change of course, it has already cancelled the agent's
        turn with `esc`, and "later" is precisely what it was refusing.

        So this is `Herdr.deliver` — the same retry-until-proved path `_spawn` uses, and
        for the same reason — with the same proof: the text in the agent's OWN
        transcript, written since the send (`_task_arrived`, whichever provider wrote
        it). Nothing herdr says about its terminal can fake that, and a prompt a dialog
        swallowed leaves no record because it never happened. With neither a recorded cwd
        nor a codex home there is no transcript to read, so `deliver` falls back to its
        own weaker test rather than to a proof that can only ever answer no.

        UNCONFIRMED IS NOT FAILED here either (see `deliver`), and the caller's handling
        of that is deliberately the strict one: an interrupt nobody could confirm raises
        `Undeliverable` and leaves the store row unread, so it stays in the agent's inbox
        and `sb inspect` shows it queued. The cost is a text that did land being read
        twice; the alternative is the failure this issue was filed for — an interrupt
        recorded as delivered that the agent never saw.
        """
        a = store.get_agent(self.db, who)
        cwd = a["cwd"] if a is not None else None
        proof = None
        if cwd or codex_mod.is_codex_agent(who, self.repo):
            proof = lambda since: self._task_arrived(who, cwd, text, since)  # noqa: E731
        self.h.deliver(who, text, proof=proof)

    def _binding_lost(self, who: str, e: HerdrError) -> bool:
        """Did that ring fail because herdr has lost the agent's NAME, not the agent?

        The distinct failure this exists to name: herdr can stop answering to a live
        agent's name — `agent prompt` says `agent_not_found`, a pane-targeted one says
        `agent_not_ready` — while the agent itself is still sitting in its pane with real
        work in it, and nothing re-registers the name. Filed as `2026-08-09-004626`.
        Nothing can ring it again, so its mail queues forever.

        The cause is ours and is now known: a `pane report-agent` on the pane evicts the
        named agent (`Herdr.report_state` measures it). The old `sb block` and its unblock
        used to make that call, which is what made blocking a one-way door; both are gone
        along with the verb. `Broker.done` still does, so this remains reachable — for an agent
        that has just said it is finished, which is the case `_finished_and_unreachable`
        already covers.

        Told apart from an agent that has simply died by asking herdr twice, in two
        different ways: `agent prompt` refuses the name, and `agent list` — asked fresh,
        after the failure, not from the cache this process may have filled minutes of
        subprocess time ago — still HAS the name. Both at once is the signature, and it is
        the one the bug report recorded (`sb status still shows the row as alive/idle`).
        An agent whose process really has gone drops out of the list, and one herdr cannot
        be asked about at all (`None`) is not evidence of anything.

        This only names it. It cannot fix it: the binding lives in herdr, which is a
        separate binary. What it buys is that a sender is told the doorbell will never
        ring rather than "mid-turn, will be rung when free" — see `unreachable`.
        """
        if e.code not in ("agent_not_found", "agent_not_ready"):
            return False
        a = store.get_agent(self.db, who)
        if a is None or a["state"] in FINISHED:
            return False
        self._forget_agent_caches()         # ask again, now: the failure is the news
        states = self._agent_states()
        return states is not None and who in states

    def unreachable(self, who: str) -> Optional[str]:
        """The doorbell's last word on this agent, if it was "this will never ring".

        Read from the event log rather than a column on the row, because it is an
        observation and not a state — and disproved by a later DELIVERY rather than by an
        event of its own. Every ring writes a row now, the successful ones included
        (`ring_sent`, which `_confirm_rings` reads back), and all of them are in
        `status.DONE_TO_THE_AGENT` — a doorbell is somebody else acting, and counting one as
        activity would reset the idle clock on exactly the silent agent a person is trying
        to spot.

        `sb tell` uses it to stop promising delivery it cannot make.

        The FINISHED case is answered first and from the row, not the log, because there is
        no failure to read: nothing is attempted at all for an agent whose turn has ended
        and whose name no longer binds (`_ring` skips it, and `sb tell` is usually the
        first thing to reach that row, so the log is empty). Without this the sender is
        told "will be rung when free" about an agent that is neither busy nor ever coming
        back — the promise this method exists to stop making.
        """
        if self._finished_and_unreachable(who):
            return "it reported done and herdr no longer answers to its name"
        failed = None
        # `message` rows are left out of the window: every message the agent sends is in
        # the event log under its name, and a chatty agent would otherwise push its own
        # `ring_failed` out of the last EVENT_SCAN rows and read as reachable again.
        for row in self.db.execute(
                "SELECT kind, payload, created_at FROM events "
                "WHERE agent=? AND kind != 'message' ORDER BY id DESC LIMIT ?",
                (who, EVENT_SCAN)):
            if row["kind"] != "ring_failed":
                continue
            payload = json.loads(row["payload"]) if row["payload"] else {}
            if payload.get("reason") != "name_binding_lost":
                return None                        # the newest failure was something else
            failed = (row["created_at"], payload)
            break
        if failed is None:
            return None
        landed = self.db.execute(
            "SELECT MAX(delivered_at) t FROM messages WHERE to_agent=?", (who,)
        ).fetchone()["t"]
        if landed is not None and landed >= failed[0]:
            return None                            # a later ring got through after all
        return failed[1].get("error") or "herdr no longer answers to its name"

    def _surface(self, who: str, text: str) -> None:
        try:
            self.h.notify(f"{who}: {text[:NOTIFY_CLIP]}")
        except HerdrError as e:
            store.log_event(self.db, kind="notify_failed", agent=who, error=str(e))

    # -- reaping and the turn log -----------------------------------------

    def _turns_forgotten(self) -> set[str]:
        """Every agent whose turn edge `status._forget_turn` threw away. -> their names.

        Read out of the event log rather than kept in a column: a column would be a second
        home for a fact the log already holds, and it would have to be migrated onto every
        store that exists. `turn_forgotten` is logged against NO agent with the name in the
        payload — deliberately, so that recording a stall does not reset the idle clock of
        the silent agent it is about (`_forget_turn`).

        Bounded rather than open-ended, and rare: one per stall repaired. A verdict old
        enough to have fallen off the end of the window reads as absent, so the gate that consults this refuses — a stale read
        costs a refusal, never a close, and `--force` is still the way through.

        A name in here is NOT on its own the fact `cleanup` acts on: the verdict is spent
        the moment the agent takes another turn, which is `agents.turn` going non-NULL
        again. See `given_up_on`, which reads both.
        """
        out: set[str] = set()
        rows = self.db.execute(
            "SELECT payload FROM events WHERE kind='turn_forgotten' "
            "ORDER BY id DESC LIMIT 500").fetchall()
        for r in rows:
            try:
                who = json.loads(r["payload"] or "{}").get("target")
            except json.JSONDecodeError:
                continue
            if who:
                out.add(who)
        return out

    # There is no `_push_state` here, and its absence is load-bearing. Every state we
    # ever reported to herdr — `working` on an unblock, `blocked` on a block, `idle` on a
    # done — was a `pane report-agent`, which REPLACES the pane's named agent rather than
    # annotating it and so evicts the name for good (`Herdr.report_state` carries the
    # measurement). Each one was removed as the bug it caused was found, `done` last, and
    # nothing was lost with any of them: herdr's own detector reads idle and working off
    # the pane unprompted, and the states it has no word for — `done`, and now an open
    # Question — have always lived in our store, which is what the board and `sb status`
    # read. Anything reaching for a state write again should read `done` first: the
    # eviction is silent, permanent, and only visible later as mail that can never be
    # delivered.

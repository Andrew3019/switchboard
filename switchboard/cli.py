"""The `sb` command — the only surface agents ever see.

Seven verbs for agents (`delegate`, `tell`, `inbox`, `done`, `ask`, `answer`, `status`) —
plus `resolve`, `withdraw` and `escalate`, which are the rest of one Question's life — a
few more for the human (`init`, `doctor`, `cleanup`, `restore`, `inspect`,
`log`, `presets`, `models`, `workspace`), and `plugin`, which is a namespace rather
than a verb: `sb plugin <name> <verb>` is whatever a plugin declared, and `sb plugin list`
says what this repo has.

Every command takes `--json` and `--full`, on either side of the subcommand, so wrapping
this in an MCP server later is mechanical (C13). It was global-only for a while, which
cost a QA run its first three spawn attempts; `tests/test_status.py` now builds the check
from the parser's own subcommand list so a verb added later cannot quietly miss it.

Arguments are checked here and nowhere else (see `_validate` and validate.py). This is
the last point where an error can name the flag the caller typed: below it, a bad value
comes back as a herdr error code, far from the caller that caused it.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, NamedTuple, Optional

from . import config
from . import guidance
from . import merging
from . import models as models_mod
from . import newtask
from . import panel as panel_mod
from . import plugins as plugins_mod
from . import pr_comment
from . import presets as presets_mod
from . import pulls
from . import later
from . import refresh
from . import roles as roles_mod
from . import stages
from . import status as status_mod
from . import store
from . import tasks
from . import usage as usage_mod
from . import validate
from . import broker as broker_mod
from .broker import HUMAN, Broker
from .herdr import Herdr, HerdrError

# THE TWO PLACEMENT KEYWORDS `--worktree` takes (§8). Anything else it is given is a
# workspace NAME to join, so these two are the whole reserved vocabulary — a workspace
# called `new` would be unreachable through this flag, which is why they are spelled here
# rather than guessed at the call site.
WORKTREE_SAME, WORKTREE_NEW = "same", "new"


def _emit(args, human: str, data: Any = None) -> None:
    if getattr(args, "json", False):
        print(json.dumps(data if data is not None else {"ok": True}, default=str))
    elif human:
        print(human)


def _preset_dir_help() -> str:
    """Where preset files live, spelled the way the config says rather than restated here.

    Same reasoning as `_tier_help`: a path written into a help string is a path that lies
    the moment `[paths]` moves it, and help is exactly where someone looks to find out.
    """
    return "{}/{}/".format(config.setting("paths.repo_dir"),
                           config.setting("paths.presets_dir"))


def _tier_help() -> str:
    """The `--model` help line, read off the tier table instead of restated here.

    Tier names are user vocabulary (C12) — the set is open, so a hardcoded list is wrong
    the moment anyone adds a tier, and it silently advertises tiers a repo may have
    renamed. Generated instead, from exactly the table `delegate` will resolve against.

    Everything is caught: this runs while the parser is being BUILT, before we know we are
    in a repo at all, and `sb --help` outside one — or with a typo in models.toml — must
    still print help rather than a traceback. The shipped names are a fine fallback,
    because they are what an unreadable config layer falls back to anyway.
    """
    try:
        names = models_mod.load(store.worktree_root()).names()
    except Exception:
        names = sorted(models_mod.SHIPPED["tiers"])
    return f"{' | '.join(names)}, or raw:<provider-model-id> (see: sb models)"


def _role_help() -> str:
    """The `--role` help line, read off the live role table for `_tier_help`'s reasons.

    Roles are repo vocabulary exactly as tiers are — a repo adds, renames and retires them in
    its own `roles.toml` — so a hardcoded list here would advertise names this repo may not
    have and hide the ones it does. It had NO help at all until this line, which left the two
    halves of a spawn's vocabulary unequal: `--model` named its tiers and the command that
    lists them, and `--role` named nothing, so the only place a caller could learn the role
    vocabulary was the refusal after it had already guessed. Generated instead, from the same
    table `delegate` resolves against.

    Everything is caught for the same reason: this runs while the parser is being BUILT,
    before we know we are in a repo at all, and `sb --help` outside one — or over a broken
    `roles.toml` — must print help rather than a traceback.

    `config.roles` and not `roles.load`, and the difference is the parser-build hot path:
    the names are the same set either way (`roles.load` iterates exactly this dict), but
    `load` also resolves the tier table and builds a `Role` per row, which is ~7ms every
    `sb` command pays for a help string almost none of them print. The raw merged table is
    cached and its keys are the vocabulary.
    """
    try:
        names = sorted(config.roles(store.worktree_root()))
    except Exception:
        names = []
    listed = f"{' | '.join(names)}, " if names else ""
    return f"{listed}or --as <prompt> with one of them for a custom prompt (see: sb roles)"


class _Gone(argparse.Action):
    """An option that was removed. Typing it does nothing but print its replacement, `const`."""

    def __init__(self, *args, **kw):
        super().__init__(*args, nargs="?", **kw)

    def __call__(self, parser, namespace, values, option_string=None):
        parser.exit(2, f"sb: {option_string} was removed, and nothing was done: {self.const}\n")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="sb", description="switchboard")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.add_argument("--full", action="store_true", help="complete detail")

    # `sb <cmd> --json` is what anyone actually types — `sb --json <cmd>` requires knowing
    # that argparse cares which side of the subcommand a global flag sits, which nobody
    # does until it has cost them three attempts. Both work, via a parent parser every
    # subcommand inherits.
    #
    # SUPPRESS is load-bearing: it makes the per-command flag only ever *set* the value.
    # A plain store_true would default to False on the subparser and silently undo
    # `sb --json <cmd>`.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                        help="machine-readable output")
    common.add_argument("--full", action="store_true", default=argparse.SUPPRESS,
                        help="complete detail")

    sub = p.add_subparsers(dest="cmd", required=True)

    # Names shown in `--help`. A hidden command is still perfectly callable — this
    # only governs what the help text advertises.
    visible: list[str] = []

    def cmd(name: str, *, hidden: bool = False, **kw) -> argparse.ArgumentParser:
        if not hidden:
            visible.append(name)
        return sub.add_parser(name, parents=[common], **kw)

    def staged(to: argparse.ArgumentParser, why: str) -> None:
        to.add_argument("--stage", metavar="STAGE",
                        help=f"{', '.join(stages.NAMED)}. {why}")
        to.add_argument("--pr", action=_Gone, help=argparse.SUPPRESS,
                        const="a stage goes on the branch you are on, so leave --pr out. To ask "
                              "about merging a pull request, link it: --stage \"Merge ready\" "
                              "--link <url>")

    nw = cmd("new", help="start or continue work from a person's own words",
             description="For a person: reads your text once, then starts a new task or "
                         "continues the one it belongs to. With no text it starts an empty "
                         "agent. For an agent: starts a separate task when a person told you "
                         "to, and needs --asked.")
    nw.add_argument("text", nargs="?", help="what you want done, in your own words")
    nw.add_argument("--file", metavar="PATH", help="read the text from a file")
    nw.add_argument("--asked", metavar="WORDS",
                    help="for an agent: the exact words in which the person told you to start "
                         "this task. They go on its timeline")
    nw.add_argument("--title", metavar="TITLE",
                    help="for an agent, with --asked: the new task's title")
    nw.add_argument("--request", metavar="ID", help="an earlier request, to see or act on")
    nw.add_argument("--go-on", action="store_true",
                    help="with --request: do what is still missing, starting nothing twice")
    nw.add_argument("--worker", action="store_true",
                    help="with --request: start a worker with the text, without the dispatcher")
    nw.add_argument("--to", metavar="TASK",
                    help="with --request: send the text to this task, without the dispatcher")
    nw.add_argument("--undo", type=int, metavar="N", help="with --request: take back job N")
    for hidden in ("--hint", "--origin"):
        nw.add_argument(hidden, help=argparse.SUPPRESS)
    nw.add_argument("--only", action="append", default=[], help=argparse.SUPPRESS)
    nw.add_argument("--answered", action="append", default=[], type=json.loads,
                    help=argparse.SUPPRESS)
    nw.add_argument("--before", type=float, help=argparse.SUPPRESS)

    st = cmd("start", hidden=True)
    st.add_argument("task", nargs="?")
    for old in ("--name", "--model", "--about"):
        st.add_argument(old)

    # Hidden on purpose. The board is a human's screen, and `sb` is the vocabulary
    # agents are handed — see the refusal in main(). SUPPRESS keeps it out of
    # `sb --help`, and it is absent from defaults/protocol.md, which is where an
    # agent actually learns what `sb` can do. `python3 -m switchboard.board` stays
    # the equivalent, unhidden way in.
    cmd("board", hidden=True)

    # Hidden like `board`: the browser page is the human's, and agents use `sb` verbs.
    # Handled in `_main` before any store opens (see there).
    web = cmd("web", hidden=True)
    web.add_argument("--port", type=int, default=8417)
    web.add_argument("--repo", action="append", default=[], metavar="PATH",
                     help="add a repo the usage log does not list (repeatable)")

    # Hidden for the same reason: it is machinery, not vocabulary. Every `sb` command
    # already flushes the doorbell before it dispatches (see main), so this one is that
    # and nothing else — the verb the collector's loop runs so that a message held back
    # while its target was mid-turn is announced without waiting for a person to type
    # something. An agent has no use for it and is not taught it.
    cmd("flush", hidden=True)

    # Hidden for the same reason, and the same shape: the verb the collector's loop runs so
    # that an agent whose pane has gone is confirmed dead and its parent told, without
    # waiting for a person to open the board. It also wakes one explicit wait after its
    # configured quiet window; ordinary stalled agents remain passive. It runs here in a
    # short-lived process on current code because the triggering loop is version-stale by
    # design (collector module note).
    # An agent has no use for this and is not taught it.
    cmd("reconcile", hidden=True)
    cmd("merges", hidden=True)

    d = cmd("delegate", help="spawn a child agent to do a task")
    # OPTIONAL, and that is the whole of #145. A parent whose real context is still coming
    # — the human said "spawn it, I will tell it what to do" — used to have nothing but the
    # topic to put here, so it put the topic, and the child executed a bare topic label as
    # if it were the instruction. Omitting it spawns the child holding `spawn.delegate_task`
    # instead: an instruction to wait for the message, and a row `status` excuses from
    # STALLED while it does (`Broker.delegate`, `agents.awaiting_task`).
    d.add_argument("task", nargs="?",
                   help="what the child is to do. Omit it ONLY when the real task is "
                        "coming next as a message — the child spawns idle and waits "
                        "for it instead of guessing from its --name. With --task-file, "
                        "this is an optional one-line summary")
    # THE SPEC'S NAME FOR THE POSITIONAL (§11), not a second thing to carry. One call sets
    # the whole configuration, and a caller writing that call out flag by flag should not
    # have to remember which single item is positional.
    d.add_argument("--task", dest="join_task", metavar="ID",
                   help="put this agent in an existing task (see `sb task list`) instead "
                        "of starting one. For a person or a dispatcher: an agent spawned "
                        "by anyone else joins its caller's task")
    d.add_argument("--assignment", action=_Gone, help=argparse.SUPPRESS,
                   const="give the task itself, as in sb delegate \"<task>\"")
    d.add_argument("--task-file", metavar="PATH",
                   help="validate this file and give the child a pointer to read and "
                        "follow it; contents are not injected. TASK may be a one-line "
                        "summary")
    d.add_argument("--role", default=broker_mod.DEFAULT_ROLE, help=_role_help())
    d.add_argument("--as", dest="as_prompt", help="ad-hoc role prompt instead of a named role")
    # `--preset` is §11's spelling of `--with`, on the SAME dest and the same append: the
    # spec names the flag, this repo shipped it, and two flags that both append presets
    # would be two answers to one question.
    d.add_argument("--with", "--preset", dest="with_", action="append", default=[],
                   metavar="PRESET",
                   help=f"preset from {_preset_dir_help()}, or @<plugin> for that plugin's "
                        f"fragment (repeatable, and `--preset` is the same flag); an "
                        f"unknown BARE value is used as a literal instruction, but @ is "
                        f"reserved and an unknown @name is an error")
    # WHAT THE RECEIVING AGENT NEEDS TO KNOW, and it travels on the ASSIGNMENT channel —
    # joined to the first user message, never into the standing prompt. That is #327's
    # separation kept: the standing payload is what is true from turn one, and a handoff is
    # about this job. One line, like the task, because herdr refuses a newline in what it
    # sends.
    d.add_argument("--handoff", metavar="TEXT",
                   help="context the child needs that the task does not carry — delivered "
                        "with the task as its first message, not as standing instructions")
    d.add_argument("--about", metavar="LINE",
                   help="one plain line on what the job is, written for the human: it is "
                        "the title they read on the agent's card. Required")
    d.add_argument("--name", metavar="TOPIC",
                   help="two or three words for the subject, passed as ONE quoted argument "
                        '(e.g. --name "api client") — the agent is named '
                        "<role>-<topic>, and that is also its workspace and its branch. "
                        "Required: a spawn with nothing to be named for is refused")
    d.add_argument("--workspace", action=_Gone, help=argparse.SUPPRESS,
                   const="use --worktree <name>")
    d.add_argument("--isolation", action=_Gone, help=argparse.SUPPRESS,
                   const="use --worktree new for a worktree of its own, or --worktree same "
                         "to share yours")
    d.add_argument("--worktree", metavar="WHERE", default=WORKTREE_SAME,
                   help="where this child works: 'same' (your checkout — the default), "
                        "'new' (a worktree and branch of its own, needs `fork`), or the "
                        "NAME of an existing workspace to join")
    d.add_argument("--onto", metavar="PR",
                   help="start the child on a new branch on top of this open pull request, for "
                        "a new large task that must come after it. sb merges the child's pull "
                        "request after that one")
    d.add_argument("--branch", metavar="PR",
                   help="put the child on this open pull request's own branch, to keep working "
                        "on it")
    d.add_argument("--model", help=_tier_help())
    staged(d, "For the branch the helper works on: yours, or its own new one. Required if your "
              "branch was made for you")
    # A capability, handed to an agent in your own subtree, for the rest of its life.
    # There is deliberately NO `sb revoke` and no `--ttl`: the agent's lifecycle is the
    # grant's, `cleanup` ends it and `restore` starts a fresh one from the stored seed. A
    # revoke would be a second, racier way to say `cleanup`, and a TTL would put a clock on
    # a decision nobody would be watching when it fired.
    g = cmd(
        "grant", help="give an agent below you a capability it does not have",
        description="One-shot and permanent for that agent's life: it holds the capability "
                    "until it closes, and there is no revoke. You may grant only what you "
                    "hold yourself, and only inside your own subtree — a grant hands a "
                    "right to somebody another lead is answerable for, so cross-subtree "
                    "sharing goes through the agent you both report to. A grant never "
                    "targets you: rights are somebody else's to give.")
    g.add_argument("agent", help="who gets it — must be in your subtree, and not you")
    g.add_argument("cap", metavar="CAPABILITY",
                   # Points at the generated catalogue rather than at the refusal. The
                   # refusal does list them, but only after a caller has guessed once; the
                   # vocabulary is a repo's own (`Broker.known_capabilities`) and `sb
                   # capabilities` is the command that prints this repo's.
                   help="the capability string (see: sb capabilities)")
    # The pass-through half of the model, and the flag exists because "may do it" and "may
    # hand it on" are two different decisions: an agent can be trusted to route a right to
    # another agent without ever being able to exercise it itself. (Equipping what you SPAWN
    # no longer needs this — a spawn seeds the child its full role template, §2.1; this is
    # the re-grant path.)
    g.add_argument("--delegable", action="store_true",
                   help="the agent may grant this ON to another agent in its subtree, "
                        "without being able to do it itself")
    g.add_argument("--reason", help="why, recorded with your name against the grant")

    # The other half of `--worktree new`: a fork gives a child its own branch, and this
    # is the way back off it. Assembly, not landing — see `Broker.merge`.
    mg = cmd(
        "merge", help="fold a finished child's branch into YOUR branch",
        description="One child at a time, into the branch you are already on, in your own "
                    "checkout. Call it as each isolated child finishes: the fourth merges "
                    "against the result of the first three. It never pushes, never touches "
                    "main and opens no pull request — landing the assembled branch is the "
                    "separate step that already exists. It refuses on a dirty checkout and "
                    "names what is uncommitted rather than stashing, because your other "
                    "children share that checkout. A real conflict spawns ONE integrator "
                    "to resolve that merge, and you carry on with the next child once it "
                    "is done.")
    mg.add_argument("child", help="the finished child whose branch is folded in")

    cmd("who-holds", hidden=True).add_argument("cap", nargs="*")

    cf = cmd("configure", help="read the repo's config layers",
             description="With `--layers`, the repo's configuration, read only, as "
                         "switchboard's default against this repo's override.")
    cf.add_argument("prefix", nargs="*",
                    help="show only the settings under a dotted prefix such as `timeouts`")
    cf.add_argument("--layers", action="store_true",
                    help="read the repo's config as default -> repo override -> effective")

    t = cmd("tell", help="send a message, do not wait")
    t.add_argument("who", nargs="+")
    t.add_argument("message")
    # Says what it does to the RECIPIENT, because what it does to the sender is nothing:
    # `tell` still returns immediately, and no agent ever waits on another agent.
    reply = t.add_mutually_exclusive_group()
    reply.add_argument("--needs-reply", action="store_true",
                       help="tell them you are waiting for a reply — they are asked to answer "
                            "at some point. You do not wait: this returns immediately")
    reply.add_argument("--no-reply", action="store_true",
                       help="tell them no reply is expected; reply only if something is "
                            "wrong or blocking")
    # §7 defines two delivery modes, and interrupt is the only one with a flag. No `--normal` flag: the default is the answer for almost every message.
    t.add_argument("--when-idle", action=_Gone, help=argparse.SUPPRESS,
                   const="leave it out, a plain sb tell does the same")
    t.add_argument("--interrupt", dest="mode", action="store_const",
                   const=broker_mod.INTERRUPT,
                   help="CANCEL what they are doing and deliver this instead — for "
                        "changing course, not for being quick")
    t.set_defaults(mode=broker_mod.NORMAL)
    t.add_argument("--handoff", action="store_true",
                   help="this message hands work over: what they are now responsible for, "
                        "your conclusions, constraints, current state, what remains, and "
                        "where the deeper context lives. Logged as a handoff")

    # Agents only. A human has no mailbox — see the `inbox` branch in `run`.
    ib = cmd("inbox", help="read your unread messages")
    ib.add_argument("--peek", action="store_true",
                    help="do not mark as read (safe for polling)")

    wt = cmd("waiting", help="end this turn while background work is still running")
    wt.add_argument("agents", nargs="*", metavar="CHILD",
                    help="live direct-child cohort; omit to snapshot every live child")
    wm = wt.add_mutually_exclusive_group()
    wm.add_argument("--any", dest="wait_mode", action="store_const", const="any",
                    help="wake when any declared live child finishes")
    wm.add_argument("--all", dest="wait_mode", action="store_const", const="all",
                    help="wake once the whole declared live-child cohort finishes")
    wt.set_defaults(wait_mode="background")

    dn = cmd(
        "done", help="you have finished",
        # PROMOTE, said where the caller looks before it types the flag. The two things
        # worth knowing before using it are that it is the CHILDREN that move (not the
        # promoter, which finishes normally) and that it needs no permission from anybody
        # — see `broker.Broker.done`.
        description="With --preserve-children this is the hand-off: your live children "
                    "rise one level and report to whoever you report to, instead of being "
                    "left under an agent that has finished. Your summary is the hand-off "
                    "note they read it with.")
    dn.add_argument("summary", help="what was done")
    dn.add_argument("--verified", metavar="HOW",
                    help='what was verified and by what command, or "not verified"')
    dn.add_argument("--not-done", metavar="WHAT",
                    help='what was not done, or "nothing outstanding"')
    dn.add_argument("--preserve-children", action="store_true",
                    help="hand your live children up to your own parent as you finish — "
                         "they keep their panes, their checkouts and their work, and "
                         "report to your parent from now on")
    staged(dn, "Where the work on your branch is now. Required if that branch was made for you")

    ak = cmd(
        "ask", help="ask a durable question and end your turn",
        # Says the two things a caller has to know before its first one: nothing waits, and
        # what the human actually reads is the agent's own chat. `broker.ask` is where the
        # rest of it is written down.
        description="Records a Question that outlives this turn. Nothing waits: you get an "
                    "id back and stop. `human` surfaces it to the person on their board and "
                    "in `sb status --needs-me`; an agent target is also delivered to them "
                    "as a message. Answered with `sb answer <id>`, and by nothing else — a "
                    "plain `sb tell` resolves no question.")
    ak.add_argument("target", metavar="WHO",
                    help="human | parent | an agent name")
    # The help string is where a caller looks before its first question, so it states the
    # split rather than just naming the field: the full text goes in the chat, one line
    # comes here. Enforced in validate.reason for a human target — this only stops the
    # enforcement being a surprise.
    ak.add_argument("question",
                    help="ONE short line for a human target: the decision you need. After "
                         "this command, write the message they read as your final reply and "
                         "end your turn. sb copies it onto their page")
    ak.add_argument("--about", metavar="TEXT",
                    help="what the work is about, if your reply does not say")
    ak.add_argument("--context", metavar="TEXT",
                    help="text to show the human in place of your final reply. May be several "
                         "lines")
    ak.add_argument("--catch-up", metavar="TEXT",
                    help="what happened since the human last replied to you, if your "
                         "reply does not say")
    ak.add_argument("--blocked", metavar="TEXT",
                    help="what is blocked until the answer comes, shown beside the answer box")
    ak.add_argument("--recommend", metavar="'LABEL | detail'",
                    help="the option you recommend; ' | detail' is optional. Required for "
                         "the human")
    ak.add_argument("--option", action="append", default=[], metavar="'LABEL | detail'",
                    help="another option (repeatable)")
    ak.add_argument("--link", action="append", default=[], metavar="'TITLE | TARGET'",
                    help="an http(s) URL or an existing file path, optionally titled "
                         "(repeatable)")

    ak.add_argument("--task", metavar="ID",
                    help="the task this is about (see `sb task list`). A dispatcher says "
                         "so; any other agent's question is filed under its own task")

    staged(ak, "Where the work on your branch is now. At Merge ready, the question is about the "
               "pull requests you --link. Required for the human if that branch was made for you")

    ak.add_argument("--last", action="store_true",
                    help="with a question about merging: these are the task's last pull "
                         "requests, so the task can close after the merge. Only its main "
                         "agent can say so")

    up = cmd("update", help="add a line to your task's timeline, and change its stage",
             description="For news between your questions and your report. Nobody is "
                         "interrupted and nothing waits for a reply. It may appear on the pull "
                         "request, where anyone who can see the repo can read it.")
    up.add_argument("line", metavar="LINE",
                    help=f"what happened, up to {validate.MAX_UPDATE_LINE} characters")
    up.add_argument("--more", metavar="TEXT",
                    help=f"a longer brief, several lines, up to {validate.MAX_UPDATE_MORE}")
    staged(up, "Leave it out when the stage has not changed")

    an = cmd("answer", help="answer somebody's question and wake them",
             description="Records the answer against the question, resolves it, and rings "
                         "the asker's doorbell with it.")
    an.add_argument("id", type=int, metavar="ID")
    an.add_argument("answer", help="the answer; may be several lines")

    rq = cmd("resolve", help="close a question with no answer text",
             description="For a question that was answered somewhere else, or that stopped "
                         "mattering. The asker is woken; the row records who closed it.")
    rq.add_argument("id", type=int, metavar="ID")

    wd = cmd("withdraw", help="retract your own still-open question")
    wd.add_argument("id", type=int, metavar="ID")

    ds = cmd("dismiss", hidden=True, help="stop showing an agent as waiting on your turn")
    ds.add_argument("agent")

    md = cmd("mode", help="switch an agent between discussion and hands-free",
             description="Andrew's switch. In discussion the agent answers him in chat and "
                         "stops. Hands-free, it works on alone, asks only when it cannot go on "
                         "and reports when done. An agent runs this only when he asks for it.")
    md.add_argument("agent")
    md.add_argument("mode", choices=store.MODES)

    ho = cmd("handoff", hidden=True, help="hand in the handoff for a refresh of your context")
    ho.add_argument("hcmd", choices=["submit"])
    ho.add_argument("file")

    rf = cmd("refresh", hidden=True, help="refresh an agent's context, from its page in sb web")
    rf.add_argument("rcmd", choices=["start", "send", "fresh", "again", "check", "resend",
                                     "cancel", "run"])
    rf.add_argument("agent")
    rf.add_argument("--picks", type=json.loads, default={}, metavar="JSON",
                    help=argparse.SUPPRESS)

    lt = cmd("later", help="save something for later, for Andrew to come back to",
             description="Pass on what Andrew asked to save, in his words. A copy of you writes "
                         "the note from this conversation, so add nothing and carry on.")
    lt.add_argument("words", help="his exact words, or with --ask the question")
    how = lt.add_mutually_exclusive_group()
    how.add_argument("--suggest", action="store_true",
                     help="he did not ask: suggest one large thing, outside your task, that would "
                          "otherwise be lost. Say what it is")
    how.add_argument("--ask", metavar="NOTE",
                     help="ask a copy of the agent that a note is from. It can take minutes")

    ln = cmd("later-note", hidden=True, help="what sb web does with a note in Later")
    ln.add_argument("lcmd", choices=["run", "quote", "typed", "edit", "keep", "change", "start",
                                     "talk", "issue", "remove", "undo"])
    ln.add_argument("note", nargs="?")
    ln.add_argument("--with", dest="body", type=json.loads, default={}, metavar="JSON",
                    help=argparse.SUPPRESS)

    es = cmd("escalate", help="re-ask the human a question nobody else answered",
             description="The question keeps its id, its asker and its text, and now "
                         "targets the human.")
    es.add_argument("id", type=int, metavar="ID")

    qs = cmd("questions", help="list open questions")
    qs.add_argument("--mine", action="store_true",
                    help="only the ones you asked (default: also the ones asked of you)")

    cl = cmd(
        "close", help="close your OWN pane — run it in the agent's bash, whatever it is doing",
        # Says the two things that separate it from its neighbours before a caller reaches
        # for the wrong one: it is SELF only (a parent closes a child with `sb cleanup`),
        # and the summary is what decides whether the parent hears (see `broker.self_close`).
        description="The close an agent runs on itself, or that you run in an agent's bash "
                    "to end it whatever state it is in — working, idle, done. "
                    "`sb cleanup <name>` is the other direction (a parent closing a child) "
                    "and refuses to close the caller's own pane; this is that missing case. "
                    "Give a summary and your parent gets it exactly as `sb done` delivers "
                    "one, and its `sb waiting` resolves; omit it and the close is silent — "
                    "nothing is reported up. Refused while an agent below you is still live: "
                    "close or wait on it first, or take the subtree from your parent with "
                    "`sb cleanup <name> --force`.")
    cl.add_argument("summary", nargs="?",
                    help="optional report to your parent; omit for a silent close")
    staged(cl, "Where the work on your branch is now. Required with a summary if that branch was "
               "made for you")

    ss = cmd("status", help="the agent tree, with drift and what needs you")
    # ACTIVE IS THE DEFAULT. A finished agent is history the moment its summary is read, and
    # a fleet accumulates them until `sb status` — and worse, `sb status --json` — is a dump
    # nobody can find the live rows in. So the tree, and the JSON, are the working set: rows
    # that are not finished, plus any finished one still holding unread mail nobody else will
    # read (that is `_filter`'s live branch, and `hidden` reports how many were dropped).
    # `--all` is the whole tree back, for a script or a person who wants the history too.
    #
    # `--live` is the older spelling of `--active` and stays forever: it is in scripts and in
    # muscle memory. All three flags share one dest, so they can never disagree — `--active`
    # and `--live` now only restate the default, and `--all` is the one that changes it.
    ss.add_argument("--active", "--live", dest="live", action="store_true", default=True,
                    help="only unfinished agents, plus any holding unread mail (the default)")
    ss.add_argument("--all", "--everything", dest="live", action="store_false",
                    help="every agent, finished ones included (the whole tree, and the "
                         "whole --json dump)")
    ss.add_argument("--needs-me", dest="needs_me", action="store_true",
                    help="only agents asking you something, at a prompt, stalled, or holding "
                         "unread mail")
    # A human has no subtree — `_subtree` reads `human` as every root and everything under
    # it, so the flag filters nothing for them. Says that rather than "for a human: every
    # agent", which read as an invitation to use this as their view; theirs is `sb board`.
    ss.add_argument("--mine", action="store_true",
                    help="only your own subtree (a human has no subtree: every agent is "
                         "theirs, and `sb board` is their view of them)")
    # Not a filter, unlike the row-droppers above: they drop rows and say so in `hidden`,
    # this only stops fully-archived subtrees being drawn as one line each. It is a DISPLAY
    # collapse, so `--json` ignores it and never collapses — but `--json` does honour
    # `--active`/`--all` like the tree does, because that is a filter on the data and not on
    # the drawing.
    ss.add_argument("--archived", action="store_true",
                    help="draw archived agents individually instead of collapsing them "
                         "(the default is display.show_archived)")

    cmd("context", help="show your current Switchboard context")
    cmd("whoami", hidden=True)
    # Naming one prints it. A preset is not always a disposition stapled onto a spawn —
    # some are procedures an agent is TOLD to go and follow, and without a way to read one
    # on demand the only way to reach a procedure was to be spawned with it already
    # attached, paying its length on every such spawn forever. Read-only, load level 1, no
    # plugin import: safe for an agent to run mid-turn.
    pr = cmd("presets", help="list available presets, print one, or apply one to yourself")
    pr.add_argument("name", nargs="?", help="print this preset instead of listing")
    # The third parameter asked for, next to list and read —
    # `sb presets` needs a parameter to list and one to apply the prompt, and applying pastes it into the caller's OWN session, the same path as any message,
    # so it arrives tagged and durable rather than as command output. No confirmation step
    # and no dry run — an agent that types this has already decided.
    pr.add_argument("--apply", action="store_true",
                    help="paste this preset into your own session instead of printing it")
    # REMAINDER, so the top-level parser stays static and unbreakable by anything on
    # disk. Registering plugin commands here would mean importing plugin code to print
    # `sb --help` — and `_tier_help` above already has to wrap a config read in a bare
    # `except Exception` so that `sb --help` outside a repo does not traceback. One such
    # hazard is enough. The plugin's own arguments are parsed after dispatch, by the
    # subparser sb builds from what `register()` declared, so deferring costs nothing in
    # error quality: `sb plugin todo add --labl x` still names the flag that was typed.
    pl = cmd("plugin", help="run an installed plugin (see: sb plugin list)")
    pl.add_argument("name", nargs="?", help="plugin name, or `list`")
    pl.add_argument("rest", nargs=argparse.REMAINDER, help=argparse.SUPPRESS)
    # Retired, and loud about it rather than silently gone: `sb plugins` used to be this
    # verb, and the word now belongs to code plugins instead. Hidden, because a retired
    # spelling should not be advertised, but still REGISTERED — an unregistered verb gets
    # an argparse usage dump, which names neither replacement. See `_dispatch`.
    cmd("plugins", hidden=True)
    # The sibling of `presets`: both answer "what vocabulary does THIS repo have?", which
    # is the question you have right before typing `--model` or `--with`. Read-only, and
    # the only place a resolved model name is ever printed — a tier is opaque by design,
    # so without this the only way to learn what one maps to is to read three config files.
    cmd("models", help="show the resolved model tiers for this repo")
    # The other two answers to that same question, and the two halves of what a spawn is
    # bounded by: `roles` is the profile `--role` names — tier, capability template,
    # config ceiling and prompt — and `capabilities` is the vocabulary `sb grant` accepts
    # here. Both are read off THIS repo's layers rather than a list written down anywhere
    # (C12), which is the only way they stay true for a repo that adds a role or mints a
    # capability of its own. Read-only, no plugin import: safe for an agent mid-turn.
    rl = cmd("roles", help="list this repo's roles, or show one in full")
    rl.add_argument("name", nargs="?", help="show this role instead of listing")
    cmd("capabilities", help="the capability vocabulary this repo grants against")
    ins = cmd("instructions", hidden=True,
              help="development view of one effective spawn instruction set")
    ins.add_argument("--role", default=broker_mod.DEFAULT_ROLE, help=_role_help())
    ins.add_argument("--model", help=_tier_help())
    ins.add_argument("--as", dest="as_prompt", help="explicit ad-hoc role prompt")
    ins.add_argument("--with", dest="with_", action="append", default=[], metavar="PRESET")
    ins.add_argument("--workspace", metavar="NAME")
    ins.add_argument("--name", default=None,
                     help="identity name shown in the preview; give a live agent's name to "
                          "preview its actual held capabilities and grants")
    ins.add_argument("--parent", default=HUMAN, help="parent shown in the preview")
    ins.add_argument("--task", help="separate initial task to show beside the standing prompt")
    cmd("init", help="pin this repo for switchboard (writes no CLAUDE.md)")
    doc = cmd("doctor", help="check herdr, version, and integration conflicts")
    # The way out of the one deadlock the store can get into: a schema change that is not
    # additive cannot be applied while agents are live, and `connect()` is the first thing
    # EVERY command does — including the `sb done` an agent would need to run to stop being
    # live. `store._reset`'s own error names this flag, so it has to exist.
    doc.add_argument("--reset-store", action="store_true",
                     help="drop and recreate the store (operational state only)")
    doc.add_argument("--force", action="store_true",
                     help="with --reset-store: do it even though agents are running")

    c = cmd(
        "cleanup", help="close finished agents, ones switchboard gave up on, and the "
                        "spaces they leave empty",
        description="With no name, closes every finished agent in your subtree (for a "
                    "human: all of them), plus any whose turn switchboard itself gave up "
                    "on — a crashed session nobody reported an end for, as long as "
                    "sb restore can still bring it back. Naming agents "
                    "closes those instead and everything under them, at the same bar; "
                    "--force is what closes them whatever state they are in. "
                    "A space whose agents have all finished is "
                    "then closed too — its worktree deleted, on the same gates as "
                    "`sb workspace close`, which keep anything dirty or still busy. "
                    "Never the space you are standing in.")
    c.add_argument("name", nargs="*", help="specific agents to close")
    c.add_argument("--force", action="store_true",
                   help="close a NAMED agent whatever state it is in, unread mail and all, "
                        "and its whole subtree with it, leaves first (the escape hatch for "
                        "one that is genuinely stuck)")
    c.add_argument("--dry-run", action="store_true")

    # Hidden for `board`'s reason: it is a human's housekeeping, not an agent's
    # vocabulary, and it is refused for an agent caller in `_dispatch` rather than merely
    # hidden. A board runs it twice an hour on its own (`switchboard/sweep.py`); this is
    # the same run, typed, and it is how a person sees what the automatic one would do.
    sw = cmd("sweep", hidden=True,
             description="Delete every worktree with nothing left to lose: no live agent, "
                         "nothing git can see uncommitted, its commits merged or pushed "
                         "(or docs-only), and quiet for over a day on both clocks. Every "
                         "deletion is `sb workspace close`'s, gates and all.")
    sw.add_argument("--dry-run", action="store_true",
                    help="say what would go and what holds each of the rest, delete nothing")

    # No `new` here. A space is minted by ONE path — a top's `sb delegate` — and this verb
    # is what is left of workspaces once that is true: the two read/teardown halves, which
    # are the human's, not an agent's.
    tk = cmd("task", help="tasks: what was asked for, its agents, pull requests and files")
    tsub = tk.add_subparsers(dest="tcmd", required=True, metavar="COMMAND")

    def tcmd(name, **kw):
        return tsub.add_parser(name, parents=[common], **kw)

    tl = tcmd("list", help="the open tasks, and those that finished in the last week")
    tl.add_argument("--all", action="store_true", help="every finished task too")
    ts = tcmd("show", help="one task in full, your own when no id is given; or one pull "
                           "request, as GitHub has it now")
    ts.add_argument("id", nargs="?", metavar="ID|URL")
    tr = tcmd("rename", help="name the task")
    tr.add_argument("title")
    tr.add_argument("--task", metavar="ID", help="default: your own")
    tn = tcmd("link", help="tie a pull request, an issue or a file to the task")
    tn.add_argument("target", metavar="TARGET",
                    help="a pull request URL, an issue URL or a file path")
    tn.add_argument("--task", metavar="ID", help="default: your own")
    tn.add_argument("--stage", metavar="STAGE",
                    help="the pull request's stage. By default it has its branch's")
    tp = tcmd("comment", help="post your summary on a pull request, with its timeline",
              description="Run it again with a new file to replace your summary. It edits the "
                          "same comment and keeps the timeline last.")
    tp.add_argument("url", metavar="URL")
    tp.add_argument("--body-file", required=True, metavar="FILE",
                    help="markdown with three headings: "
                         + ", ".join(f"## {h}" for h in pr_comment.HEADINGS))
    ta = tcmd("approve", help="merge one commit of a pull request once its checks pass; only a "
                              "person can",
              description="Asks GitHub first, and starts nothing if --head is not the newest "
                          "commit, a check failed, or it has a conflict.")
    ta.add_argument("url", metavar="URL")
    ta.add_argument("--head", metavar="COMMIT", help="the full commit you looked at")
    ta.add_argument("--to", metavar="AGENT", help="which of the task's main agents hears about "
                                                  "it. By default, the one it came from")
    ta.add_argument("--close-task", action="store_true",
                    help="close the task too once it has merged, if nothing is left in it")
    ta.add_argument("--answers", metavar="ID", type=int, action="append", default=[],
                    help="an open question of that agent's that this also answers")
    how = ta.add_mutually_exclusive_group()
    how.add_argument("--take-back", action="store_true",
                     help="do not merge that commit after all")
    how.add_argument("--ask-changes", metavar="TEXT",
                     help="send the agent this instead, and take back any approval")
    ti = tcmd("ignore", help="stop listing a pull request that belongs to no task")
    ti.add_argument("url", metavar="URL")
    tm = tcmd("move", help="move an agent and everything under it, a pull request, or "
                           "everything in a task, into another task")
    tm.add_argument("what", metavar="WHAT", help="an agent, a pull request URL or a task id")
    tm.add_argument("--to", required=True, metavar="ID",
                    help=f"the task to move it into, or `{tasks.NEW}` for one of its own")
    tc = tcmd("close", help="close a task's agents and withdraw its questions",
              description="Shows what closing would take and changes nothing, until --yes. "
                          "Pull requests, worktrees and branches are left alone.")
    tc.add_argument("id", metavar="ID")
    tc.add_argument("--yes", dest="confirm", action="store_true", help="close it")
    tcmd("sync", help="bring the tasks up to date with GitHub and the running agents; "
                      "`list` and `sb web` run this themselves")

    pm = cmd("pr", help="merge a pull request of yours, once you were told you may")
    psub = pm.add_subparsers(dest="pcmd", required=True, metavar="COMMAND")
    pg = psub.add_parser(
        "merge", parents=[common], help="merge one commit once its checks pass",
        description="sb waits for the checks and merges, so nothing here waits and you merge "
                    "nothing yourself. You are told if it cannot be merged.")
    pg.add_argument("url", metavar="URL")
    pg.add_argument("--head", metavar="COMMIT", required=True,
                    help="the full commit that was approved")
    pg.add_argument("--last", action="store_true",
                    help="a person approved this merge, and it is the task's last, so the task "
                         "can close after it. Only its main agent can say so")

    w = cmd("workspace", help="workspaces (worktree + herdr workspace + lead)")
    wsub = w.add_subparsers(dest="wcmd", required=True)

    wsub.add_parser(
        "list", parents=[common],
        help="every workspace: where it is, what is live in it, what is left behind",
        description="The cross-reference that otherwise has to be done by hand. Built "
                    "from the union of `git worktree list`, the workspaces table and the "
                    "agent rows, because each one knows something the other two cannot — "
                    "an orphan checkout with no rows, a retired workspace with no "
                    "checkout, a workspace that escaped the table.")
    wc = wsub.add_parser(
        "close", parents=[common],
        help="retire a workspace, and remove its checkout if it still has one",
        description="Checks what is still in the checkout — our own rows AND every "
                    "process actually sitting in the directory — closes the workspace's "
                    "panes, checks again, then deregisters the one named worktree (never "
                    "a repo-global prune) and deletes its branch with the safe delete "
                    "that refuses an unmerged one. A workspace with no checkout of its "
                    "own is simply retired: there is nothing there to lose.")
    wc.add_argument("name")
    wc.add_argument("--yes", dest="confirm", action="store_true",
                    help="delete the ignored files the refusal listed along with the "
                         "checkout (git does not track them and will not miss them)")
    wc.add_argument("--resume", action="store_true",
                    help="take over a retiring mark left behind by a teardown that died, "
                         "and run the whole command again — never for an owner confirmed "
                         "still going")

    r = cmd(
        "restore", help="bring a closed agent back with its context",
        description="Names one agent and brings it back in a fresh pane, resumed, in the "
                    "workspace it came from. --sweep instead brings back every agent in "
                    "your scope whose session is gone and that nobody closed, however long "
                    "ago it went down — the one command for after a herdr restart or a "
                    "reboot. What --sweep can reach is "
                    "your own scope, and that is the whole point to know about it: run by "
                    "a HUMAN it covers every tree in the store, which is the only way it "
                    "means 'everything'; run by an agent it covers that agent's own "
                    "subtree and nothing else, so a crash spread across several trees "
                    "needs the human to type it. Agents with no recorded session id "
                    "cannot be restored at all; they are named in the report rather than "
                    "left out of it.")
    r.add_argument("name", nargs="?", help="the agent to bring back")
    r.add_argument("--sweep", action="store_true",
                   help="bring back everything in your scope whose session is gone and "
                        "that nobody closed, parents before children (a second run is a "
                        "no-op). There is no recency window: an old long-lived session "
                        "restores like a fresh one. A herdr "
                        "restart also runs this by itself, once the deaths it caused are "
                        "confirmed — see `[restore] auto`")
    r.add_argument("--dry-run", action="store_true",
                   help="with --sweep: classify the cohort and print it, restore nothing")
    # The collector's automatic sweep, and nothing else, says this. It changes no
    # behaviour: it marks the `restore_sweep` event as unattended, so a fleet that came
    # back on its own can be told in `sb log` from one somebody typed. Hidden because it
    # is a fact about the caller rather than an option anybody has a reason to choose.
    r.add_argument("--auto", action="store_true", help=argparse.SUPPRESS)
    r.add_argument("--after-restart", action="store_true", help=argparse.SUPPRESS)

    ins = cmd(
        "inspect", help="everything about ONE agent, including its recent terminal output",
        description="What is going on with this agent: its task, state, drift, workspace, "
                    "mail, last summary, recent "
                    "events, and the tail of its terminal — live pane if it has one, the "
                    "on-disk transcript if it does not.")
    ins.add_argument("name")
    ins.add_argument("-n", type=int, default=status_mod.DEFAULT_LINES,
                     help="lines of terminal output to show")
    ins.add_argument("--events", type=int, default=status_mod.DEFAULT_EVENTS,
                     help="how many recent events to include")

    lg = cmd("log", help="recent events: the one event log, or one agent's or Task's history")
    lg.add_argument("--agent")
    lg.add_argument("--task", help="only events about this Task")
    lg.add_argument("-n", type=int, default=config.setting("display.log_events"))

    us = cmd("usage", help="cross-repository sb call counts, outcomes, latency, and output")
    us.add_argument("--days", type=int, default=config.setting("limits.usage_retention_days"),
                    help="report this many recent days (default: retained 30 days)")
    us.add_argument("--repo", help="only the exact shared .git repo identity")
    us.add_argument("--cmd", dest="usage_cmd",
                    help="only a core command or plugin:<name>:<subcommand>")

    # argparse builds this from every registered choice, hidden ones included, and
    # `add_parser(help=SUPPRESS)` does not suppress a subcommand — it prints a
    # literal "==SUPPRESS==" instead. So the list is rewritten from `visible`.
    sub.metavar = "{" + ",".join(visible) + "}"
    return p


def _validate(args) -> None:
    """Check and normalise every argument, before anything spawns or is written.

    All of it happens here, at the boundary, rather than in the broker: once a value has
    reached the broker it is already on its way into herdr or the store, and herdr's own
    complaint about it names neither the flag that carried it nor the fix. Validators
    return the normalised value, so this writes back onto the namespace — downstream code
    then sees the stripped, checked version and nothing else has to care.

    See validate.py for the rules; the two that bite are herdr's agent-name pattern and
    its outright refusal of a newline in ANY agent argument.
    """
    cmd = args.cmd

    if cmd == "new":
        acts = [args.go_on, args.worker, args.to is not None, args.undo is not None]
        if args.text is not None and args.file is not None:
            raise validate.Invalid("give the text or --file, not both")
        if sum(acts) > 1 or (any(acts) and (args.text or args.file or not args.request)):
            raise validate.Invalid("--go-on, --worker, --to and --undo each go alone, with "
                                   "--request")
        if args.title is not None:
            args.title = validate.line(args.title, "--title")
        args.asked = validate.text(args.asked, "--asked") if (args.asked or "").strip() else None

    elif cmd == "delegate":
        # `same` and `new` are the broker's two isolations. Anything else names a workspace
        # to JOIN, which must already exist.
        where = validate.line(args.worktree, "--worktree", max_len=validate.MAX_TOKEN)
        args.isolation = (broker_mod.ISOLATION_OWN if where == WORKTREE_NEW
                          else broker_mod.ISOLATION_SHARED)
        args.workspace = (None if where in (WORKTREE_SAME, WORKTREE_NEW)
                          else validate.ref_name(where, "--worktree"))
        if len([x for x in (args.onto, args.branch, where != WORKTREE_SAME) if x]) > 1:
            raise validate.Invalid("--onto, --branch and --worktree each say where the child "
                                   "works, so give only one")
        for flag in ("onto", "branch"):
            if getattr(args, flag) is not None:
                setattr(args, flag, validate.line(getattr(args, flag), f"--{flag}").lstrip("#"))
        # None is a taskless spawn and is legal (#145) — the broker substitutes the
        # placeholder that tells the child to wait. A file is deliberately a POINTER, not
        # an inline payload: herdr rejects newline-bearing agent arguments, and the child
        # can read the actual brief from the absolute path in its own checkout context.
        if args.task_file is not None:
            args.task_file = validate.line(args.task_file, "--task-file")
            path = Path(args.task_file).expanduser()
            try:
                path = path.resolve(strict=True)
            except (OSError, RuntimeError) as e:
                raise validate.Invalid(
                    f"cannot read --task-file {args.task_file!r}: {e}") from e
            if not path.is_file():
                raise validate.Invalid(
                    f"cannot read --task-file {args.task_file!r}: path is not a file")
            try:
                with path.open("rb"):
                    pass
            except OSError as e:
                raise validate.Invalid(
                    f"cannot read --task-file {args.task_file!r}: {e}") from e
            args.task_file = str(path)
            summary = validate.line(args.task, "task") if args.task is not None else None
            if summary:
                args.task = f"{summary} — full brief: {path}"
            else:
                args.task = f"Read and follow the full brief in {path}."
            args.task = validate.line(args.task, "task")
        elif args.task is not None:
            args.task = validate.line(args.task, "task")
        # A person may leave it out: their agent names the task once it knows the job.
        if args.about is not None:
            args.about = validate.line(args.about, "--about", max_len=validate.MAX_ABOUT)
        elif _agent_caller(HUMAN) is not None:
            raise validate.Invalid(
                "--about is required: one plain line on what the job is, written for the "
                "human. It is the title they read on the task's card.")
        # Not slugified here: the role is a user-facing lookup key. The resolver accepts
        # unique case/punctuation variants and refuses unknown or ambiguous values.
        args.role = validate.line(args.role, "--role", max_len=validate.MAX_TOKEN)
        # NOT `agent_name`: `--name` is no longer the name. It is the topic half, and the
        # broker composes `<role>-<topic>` from it (`Broker._compose_name`), so a topic
        # checked against herdr's 32 characters here would pass and then compose into
        # something too long. Checked as a LINE, and slugged by the broker with the role in
        # front so the truncation falls on the topic rather than on the prefix.
        if args.name is not None:
            args.name = validate.line(args.name, "--name", max_len=validate.MAX_TOKEN)
        if args.model is not None:
            args.model = validate.line(args.model, "--model", max_len=validate.MAX_TOKEN)
        if args.as_prompt is not None:
            args.as_prompt = validate.line(args.as_prompt, "--as",
                                           max_len=validate.MAX_PROMPT)
        # A `--with` value is either a preset name or a literal instruction; both become
        # prompt text, so both are checked again after resolution (see _dispatch).
        args.with_ = [validate.line(w, "--with", max_len=validate.MAX_PROMPT)
                      for w in args.with_]
        # ONE LINE, like the task it rides with: it is delivered inline as the child's
        # first message, and herdr refuses a newline in anything it sends. Checked AS
        # JOINED as well, through the broker's own formatter: two values each inside the
        # limit compose to one that is not, and the refusal has to name the flag while
        # there is still a flag to name.
        if args.handoff is not None:
            args.handoff = validate.line(args.handoff, "--handoff")
            if args.task is not None:
                validate.line(broker_mod.with_handoff(args.task, args.handoff),
                              "the task and --handoff together")

    elif cmd == "instructions":
        args.role = validate.line(args.role, "--role", max_len=validate.MAX_TOKEN)
        if args.name is not None:
            args.name = validate.agent_name(args.name, "--name")
        args.parent = validate.line(args.parent, "--parent", max_len=validate.MAX_TOKEN)
        if args.model is not None:
            args.model = validate.line(args.model, "--model", max_len=validate.MAX_TOKEN)
        if args.as_prompt is not None:
            args.as_prompt = validate.line(args.as_prompt, "--as",
                                           max_len=validate.MAX_PROMPT)
        if args.workspace is not None:
            args.workspace = validate.ref_name(args.workspace, "--workspace")
        if args.task is not None:
            args.task = validate.line(args.task, "--task")
        args.with_ = [validate.line(w, "--with", max_len=validate.MAX_PROMPT)
                      for w in args.with_]

    elif cmd == "grant":
        args.agent = validate.agent_name(args.agent)
        # One word, and the broker checks it against the vocabulary — this only keeps a
        # sentence out of the column. Names like `write-tracked` carry a hyphen, which
        # `token` allows; whitespace is what it refuses.
        args.cap = validate.token(args.cap, "capability")
        if args.reason is not None:
            args.reason = validate.line(args.reason, "--reason")

    elif cmd == "configure":
        if not args.layers:
            raise validate.Invalid(
                "`sb configure` no longer tunes an agent's reminders, and nothing replaces "
                "it. `sb configure --layers` shows this repo's settings.")
        if len(args.prefix) > 1:
            raise validate.Invalid(
                "`sb configure --layers` reads the repo's configuration and writes nothing "
                "— drop the value. An override is a line in the repo's settings file, and "
                "the readout names the file and the line for every key.")

    elif cmd == "merge":
        args.child = validate.agent_name(args.child)

    elif cmd == "roles":
        # The same check `delegate --role` gets, because it is the same string looked up in
        # the same table: a name one accepts and the other rejects would be two answers to
        # one question. Not `token` — a role name is a lookup key, not a slug.
        if args.name is not None:
            args.name = validate.line(args.name, "role", max_len=validate.MAX_TOKEN)

    elif cmd == "tell":
        args.who = validate.targets(args.who)
        # An interrupt's text travels INLINE — it is the prompt herdr sends, and herdr
        # refuses any agent argument holding a newline. The other two modes only ring a
        # fixed doorbell, so their body never reaches that call and may be as long and as
        # multi-line as the sender likes. Checked here rather than left to herdr, which
        # would fail after the escape keypress had already cancelled the target's turn.
        if args.mode == broker_mod.INTERRUPT:
            args.message = validate.line(args.message, "message")
        else:
            args.message = validate.text(args.message, "message")

    elif cmd == "waiting":
        args.agents = [validate.agent_name(name) for name in args.agents]

    elif cmd == "done":
        if args.verified is None or args.not_done is None:
            raise validate.Invalid(
                'sb done takes three fields: the summary (what was done), --verified '
                '"<what you checked and the command>" (or "not verified"), and --not-done '
                '"<what you left out or deferred>" (or "nothing outstanding")')
        args.summary = validate.line(
            broker_mod.done_report(validate.line(args.summary, "summary"),
                                   validate.line(args.verified, "--verified"),
                                   validate.line(args.not_done, "--not-done")),
            "the summary, --verified and --not-done together")

    elif cmd == "close":
        # Optional — a summary-less close is the kill switch. When present it is a report to
        # the parent, carried as a one-line `[done]` message like `sb done`'s.
        if args.summary is not None:
            args.summary = validate.line(args.summary, "summary")
        elif args.stage is not None:
            raise validate.Invalid("--stage goes with a summary, and you gave none")

    elif cmd == "update":
        args.line = validate.line(args.line, "the line", max_len=validate.MAX_UPDATE_LINE)
        if args.more is not None:
            args.more = validate.text(args.more, "--more", max_len=validate.MAX_UPDATE_MORE)

    elif cmd == "ask":
        args.target = validate.target(args.target, "question target")
        if args.target == broker_mod.HUMAN:
            # Not `line`: a question put to a person has its own rule and its own error,
            # because they never read this field — they read the agent's own chat — and a
            # caller told only "one line" flattens a whole report into it. See
            # validate.reason. An agent-targeted question is an ordinary message and is
            # capped like one.
            args.question = validate.reason(args.question, "question")
        else:
            args.question = validate.line(args.question, "question")
        args.parts = validate.question_parts(
            about=args.about, context=args.context, catch_up=args.catch_up, blocked=args.blocked,
            recommend=args.recommend, options=args.option, links=args.link,
            cwd=os.getcwd())
        if args.target == broker_mod.HUMAN:
            validate.human_question(args.parts)

    elif cmd == "later":
        args.words = validate.text(args.words, "the words")

    elif cmd == "answer":
        args.answer = validate.text(args.answer, "answer")

    elif cmd == "task" and args.tcmd == "approve":
        if args.to is not None:
            args.to = validate.agent_name(args.to)
        if args.ask_changes is not None:
            args.ask_changes = validate.text(args.ask_changes, "--ask-changes")
        elif not re.fullmatch(r"[0-9a-f]{40}", args.head or ""):
            raise validate.Invalid("--head needs the full commit, 40 characters")

    elif cmd == "pr":
        if not re.fullmatch(r"[0-9a-f]{40}", args.head):
            raise validate.Invalid("--head needs the full commit, 40 characters")

    elif cmd == "task" and args.tcmd == "rename":
        args.title = validate.line(args.title, "title", max_len=validate.MAX_ABOUT)

    elif cmd == "workspace":
        # `list` takes no arguments at all and `close` takes only a name, so each one is
        # checked for what it actually carries.
        if getattr(args, "name", None) is not None:
            args.name = validate.ref_name(args.name)

    elif cmd == "restore":
        # One shape or the other, never both and never neither. A bare `sb restore` used
        # to be an argparse usage error and still has to say something, and `sb restore
        # <name> --sweep` is two different commands typed at once — guessing which one was
        # meant would spawn panes nobody asked for.
        if args.sweep and args.name is not None:
            raise validate.Invalid(
                "`sb restore --sweep` takes no name: it is the whole cohort. "
                f"For one agent: `sb restore {args.name}`")
        if not args.sweep:
            if args.name is None:
                raise validate.Invalid(
                    "`sb restore` needs the name of the agent to bring back — or "
                    "`sb restore --sweep` for everything in your scope that is gone")
            args.name = validate.agent_name(args.name)
        if args.dry_run and not args.sweep:
            raise validate.Invalid("--dry-run belongs to `sb restore --sweep`")

    elif cmd == "inspect":
        args.name = validate.agent_name(args.name)
        args.n = validate.positive_int(args.n, "-n")
        args.events = validate.positive_int(args.events, "--events")

    elif cmd == "cleanup":
        args.name = [validate.agent_name(n) for n in args.name]

    elif cmd == "log":
        if args.agent is not None:
            args.agent = validate.agent_name(args.agent, "--agent")
        args.n = validate.positive_int(args.n, "-n")

    elif cmd == "usage":
        args.days = validate.positive_int(args.days, "--days")

    elif cmd == "plugin":
        _validate_plugin(args)

def _plugins_file() -> str:
    """Where enablement is written, spelled the way the config says. See `_preset_dir_help`."""
    return "{}/{}".format(config.setting("paths.repo_dir"),
                          config.setting("paths.plugins_file"))


def _validate_plugin(args) -> None:
    """Resolve the plugin, its command, and its arguments — here, like everything else.

    This is level 3 and level 3 only happens for `sb plugin …`: the name is looked up, the
    module is imported, `register()` is called, and the rest of the command line is parsed
    by the subparser sb builds from what it declared. Doing it in `_validate` rather than in
    `_dispatch` keeps cli.py's one rule intact — arguments are checked at the boundary and
    nowhere else — and means a typo is answered before the store is even opened.

    Everything resolvable is stashed on the namespace, so `_dispatch` looks nothing up
    twice and the import happens exactly once per invocation.
    """
    if args.name is None:
        raise validate.Invalid("`sb plugin` needs a plugin name — see `sb plugin list`")

    if args.name == "list":
        # A verb, not a plugin: `list` and `info` are reserved names. Parsed rather than
        # waved through, so `sb plugin list --oops` is a usage error like any other.
        lp = argparse.ArgumentParser(prog="sb plugin list",
                                     description="what this repo has, and its state")
        lp.add_argument("--json", action="store_true", help="machine-readable output")
        lp.add_argument("--full", action="store_true", help="complete detail")
        parsed = lp.parse_args(args.rest)
        args.json = parsed.json or args.json
        args.full = parsed.full or args.full
        return

    try:
        repo = store.worktree_root()
    except Exception:
        # Not in a repo. `store.connect()` is a few lines below and says so far better than
        # a complaint about a plugin name could.
        return

    found = plugins_mod.available(repo)
    if args.name not in found:
        raise validate.Invalid(
            f"no such plugin: '{args.name}'{plugins_mod.did_you_mean(args.name, found)}"
            f" — see `sb plugin list`")
    if args.name not in plugins_mod.enabled(repo):
        raise validate.Invalid(
            f"plugin '{args.name}' is not enabled — add it to "
            f"{_plugins_file()}: enabled = [\"{args.name}\"]")

    p = plugins_mod.must_load(repo, args.name)          # PluginError -> caught in main
    if args.rest and not args.rest[0].startswith("-") and args.rest[0] not in p.commands:
        raise validate.Invalid(
            f"plugin '{p.name}' has no command '{args.rest[0]}'"
            f"{plugins_mod.did_you_mean(args.rest[0], p.commands)} — "
            f"try: {', '.join(sorted(p.commands))}")

    # argparse from here: `--help`, a missing command, an unknown flag and a bad choice all
    # come back in sb's own voice and exit 2, because they ARE sb's parser.
    ns = plugins_mod.build_parser(p).parse_args(args.rest)
    args.plugin = p
    args.command = p.commands[ns._command]
    args.pargs = ns
    args.json = getattr(ns, "json", False) or args.json
    args.full = getattr(ns, "full", False) or args.full


# The only verbs refused while the store is degraded — see `store.schema_deficit`. All
# three create an agent, which is what writes the columns a degraded store does not have;
# everything else runs, because a live fleet has to be able to drain itself and a human has
# to be able to watch it do so. A deny-list, not an allow-list, on purpose: a verb added
# later defaults to *working*, and after a deadlock that cost seventeen agents, that is the
# direction to be wrong in.
#
# `workspace` left the list with `workspace new`: what is left of the verb reads and tears
# down, and a store too old to spawn into is exactly when a human still needs both.
_NEEDS_FRESH_SCHEMA = {"new", "later", "later-note", "delegate", "restore", "task", "update", "pr"}


# Markers that say the typing is not being done by a human, any one of which is enough.
# The first two are Claude Code's, set in the environment of every command such a session
# runs — two rather than one because different parts of that harness set them and an agent
# with only one of them is still an agent. The third is switchboard's own, put on the pane
# at creation (`Broker._spawn_env`) and inherited by everything the agent runs; it is the
# only one a codex agent has, since codex sets no session variable of its own.
_AGENT_SESSION_ENV = ("CLAUDE_CODE_SESSION_ID", "CLAUDECODE", "SB_AGENT")


def _agent_caller(me: str) -> Optional[str]:
    """The agent behind this call, described; None if a human is typing.

    Two signals, because one of them has a hole exactly where it matters.

    `whoami()` is the good signal: it resolves a caller against the agents THIS store
    knows, by session id, agent name or pane id, all three injected into every pane we
    spawn. It is what
    `sb board` is gated on. But it can only recognise an agent the store has a row for,
    and an agent standing in a fresh `git clone` is driving that clone's own store, which
    has no rows at all — so it resolves to HUMAN. That clone is not a hypothetical: it is
    this repo's verification convention, and it is how an agent created three unwanted top
    agents in one afternoon.

    So the environment is the second signal, and it is the one that closes the clone: an
    agent's pane carries a marker in the environment of every command it runs, wherever it
    is standing and whatever store it is talking to.

    This fails CLOSED on the unnameable caller, and the cost is worth naming: a human who
    runs `sb start` from inside an agent session — `!sb start` at the prompt — is
    refused along with the agents, because at that point nothing distinguishes them.
    Failing open instead would leave the rule enforced only where it was already enforced.
    A human's own terminal carries neither marker and is untouched, which is the case the
    command exists for.
    """
    if me != HUMAN:
        return f"you are '{me}'"
    if any(os.environ.get(v) for v in _AGENT_SESSION_ENV):
        # No name to give: an agent this store has never heard of, which in practice means
        # one running against a clone's store rather than the fleet's.
        return "you are an agent, and this store has no row for you"
    return None


def _scope(b: Broker, me: str, mine: bool) -> dict:
    """What `sb status` is allowed to show this caller, as `collect`'s two scope kwargs.

    `tree` is the boundary — the caller's own top's whole tree, siblings included, or
    `None` for the human, who is bounded by nothing —
    Only agents have the scope constraints.
    `mine` is the `--mine` flag and still means the caller's own subtree, which is
    narrower; the flag asks for less and cannot ask for more.

    Before this, both were off by default, which is why any agent could read every other
    tree's state by typing the command with no flags at all.
    """
    return {"tree": b.tree_of(me), "mine": me if mine else None}


def _config_layers(repo, prefix: str) -> dict:
    """The whole two-level readout as data — `--json`, and what `_layers_text` renders.

    EVERY row whatever the prefix, because this is the browser's shape (spec §10) and a
    listing that dropped the un-overridden keys would leave it unable to offer a default to
    reset to. `prefix` narrows the settings only, and the text renderer does the eliding.
    """
    return {
        "override_file": str(config.override_path(repo) or ""),
        "prefix": prefix,
        "settings": [r.as_dict() for r in config.setting_layers(repo, prefix)],
        "vocabularies": {kind: [d.as_dict() for d in rows]
                         for kind, rows in config.vocabulary_layers(repo).items()},
    }


def _layers_text(data: dict, repo, prefix: str) -> str:
    """The two-level readout, for a reader rather than for the browser.

    ELIDED WITHOUT A PREFIX, and that is the whole of the display decision here. This repo
    resolves about 130 settings and overrides two of them; printing all 130 to say so buries
    the answer, and `sb configure --layers` with no argument is asked by somebody who wants
    to know what this repo has CHANGED. Name a prefix — `timeouts`, `limits.text` — and
    every row under it prints, defaults included, because then the question is the other one:
    what is there to tune and what is it set to now.

    The vocabularies are never elided. There are a dozen names in all of them together, and
    which layer defines a role is the part of §10 nobody can guess from a file listing.
    """
    file = data["override_file"] or "(no repo config directory)"
    rows = data["settings"]
    shown = rows if prefix else [r for r in rows if r["overridden"]]
    head = f"switchboard default -> repo override -> effective; overrides live in {file}"
    lines = [head, f"settings ({len(shown)} of {len(rows)} shown):" if not prefix
             else f"settings under `{prefix}`:"]
    if not shown:
        lines.append("  (this repo overrides nothing; name a prefix to see the defaults)")
    for r in shown:
        if r["overridden"]:
            arrow = f"{r.get('shipped', '(not shipped)')!r} -> {r['override']!r}"
            tail = f"   (joined -> {r['effective']!r})" if r["joined"] else ""
            lines.append(f"  {r['key']:44}{arrow}{tail}")
            lines.append(f"  {'':44}reset: {r['reset']}")
        else:
            lines.append(f"  {r['key']:44}{r['effective']!r}   (switchboard default)")
        if r["note"]:
            lines.append(f"  {'':44}!! {r['note']}")
    for kind, defined in data["vocabularies"].items():
        # Shipped names are listed too: "which roles does this repo add" is unanswerable
        # without the set it is adding to, and there are few enough of either to print.
        lines.append(f"{kind}:")
        for d in defined:
            mark = " (overrides the shipped one)" if d["overrides_default"] else ""
            lines.append(f"  {d['name']:28}{d['origin']}{mark}")
    return "\n".join(lines)


# THE COMMANDS WHOSE OUTPUT CARRIES THE CALLER'S STATE (E2, spec §2.4), and the key a
# `command` guidance rule is matched on. Deliberately short, and chosen by a rule rather
# than by taste: these are the verbs that SPEND something of the caller's — a capability
# (`delegate` spends `spawn` and `fork`, `grant` spends what you hold or may pass down),
# or a resource it is answerable for (`merge` folds another branch into your checkout,
# `workspace close` destroys one). They are exactly the commands where "what am I, and
# where am I?" changes what the caller should do next.
#
# Everything else stays quiet, and that is the half worth defending (obj. 5). `tell`,
# `inbox`, `done`, `ask`, `status`, `log`, `inspect` are the verbs an agent runs dozens
# of times a turn-cycle; a state readout under each of them would be the nag-fatigue
# §5 warns about, arriving through a second channel. The read verbs are also the ones
# that already SHOW state — `sb status` draws the divergence marker — so a footer there
# would be a second, shorter answer to the question the command was asked.
STATE_COMMANDS = frozenset({"delegate", "grant", "merge", "workspace"})
# Report verbs use the same guidance delivery door after their body is durable, but do not
# carry the caller-state readout above: `done` and `tell` are frequent report channels and
# a capabilities footer there would add noise to the report it is meant to keep short.
REPORT_COMMANDS = frozenset({"done", "tell"})


def _state_key(args) -> Optional[str]:
    """The command key for this invocation, or None on a trivial one.

    `workspace` is the one verb that splits: `close` retires a checkout somebody is
    responsible for, `list` is a read like any other, so the key is the verb only when the
    subcommand is the one that acts.
    """
    cmd = getattr(args, "cmd", None)
    if cmd not in STATE_COMMANDS:
        return None
    if cmd == "workspace" and getattr(args, "wcmd", None) != "close":
        return None
    return cmd


def _guidance_key(args) -> Optional[str]:
    """Return the state-readout or report verb whose post-command guidance may fire."""
    return _state_key(args) or (
        getattr(args, "cmd", None) if getattr(args, "cmd", None) in REPORT_COMMANDS else None
    )


def _state_output(args, b: Broker, db, key: Optional[str], *, code: int = 0) -> None:
    """Print caller state, or report guidance, under the command that just ran.

    TWO THINGS THROUGH ONE DOOR, and neither is a new mechanism. The readout is
    `guidance.state_note` — what this agent may do, where it is attached, what config it
    runs under, what was granted to it since it was spawned. The rules are
    `guidance.deliver` with the command in hand, which is the call site E1 built the
    `command` key for and left with nobody to call it: until this line existed, a rule
    keyed on a command could never match, because the only resolver call passed None.
    `delegate-to-a-lead` is that rule, and this is where it starts firing. Report guidance
    uses the same `guidance.deliver` call after `done`/`tell`, once the body is durable.

    A COMPLEMENT TO THE TURN-START CHANNEL, NOT A REPLACEMENT (obj. 2). Both ship, and they
    answer different questions: the hook says "before your next action, remember X" at the
    turn, this says "here is what you are" at the action. The cursor is shared, so a `once`
    rule said here is not said again at the next turn start — one ledger, one memory, two
    moments.

    QUIET IN `--json`. The footer is prose for a reader, and stdout in `--json` mode is one
    JSON document that a program parses; appending lines to it would corrupt the one output
    of `sb` that is machine-readable. A caller that wants this data structured already has
    `sb inspect --json`.

    QUIET FOR THE HUMAN, and for a caller with no row: neither holds capabilities, neither
    is attached to anything, and `held_for` answers None for both — the same rowless
    fail-open the capability gate has.

    NEVER FATAL. Wrapped whole, for `hooks.run_activity`'s reason: the command has already
    run and its result is already printed, so a ledger that will not parse or a store that
    lacks the cursor table must cost a reminder nobody got, not an exit code on work that
    succeeded.
    """
    if key is None or getattr(args, "json", False):
        return
    try:
        me = b.whoami()
        if me == HUMAN:
            return
        if key in REPORT_COMMANDS:
            # A refused report command did not write a new body. Do not resolve against an
            # older report and turn a failed tell/done into an unrelated reminder.
            if code != 0:
                return
            text = guidance.deliver(db, me, command=key, repo=b.repo)
            if text:
                print(text)
            return
        held, passable = b.held_for(me), b.passable_for(me)
        if held is None or passable is None:
            return
        row = store.get_agent(db, me)
        # The config in effect: the tier this agent was pinned to, else its role's own.
        # `agents.tier` is NULL for every agent nobody pinned, which is most of them, and
        # the role's answer is the true one there.
        tier = (store._value(row, "tier") if row is not None else None) or (
            roles_mod.get_or_fallback(b.roles, row["role"], b.repo).model
            if row is not None else None)
        text = "\n".join(t for t in (
            guidance.state_note(db, me, held=held, delegable=passable - held, tier=tier),
            guidance.deliver(db, me, command=key, repo=b.repo),
        ) if t)
        if text:
            print(text)
    except Exception:                            # noqa: BLE001 — never over a reminder
        pass


def _degraded(deficit: list[str], cmd: str) -> str:
    """Why this one command cannot run while the rest of `sb` still can.

    Names what is missing, what an agent can still do, and that it clears itself. The old
    message said only "let them finish", which was advice an agent could not take: to
    finish it had to run `sb done`, and `sb done` was the command being refused.
    """
    return (f"sb: `sb {cmd}` cannot run against this store yet —\n"
            + "".join(f"      {d}\n" for d in deficit)
            + "    A fleet is still running on the older store, so it has not been\n"
              "    rebuilt yet. Reporting is unaffected: sb done, sb ask, sb tell and\n"
              "    sb inbox all still work, and the store rebuilds itself as soon as the\n"
              "    last agent finishes. To rebuild NOW and lose their state:\n"
              "      sb doctor --reset-store --force")


def _context_data(b: Broker, db, me: str, *, full: bool = False) -> dict:
    """Build the low-cost, authoritative context snapshot used by ``sb context``.

    Context deliberately reads Switchboard's store rather than collecting Herdr or
    importing plugins. The default is the universal/assignment layer; ``--full`` adds
    placement and runtime identifiers for deliberate debugging.
    """
    if me == HUMAN:
        data = {
            "agent": HUMAN,
            "role": None,
            "task": None,
            "assignment": None,
            "parent": None,
            "workspace": None,
            "pending_messages": 0,
            "pending_questions": 0,
            "status": "human",
        }
        if full:
            data.update(children=[], session_id=None, cwd=None, branch=None,
                        pane_id=None, turn=None, tier=None)
        return data

    row = store.get_agent(db, me)
    if row is None:
        # ``whoami`` can resolve a caller while a store is being migrated. Keep the
        # context command useful without inventing a role or assignment.
        data = {
            "agent": me, "role": None, "task": None, "assignment": None,
            "parent": None, "workspace": None, "pending_messages": 0,
            "pending_questions": 0, "status": "unknown",
        }
        return data

    unread = store.unread_for(db, me, mark=False)
    pending_questions = sum(
        1 for message in unread if bool(store._value(message, "needs_reply"))
    )
    task = store._value(row, "task")
    if not full and isinstance(task, str):
        task = status_mod.clip(task, 240)
    tid = store._value(row, "task_id")
    mine = tasks.resolve(db, tid) if tid else None
    data = {
        "agent": me,
        "role": row["role"],
        "task": task,
        "assignment": task,
        "in_task": ({"id": mine["id"], "title": mine["title"]} if mine else None),
        "stage": (stages.History(db).stage(mine["id"]) if mine and stages.ready(db)
                  else None),
        "parent": store._value(row, "parent"),
        "workspace": store._value(row, "workspace"),
        "pending_messages": len(unread),
        "pending_questions": pending_questions,
        "status": store._value(row, "state") or "unknown",
        "mode": store.mode_of(row),
    }
    if full:
        data.update(
            children=[child["name"] for child in store.children_of(db, me)],
            session_id=store._value(row, "session_id"),
            cwd=store._value(row, "cwd"),
            branch=store._value(row, "branch"),
            pane_id=store._value(row, "pane_id"),
            turn=store._value(row, "turn"),
            tier=store._value(row, "tier"),
        )
    return data


# How long a finished task stays in a plain `sb task list`.
TASKS_RECENT = 7 * 86400


def _task(args, b: Broker, db, h, me: str) -> int:
    """`sb task ...`."""
    verb = args.tcmd
    if verb == "sync":
        r = tasks.sync(db, b.repo)
        later.tick(b)
        r["comments"] += merging.follow(b, r["prs"])
        _emit(args, f"{len(r['prs'])} open pull request(s), {len(r['no_task'])} of yours "
                    f"with no task" + (f"; not checked: {r['error']}" if r["error"] else "")
                    + "".join(f"\n{said}" for said in r["comments"]), r)
        merging.wake(db, b.repo)
    elif verb == "show" and (pull := tasks.github_url(args.id or "")) and pull[1] == "pull":
        r = _pull(b, db, me, pull[0])
        _emit(args, _pull_text(r), r)
    elif verb == "approve":
        if (who := _agent_caller(me)) is not None:
            raise ValueError(f"only a person can approve a merge, and {who}. Nothing was "
                             f"started. If you were told to merge it: sb pr merge")
        if args.ask_changes is not None:
            r = pulls.ask_changes(b, args.url, args.ask_changes, to=args.to)
            said = f"asked {r['to']} for changes" + (
                f" and took back your approval of {pulls.short(r['took_back'])}"
                if r["took_back"] else "")
        elif args.take_back:
            r = pulls.take_back(b, args.url, head=args.head)
            said = f"took back your approval of {pulls.short(r['head'])}" + (
                f", so sb will not merge it, and told {r['to']}" if r["told"]
                else f". {r['to']} is closed, so nobody was told")
        else:
            r = pulls.approve(b, args.url, head=args.head, to=args.to, answers=args.answers,
                              close=args.close_task)
            said = f"sb is merging commit {pulls.short(r['head'])}, and told {r['to']}"
        _emit(args, said, r)
    elif verb in ("list", "show"):
        synced = tasks.sync(db, b.repo) if verb == "list" else {}
        if synced:
            merging.follow(b, synced["prs"])
            merging.wake(db, b.repo)
        snap = status_mod.collect(db, h, repo=b.repo)
        found = tasks.view(db, {a.name: a.as_dict() for a in snap.agents},
                           synced.get("prs", ()))
        seen = b.tree_of(me)
        for t in found:
            hidden = tasks.outside(t["agents"], seen)
            t["agents_elsewhere"] = sum(m["name"] in hidden for m in t["agents"])
            t["agents"] = [m for m in t["agents"] if m["name"] not in hidden]
            if seen is not None:
                t["questions"] = [q for q in t["questions"] if q["asker"] in seen]
            t["timeline"] = [x for x in t["timeline"] if x["agent"] not in hidden]
        if verb == "show":
            tid = (tasks.resolve(db, args.id) if args.id
                   else tasks.own_or(db, me, None))["id"]
            t = next(t for t in found if t["id"] == tid)
            _emit(args, _task_text(t, full=getattr(args, "full", False)), t)
            return 0
        if not args.all:
            since = store.now() - TASKS_RECENT
            found = [t for t in found if not t["finished"] or t["finished_at"] >= since]
        lines = [_task_line(t) for t in found] or ["no tasks"]
        lines += [f"No task yet: {p['title']}  {p['url']}" for p in synced["no_task"]]
        if synced["error"]:
            lines.append(f"GitHub was not checked: {synced['error']}")
        _emit(args, "\n".join(lines), {"tasks": found, "no_task": synced["no_task"],
                                       "error": synced["error"]})
    elif verb == "rename":
        r = tasks.rename(db, args.title, me=me, task=args.task)
        _emit(args, f"task {tasks.label({'id': r['task'], 'title': r['title']})}", r)
    elif verb == "link":
        r = tasks.link(db, args.target, me=me, cwd=Path.cwd(), task=args.task,
                       stage=args.stage)
        late = pr_comment.push(db, [r["target"]], Path.cwd()) if r["kind"] == "pr" else []
        _emit(args, f"linked {r['target']} to task {r['task']}"
                    + (f" (GitHub was not checked: {r['error']})" if r["error"] else "")
                    + (f"\nstage: {r['stage']}" if r.get("stage") else "")
                    + "".join(f"\n{note}" for note in late)
                    + (f"\n{b._say('request.comment_format', url=r['target'])}"
                       if r.get("stage") and me != HUMAN else ""), r)
    elif verb == "comment":
        try:
            text = Path(args.body_file).expanduser().read_text()
        except (OSError, UnicodeDecodeError) as e:
            raise ValueError(f"cannot read --body-file {args.body_file!r}: {e}") from e
        error = pr_comment.write(db, args.url, text, me=me, cwd=Path.cwd())
        _emit(args, f"your summary is saved, and sb will post it once it can: {error}" if error
              else f"your summary is on {args.url}", {"url": args.url, "posted": not error,
                                                      "error": error})
    elif verb == "ignore":
        r = tasks.ignore(db, args.url, me=me)
        _emit(args, f"ignored {r['ignored']}", r)
    elif verb == "move":
        r = tasks.move(db, args.what, args.to, me=me, seen=b.tree_of(me))
        _emit(args, f"moved {r['moved']} from task {r['from']} to {r['to']}"
                    + (f" with {', '.join(r['agents'])}" if r["agents"] else ""), r)
    elif args.confirm:
        r = tasks.close(b, args.id, me=me)
        _emit(args, f"closed task {tasks.label({'id': r['task'], 'title': r['title']})}"
                    + (f" and {', '.join(r['closed'])}" if r["closed"] else "")
                    + (f", with {len(r['terminals'])} terminal(s)" if r["terminals"] else ""), r)
    else:
        r = tasks.close_preview(b, args.id, me=me)
        lines = [f"Closing task {tasks.label({'id': r['task'], 'title': r['title']})} would:",
                 f"  close these agents: {', '.join(r['closing']) or 'none'}"]
        lines += [f"  close the terminal {x['name']} in {x['worktree']}"
                  + (f", ending {x['running']}" if x["running"] else "") for x in r["terminals"]]
        lines += [f"  leave the terminal {x['name']}, which another open task uses"
                  for x in r["terminals_kept"]]
        lines += [f"  fail on {n}: {why}" for n, why in r["refused"]]
        lines += [f"  withdraw {q['asker']}'s question {q['id']}: {q['body']}"
                  for q in r["questions"]]
        lines += [f"  remove {w['worktree']}, keeping its branch {w['branch']}"
                  for w in r["removed"]]
        lines += [f"  leave {w['worktree']} with {w['uncommitted']} uncommitted change(s) "
                  f"and {w['unpushed']} unpushed commit(s)" for w in r["work"]]
        lines += [f"  leave this pull request open: {p['title'] or p['url']}"
                  for p in r["prs"]]
        lines.append(f"Nothing has changed. To close it: sb task close {r['task']} --yes")
        _emit(args, "\n".join(lines), r)
    return 0


def _pull(b: Broker, db, me: str, url: str) -> dict:
    """One pull request, from GitHub and from the store, with other trees' agents left out."""
    got, error = pulls.github(url, Path.cwd(), pulls.saved_comment(db, url))
    past = stages.History(db)
    known = pulls.known(db, got["url"] if got else url, past, b.repo)
    missing = bool(error) and tasks.NOT_THERE in error
    if known["ours"]:
        hidden = tasks.outside(past.agents.get(known["task"]["id"], []), b.tree_of(me))
        known["timeline"] = [x for x in known["timeline"] if x["agent"] not in hidden]
        known["questions"] = [q for q in known["questions"] if q["asker"] not in hidden]
        known["choices"] = [n for n in known["choices"] if n not in hidden]
        if me == HUMAN and got and got["state"] == "open":
            known["closing"] = merging.closing(b, known["url"], got["head"])
    return {**known, "github": got, "error": error, "missing": missing}


def _pull_text(r: dict) -> str:
    g, task = r["github"], r["task"]
    lines = [f"{(g or r).get('title') or r['url']}  {r['url']}"]
    if task:
        lines.append(f"  task {tasks.label(task)}" + (f", {r['stage']}" if r.get("stage") else "")
                     + ("" if r["ours"] else ", linked for reference"))
    if not g:
        why = "GitHub has no pull request there that you can see" if r["missing"] \
            else f"GitHub did not answer: {r['error']}"
        return "\n".join([*lines, f"  {why}"])
    lines.append(f"  {'draft' if g['draft'] else g['state']}, newest commit {g['head']}, "
                 f"{g['files']} file(s), +{g['added']} -{g['removed']}, "
                 + {"MERGEABLE": "no conflicts", "CONFLICTING": f"conflicts with {g['base']}"}
                 .get(g["mergeable"], "conflicts not worked out yet"))
    lines += [f"  check {c['name']}: {c['result']}" for c in g["checks"]]
    if r.get("stage") == "Merge ready":
        late = sum(at > (r["stage_at"] or 0) for at in g["commits"])
        lines += [f"  {late} commit(s) added since it was marked Merge ready"] if late else []
    if r.get("merging"):
        lines.append(f"  sb is merging commit {r['merging']['head']}")
    elif r.get("approval"):
        a = r["approval"]
        lines.append(f"  approved for commit {a['head']}, sent to {a['to']}"
                     + ("" if a["read"] else ", not read yet"))
    lines += [f"  question {q['id']} from {q['asker']}: {q['body']}"
              for q in r.get("questions", ())]
    if g["comment"]:
        lines += ["", g["comment"]["text"]]
    elif g["comment_error"]:
        lines.append(f"  {g['comment_error']}")
    return "\n".join(lines)


def _notes(b: Broker) -> str:
    return "".join(f"\n{note}" for note in b.landing.notes)


def _stage_text(b: Broker) -> str:
    """What the command's `--stage` did, under the command's own answer."""
    return (f"\nstage: {stages.said(b.landing)}" if b.landing.stage else "") + _notes(b)


def _task_line(t: dict) -> str:
    state = "finished" if t["finished"] else t["activity"]
    if t["stage"]:
        state = f"{stages.say(t['stage'])}, {state}"
    total = len(t["agents"]) + t["agents_elsewhere"]
    prs = [f"PR {p['number']} {p['state']}" for p in t["prs"]]
    return f"{tasks.label(t)}  {state}" + (", not checked" if t["unchecked"] else "") \
        + f"  {total} agent(s)" + (f"  {', '.join(prs)}" if prs else "")


# How many timeline entries `sb task show` prints without --full.
ENTRIES_SHOWN = 10


def _entry_text(x: dict) -> str:
    when = time.strftime("%d %b %H:%M", time.localtime(x["at"]))
    said = ("Asked you: " if x["kind"] == "question" else "") + (x["text"] or "Stage changed")
    out = f"    {when}  " + (f"[{x['stage']}] " if x["stage"] else "") \
        + (f"{x['agent']}: " if x["named"] else "") + said \
        + (f"  ({x['pr']['title'] or x['pr']['url']})" if x["pr"] else "")
    out += f"\n      You answered: {x['answer']}" if x["answer"] else ""
    return out + "".join(f"\n      {line}" for line in (x["more"] or "").splitlines())


def _task_text(t: dict, *, full: bool = False) -> str:
    lines = [_task_line(t)]
    lines += [f"  agent {m['name']} ({'closed' if m['closed'] else m['state']})"
              for m in t["agents"]]
    if t["agents_elsewhere"]:
        lines.append(f"  {t['agents_elsewhere']} agent(s) not under you")
    lines += [f"  pull request {p['state']}: " + (f"[{p['stage']}] " if p.get("stage") else "")
              + f"{p['title'] or ''} {p['url']}"
              + (" (stage assumed)" if p.get("stage_assumed") else "")
              + (" (no summary yet)" if p["no_summary"] else "") for p in t["prs"]]
    lines += [f"  issue: {x['title'] or ''} {x['target']}" for x in t["issues"]]
    lines += [f"  file: {x['target']}" for x in t["files"]]
    lines += [f"  question {q['id']} from {q['asker']} to {q['target']}: {q['body']}"
              for q in t["questions"]]
    own = [x for x in t["timeline"] if not x["helper"]]
    helpers = [x for x in t["timeline"] if x["helper"]]
    if own:
        shown = own if full else own[:ENTRIES_SHOWN]
        lines.append("  timeline, newest first:")
        lines += [_entry_text(x) for x in shown]
        left = len(own) - len(shown)
        if helpers and full:
            lines.append("  reports by helpers:")
            lines += [_entry_text(x) for x in helpers]
        elif helpers or left:
            rest = [f"{n} {what}" for n, what in (
                (left, "earlier"), (len(helpers), "by helpers")) if n]
            lines.append(f"    and {', '.join(rest)}: add --full")
    return "\n".join(lines)


def _context_text(data: dict) -> str:
    """Render context vertically so it remains skimmable in a narrow pane."""
    def shown(value) -> str:
        return str(value) if value not in (None, "") else "none"

    mine = data.get("in_task")
    lines = [
        f"Agent: {shown(data.get('agent'))}",
        f"Role: {shown(data.get('role'))}",
        f"In task: {tasks.label(mine) if mine else 'none'}",
        f"Stage: {stages.say(data['stage']) if data.get('stage') else 'none'}",
        f"Task: {shown(data.get('task'))}",
        f"Assignment: {shown(data.get('assignment'))}",
        f"Parent: {shown(data.get('parent'))}",
        f"Workspace: {shown(data.get('workspace'))}",
        f"Pending questions: {data.get('pending_questions', 0)}",
        f"Pending messages: {data.get('pending_messages', 0)}",
        f"Status: {shown(data.get('status'))}",
        f"Mode: {shown(data.get('mode'))}",
    ]
    if "children" in data:
        lines.extend([
            f"Children: {', '.join(data['children']) if data['children'] else 'none'}",
            f"Branch: {shown(data.get('branch'))}",
            f"Cwd: {shown(data.get('cwd'))}",
            f"Pane: {shown(data.get('pane_id'))}",
            f"Session: {shown(data.get('session_id'))}",
            f"Turn: {shown(data.get('turn'))}",
            f"Tier: {shown(data.get('tier'))}",
        ])
    return "\n".join(lines)


# Commands the usage log deliberately skips. `board` is the interactive TUI: it is
# human-only, its `wall_ms` would be the whole session's dwell time rather than a command's
# cost, and its screen output goes straight to the fd (`board.py` uses `os.write`), bypassing
# the counter — so a `board` row would pair a huge latency with ~zero counted output and skew
# the fleet-wide max/p95 this report exists to make legible. Nothing is lost: efficiency
# analysis is about command cost, not how long a person left a dashboard open.
_USAGE_SKIP = {"board", "web", "merges"}
# An env marker an internal sb-subprocess sets to keep its own call out of the usage log.
# The board's per-agent `sb inspect` poll (board.py `_inspect`) sets it: that poll was
# ~99.7% of every `inspect` row and buried the real agent/human signal the log exists for.
# Agents never set it, so their own `sb inspect` calls are still recorded.
_USAGE_SKIP_ENV = "SB_BOARD_POLL"

_LOOKS = {"status", "context", "whoami", "questions", "configure", "models", "roles",
          "capabilities", "instructions", "inspect", "log", "usage"}


def _usage_command(argv: list[str]) -> Optional[str]:
    """Best available command name before argparse has produced a namespace."""
    return next((word for word in argv if not word.startswith("-")), None)


def _usage_model(capture: dict[str, Any], b: Broker, row) -> None:
    """Record the config this call actually ran on: the tier, and what it resolves to.

    The tier in effect is the one a spawn PINNED, else the role's own — `agents.tier` is
    NULL for everyone nobody pinned, which is most of the fleet, and the role's answer is
    the true one there. Same rule as `_footer`'s, for the same reason.

    `stored_spec` rather than `spec`: this is a tier already recorded against a live agent,
    and it passed the role gate on the way in. Re-gating here would mean a settings switch
    flipped off since the spawn turns every later call by that agent into an unrecorded
    one, which is the opposite of what a log is for.

    Best effort by position, not by a `try` of its own: it runs after `role` is set inside
    the enrichment block's existing boundary, so a repo whose tier table will not load
    loses the model and keeps everything else.
    """
    if row is None:
        return
    role = roles_mod.get_or_fallback(b.roles, row["role"], b.repo)
    spec = role.stored_spec(store._value(row, "tier"))
    capture["tier"] = spec.tier
    # None where a tier names no model and defers to the provider CLI's own default. It
    # stays None rather than becoming a guess: `sb usage` groups that as "unknown", which
    # is exactly what is known about it.
    capture["model"] = spec.model


def _usage_args(capture: dict[str, Any], args) -> None:
    """Copy the invocation vocabulary used to GROUP rows in a report.

    Not the privacy bound it once was: the full argument vector, bodies included, is
    captured separately in `main()`. These fields stay narrow for a different reason —
    `usage.command_key` builds a grouping key out of them, and a key made from body text
    would give every distinct message its own row in the report.
    """
    capture["command"] = getattr(args, "cmd", capture.get("command"))
    if capture["command"] != "plugin":
        return
    plugin = getattr(args, "plugin", None)
    command = getattr(args, "command", None)
    # `plugin_command` is taken ONLY from the RESOLVED subcommand (`command.name`), never
    # from raw `rest` — `rest` is the argparse REMAINDER, so `rest[0]` on a call that fails
    # validation is whatever body text the caller typed after the plugin name, and that
    # text is a grouping key nobody wants. The `argv` field keeps it verbatim instead. A
    # call that never resolves a subcommand simply groups under the plugin alone.
    capture["plugin"] = getattr(plugin, "name", None) or getattr(args, "name", None)
    capture["plugin_command"] = getattr(command, "name", None)


def _only_looks(args) -> bool:
    """Whether a side chat may run this: it shows something and changes nothing."""
    return {"task": lambda: args.tcmd == "show",
            "workspace": lambda: args.wcmd == "list",
            "presets": lambda: not args.apply,
            "plugin": lambda: args.name in (None, "list"),
            "doctor": lambda: not args.reset_store,
            }.get(args.cmd, lambda: args.cmd in _LOOKS)()


def main(argv: Optional[list[str]] = None) -> int:
    """Run one command and append its measurements without changing its behaviour."""
    actual_argv = list(argv) if argv is not None else sys.argv[1:]
    capture: dict[str, Any] = {
        "command": _usage_command(actual_argv),
        # The whole vector, taken before anything parses it, so a row exists for calls
        # argparse or `_validate` rejects too — see `usage.build_record` for why in full.
        "argv": actual_argv,
        "plugin": None,
        "plugin_command": None,
        "repo": None,
        "worktree": None,
        "repo_path": None,
        "caller": None,
        "caller_kind": "unknown",
        "role": None,
        "tier": None,
        "model": None,
    }
    original_stdout = sys.stdout
    counted = usage_mod.CountingStdout(original_stdout)
    started = time.monotonic()
    code = 1
    sys.stdout = counted
    try:
        code = _main(argv, capture)
        return code
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else 1
        raise
    finally:
        sys.stdout = original_stdout
        # This is deliberately one broad best-effort boundary: even constructing the
        # record can touch config or paths, and observability may never change sb's result.
        # Never `return`/`break` here: a finally that returns would swallow the SystemExit
        # this block re-raises. Guard with a plain condition instead.
        try:
            if capture["command"] not in _USAGE_SKIP and not os.environ.get(_USAGE_SKIP_ENV):
                # Validation and parser failures happen before the store is opened. They
                # still get repo identity when git can resolve it; outside a repo, null.
                if capture["repo"] is None:
                    worktree = store.worktree_root()
                    capture.update(
                        repo=str(store.repo_root(worktree)), worktree=str(worktree),
                        repo_path=worktree,
                    )
                record = usage_mod.build_record(
                    timestamp=store.now(), repo=capture["repo"],
                    worktree=capture["worktree"], caller=capture["caller"],
                    caller_kind=capture["caller_kind"], role=capture["role"],
                    tier=capture["tier"], model=capture["model"],
                    command=capture["command"], plugin=capture["plugin"],
                    plugin_command=capture["plugin_command"],
                    argv=capture["argv"], code=code,
                    wall_ms=(time.monotonic() - started) * 1000,
                    stdout_bytes=counted.bytes, stdout_chars=counted.chars,
                )
                usage_mod.record_best_effort(record, repo=capture["repo_path"])
        except Exception:                       # noqa: BLE001 — logging is never fatal
            pass


def _main(argv: Optional[list[str]], capture: dict[str, Any]) -> int:
    args = build_parser().parse_args(argv)
    _usage_args(capture, args)

    if os.environ.get(store.SIDE_CHAT_ENV) and not _only_looks(args):
        print("sb: a side chat can only look with sb. Nothing was done. "
              "Say it in this chat instead.", file=sys.stderr)
        return 2

    try:
        _validate(args)
        _usage_args(capture, args)
    except validate.Invalid as e:
        # 2, like argparse's own usage errors: nothing ran, and nothing is wrong with the
        # system — only with what was typed.
        print(f"sb: {e}", file=sys.stderr)
        return 2
    except plugins_mod.PluginError as e:
        # A plugin that will not import. 1, not 2: what was typed was fine.
        return _plugin_failed(e)

    # Before the store, because a retired verb has no work to do and should say so wherever
    # it is typed — including outside a repo, where connect() would answer with something
    # else entirely. Exit 2, like a usage error: nothing ran, and nothing is wrong with the
    # system, only with what was typed.
    if args.cmd == "plugins":
        print("sb: `sb plugins` has been split. Prompt fragments are now `sb presets`;\n"
              "    code plugins are `sb plugin list`.", file=sys.stderr)
        return 2

    if args.cmd == "who-holds":
        print("sb: `sb who-holds` was removed, and nothing replaces it.", file=sys.stderr)
        return 2

    if args.cmd == "start":
        print("sb: `sb start` is now `sb new`. Say what you want done and it starts or continues "
              "the work:\n      sb new \"<what you want>\"\n"
              "    Nothing was started. Dispatchers that are already open keep working.",
              file=sys.stderr)
        return 2

    # Before the store: it serves every repo, so it must not open or migrate the one it is
    # started in. `whoami` needs a store, so only the environment half of `_agent_caller`
    # can run here.
    if args.cmd == "web":
        if any(os.environ.get(v) for v in _AGENT_SESSION_ENV):
            print("sb: `sb web` is the human's page; agents use `sb` verbs.",
                  file=sys.stderr)
            return 2
        from . import web
        return web.run(port=args.port, extra_repos=args.repo)

    # Writable, deliberately, even for `sb status` and `sb log`. This is the short-lived
    # process running current code that `store._connect_readonly` says the migration
    # belongs to — make this readonly and nothing reconciles the schema at all. It is also
    # not read-only in fact: `flush_pending` below writes, `whoami` revives, and `collect`
    # reaps. Making the read verbs genuinely read-only is a bigger change than a flag —
    # see `.switchboard/design/status-truth.md` §6(c).
    try:
        db = store.connect()
    except Exception as e:                       # not in a repo, or an unreadable store
        print(f"sb: {e}", file=sys.stderr)
        return 2

    deficit = store.schema_deficit(db)
    if deficit and args.cmd in _NEEDS_FRESH_SCHEMA:
        print(_degraded(deficit, args.cmd), file=sys.stderr)
        return 1

    h = Herdr(on_event=lambda **kw: store.log_event(db, **kw))
    # THIS worktree, not the main checkout. repo_root() is the shared .git,
    # which is deliberately identical from every worktree.
    repo = store.worktree_root()
    b = Broker(db, h, repo=repo)

    # Caller/repo enrichment is part of telemetry, not command execution.  Keep it behind
    # its own best-effort boundary so a missing old-schema column cannot break `sb done`.
    try:
        repo_identity = store.repo_root(repo)
        me = b.whoami()
        capture.update(
            repo=str(repo_identity), worktree=str(repo), repo_path=repo,
            caller=None if me == HUMAN else me,
            caller_kind="human" if me == HUMAN else "agent",
        )
        if me != HUMAN:
            row = store.get_agent(db, me)
            capture["role"] = row["role"] if row is not None else None
            _usage_model(capture, b, row)
    except Exception:                           # noqa: BLE001 — logging is never fatal
        pass

    # Every `sb` invocation is also a tick of the doorbell. A message to an agent that was
    # mid-turn is held back rather than injected into its turn (see Broker._ring), and
    # something has to ring it once it is free. That was ONLY the next command anyone
    # happened to run, which left a parent whose last child reported mid-turn waiting for
    # traffic that may never come; `sb flush` is the same tick with nothing after it, and
    # the collector's loop runs it on a timer so the fleet no longer depends on a person.
    # Never fatal: a doorbell that cannot ring must not take down `sb status`.
    rung: list[str] = []
    try:
        rung = b.flush_pending()
    except Exception as e:                       # noqa: BLE001 — best effort, always
        store.log_event(db, kind="flush_failed", error=str(e))

    if args.cmd == "flush":
        _emit(args, f"rang {', '.join(rung)}" if rung else "rang nobody", {"rung": rung})
        return 0

    if args.cmd == "merges":
        merging.watch(b)
        return 0

    if args.cmd == "reconcile":
        # Never fatal, for `flush`'s reason turned around: this one runs unattended on the
        # collector's timer, so a failure has nobody to read it and must not be a traceback
        # in a spawned process — it is a line in the log the next `sb log` shows.
        #
        # **`reap=True`, and this is the only unattended path that reaps.** `collect`'s
        # writes end a dead agent's turn and ping its parent (`status._record_gone`), and
        # otherwise `sb status` is the only caller that passes `reap=True` — so how soon a
        # parent learned its child had died would depend on somebody happening to look at
        # the board. With the failure arriving as mail, that latency is the difference
        # between a notification and archaeology.
        #
        # Here rather than in `flush`, which is the other unattended path and the tempting
        # one: `flush_pending` runs at the top of EVERY `sb` command and is free when the
        # mailbox is quiet — it asks herdr nothing at all unless something is pending — so
        # putting a `collect` in it would buy an `agent list` subprocess for every `sb log`,
        # `sb tell` and `sb inbox` in the fleet. This verb already runs on the collector's
        # timer, and is short-lived and running current code, which is the condition
        # `collect` documents for reaping at all.
        try:
            snap = status_mod.collect(db, h, reap=True, repo=repo)
        except Exception as e:                   # noqa: BLE001 — best effort, always
            store.log_event(db, kind="reconcile_failed", error=str(e))
            print(f"sb: reconcile: {e}", file=sys.stderr)
            return 1
        # The names this pass READ as gone, not the names it wrote: the first reading of
        # an absence is still inside `GONE_CONFIRM_GRACE` and records nothing, and the
        # second one a minute later is what confirms it (`status._confirmed_gone`).
        gone = sorted(a.name for a in snap.agents if a.gone)
        woken = b.wake_expired_waits(a.name for a in snap.agents if a.wait_expired)
        merging.wake(db, repo, look=True)
        later.tick(b)
        human = []
        if gone:
            human.append(f"gone: {', '.join(gone)}")
        if woken:
            human.append(f"expired waits: {', '.join(woken)}")
        _emit(args, "; ".join(human) if human else "nothing to reconcile",
              {"gone": gone, "expired_waits": woken})
        return 0

    try:
        code = _dispatch(args, b, db, h)
    except HerdrError as e:
        print(f"sb: herdr [{e.code}] {e.message}", file=sys.stderr)
        code = 1
    except sqlite3.OperationalError as e:
        # On a degraded store this is a command that turned out to need the new schema
        # after all — `_NEEDS_FRESH_SCHEMA` is a judgement, and this is what a wrong
        # judgement looks like from the caller's side. Say which, rather than leaking
        # "no such column: agents.branch" to an agent that cannot act on it.
        print(_degraded(deficit, args.cmd) if deficit else f"sb: store: {e}",
              file=sys.stderr)
        code = 1
    except plugins_mod.PluginError as e:
        # Already logged, by the dispatch that raised it — one event per handler
        # invocation, not two for the ones that failed.
        code = _plugin_failed(e)
    except (ValueError, KeyError) as e:
        print(f"sb: {_reason(e)}", file=sys.stderr)
        code = 1

    # AFTER the command, and on the refusals too. State is most worth reading exactly when
    # a command did not do what its caller expected — an agent refused `--worktree new`
    # wants to see that it does not hold `fork` — and reading it afterwards is what makes
    # it true: a spawn that just moved this agent's child into a new workspace, or a grant
    # that just widened somebody, is already reflected.
    _state_output(args, b, db, _guidance_key(args), code=code)
    return code


def _plugin_failed(e: plugins_mod.PluginError) -> int:
    """One line naming the plugin, never a traceback. Exit 1, like every other failure.

    No exit code is reserved for this, and that is a decision rather than an omission: sb
    has no reserved codes at all, and minting one here would add a second machine-readable
    channel beside the one `--json` already is, where a failed handler is `ok: false` with
    a reason. A plugin that wants a code of its own sets `Result.code`.
    """
    print(e.tb if e.tb and os.environ.get("SB_DEBUG") else f"sb: {e}", file=sys.stderr)
    return 1


def _reason(e: Exception) -> str:
    """The message, without the quotes `str(KeyError)` adds.

    `KeyError("no such agent: w1")` stringifies as `"'no such agent: w1'"`, so half the
    errors this CLI prints came out quoted and half did not — for no reason a reader could
    see, since both are the same kind of "you named something that is not there". Same
    error shape for the same class of mistake.
    """
    return str(e.args[0]) if isinstance(e, KeyError) and e.args else str(e)


def _needs_reply(m) -> bool:
    """Whether this message's sender said it is waiting for a reply.

    Tolerant of the column being absent, which is a real state and not a hypothetical: a
    store kept on the old shape because a live fleet was running (`store.schema_deficit`)
    hands back rows without it, and a `sb inbox` that raised there would take an agent's
    whole mailbox down over a flag. No column means no such message was ever sent.
    """
    try:
        return bool(m["needs_reply"])
    except (IndexError, KeyError):
        return False


def _no_reply(m) -> bool:
    """Whether this message asks the recipient not to answer by default.

    Older stores do not have the additive column, so they keep their pre-v2 meaning and
    render without the courtesy line until the schema migrates.
    """
    try:
        return bool(m["no_reply"])
    except (IndexError, KeyError):
        return False


def _new(args, b: Broker, me: str) -> int:
    who = _agent_caller(me)
    asker = me if me != HUMAN else "an agent"
    retry = args.go_on and who and newtask.started_by(b.db, args.request) == asker
    if who and not args.asked and not retry:
        print(f"sb: nothing was started; {who}, and an agent starts a task only when a person "
              f"tells it to.\n"
              f"    If they did, pass the words they used:\n"
              f"      sb new \"<the job>\" --title \"<title>\" --asked \"<their exact words>\"\n"
              f"    If they did not, suggest the task with `sb ask human`.\n"
              f"    For help with your own task:\n"
              f"      sb delegate \"<task>\" --role worker --name \"<topic>\" "
              f"--about \"<the job>\"", file=sys.stderr)
        return 1
    if (args.asked or args.title) and not who:
        raise ValueError("--asked and --title are for an agent. Type what you want instead")
    if args.asked and (args.request or args.worker or args.to):
        raise ValueError("--asked starts a new task, so it goes with the job and nothing else")
    text = args.text
    if args.file is not None:
        try:
            text = Path(args.file).read_bytes().decode()
        except (OSError, UnicodeDecodeError) as e:
            raise ValueError(f"--file {args.file}: {e}") from None
    if text and text.strip():
        validate.text(text, "the text")
    elif args.asked:
        raise ValueError("say what the job is: sb new \"<the job>\" --asked \"<their words>\"")
    request = newtask.Request(b, args.request or newtask.new_id())
    if args.undo is not None:
        request.undo(args.undo - 1)
    elif args.go_on or args.worker or args.to:
        request.go_on(worker=args.worker, to=args.to)
    elif args.request and text is None:
        if request.readout() is None:
            raise ValueError(f"no such request: {args.request}")
    else:
        request.start(text or "", before=args.before, hint=args.hint, origin=args.origin,
                      only=args.only, answered=args.answered, by=args.asked and asker,
                      said=args.asked, title=args.title)
    x = request.readout()
    if x is None:
        raise ValueError("nothing was started: the request came too late")
    _emit(args, newtask.say(x, person=who is None), x)
    return 1 if x["state"] == "failed" or any(
        j["state"] in ("failed", "unfinished", "undelivered") for j in x["jobs"]) else 0


def _later(args, b: Broker, me: str) -> int:
    if args.ask:
        said = later.ask(b, args.ask, args.words)
        _emit(args, said, {"answer": said})
        return 0
    if me == HUMAN:
        if who := _agent_caller(me):
            raise ValueError(f"{who} that sb does not know here, so nothing was saved")
        if args.suggest:
            raise ValueError("--suggest is for an agent. Type what you want to save")
        r = later.save_typed(b, args.words)
        _emit(args, "Saved for later.", {"id": r["id"]})
        return 0
    r = later.save_words(b, me, args.words, suggest=args.suggest)
    if r is None:
        raise ValueError("you already have a suggestion waiting in Later, and only one can be open")
    _emit(args, "Passed on. Andrew sees it in Later if it is worth it. Carry on with your work."
          if args.suggest else
          "Saved. A copy of you writes the note from this conversation, and it will be in Later. "
          "Tell him so in a few words, and carry on with your work.", {"id": r["id"]})
    return 0


def _later_note(do: str, nid: Optional[str], body: dict, b: Broker) -> dict:
    if do == "run":
        later.run(b, nid)
        return {}
    if do == "quote":
        return {"id": later.save_quote(b, body["agent"], body["at"], body["quote"], body["why"],
                                       body["on"], entry=body["entry"], session=body["session"],
                                       side=body["side"])["id"]}
    if do == "typed":
        return {"id": later.save_typed(b, body["text"], body["task"])["id"]}
    if do in ("start", "talk"):
        return later.start(b, nid, talk=do == "talk")
    told = {"edit": ("title", "parts", "answers", "text"), "change": ("say",), "issue": ("text",)}.get(do, ())
    return getattr(later, do)(b, nid, *(body[k] for k in told))


def _dispatch(args, b: Broker, db, h: Herdr) -> int:
    cmd = args.cmd

    if cmd == "usage":
        directory = usage_mod.usage_dir(b.repo)
        retention = int(config.setting("limits.usage_retention_days", repo=b.repo))
        if directory.is_dir():
            usage_mod.prune(directory, retention_days=retention)
        rows = usage_mod.read_records(
            directory=directory, days=args.days, repo=args.repo, command=args.usage_cmd,
        )
        report = usage_mod.aggregate(rows, days=args.days)
        _emit(args, usage_mod.format_report(report), report)
        return 0

    if cmd == "doctor":
        if args.reset_store:
            try:
                store.reset(db, force=args.force)
            except store.LiveAgentsError as e:
                print(f"sb: {e}", file=sys.stderr)
                return 1
            _emit(args, f"store reset: {store.db_path()}", {"reset": True})
            return 0
        # The store's condition is reported here whatever herdr says. A degraded store is
        # invisible by design — every verb an agent uses keeps working — so `doctor` is
        # the one place it has to be legible, or nobody learns the rebuild is pending.
        deficit = store.schema_deficit(db)
        schema = "".join(f"\n       PENDING REBUILD — {d}" for d in deficit)
        if schema:
            schema += ("\n       (a fleet is live; it rebuilds when the last one finishes)")
        # Level 3: `doctor` imports every plugin, which is exactly what it is for. Wrapped
        # per plugin by `load_all`, so the one that will not import is a row here rather
        # than a traceback instead of the report.
        pl = _doctor_plugins(b.repo)
        # Whether the panel every pane is drawing is actually fresh. The counters ride in
        # the snapshot file the collector writes anyway, so this costs no store write —
        # see `panel.doctor_line`, and split-tab.md §2.5 for why it is not an `on_event`.
        panel_line = "\n" + panel_mod.doctor_line()
        try:
            h.check()
            _emit(args, f"herdr {h.version()} ok\nstore  {store.db_path()}{schema}"
                        f"{panel_line}{pl.text}",
                  {"ok": not deficit and not pl.problems, "schema_deficit": deficit,
                   "panel": panel_mod.doctor_dict(), **pl.data})
        except HerdrError as e:
            _emit(args, f"PROBLEM [{e.code}]\n  {e.message}{schema}{pl.text}",
                  {"ok": False, "code": e.code, "schema_deficit": deficit, **pl.data})
            return 1
        # Non-zero for a pending rebuild, so the exit code and the `ok` field cannot
        # disagree. Nothing is broken — but `doctor` is the verb whose whole job is to
        # say so out loud, and a script checking it should see the difference.
        #
        # Plugin PROBLEMS join it; plugin NOTICES do not. An orphaned state directory is
        # permanent by design — nothing ever deletes it and the human may well be keeping
        # it — so letting one hold `sb doctor` at non-zero forever would train everybody to
        # stop reading the exit code, which is the only thing it is for.
        return 1 if (deficit or pl.problems) else 0

    if cmd == "init":
        p = b.init()
        _emit(args, f"switchboard initialised for {p}\n"
                    f"(no CLAUDE.md written — the protocol travels as a system prompt)",
              {"repo": str(p)})
        return 0

    me = b.whoami()

    if cmd == "board":
        # The one verb in `sb` that an agent may not run. Gated on identity rather
        # than on hiding it: hiding stops it being *learned*, this stops it being
        # *used*, and only the second one holds if a agent guesses the name.
        #
        # Fails closed. `whoami()` resolves an agent by session id or pane id, both
        # injected into every pane we spawn, so anything with an agent row is
        # refused; only a caller with no row at all reads as the human.
        if me != broker_mod.HUMAN:
            print(f"sb: board is a human-only view; you are '{me}'.\n"
                  f"    Use `sb status` for the same tree as text.", file=sys.stderr)
            return 1
        from . import board as board_mod
        return board_mod.main()

    if cmd == "new":
        return _new(args, b, me)

    if cmd == "delegate":
        # `--with` goes down as NAMES. Resolution and layering live in the broker's
        # `_resolve_bindings`, because this branch is not the only way a spawn happens:
        # `sb workspace new` and `sb start` reach `delegate` directly, and while the
        # layering lived here their leads got nothing bound at all.
        # `--worktree <name>` says WHERE, and only where: the broker resolves the name to the
        # placement keywords `delegate` already takes, so a join spawns through exactly
        # the same call an inheriting child does. Without it, `delegate` inherits the
        # caller's workspace or forks, as it always has.
        join = b.join_workspace(args.workspace) if args.workspace \
            else b.join_pr(args.branch) if args.branch else {}
        name = b.delegate(args.task, role=args.role, as_prompt=args.as_prompt,
                          topic=args.name, isolation=args.isolation, onto=args.onto,
                          model=args.model, with_=args.with_, me=me, handoff=args.handoff,
                          about=args.about, join_task=args.join_task,
                          stage=args.stage, needs_stage=True,
                          emit_guidance=not getattr(args, "json", False), **join)
        where = f" (joined workspace '{join['workspace']}')" if join else ""
        # A spawn can end in three places, not two: confirmed, confirmed-nowhere-but-the
        # agent is plainly running (this note), or raised. The middle one is a name plus a
        # caveat and it must arrive WITH the name — a caller that reads "delegated to w3"
        # and nothing else has been told the delivery was proved, and the note is the
        # difference between that and "something is running; go and look".
        #
        # Exit 0, and deliberately: an agent is up, it has been sent the task three times,
        # and the actions this would otherwise provoke — respawn, force-close — are the
        # expensive ones. See `Broker._took_a_turn`.
        note = b.delivery_note
        receipt = {"name": name, "workspace": join.get("workspace"),
                   "unconfirmed": note}
        human = f"delegated to {name}{where}" + (f" — {note}" if note else "") \
            + _stage_text(b)
        if getattr(args, "full", False):
            row = store.get_agent(db, name)
            if row is not None:
                agent = {key: store._value(row, key) for key in (
                    "name", "role", "task", "state", "parent", "workspace", "branch",
                    "cwd", "pane_id", "session_id", "tier")}
                receipt["agent"] = agent
                human += (f"\n  role      {agent['role']}\n"
                          f"  task      {agent['task'] or '(none)'}\n"
                          f"  workspace {agent['workspace'] or '(none)'}\n"
                          f"  branch    {agent['branch'] or '(none)'}\n"
                          f"  state     {agent['state']}")
        _emit(args, human, receipt)
        return 0

    if cmd == "task":
        return _task(args, b, db, h, me)

    if cmd == "pr":
        if me != HUMAN:
            r = pulls.merge(b, args.url, head=args.head, me=me, last=args.last)
        elif (who := _agent_caller(me)) is not None:
            raise ValueError(f"{who}, so nothing was started")
        else:
            r = pulls.approve(b, args.url, head=args.head, close=args.last)
        _emit(args, f"sb is merging commit {pulls.short(r['head'])} of {r['url']} once its "
                    f"checks pass", r)
        return 0

    if cmd == "grant":
        r = b.grant(args.agent, args.cap, delegable=args.delegable,
                    reason=args.reason, me=me)
        # The two halves are said apart, because they are two different facts about the
        # recipient and confusing them is the whole reason `--delegable` exists: one says
        # what that agent may now DO, the other says what it may GRANT ON to another agent
        # while it still may not do it itself.
        what = (f"may grant {r['cap']} on to another agent (it still does not hold "
                f"{r['cap']} itself)" if r["delegable"] else f"holds {r['cap']}")
        _emit(args, f"{r['agent']} {what} — for the rest of its life; there is no revoke",
              r)
        return 0

    if cmd == "merge":
        r = b.merge(args.child, me=me)
        if r["status"] == "conflict":
            # Exit 0 and a description, not a failure: the merge is UNDERWAY, an agent is
            # resolving it, and the caller's next move is to wait for that agent rather
            # than to retry the command. A non-zero exit here reads as "nothing happened".
            text = (f"{r['child']} ({r['branch']}) conflicts with {r['into']} in "
                    f"{', '.join(r['conflicts'])} — {r['integrator']} is resolving that "
                    f"merge in your checkout. It is left in progress until they finish; "
                    f"merge your next child against the result once they report.")
        elif r["status"] == "up-to-date":
            text = (f"{r['child']} ({r['branch']}) was already in {r['into']} — nothing "
                    f"to fold in.")
        else:
            text = (f"merged {r['child']} ({r['branch']}) into {r['into']} — your branch "
                    f"only: nothing pushed, no pull request opened.")
        _emit(args, text, r)
        return 0

    if cmd == "configure":
        prefix = args.prefix[0] if args.prefix else ""
        data = _config_layers(b.repo, prefix)
        _emit(args, _layers_text(data, b.repo, prefix), data)
        return 0

    if cmd == "tell":
        ids = b.tell(args.who, args.message, me=me,
                     needs_reply=args.needs_reply, no_reply=getattr(args, "no_reply", False),
                     mode=args.mode, handoff=getattr(args, "handoff", False))
        # Whether the doorbell actually rang. `tell` used to report plain success even
        # when the ring failed outright, so the sender proceeded believing the handoff had
        # happened — liveness loss, which in an async system is worse than an error.
        #
        # Still exit 0, and deliberately: the message is durable, and the next `sb`
        # command anyone runs re-rings it (see Broker.flush_pending). Being mid-turn is
        # the ordinary reason, not a failure. The report says who has not been told YET.
        mine = [m for m in (store.get_message(db, i) for i in ids) if m is not None]
        undelivered = sorted({m["to_agent"] for m in mine if m["delivered_at"] is None})
        # "will be rung when free" is a promise, and for one of these it is a false one:
        # herdr can lose a live agent's name binding, and then no `sb` command anybody
        # runs will ever ring it again. Saying so is the whole recovery path — a person
        # goes and types in that pane.
        #
        # Asked of every target and not only of the ones still un-announced, because an
        # agent that has finished no longer leaves its mail un-announced: it is stamped on
        # the spot precisely so nothing retries it (`_clear_unreadable_mail`). Reading the
        # note off the undelivered set alone would have printed nothing at all — plain
        # "sent to w2", the same words a delivery gets.
        lost = [n for n in sorted({m["to_agent"] for m in mine}) if b.unreachable(n)]
        waiting = [n for n in undelivered if n not in lost]

        def _has_pane(n: str) -> bool:
            a = store.get_agent(db, n)
            return bool(a and a["pane_id"])

        # The two unreachable populations differ only in what a person can do about it, and
        # that is the whole content of the note: a pane that is still open can be typed in.
        closed = [n for n in lost if not _has_pane(n)]
        lost = [n for n in lost if n not in closed]
        notes = []
        if waiting:
            # NORMAL queues at the next turn boundary, so an undelivered target is
            # unavailable rather than merely mid-turn.
            notes.append(f"{', '.join(waiting)} not reachable right now — "
                         "will be rung when free")
        if lost:
            notes.append(f"{', '.join(lost)} UNREACHABLE — herdr no longer answers to its "
                         f"name and the doorbell will not ring again; the message is "
                         f"stored and still in its inbox, but somebody has to go to its "
                         f"pane")
        if closed:
            notes.append(f"{', '.join(closed)} has finished and its pane is closed — the "
                         f"message is stored (`sb inspect {closed[0]}`) but nobody will "
                         f"read it")
        note = f" ({'; '.join(notes)})" if notes else ""
        _emit(args, f"sent to {', '.join(args.who)}{note}",
              {"ids": ids, "undelivered": waiting, "unreachable": lost + closed,
               "closed": closed})
        return 0

    if cmd == "inbox":
        if me == HUMAN:
            # A person has no mailbox — an agent that needs you asks a Question instead,
            # and that question waits on the board until somebody answers it. Saying so
            # beats printing "(no new messages)", which reads as "nothing needs you" and is
            # a different claim entirely. The board, not `sb status`: `sb board` is the
            # human's surface, and an asking agent is a marked row there
            # carrying its question (`board.wants_you`, `board.marker`).
            _emit(args,
                  "you have no inbox — agents that need you ASK, and an open question "
                  "waits on `sb board` as a marked row (`sb questions` lists them; answer "
                  "with `sb answer <id> \"...\"`)",
                  {"messages": [], "human": True})
            return 0
        msgs = b.inbox(me=me, peek=args.peek)
        if not msgs:
            _emit(args, "(no new messages)", {"messages": []})
            return 0
        lines = []
        payload = []
        for m in msgs:
            payload.append(dict(m))
            lines.append(f"[{m['id']}] {b.tag_for(m['from_agent'], me)} {m['body']}")
            if _no_reply(m):
                lines.append("    " + config.prompt("notify.no_reply", b.repo))
            if _needs_reply(m):
                lines.append("    " + config.prompt("notify.needs_reply", b.repo,
                                                    who=m["from_agent"]))
        _emit(args, "\n".join(lines), {"messages": payload})
        return 0

    if cmd == "waiting":
        result = b.waiting(mode=args.wait_mode, cohort=args.agents, me=me)
        if result["mode"] == "background":
            text = "waiting for background work"
        else:
            text = (f"waiting for {result['mode']} of: "
                    + ", ".join(result["cohort"]))
        _emit(args, text, result)
        return 0

    if cmd == "update":
        landing = b.update(args.line, more=args.more, stage=args.stage, me=me)
        _emit(args, f"added: {stages.said(landing)}" + _notes(b),
              {"agent": me, "stage": landing.stage, "prs": landing.prs, "notes": landing.notes})
        return 0

    if cmd == "done":
        still = b.done(args.summary, me=me, preserve_children=args.preserve_children,
                       stage=args.stage)
        # Legal, and worth saying out loud: the agent is finishing a turn its children
        # have not finished, and their summaries will arrive here after it.
        note = "done" if not still else (
            "done — still working underneath you: " + ", ".join(still)
            + ". Their summaries will reach you here, and nothing will close your pane "
              "while they run.")
        if b.done_replay:
            # Not a failure either, and for the same reason — but the words have to differ
            # from the repeat's. This agent has not said the same thing twice; it has been
            # restored and handed new work, and has reported on the old work without
            # noticing. So it is pointed at the mail, and told its row still says working.
            note = ("not sent — that is word for word the summary you already reported, "
                    "and you have been restored and given new work since. It is in the log, "
                    "your parent still has the first report, and your row still says you "
                    "are working. Read `sb inbox` for what you were given, do that work, "
                    "and report it in your own words.")
        if b.done_repeat:
            # Not a failure — exit 0, and the text says what was and was not done. An
            # agent told only "already done" reaches for a way to make it stick; an agent
            # told its report is recorded and its parent already has the first one has
            # nothing left to do.
            note = ("already reported — you called `sb done` before, and your parent has "
                    "that summary. This one is recorded in the log, but it is not sent "
                    "again and the first summary stays on the board. Nothing to redo.")
        if b.promoted:
            # The promote is worth saying back even though it succeeded: the caller has
            # just changed somebody ELSE's reporting line, and this is the only place it
            # sees whose. `still` is empty by construction after one — the children are no
            # longer underneath it — so the "still working underneath you" note above is
            # not the thing that reports this.
            up_to = b.current_parent(me) or "the human"
            note += (f"\nhanded up to {up_to}: {', '.join(b.promoted)}. They report "
                     f"there from now on and have been told so; nothing else about them "
                     f"moved.")
        if b.done_flags:
            # The `done` boundary of the side-effect class (E4). A FLAG, not a refusal:
            # exit 0, the report stands and has already been mailed, and this is what says
            # — to the one agent that can still do something about it — that the branch
            # underneath the report will be refused at `sb merge`.
            note += ("\n" + "\n".join(
                f"flagged: you do not hold `{cap}`, and there is tracked work on your "
                f"branch. `sb merge` will refuse to fold it in for whoever runs it. Say so "
                f"to your parent — they can `sb grant` it if that was wrong."
                for cap in b.done_flags))
        if not b.done_replay:
            note += _stage_text(b) + "".join(
                f"\n{line}" for line in stages.others(db, me, b.landing))
        _emit(args, note, {"agent": me, "live_children": still, "stage": b.landing.stage,
                           "repeat": b.done_repeat, "replay": b.done_replay,
                           "flagged": b.done_flags,
                           "promoted": b.promoted})
        return 0

    if cmd == "close":
        # Two calls in order, and the split is deliberate: the first does every durable
        # write and hands back the pane; the emit below is the caller's confirmation, and it
        # has to print while there is still a pane to print into; the second closes that
        # pane and kills the process this is running in, so it is the last thing that runs.
        r = b.self_close(args.summary, me=me, stage=args.stage)
        # Keyed off the summary, not `reported`: a root self-closing WITH a summary was not
        # mailed to anybody (there is no parent mailbox) but did surface the end of its run
        # to the human, so "reported to the human" is right and `reported` alone would miss
        # it. A summary-less close is the silent one.
        note = (f"closed — reported to {b.current_parent(me) or 'the human'}"
                if r["summary"] is not None else "closed (silent — nothing reported up)") \
            + _stage_text(b)
        _emit(args, note, {"agent": r["agent"], "reported": r["reported"],
                           "summary": r["summary"]})
        b.close_own_pane(r["target"], me=me)
        return 0

    if cmd == "ask":
        r = b.ask(args.target, args.question, parts=args.parts, me=me, task=args.task,
                  stage=args.stage, last=args.last)
        if r["target"] == HUMAN:
            # Says WHAT they read, not just that they were told. "The board", not `sb
            # board`: this is read by an agent, and the verb is deliberately not part of an
            # agent's vocabulary (see the human-only refusal in `board` above, and the
            # shipped prompts, which say "a board row" and never name the command).
            note = (f"asked the human — question {r['id']}. It marks your row on their "
                    f"board and their page until somebody answers it; sb "
                    f"copies your final reply there. Write the whole message they should read "
                    f"as that reply now, and end your turn")
        else:
            note = (f"asked {r['target']} — question {r['id']}. Nothing waits: they are "
                    f"told, and you are woken when they answer")
        _emit(args, note + _stage_text(b), r)
        return 0

    if cmd == "answer":
        r = b.answer(args.id, args.answer, me=me)
        rid = newtask.is_request(r["asker"]) and newtask.bare(r["asker"])
        _emit(args, f"answered question {args.id}. See what it starts: sb new --request {rid}"
              if rid else f"answered question {args.id} — {r['asker']} has been woken with it", r)
        return 0

    if cmd == "resolve":
        r = b.resolve_question(args.id, me=me)
        _emit(args, f"resolved question {args.id} with no answer text", r)
        return 0

    if cmd == "withdraw":
        r = b.withdraw(args.id, me=me)
        _emit(args, f"withdrew question {args.id}", r)
        return 0

    if cmd == "dismiss":
        if me != HUMAN:
            raise ValueError("only a person dismisses a Your turn item")
        row = store.get_agent(db, args.agent)
        if row is None:
            raise KeyError(f"no such agent: {args.agent}")
        if row["your_turn"] is None:
            raise ValueError(f"{args.agent} is not waiting on your turn")
        store.set_your_turn(db, args.agent, row["your_turn"], dismissed=True)
        _emit(args, f"{args.agent} no longer shows as your turn", {"agent": args.agent})
        return 0

    if cmd == "handoff":
        if me == HUMAN:
            raise ValueError("only an agent hands in its handoff")
        got = refresh.submit(b, me, Path(args.file))
        _emit(args, f"handed in {got['items']} lines. End your turn: Andrew checks them now", got)
        return 0

    if cmd == "refresh":
        if who := _agent_caller(me):
            raise ValueError(f"{who}, and only Andrew refreshes an agent's context")
        if args.rcmd in ("send", "fresh"):
            getattr(refresh, args.rcmd)(b, args.agent, args.picks.get("round"),
                                        args.picks.get("lines"))
        else:
            getattr(refresh, args.rcmd)(b, args.agent)
        _emit(args, f"{args.agent}: ok", {"agent": args.agent})
        return 0

    if cmd == "later":
        return _later(args, b, me)

    if cmd == "later-note":
        if who := _agent_caller(me):
            raise ValueError(f"{who}, and only Andrew changes his notes. To save something he asked "
                             f"you to, run: sb later \"<his words>\"")
        _emit(args, "", _later_note(args.lcmd, args.note, args.body, b))
        return 0

    if cmd == "mode":
        said = b.set_mode(args.agent, args.mode, me=me)
        _emit(args, said, {"agent": args.agent, "mode": args.mode})
        return 0

    if cmd == "escalate":
        r = b.escalate(args.id, me=me)
        _emit(args, f"question {args.id} now goes to the human", r)
        return 0

    if cmd == "questions":
        rows = store.open_questions(db, asker=me)
        if not args.mine and me != HUMAN:
            rows = list(rows) + [q for q in store.open_questions(db, target=me)]
        elif not args.mine and me == HUMAN:
            rows = list(store.open_questions(db, target=HUMAN))
        data = [{"id": q["id"], "asker": q["asker"], "target": q["target"],
                 "body": q["body"], "created_at": q["created_at"],
                 "parts": (json.loads(store._value(q, "parts"))
                           if store._value(q, "parts") else None)} for q in rows]
        human = "\n".join(f"{q['id']:>4}  {q['asker']} -> {q['target']}: {q['body']}"
                           for q in data) or "no open questions"
        _emit(args, human, {"questions": data})
        return 0

    if cmd == "status":
        # Straight to the module, like `output`: this reads the store and herdr side by
        # side and belongs to neither. The whole tree, not just the caller's children —
        # drift two levels down is still drift the caller is being lied to about.
        # THE TREE BOUNDARY. An agent sees its own top's whole tree and no other's;
        # the human sees everything. `--mine` still means the caller's own subtree, which
        # is narrower — the flag asks for less, and cannot ask for more.
        snap = status_mod.collect(db, h, live_only=args.live, needs_me=args.needs_me,
                                  # THIS repo's role definitions: the ROLE column reads
                                  # divergence against the same templates the spawn seeded
                                  # from, and a repo that redefined a bundle must not have
                                  # its rows measured against the shipped one.
                                  repo=b.repo, **_scope(b, me, args.mine))
        # None, not False: the flag can only ever turn collapse OFF, so with no flag the
        # answer comes from `display.show_archived` rather than from here.
        if getattr(args, "full", False):
            human = status_mod.render(snap, show_archived=True if args.archived else None)
        else:
            human = status_mod.render_compact(
                snap, show_archived=True if args.archived else None)
        data = snap.as_dict() if getattr(args, "full", False) else status_mod.compact_dict(snap)
        _emit(args, human, data)
        return 0

    if cmd in ("context", "whoami"):
        context = _context_data(b, db, me, full=getattr(args, "full", False))
        _emit(args, _context_text(context), context)
        return 0

    if cmd == "presets":
        if args.name:
            try:
                if args.apply:
                    # The text goes to the caller's own session, so what is printed here is
                    # a receipt, not the preset: printing both would deliver it twice, once
                    # as output and once as the message that is the point of the verb.
                    mid = b.apply_preset(args.name, me=me)
                    _emit(args, f"applied preset '{args.name}' to this session",
                          {"preset": args.name, "applied": True, "message_id": mid})
                    return 0
                path, body = presets_mod.text(b.repo, args.name)
            except KeyError:
                # Name the alternatives rather than just refusing: the caller is an agent
                # that was told to follow a procedure and got the name slightly wrong, and
                # the whole list is four items long.
                known = ", ".join(sorted(presets_mod.available(b.repo))) or "none"
                print(f"sb: no preset '{args.name}' (have: {known})", file=sys.stderr)
                return 1
            _emit(args, body.rstrip("\n"),
                  {"preset": args.name, "path": str(path), "text": body})
            return 0
        if args.apply:
            # Listing is what a bare `sb presets` does, and applying "all of them" is not a
            # thing. Refused here rather than silently listing, because the caller asked
            # for a side effect and would otherwise be told nothing happened by being shown
            # something that looks like success.
            print("sb: --apply needs a preset name — `sb presets` lists them",
                  file=sys.stderr)
            return 2
        found = presets_mod.available(b.repo)
        every, per_role = presets_mod.bindings(b.repo)
        without_all = config.preset_exceptions(b.repo)
        lines = []
        for n in found:
            using = [r for r, ps in per_role.items() if n in ps]
            without = ", ".join(r for r, ps in without_all.items() if n in ps)
            tag = (f" [every agent{f' but {without}' if without else ''}]" if n in every
                   else f" [{', '.join(using)}]" if using else "")
            lines.append(f"  {n:16}{tag}")
        _emit(args, "\n".join(lines) or f"(none — add {_preset_dir_help()}<name>.md)",
              {"presets": sorted(found), "all": list(every),
               "roles": {k: list(v) for k, v in per_role.items()}})
        return 0

    if cmd == "plugin":
        return _plugin_list(args, b) if args.name == "list" else _plugin_run(args, b, db, me)

    if cmd == "instructions":
        path = b.instruction_workspace(args.workspace) if args.workspace else None
        manifest = b.effective_instructions(
            role=args.role, name=args.name, parent=args.parent, model=args.model,
            as_prompt=args.as_prompt, with_=args.with_, workspace=args.workspace,
            path=path, task=args.task)
        resolved = manifest["resolved"]
        delivery = manifest["delivery"]
        lines = [
            f"{resolved['requested_role']} -> role {resolved['role']}, tier "
            f"{resolved['tier']}, provider {resolved['provider']}",
            f"standing delivery: {delivery['standing_instructions']} "
            f"({delivery['characters']} characters)",
            "segments:",
        ]
        for segment in manifest["segments"]:
            marker = "+" if segment["included"] else "-"
            # The LABEL, not only the kind: it is the heading the segment is actually
            # delivered under (INV-62), so a readout that showed the kind alone would be
            # describing a prompt shape rather than the one the agent gets.
            lines.append(
                f"  {segment['order']:02d} {marker} {segment['kind']} "
                f"-> ## {segment['label']} "
                f"[{segment['source']}; {segment['condition']}; "
                f"{segment['ownership']}; {segment['characters']} chars]")
            if segment["included"]:
                lines.append(f"     {segment['text']}")
        caps = manifest["capabilities"]
        lines.append("capabilities:")
        lines.append(
            f"  seed {', '.join(caps['seed']) or 'nothing'} "
            f"[template {', '.join(caps['template']) or 'nothing'} via "
            f"{caps['template_source']}; {caps['template_ownership']}]")
        # No "withheld by spawner" line: a spawn seeds the child its full role template
        # now (§2.1), so the seed above is never short of the template.
        if caps["live"]:
            lines.append(f"  live now: may do {', '.join(caps['held']) or 'nothing'}"
                         + (f"; may pass down only {', '.join(caps['delegable_only'])}"
                            if caps["delegable_only"] else ""))
        for g in caps["grants"]:
            lines.append(f"  granted {g['capability']} by {g['granted_by']}"
                         + (f" — {g['reason']}" if g["reason"] else ""))
        lines.append("just-in-time (not in the standing prompt): "
                     + delivery["just_in_time"])
        for segment in manifest["just_in_time"]:
            marker = "+" if segment["included"] else "-"
            named = segment.get("rule") or segment.get("prompt")
            lines.append(
                f"  {segment['order']:02d} {marker} {segment['kind']} {named} "
                f"[{segment['source']}; {segment['condition']}; "
                f"{segment['ownership']}; {segment['characters']} chars]")
            lines.append(f"     {segment['resolution']} -> {segment['channel']}")
            # Same convention as the segments block above: the text of what is actually
            # delivered, for the rows that would be. A `-` row's text is in the JSON —
            # printing all twenty of them would bury the two that fire.
            if segment["included"]:
                lines.append(f"     {segment['text']}")
        lines.append("external boundaries:")
        lines.extend(
            f"  - {boundary['source']} [{boundary['ownership']}; "
            f"{'inspectable' if boundary['inspectable'] else 'not inspectable'}]"
            for boundary in manifest["external_boundaries"])
        lines.append("initial task: " + (manifest["task"] or "(none; delivered separately)"))
        _emit(args, "\n".join(lines), manifest)
        return 0

    if cmd == "models":
        tiers = models_mod.load(b.repo)
        rows = [(n, tiers.resolve(n)) for n in tiers.names()]
        # The flags column is what actually reaches the provider CLI, so it is what gets
        # shown. THREE rows read as empty for different reasons and must not look alike: a
        # tier with neither model nor effort is deferring to the CLI's own default (a
        # choice); a codex tier has a model and an effort and simply does not deliver them
        # as flags (they are keys in a private per-agent `CODEX_HOME/config.toml` —
        # `switchboard/codex.py`), so printing "(provider default)" there would say the
        # opposite of what is true; and an unwired provider cannot be spawned at all. The
        # last is legal config — models.py keeps `provider` real ahead of its backend — so
        # it is reported per row rather than allowed to take the whole listing down, since
        # finding out WHICH tier is unspawnable is why anyone runs this.
        #
        # A TIER'S GATES ARE PART OF THE ROW, for the same reason the unwired note is: the
        # question this command answers is "what would I get if I named this", and a tier
        # switched off at `enabled_by`, or kept away from some roles, would otherwise list
        # as ordinarily available and then be refused at the spawn. They are reported
        # rather than hidden — a switched-off tier is still config somebody wrote and the
        # listing is where they find out which key turns it on.
        out: dict[str, dict] = {}
        lines = []
        width = max((len(n) for n, _ in rows), default=0) + 2
        for n, s in rows:
            try:
                flags, note = s.cli_args(), ""
            except models_mod.ModelConfigError as e:
                flags, note = [], f"UNAVAILABLE — {e}"
            out[n] = {"provider": s.provider, "model": s.model, "effort": s.effort,
                      "cli_args": flags, "error": note or None,
                      "enabled": s.enabled, "enabled_by": s.enabled_by,
                      "forbidden_roles": list(s.forbidden_roles)}
            settings = " ".join(
                x for x in (f"model {s.model}" if s.model else "",
                            f"effort {s.effort}" if s.effort else "") if x)
            shown = note or " ".join(flags) or (
                f"{settings} (in the agent's codex home)" if settings
                else "(provider default)")
            gates = []
            if not s.enabled:
                gates.append(f"OFF — set `{s.enabled_by} = true` to enable")
            if s.forbidden_roles:
                gates.append("not for " + ", ".join(s.forbidden_roles))
            if gates:
                shown = f"{shown}  [{'; '.join(gates)}]"
            lines.append(f"  {n:{width}}{s.provider:10}{shown}")
        _emit(args, "\n".join(lines),
              {"default_provider": tiers.default_provider, "tiers": out})
        return 0

    if cmd == "roles":
        defined = roles_mod.load(b.repo)
        if args.name:
            # The detail view and delegation use the same resolver, including retired
            # aliases and unique punctuation/case variants. A lookup command that rejects
            # a spelling the action accepts would make the live vocabulary harder to debug.
            role = roles_mod.get(defined, args.name, b.repo)
            # Both read off the functions the SEEDER and the gate read them off, rather
            # than off the Role's raw fields: a readout keeping its own copy of "what a
            # lead gets" is how a listing comes to disagree with what a spawn hands out.
            #
            # `is_top=False` because a role is not a placement. The top's fixed set (§2.0)
            # belongs to the `is_top` stamp, not to `dispatcher` the template, and printing
            # it here would say a role grants something no `--role dispatcher` spawn gets.
            caps = sorted(roles_mod.template_capabilities(
                defined, role.name, is_top=False, repo=b.repo))
            # THE CAPABILITY LINE IS A DEFAULT, not a fact about this role, and since #326
            # it is the same four strings under every name — so printing it bare read as
            # nine roles that happen to agree, which is the opposite of what it means.
            # Roles are not permission classes: the shipped set is what every role holds,
            # and the only per-role fact is what a definition ADDS to it (a repo-minted
            # `deploy`, which `sb grant` then has a vocabulary for).
            shipped = sorted(roles_mod.ROLE_CAPABILITIES)
            extra = [c for c in caps if c not in roles_mod.ROLE_CAPABILITIES]
            provenance = (f"the default every role holds; this one adds "
                          f"{', '.join(extra)}" if extra else
                          "switchboard's default, held by every role")
            lines = [role.name,
                     f"  {'tier':16}{role.model}",
                     f"  {'capabilities':16}{', '.join(caps) or '(none)'}",
                     f"  {'':16}({provenance})",
                     "  prompt:",
                     role.prompt.rstrip("\n") or "  (none)"]
            _emit(args, "\n".join(lines),
                  {"name": role.name, "model": role.model, "capabilities": caps,
                   # Apart in the JSON for the same reason, and because a reader of the
                   # data has no line of prose to read it off: `capabilities` stays the
                   # whole effective set, and these two say which half is which.
                   "capabilities_default": shipped, "capabilities_added": extra,
                   "prompt": role.prompt})
            return 0
        _emit(args, "\n".join(f"  {n:16}{defined[n].model}" for n in sorted(defined))
              or "(none)", {"roles": sorted(defined)})
        return 0

    if cmd == "capabilities":
        # The broker's vocabulary and not `roles.CAPABILITIES`: what this repo will GRANT
        # is the shipped set plus whatever its own templates and side-effect table name,
        # minus `start`, and answering from the constant would advertise a different set
        # from the one `sb grant` accepts.
        vocab = sorted(b.known_capabilities())
        # An OBJECT, like every other listing here (`{"presets": ...}`, `{"tiers": ...}`,
        # `{"roles": ...}`): a bare array is one shape a reader has to special-case, and
        # nothing about this listing is different enough to earn it.
        _emit(args, "\n".join(f"  {c}" for c in vocab), {"capabilities": vocab})
        return 0

    if cmd == "cleanup":
        names = b.cleanup(args.name, force=args.force, dry_run=args.dry_run, me=me)
        verb = "would close" if args.dry_run else "closed"
        text = f"{verb}: {', '.join(names) or '(nothing)'}"
        # Named agents always get every reason, because naming one is asking about it in
        # particular — and so does a sweep that closed NOTHING, where the refusals are
        # the entire outcome.
        #
        # A sweep that closed SOMETHING used to print no refusals at all, and that was
        # the same silence in a better disguise: `closed: five names` reads as "all
        # done", and twice in acceptance run 4 the row it left out was the one the human
        # needed. The whole fleet is not the answer either — a sweep skips most of it by
        # design, so listing every skip grows with
        # the fleet and buries the line that matters. So it reports `refused.notable`:
        # rows already closed and agents merely working are the sweep working as intended
        # and stay quiet, everything else gets its name and its reason. `--json` is
        # unchanged and still carries every refusal of either kind.
        if names.refused and (args.name or not names):
            text += "\n" + "\n".join(f"  refused {n}: {why}" for n, why in names.refused)
        elif names.notable:
            text += "\n" + _sweep_refusals(names.notable)
        # A deleted worktree is always news, so closed spaces get a line whenever there
        # are any. The spaces left standing are not: a sweep looks at every space its
        # scope touches and most of them are held back by an agent still working in them,
        # which the lines above already said. So they go to `--json` always, and to the
        # text only when the caller named agents outright — the shape where they asked
        # about something in particular and silence would be a lie.
        if names.spaces:
            verb = "would close" if args.dry_run else "closed"
            text += f"\n  {verb} space(s): {', '.join(names.spaces)}"
        if names.spaces_refused and args.name:
            text += "\n" + "\n".join(f"  kept space {n}: {why}"
                                     for n, why in names.spaces_refused)
        _emit(args, text,
              {"closed": list(names),
               "refused": [{"name": n, "reason": why} for n, why in names.refused],
               "expected": sorted(names.expected),
               "spaces": list(names.spaces), "terminals": list(names.terminals),
               "spaces_refused": [{"name": n, "reason": why}
                                  for n, why in names.spaces_refused]})
        return 0

    if cmd == "sweep":
        # Human-only, and gated the same way `board` is rather than merely hidden: this
        # deletes checkouts across the whole fleet, which is nobody's subtree. The board
        # that runs it on a schedule is a human's pane and resolves to the human here.
        if me != broker_mod.HUMAN:
            print(f"sb: sweep is the human's housekeeping; you are '{me}'.\n"
                  f"    `sb cleanup` is yours, and it is scoped to your own subtree.",
                  file=sys.stderr)
            return 1
        d = b.sweep(dry_run=args.dry_run)
        verb = "would delete" if args.dry_run else "deleted"
        text = f"{verb}: {', '.join(d['swept']) or '(nothing)'}"
        if d.get("stopped"):
            text = f"nothing swept: {d['stopped']}"
        # Every held space gets a line, unlike `cleanup`'s sweep, which stays quiet about
        # the ordinary ones. This is the readout that has to name the three worktrees
        # holding unpushed code every half hour until somebody deals with them, and a
        # sweep that printed only what it deleted would be the silence this whole change
        # is about. It is a hidden verb a person types, not something an agent reads.
        for h in d["held"]:
            text += f"\n  kept {h['name']}: {h['reason']}"
        if d["forgotten"]:
            # Counted rather than named. A swept worktree is a deletion somebody may want
            # to argue with; a forgotten row is bookkeeping for something that already
            # stopped existing, and 111 names would bury the two lines above that matter.
            verb = "would forget" if args.dry_run else "forgot"
            text += f"\n  {verb} {len(d['forgotten'])} retired row(s)"
        text += f"\n({d['looked']} workspace(s) looked at)"
        _emit(args, text, d)
        return 0

    if cmd == "workspace" and args.wcmd == "list":
        d = b.workspace_list()
        _emit(args, _workspace_listing(d), d)
        return 0

    if cmd == "workspace" and args.wcmd == "close":
        r = b.workspace_close(args.name, me=me, resume=args.resume, confirm=args.confirm)
        # Reshaped for `--json` on BOTH exits and not only the one that can fill the
        # list today: two shapes for one key, decided by which branch was taken, is a
        # divergence waiting for the day something fills it on the `already` route.
        out = {**r, "spaces_refused": [{"name": n, "reason": why}
                                       for n, why in r["spaces_refused"]]}
        if r["already"]:
            _emit(args, f"{r['workspace']} was retired already — nothing left to do", out)
            return 0
        _emit(args, _workspace_closed(r), out)
        return 0

    if cmd == "restore" and args.sweep:
        r = b.restore_sweep(dry_run=args.dry_run, me=me, auto=args.auto,
                            after_restart=args.after_restart)
        _emit(args, _sweep_restored(r, dry_run=args.dry_run),
              {"restored": list(r),
               "skipped": [{"name": n, "reason": why} for n, why in r.skipped],
               "unrestorable": [{"name": n, "reason": why}
                                for n, why in r.unrestorable],
               "failed": [{"name": n, "reason": why} for n, why in r.failed],
               "dry_run": args.dry_run})
        return 0

    if cmd == "restore":
        b.restore(args.name, me=me)
        # The capability note, when there is one. A restored agent comes back on its
        # stored seed and its grants are gone — a narrowing the operator can put right in
        # one line, and cannot if nobody says it happened. The agent is told the same
        # thing through its inbox (`Broker._reseed_on_restore`).
        note = b.restore_note
        _emit(args, f"restored {args.name}" + (f" — {note}" if note else ""),
              {"name": args.name, "capabilities": note})
        return 0

    if cmd == "inspect":
        # Straight to the module, like `status`: this reads the store and herdr side by
        # side and belongs to neither. It subsumes the old `sb output` — output.py is still
        # the reader underneath, it is just no longer a verb of its own, because "show me
        # the terminal" was never really the question anyone had.
        # Refused across the tree boundary before anything is read: `inspect` is the
        # widest read in the CLI (task, transcript, events) and takes a bare name.
        b.require_same_tree(me, args.name)
        d = status_mod.inspect(db, h, args.name, lines=args.n, events=args.events,
                               repo=b.repo)
        full = getattr(args, "full", False)
        _emit(args, status_mod.render_detail(d) if full else status_mod.render_compact_detail(d),
              d.as_dict() if full else status_mod.compact_detail_dict(d))
        return 0

    if cmd == "log":
        if args.agent:
            b.require_same_tree(me, args.agent)
        # Every history is a filter over the one log (`store.history`); with no subject
        # this is the same tail it has always been.
        rows = store.history(db, agent=args.agent, task_id=getattr(args, "task", None),
                             limit=args.n, newest_first=True)[::-1]
        if me != HUMAN:
            # The unfiltered log is every tree's. An event with no agent belongs to the
            # machine rather than to anybody's tree, so it stays: hiding it would say a
            # store-wide failure happened in somebody else's tree, which is not true.
            rows = [r for r in rows if not r["agent"] or b.same_tree(me, r["agent"])]
        lines = [f"{r['id']:5} {r['agent'] or '-':16} {r['kind']:18} {(r['payload'] or '')[:80]}"
                 for r in rows] or ["(no events)"]
        _emit(args, "\n".join(lines), {"events": [dict(r) for r in rows]})
        return 0

    return 2


_SWEEP_REFUSALS_SHOWN = 5


def _sweep_refusals(notable: list[tuple[str, str]]) -> str:
    """What a sweep that closed something still has to say about what it did not.

    Named and reasoned, like every other refusal, because "one row was left behind" that
    does not say WHICH row sends the human back to `sb status` to find it. Bounded,
    because a sweep is the one shape of this command whose refusal list scales with the
    fleet: past a handful the lines stop being a report and start being a listing, and
    the tail is one line saying so rather than a hundred saying it individually.

    The cut is `CleanupResult.notable`, made in the broker where the gates are — so this
    is only formatting, and the decision about what counts as news lives next to the code
    that knows why a row was held.
    """
    shown = notable[:_SWEEP_REFUSALS_SHOWN]
    lines = [f"  refused {n}: {why}" for n, why in shown]
    rest = len(notable) - len(shown)
    if rest:
        lines.append(f"  … and {rest} more refused — `sb cleanup --json` lists them all")
    return "\n".join(lines)


def _sweep_restored(r, *, dry_run: bool) -> str:
    """One line per row the sweep considered, then a count.

    Every candidate gets a line, and nothing is truncated the way `_sweep_refusals`
    truncates: a crash cohort is bounded by the crash, not by the fleet, and this is read
    once right after a scary event by somebody who wants the list rather than a number.
    The two things that must be legible without re-reading are which agents came back and
    which ones nothing can bring back — so the unrestorable rows are last, where the eye
    stops, rather than buried between the successes.

    The summary line names the scope out loud. A sweep an agent ran saw its own subtree,
    and a count with no scope on it reads as "the fleet is back" when it may be a third
    of it.
    """
    lines = [f"would restore {n}" if dry_run else f"restored {n}" for n in r]
    lines += [f"already running, skipped {n}" for n, _ in r.skipped]
    # "failed" is what it is called once something was attempted. In a preview nothing
    # was, so the same row says what it would run into rather than claiming an error.
    lines += [(f"would not restore {n}: {why}" if dry_run else f"restore failed: {n}: {why}")
              for n, why in r.failed]
    lines += [f"cannot restore {n}: {why}" for n, why in r.unrestorable]
    if not lines:
        return ("nothing in your scope is waiting to be restored — every agent is "
                "either running or one somebody closed.")
    verb = "would restore" if dry_run else "restored"
    lines.append(f"{verb} {len(r)} of {r.considered} considered"
                 + (f"; {len(r.unrestorable)} cannot be restored at all"
                    if r.unrestorable else ""))
    return "\n".join(lines)


def _workspace_closed(r: dict) -> str:
    """What `sb workspace close` actually did, named rather than implied.

    Which of the three routes the workspace took is the first thing to say, because "bare"
    doing nothing to a directory and "worktree" deleting one are the same word otherwise.
    A branch left behind is said out loud with the reason: it stays forever, and a person
    who does not know that is a person who thinks the cleanup finished. Two reasons it can
    be left, and they are not the same news — git refusing an unmerged branch is one, and
    nothing being able to NAME the branch is the other, which leaves a person looking for
    a branch this command never identified.
    """
    lines = []
    if r["closed"]:
        lines.append(f"closed {len(r['closed'])} pane(s): {', '.join(r['closed'])}")
    if r["kind"] == "bare":
        # "nothing was deleted" only while that is still true of the whole command. The
        # cascade made `bare` a route that destroys directories — somebody else's, one
        # indented line further down — and a headline sentence written to keep "bare" and
        # "worktree" apart becomes the wrong half of a contradiction the moment it is not
        # revisited. The word `deleted` belongs where deletion happened.
        if r["spaces"]:
            lines.append(f"retired {r['workspace']} — no checkout of its own, and "
                         f"{len(r['spaces'])} forked space(s) below it DELETED")
        else:
            lines.append(f"retired {r['workspace']} — no checkout of its own, so nothing "
                         f"was deleted")
    else:
        lines.append(f"retired {r['workspace']}: worktree {r['worktree']}")
        if not r["branch"]:
            lines.append(f"  no branch deleted — nothing recorded one for "
                         f"{r['workspace']} and git named none for its checkout, and a "
                         f"branch is not guessed at from a workspace name")
        elif not r["branch_deleted"]:
            lines.append(f"  branch {r['branch']} kept — git will not delete an unmerged "
                         f"branch, and it stays until somebody decides otherwise")
    # The cascade, in `cleanup`'s own words because it is `cleanup`'s own machinery: a
    # bare orchestrator's children forked spaces of their own, and what happened to them
    # is not implied by "retired <name>". Both halves get a line, unlike the sweep's
    # quiet one — this is a command a person typed about one named workspace, and a space
    # left standing is the thing they will trip over later.
    if r["spaces"]:
        lines.append(f"  deleted space(s): {', '.join(r['spaces'])}")
    lines.extend(f"  kept space {n}: {why}" for n, why in r["spaces_refused"])
    return "\n".join(lines)


def _workspace_listing(d: dict) -> str:
    """`sb workspace list` as text: one line per workspace, and the path under it.

    The columns are the questions somebody tidying up actually has: is the checkout still
    there, is anything running in it, what is in it that git does not track, and what will
    be left behind if it goes. `unknown` in the live column is not `clear` — a scan that
    could not be made is not the answer "nobody is in there", and printing them the same
    way is how a person comes to believe the wrong one.
    """
    lines = []
    if d["gap"]:
        lines += ["  the workspace records are incomplete, so this listing is not the "
                  "whole story:", f"  {d['gap']}", ""]
    lines.append(f"  {'workspace':<20}{'checkout':<10}{'rows':<12}{'live':<10}"
                 f"{'ignored':<9}left behind")
    for w in d["workspaces"]:
        rows = f"{w['rows']['total']}"
        if w["rows"]["unfinished"]:
            rows += f" ({w['rows']['unfinished']} busy)"
        live = {"clear": "-", "unknown": "UNKNOWN", "skipped": ""}.get(
            w["live_verdict"], f"{len(w['live'])} here")
        ign = "" if w["ignored"] is None else (
            "?" if w["ignored"]["unknown"] is None else str(w["ignored"]["unknown"]))
        left = []
        if w["branch"]:
            left.append("branch UNMERGED" if w["unmerged"] else "branch")
        if w["prunable"]:
            left.append("worktree registered but gone")
        if w["retiring"]:
            left.append(f"being closed by {w['retiring']}")
        left.append("+".join(w["sources"]))
        lines.append(f"  {w['name']:<20}{w['verdict']:<10}{rows:<12}{live:<10}"
                     f"{ign:<9}{', '.join(left)}")
        if w["checkout"]:
            lines.append(f"    {w['checkout']}")
    return "\n".join(lines)


def _plugin_list(args, b: Broker) -> int:
    """`sb plugin list` — every available plugin and how far sb got with it.

    Level 3: each one is imported, and each import is wrapped. One plugin with a
    SyntaxError is a row saying so, and costs the others nothing. `SB_DEBUG=1` prints the
    tracebacks after the table rather than instead of it, so a broken plugin never hides
    the working ones.
    """
    rows = plugins_mod.load_all(b.repo)
    binds = plugins_mod.bound(b.repo)
    lines, tracebacks = [], []
    for p in rows:
        tags = ["enabled" if p.enabled else "not enabled"]
        if p.name in binds:
            tags.append(f"@{p.name} bound to {', '.join(binds[p.name])}")
        note = p.error or f"[{', '.join(tags)}]"
        lines.append(f"  {p.name:<14}{p.version:<8}{p.status:<14}{note}")
        if p.traceback:
            tracebacks.append(f"--- {p.name}\n{p.traceback}")
    if tracebacks and os.environ.get("SB_DEBUG"):
        print("\n".join(tracebacks), file=sys.stderr)
    _emit(args, "\n".join(lines) or f"(no plugins — a plugin is a directory in "
                                    f"{_plugin_dir_help()} with an __init__.py)",
          {"plugins": [p.as_dict() for p in rows],
           "enabled": list(plugins_mod.enabled(b.repo))})
    return 0


class _PluginReport(NamedTuple):
    """What `sb doctor` has to say about plugins: what is wrong, and what is merely so."""

    problems: list[str]
    notices: list[str]
    data: dict

    @property
    def text(self) -> str:
        return "".join(f"\n  {'PROBLEM' if kind else 'note'}  {line}"
                       for kind, group in ((1, self.problems), (0, self.notices))
                       for line in group)


def _doctor_plugins(repo) -> _PluginReport:
    """The four plugin questions `doctor` answers, and which of them are problems.

    **Problems** — a plugin that will not import, and one targeting an API this sb does not
    support. Both mean a command an agent may have been told to run does not exist, and
    incompatibility in particular is not caught at spawn time by design (§11 item 4): the
    fragment is injected anyway, because `delegate` never imports, so this is the only place
    the mismatch is visible before an agent trips over it.

    **Notices** — an orphaned state directory (§5.6), a plugin sb is importing out of the
    repo rather than out of `defaults/`, and the pre-rename spellings of §8.2. None of these
    is broken; all three are things a person should know and cannot otherwise see.

    The repo-sourced note is visibility, not a gate. There is no trust prompt and no content
    pinning, because the party who can write `.switchboard/plugins/` can already run code on
    this machine through `conftest.py`, a `Makefile`, or a git hook. What `doctor` adds is
    that you find out sb is importing it.
    """
    problems, notices = [], []
    rows = plugins_mod.load_all(repo)
    for p in rows:
        if p.status in ("broken", "incompatible"):
            problems.append(f"plugin '{p.name}' {p.status}: {p.error}")
        elif p.source == "repo":
            notices.append(f"plugin '{p.name}' is loaded from {_plugin_dir_help()}, "
                           f"not from defaults/ — sb imports it as-is")
    orphans = plugins_mod.orphans(repo)
    for o in orphans:
        notices.append(f"orphaned plugin state: {o.path}/  (no such plugin; "
                       f"rm -rf to discard)")
    deprecated = presets_mod.deprecations(repo)
    notices.extend(deprecated)
    return _PluginReport(problems, notices, {
        "plugins": [p.as_dict() for p in rows],
        "plugin_problems": problems,
        "orphaned_state": [o.as_dict() for o in orphans],
        "deprecations": deprecated,
    })


def _plugin_dir_help() -> str:
    return "{}/{}/".format(config.setting("paths.repo_dir"),
                           config.setting("paths.plugins_dir"))


def _plugin_run(args, b: Broker, db, me: str) -> int:
    """`sb plugin <name> <verb> …` — level 4, the only level that invokes a handler.

    `audience` is enforced here rather than inside the plugin: declared once, and
    impossible for a plugin author to forget (C6). The refusal names what to do instead,
    the same treatment a message addressed to the human gets.
    """
    p, c = args.plugin, args.command
    agent = None if me == HUMAN else me
    if c.audience == "human" and agent is not None:
        print(f"sb: `{p.name} {c.name}` is for the human, and you are '{me}'.\n"
              f"    Ask for it with `sb ask human \"...\"`, which surfaces to them.",
              file=sys.stderr)
        return 1
    if c.audience == "agent" and agent is None:
        print(f"sb: `{p.name} {c.name}` is for agents, and you are the human.\n"
              f"    Run `sb plugin {p.name} --help` for what is meant for you.",
              file=sys.stderr)
        return 1

    d = plugins_mod.state_dir(p, b.repo)
    ctx = plugins_mod.Context(
        api=plugins_mod.API, name=p.name, state_dir=d, repo=store.repo_root(b.repo),
        worktree=b.repo, agent=agent, json=bool(args.json),
        events=plugins_mod.EventLog.bind(db, agent, p.name))
    try:
        # sb holds the lock, so a plugin doing read-modify-write on a JSON file is correct
        # without its author knowing the word "lock". Around the handler and nothing else.
        with plugins_mod.locked(d, p.lock):
            r = plugins_mod.run(p, c, ctx, args.pargs)
    except plugins_mod.PluginError:
        _log_plugin(db, agent, p.name, c.name, ok=False)
        raise
    # One event per handler invocation, written by sb on the plugin's behalf: plugin,
    # command, ok. Plugins get no database handle of their own, and this is why they do not
    # need one to show up in `sb log` beside agent activity.
    _log_plugin(db, agent, p.name, c.name, ok=r.ok)

    payload = {"ok": r.ok, "plugin": p.name, "command": c.name, "data": r.data}
    if r.ok:
        _emit(args, r.human, payload)
    elif args.json:
        _emit(args, "", payload)
    elif r.human:
        print(r.human, file=sys.stderr)
    # The plugin's own exit status to spend. A handler that reported failure and no code
    # still has to be non-zero, or `sb plugin … && …` in a shell means the wrong thing.
    return r.code or (0 if r.ok else 1)


def _log_plugin(db, agent: Optional[str], plugin: str, command: str, *, ok: bool) -> None:
    store.log_event(db, kind="plugin", agent=agent, plugin=plugin, command=command, ok=ok)


if __name__ == "__main__":
    raise SystemExit(main())

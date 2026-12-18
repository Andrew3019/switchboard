# DESIGN-TRUTH.md — what Andrew has actually confirmed

The confirmed design truth for switchboard. Critical user journeys, product decisions,
and the things that have been ruled out — held to a much higher bar than any other doc
in this repo, because everything else may be inferred and this may not.

## The rules of this file

**Everything in here is confirmed by Andrew himself. Nothing enters it any other way.**

- **Agents must not add, edit, reword, or "improve" entries.** Only Andrew adds entries —
  or an agent transcribing something Andrew said verbatim in that same conversation.
- **No inference.** Extrapolation, "this seems consistent with", something read out of
  the code or git history, and conclusions another agent reached are all disallowed. An
  entry is a thing Andrew said, not a thing that follows from what he said.
- **Read this file first when building here, and do not contradict it.** If a task looks
  like it requires contradicting an entry, stop and ask Andrew rather than proceeding.
- **Absence is not a decision.** If something is not in this file it is undecided, not
  free. An unconfirmed assumption gets flagged as one — never silently baked in.
- **If in doubt, leave it out.** Uncertain or half-remembered items do not go in. A thin
  file that is entirely true is the point; a fuller file that is partly guessed is worse
  than no file.
- **Every addition triggers a pass over the whole file.** Whoever writes an entry then
  re-reads all of it and leaves it consistent: contradictions resolved, overlapping
  entries merged, anything redundant removed. Where two statements disagree, the newest
  one wins and the older goes — and Andrew is told what was dropped.

**This is the only file held to that bar.** Every other doc, README and code comment in the
repo stays untrusted until checked against the code. — confirmed 2026-08-18, the plans file that
shared the bar deleted 2026-12-16

Entry format: one short claim, plus the date it was confirmed.

---

## Critical user journeys (CUJs)

**Starting work.** I type what I want in the New task box on `sb web`, or run `sb new "<what
I want>"` anywhere in the repo. The dispatcher is now one short model call: it reads my text
once, decides which task it belongs to, and is gone. `sb` then starts an agent in a new
task, or sends my text to the agent already on that work and brings it back if it was
closed. If that agent cannot come back, or I ask for another one, a new agent joins the same
task. The agent gets my exact words. If the text is unclear I get a question, and nothing
starts until I answer it. With no text, an empty agent starts and waits for my first
message. I can also tell any agent to start a new task for me. Each job has its own Undo for
10 minutes. `sb start` starts nothing now and points to `sb new`. — confirmed 2026-08-09,
replaced by the New task box and `sb new` 2026-12-17

**A dispatcher opened with `sb start` keeps working until I close it.** It sits in a bare
space over the repo's main checkout, bare meaning no worktree of its own. Where this file
gives a dispatcher a space, children or a conversation, it means one of these. The other
dispatcher is the one short model call behind `sb new`, and it has none of them. — the
dispatcher's home confirmed 2026-08-14, no new ones 2026-12-17

**How work enters the system.** Research, discussion and advice just begin. A clear bounded
change is handed to one task-owning agent and runs directly, with no approval step before it.
Work that needs investigation, design, a tradeoff, coordination or material risk managed is
shaped first: its owner investigates, then gets the proposed change approved with `sb ask
human` before it or any agent it spawns edits a tracked file. He is asked once per change. A
direct change that uncovers material uncertainty stops and does the same. Choosing who owns
the work never decides the solution. — confirmed 2026-08-27, the approval kept without a plan
2026-12-16

**A dispatcher chooses an initial task owner, not an agent tree.** It picks a worker or a
researcher. A researcher is right only when the ask is explicitly to look, find out, propose or
give an opinion. Everything else, and anything unclear, is a worker. Neither choice decides who
else is needed: a worker may do the whole job itself or put up helpers, and it stays the owner
of the whole job. — confirmed 2026-08-27, a worker or a researcher in place of a lead or a
worker 2026-12-17

**Nothing creates a TOP any more.** Only `sb start` ever did, so the tops that exist are the
dispatchers still open. An agent started with `sb new` is not one: it has no parent and no
stamp. Being a top was stamped at the start, and `sb delegate` still branches on the stamp, not
on the role or the prompt. Where each spawn lands is below. — confirmed 2026-08-09, no new tops
2026-12-17

**The dispatcher ROLE is not gated, and saying "only a top has the dispatcher role" would be
false.** `dispatcher` is a name `--role` takes like any other. The list of roles every agent
gets does not offer it, but an agent that types it spawns a child holding the dispatcher
prompt, with no stamp and a parent above it. Nothing stops that, because enforcement of what a
dispatcher is and does was rejected. The two halves are separate and both true: top-ness was
stamped by `sb start` and nothing gives it now, and the role is only a prompt. — confirmed
2026-08-14, the role list and the end of new tops 2026-12-17

**An agent starts a task only when Andrew tells it to.** His word in its chat or in an answer
is enough, and it then runs `sb new "<the job>" --title "<title>" --asked "<his exact words>"`.
The result is the same as from the New task box: a separate task with an agent of its own, which
answers to him and not to the agent that started it. The new task's timeline shows his words and
which agent started it. Without his words the command is refused, and the agent may suggest the
task with `sb ask human`. `sb` cannot check that he really said it, so this is a rule agents are
told, with a record he can see. An agent that needs help with its own task uses `sb delegate`.
Asking for the dispatcher role there is a different act and is not refused, per the entry above.
No capability string stands for any of this — see Explicitly rejected. — confirmed 2026-12-17, in
place of the 2026-08-11 rule that only a human may start one

**A fork that fails refuses the spawn and tells the parent.** It never falls back to
Andrew's own checkout. If I started the agent myself, the New task line or `sb new` tells me.
`sb new` may be run inside a worktree, and the agent it starts still forks from the default
branch. — confirmed 2026-08-09, `sb new` 2026-12-17

**Where each spawn lands.** Anything I start myself gets a new space and worktree, in a new
task or an existing one. So does a dispatcher's spawn, whatever its role. Any other agent's
spawn is a new tab in the same space, and so is everything under it, unless that spawn asks for
a worktree of its own with `--worktree new`. A dispatcher's reviewer is the one exception: it joins
the checkout it was spawned from, because a fresh worktree has nothing in it to review. A worker's
whole subtree therefore stays in that one space by default. — confirmed 2026-08-09, asking for
isolation 2026-08-23, `sb new` 2026-12-17

**A worktree belongs to a space, not to an agent.** Every agent in a space shares its worktree
and branch. A child spawned with `--worktree new` gets its own worktree because it gets its own
space: isolation never gives one agent a private tree inside somebody else's. — confirmed
2026-08-09, read-only exception dropped 2026-08-12, isolation added 2026-08-23

**There are no plans.** Switchboard keeps no plan, step, template or change record, and the
plans plugin and its planner role are deleted. The task's timeline shows how the work went, the
seven stages say how far it is, and the pull request with its one comment is the record of a
change. — confirmed 2026-12-16

**While the work runs.** No dispatcher is involved. An agent started with `sb new` has no
parent, so it asks me and reports to me directly, and the task's page shows its progress,
questions and pull requests. A dispatcher still open is just idle while its children work. It
should not be monitoring. — confirmed 2026-08-09, work started without one 2026-12-17

**When implementation finishes.** The agent that owns the work verifies the finished change in
proportion to its risk and fixes ordinary failures. A fresh reviewer then reads the current
result, under the review rules in General below. The PR opens only when that verification is
current and no major review issue remains. — confirmed 2026-08-27

**When the PR opens.** The agent that owns the work pushes, opens it, ties it to the task with
`sb task link`, and writes its one comment with `sb task comment`. The comment begins with
exactly what Andrew must do: only decisions or manual checks agents could not cover, or an
explicit statement that nothing remains. What was asked for and what changed follow, then the
verified commit with its results, the reviewed commit with its reviewer and findings, and the
risks. The pull request's timeline (see Stages below) comes last. The agent edits that same
comment when any of it changes, and never adds a second one. It remains the channel for this
review rather than handing it back through an idle dispatcher. — confirmed 2026-08-27, the
timeline's place and the comment without a plan 2026-12-16

**When the work lands, `sb` does the merge, not an agent.** Andrew's Approve button starts it,
or an agent does with `sb pr merge` when it was told to. Typed text on a merge question means
"not yet". A merge needs Andrew's approval of the current reviewed commit, or an instruction
from a parent agent that holds that authority. An approval covers one commit. `sb` waits for
the checks in the background and merges exactly that commit, without repeating tests, builds,
reviews or manual checks. It works on any repo and uses only what GitHub reports. No checks
means it merges at once. The merge method is the one per-repo setting, and GitHub's auto-merge
is not used. A failed or cancelled check, a conflict or a new commit sends the work back to the
agent with the reason, and after a new commit the agent verifies and reviews what changed and
asks again. Open major findings stay visible and unfinished. A child's own branch is folded in
before the assembled branch is pushed. — confirmed 2026-08-27, the parent's authority
2026-09-01, `sb` merging 2026-12-17

**I approve a merge on the pull request's page, and `sb` does the merging.** GitHub stays where
I judge the change, and the page copies from it. Approve merge is there for any open pull
request that is not a draft, whatever its stage. A failing check or a conflict blocks it. Other
things that deserve a second look, such as unticked boxes or commits added since Merge ready,
warn without blocking. It names one full commit and tells the agent, and nothing starts if
GitHub has a newer one. I can stop the merge, or ask for changes, which also stops it. `sb task
approve` does the same from a terminal and refuses an agent. — confirmed 2026-12-17

**Helpers close when merging starts, and `sb` closes a finished task itself.** When a merge
starts, `sb` closes the finished helpers on that pull request's branch, such as reviewers. The
main agent stays open, and so does the worker that owns the pull request. A helper with running
children or uncommitted work stays too. After the merge `sb` closes the task, but only when the
main agent said it was the last pull request when it asked to merge, or Andrew ticked "Also
close the task" when approving, and all of these hold: no other open pull request, no other
branch short of Done, no helper working, no other open question, no uncommitted or unpushed
work, and no terminal with something running. It checks them again after the merge. If one
fails, the task stays open and says why. A failed merge closes nothing. Removing the agents and
worktrees is fine and nothing is saved first, because the branch is still there. A merge Andrew
clicks on GitHub gets the same cleanup. — confirmed 2026-12-17, the tick 2026-12-18

**Cleanup follows a merge's authority, not who is above it.** Apart from the helpers `sb`
closes itself, in the entry above, a child closes when its work lands, except after a merge it
decided on its own standing authority: then it stays open until whoever is above it has
reviewed it. That holds at every level. Below that, a worker closes its children on its own
judgment and a dispatcher on Andrew's. An agent started with `sb new` has nobody above it, so
no other agent closes it when its work lands: it stays until Andrew closes it, or until its
task closes, by Andrew or by `sb` as above. Which of the two a merge was is decided by WHO
DECIDED IT rather than who typed it, and an agent that cannot tell from what it was told treats
it as the standing one and keeps the child open. — confirmed 2026-09-02, agents started with
`sb new` 2026-12-17

**A throwaway delegatee is the delegator's to close on done, without asking.** An agent
given a task that delegates a small throwaway piece of it — filing GitHub issues, a short
bounded errand, anything that produces nothing worth reviewing or opening — closes that
child the moment it reports done and simply reports the result, rather than asking whoever
is above it. It holds for whoever did the delegating. What bounds it is the KIND of work and not
the role: research, the review of a change, a change heading for a PR, or any big or uncertain
piece is not a throwaway and closes on the rules above. A delegatee that left an open question
or an unmerged branch, or whose finish is uncertain, is not this either and stays open.
— confirmed 2026-09-18

**A follow-up on a child's report is a handoff, not another relay.** A parent may report a
child's work once. It may not become the channel for the conversation about it. The first time,
it writes a short line in the child's own words and asks me what is needed, or folds it into a
synthesis. If I come back wanting more on a piece of work already reported — explain it further,
defend it, walk me through the reasoning — that belongs to the child. The parent restores the
child if needed, tells it what to explain and to `sb ask human` once it has, then reports itself
done and steps aside. I talk to the child directly from there. When I am done with it, it reports
done to its own parent as usual. — confirmed 2026-08-16

---

## Product decisions

### General

**If it needs to be known, it is known at spawn.** An agent needs to know a thing exists
and that it can call it — not specifically how to use it; it can then go in and poke it.
Agents cannot be trusted to take the initiative and work out what is available. What
needs to be known differs by agent and by role: not every plugin for every agent, and the rules
for editing code do not go to researchers and reviewers. What must be true from turn one is in
the starting text, and that text is kept short: each rule is said once, and a rule that matters
only at one moment is delivered then, by the guidance ledger below or by the command itself. The
format of the pull request comment is printed by `sb task link`, for example. — confirmed
2026-08-09, the ledger 2026-08-23, the starting text cut by 19% to 35% 2026-12-17

**How herdr actually talks to Claude.** It types into the chat box and presses enter, so
a message from sb arrives looking exactly like one Andrew typed — they are the same
thing to Claude. If Andrew is halfway through typing when a message is sent, the
half-written text goes along with it, because sb pastes and hits enter. While Claude is
working, a message is queued by Claude's own system and delivered on the next turn.
Interrupt is pressing escape on the chat window, which interrupts the model, and then
the message goes in directly without waiting. — confirmed 2026-08-09

**Every sb message is prefixed so it is clearly an sb message**, and the prefix can
carry more — the sender agent's name and the like: `[sb: from <name>]`. The channel is
the same as Andrew typing; the prefix is what tells them apart. — confirmed 2026-08-09

**switchboard is personal, for now.** — confirmed 2026-08-09

**The role list is live vocabulary, not a hardcoded prompt list.** Every agent can inspect
the configured roles, and generated text names them from configuration. Adding or removing a
configured role changes the vocabulary without another maintained prose list. The shipped roles
are `worker`, the default, `researcher`, `reviewer` and `dispatcher`. `lead`, `orchestrator`,
`builder` and `qa` are retired and work as other names for `worker`, unless a repo defines them
itself. — confirmed 2026-08-27, the shipped set 2026-12-16

**Model choice is configured and human intent must resolve reliably.** Exact configured
names and unambiguous common formatting variants resolve to the same tier. Unknown or
ambiguous names fail actionably rather than becoming accidental raw provider identifiers;
raw models remain an explicit escape path. — confirmed 2026-08-27

**We should detect failures, and can start with just telling the parent that it has
failed.** An agent with no parent shows on the board and under Needs you instead. What becomes of
half-finished work is deferred for now. One known hole to be aware of while it is: a dead
agent's half-finished edits sit in the worktree its whole space shares — or in its own, if it was
spawned isolated — and nobody owns them. — confirmed 2026-08-09, the isolated case named
2026-08-23

**How many spaces and agents are alive at once is fine as it is right now.** Nothing counts
them. The one limit is the computer being low on memory: `sb delegate` then refuses the spawn and
says why. — confirmed 2026-08-09, the memory check 2026-11-25

**There should not be too many hard guidelines and rules.** Catching the general case is
worth more than a rule for each one — e.g. a reply that was asked for and never came
surfaces through the idle state, which is enough for it to be noticed and chased. —
confirmed 2026-08-09, the reconciler's ping dropped out of it 2026-08-25 with the entry
under Explicitly rejected

**Implementation is kept coherent before normal verification.** The agent that owns the work
completes the related implementation, then runs tests, builds and agent-driven walkthroughs in
proportion to scope and risk. Early diagnostic checks are allowed when they distinguish
causes or guide implementation. Full suites are not universal and are not repeated between
related edits. It owns ordinary failures and fixes. A separate testing agent is used only for a
specialized environment, perspective or scenario that adds coverage; it is not the routine
test runner. — confirmed 2026-08-27

**Every landing change receives fresh implementation review.** The reviewer did not author the
change, and the agent that owns the work puts it up itself, in its own worktree, before it
reports done. Review breadth may have one or several facets according to risk. Findings are
major, minor or nit. Nits are omitted. A safe local unambiguous
minor fix is applied by the reviewer and named in the result. A major issue returns to the
owner and must be defensible by reachable live path, likelihood, impact and remediation
value. A rare low-impact issue does not justify a large complex fix merely because it can be
imagined. — confirmed 2026-08-27

**Intentional waiting is a runtime state, not repeated polling.** Plain waiting covers
native subagents and background work; any-child and all-child waiting cover declared
cohorts. Stall detection recognizes each declaration for 30 minutes. A causally relevant event
may wake the agent sooner. After 30 minutes the reconciler sends it one targeted prompt to
check status and either resume or declare the appropriate waiting state again. Ordinary message
content arrives with its notification when it fits, and is kept in the inbox either way. —
confirmed 2026-08-27, bounded reminder confirmed 2026-08-28, 30 minutes reconfirmed
2026-12-18

**Operational vocabulary comes from live configuration.** Supported roles, models,
capabilities, plugins and presets are generated and inspectable. Safe common
spelling and punctuation variants normalize only when they identify one target. Unknown or
ambiguous input fails with nearby valid choices. Raw provider models and ad-hoc prompts
remain explicit escape paths rather than the silent meaning of a typo. A removed command or
option does nothing except print one line naming what to use instead. — confirmed
2026-08-27, removed options 2026-12-17

**Agents should avoid blocking unless it is really needed** — blocking means `sb ask human`,
which ends the turn. The reasons are a genuine, big, behaviour-changing design question; being
stuck on running some command; being explicitly told to ask; an ambiguous instruction; going back
and forth with the agent itself; or finished work that needs Andrew's input or approval to
complete. — confirmed 2026-08-09, ambiguous instruction confirmed 2026-08-12

### Human-facing output

*Who reads it decides whether these rules apply — not which command carried it, and not
where in a task it happens. Covered: the message written before `sb ask human`, the parts of
the question itself, a reply to something Andrew typed, a write-up or progress update he asked
for in the pane, any back and forth with him, and an `sb done` summary whose parent is him. His
words on the session write-up that prompted this: "that was just a summary i asked for the entire
session, not sb done, but same should apply". Not covered: what only another agent reads — `sb
tell`, a summary a parent agent reads, task text sent to a child. — confirmed 2026-08-14, the
parts of a question 2026-12-17*

**Skimming it is the test.** Andrew skims. He is not fixating word by word checking that
each claim is correct; he is trying to get the idea. So a message passes if skimming it
conveys the right idea, and fails if he has to reread it word by word to get there —
however accurate it is. This is the primary rule and the rest serve it. Prefer bullets,
lists, nested lists and diagrams — things that can be visually skimmed — and break into
sections where it helps. One idea per bullet: a second independent point is a second
bullet, not the same one stretched with a dash or a semicolon. And several short items that
belong side by side — PRs, files, names — get a line each, or a table where they share the
same fields, never one crowded line. — confirmed 2026-08-14, superseding the 2026-08-09
rule that listed what a message must say; one idea per bullet and no crowded lines
confirmed 2026-08-16

**Skimming happens down the message, not along the line, so the message needs places for
the eye to stop.** The complaint was two halves — "too much line wrapping, not enough
spacing" — and devices are only the first. What is wrong with a wall is the wall: runs
that never break, paragraphs that wrap into a slab, one idea running into the next with
no gap. Length that cannot be cut can still be broken up, and whitespace is what makes a
long message survivable rather than decoration. A property the message has to have, never
a layout — which supersedes "without overdoing the spacing". — confirmed 2026-08-14

**What goes in is decided by the reader's next move, not by a checklist.** If removing
something would not change what he does next, cut it. There is no ordered list of things
to include: a list of inclusions with nothing saying when to leave something out gets
optimised for completion instead of for the reader. — confirmed 2026-08-14

**Restating the task stays, at one sentence.** It reorients him, so it is
unconditional — not "if the context is unclear" — and it is stated once. Instructing it
in seven separate places across the protocol and role files is what turned one sentence
into a ritual paragraph. — confirmed 2026-08-14

**A message that ends in a question to Andrew closes with "Where we are now".** Its own header,
one line under it, twenty words at most and the header not counted: what the overall task or
topic is, and which of the seven stages it is at — Clarifying, Investigating, Building, In review,
Merge ready, Merging or Done. What each one means is under Stages below. It is a different job from
the restatement above, which says what was asked and not where the work stands, and it sits
at the end because that is the last thing read before the turn ends. — confirmed 2026-08-16,
the stage names 2026-12-16, Merging 2026-12-17

**Compression is checked for meaning, not only for size.** A real failure: "a child forks
from the branch its parent is on" was shortened to "only when the parent has its own
worktree" — a different rule, and one that carved out the exact case causing the bug
being reported. Andrew would have approved it and the bug would have survived. The danger
is the skimmed idea being wrong, not a word being imprecise. — confirmed 2026-08-14

**Options must be comparable without re-reading, and the seam between what is being asked
and what is recommended must be visible without reading either.** Three options each
written in a different shape made him parse each one separately instead of comparing
them; options that differ in content but not in shape compare at a glance. This is a
property the message has to have, not a layout to copy. — confirmed 2026-08-14

**Telegraphic register is allowed on scaffolding, and it is the smaller lever.** Andrew
reads faster in clipped, "caveman" phrasing and wants it partially applied. Drop
articles, copulas, hedges and filler freely. Never drop a preposition, a comparative, or
any word doing disambiguating work — `a`/`the` where it distinguishes, `will`/`may`,
`and`/`or`. Real breakages: "raise gone_grace 287s" does not say to 287 or by 287; "waits
5 min declaring a target gone" lost its `before`; "child forks parent branch" has three
readings. Shape is a bigger lever than register — which is worth saying, because it stops
agents reaching for register first. — confirmed 2026-08-14

**Almost none of this may be turned into something to copy.** No template, no worked
example, no "here is what a good one looks like". The two exceptions are the length aim
below and the one section named above, "Where we are now"; there is no other fixed section
list and nothing else to reproduce. Anything an agent can pattern-match and reproduce
collapses every message into one shape and gets gamed on length instead of judgement. —
confirmed 2026-08-14, the two exceptions 2026-08-16

**A rough length aim, not a limit to hit.** Bullets run short — a plain fact in around ten
words, something genuinely more tangled up to about twenty — judged by feel, not counted or
labelled. This trades away the airtight version of the entry above, because the stated cost
of no aim at all (bullets Andrew cannot skim) is worse than the cost of a loose aim
occasionally drifting long. What it does not trade away: nothing here is a template, a
worked example, or a category to sort a bullet into before writing it. It is the same
instruction Andrew gives by hand — "depends how complex, sometimes ten words, sometimes
twenty" — asked of the agent instead of decided for it. — confirmed 2026-08-16

### Dispatchers and task owners

**The hierarchy, and what a dispatcher sits above.** An agent started with `sb new` is at the
top of its own tree, in a worktree of its own, and answers to Andrew. Its helpers are below it,
and theirs below them, to no fixed depth: unlimited levels are allowed, but stupid levels of it
are not wanted and have not been observed. A dispatcher still open is one level higher. It is
above spaces and worktrees, its scope is the whole of its own tree, and it does not hold the
right to write files git tracks — see the entry on its fixed set below. — confirmed 2026-08-09,
hierarchy restated 2026-08-14, the capability half 2026-08-23, agents with no dispatcher above
them 2026-12-17

**One space per repo, and everything else nested under it.** That is what the herdr UI
should show. The exception is a dispatcher still open, which has a single space of its own.
An agent started with `sb new` gets its space under the repo like any other. — confirmed
2026-08-14, the dispatcher's space narrowed to those still open 2026-12-17

**Where that model can bend, and it is deliberately left bending.** herdr picks one pane
already sitting in a repo's folder to serve as that repo's group parent. A dispatcher's
home is in that folder, so a dispatcher is a candidate like any other pane. In practice
Andrew's own manually opened pane on the repo has always been picked first, so dispatchers
have stayed separate — the other outcome has been seen once, in a throwaway clone, and
never in the live fleet. If a dispatcher were picked, that repo's space would *be* the
dispatcher, and every worktree agent for the repo, including other dispatchers' children,
would nest inside it. Nothing breaks functionally; the view is muddled. The only real fix
is a small flag in herdr, which Andrew has chosen not to take; the alternative of moving
dispatchers outside the repo would mean separating a dispatcher's home from the repo it
dispatches into, which `sb start` never supported. So this is a known limitation,
not pending work. — confirmed 2026-08-14

**A dispatcher only dispatches; it does not interpret the engineering solution.** It decides
which repo and task the text belongs to, how many jobs it holds, and who owns each. It never
rewrites Andrew's words, and it passes no questions or reports on, because it is gone before
the work starts. It asks only when the text could mean two different jobs, continues work it
cannot find, or belongs in another repo, and never how to do the work. Closing, renaming,
moving and approving are not done from the box: the answer names the button that does it.
Research, direct and shaped paths are task-owner judgments after context is gathered, not
categories Andrew must choose before a context-free dispatcher can act. Choosing who owns
the work never decides how that owner must solve or decompose it. A dispatcher still open
does not interpret either. It asks only when a missing decision materially changes the owner
or its authority, and it does relay: it passes Andrew's words to a child and puts that
child's first report in front of him. — confirmed 2026-08-27, the single call that relays
nothing 2026-12-17

**A delegation brief goes to `.switchboard/briefs/<name>/brief.md`.** A task argument
cannot carry a newline, so an agent handing on an ask longer than one line writes
it to a file and spawns with a one-line task naming the job and that path. That directory
is gitignored and symlinked into every worktree, so the brief stays off `main` and the one
path reads the same from the child's tree as from the writer's. It used to be `notes/`,
which is tracked — about 48 briefs were committed to `main` in two weeks as a side effect.
Convention in the prompts, with no `sb delegate` flag behind it. — confirmed 2026-08-16

**A brief defines ownership, not the receiver's internal procedure.** It states the
objective, broad but firm scope, constraints, acceptance conditions, evidence expectations
and ownership boundary. It names files or commands only when they are load-bearing. The
receiving agent gathers context, reasons about alternatives and chooses the detailed method.
Related edits remain one coherent assignment unless isolation, specialization or genuine
parallelism justifies a split. — confirmed 2026-08-27

**Work that belongs in another repo is a question first, and one click then starts it there.**
When the text is clearly about a repo other than the one selected, nothing starts until
Andrew picks: start it there, start it here, or cancel. Picking the other repo runs `sb new`
in that repo, so the agent is in that repo's own space and store and can continue a task it
already has. The box only knows repos `sb` already runs in; setting one up is still his. A
dispatcher still open asks and starts nothing, because no agent can put an agent in another
repo (see Open: real cross-repo dispatch does not exist). This is a separate thing from the
grouping limitation above, and the two should not be run together: here the work was in a
repo switchboard had never been set up in, and an agent with no way to root a child there
forked a worktree of *this* repo instead and appeared in this repo's space. Nothing was
adopted by anything; an agent was simply in the wrong repo. — confirmed 2026-08-14, the one
click that starts it there 2026-12-17

**Shared placement does not determine decomposition.** Children share their parent's worktree by
default, so overlapping concurrent writes must be avoided, serialized or isolated. The parent
first chooses coherent outcome boundaries; it does not create children merely to assign
disjoint files. `--worktree new` remains the per-child escape hatch when overlap or
independent integration justifies it, and `sb merge` folds that branch back. — confirmed
2026-08-27

**Not every level gets a worktree of its own — the shared model is the one Andrew means.** An
agent started with `sb new` and each of a dispatcher's children get a worktree and a space of
their own. Everything below that shares the worktree and branch above it, unless one spawn asks
for its own. He had earlier described every level as isolated, and has said plainly that he meant
the shared model. No collision between siblings editing the same file had been observed in this
repo when he confirmed this, which is the record's silence and not a failed attempt to provoke
one. — confirmed 2026-08-14, the per-spawn escape hatch built 2026-08-23, `sb new` 2026-12-17

**A task owner owns the requested outcome and may perform every ordinary part of it.** It may
investigate, read and edit the codebase, design, implement, verify, integrate, communicate
with Andrew and land the work within its authority. It delegates only when independence,
specialization, useful parallelism, extensive research, review or genuinely separable scale
earns the coordination cost. Review is always assigned to a fresh agent; other delegation is
optional. — confirmed 2026-08-27, any task owner in place of a lead 2026-12-16

### Capabilities and isolation

*What an agent may DO, and where its children land. The first is a live per-agent set. The
second is the `is_top` stamp and what the spawn asks for, as the CUJs above say. — confirmed
2026-08-23*

**Roles are guidance, not permission classes.** A role gives an agent its prompt and its model
tier. Every role, shipped or a repo's own, is seeded with the whole capability set, so any agent
may delegate, isolate a child and edit, and nothing is refused because of a role. The checks are
still there and read a live per-agent set of capability strings: `spawn`, `fork`,
`write-tracked` and `dispatch`, plus any a repo adds. Nothing checks `dispatch`. An agent whose
set lacks `spawn` is refused when it delegates, though no role leaves it out now. A spawn gives
the child its role's set, whatever the spawner holds. — confirmed 2026-09-18, in place of
2026-08-23, 2026-08-31 and 2026-09-08 entries that seeded each role differently

**The top dispatcher's capability set is fixed, and it holds no `write-tracked`.** It is
the one set that is not a role's: not editable by a repo's role files and never the target of a
grant. It holds `spawn`, `dispatch` and `fork`, and it does not hold the right to write files git
tracks, because it works over a person's own main checkout. This follows the stamp and not the
role: a non-top agent given the `dispatcher` role is an ordinary agent with that prompt. —
confirmed 2026-08-23, against the merged code

**`sb grant` is how an agent gets a capability it was not seeded with.** Since every role is
seeded with all the shipped ones, that now means mostly a string a repo added. It is one shot and
lifetime-scoped: `cleanup` ends the grant and `restore` starts a fresh lifetime from the stored
seed. The refusals are the design: an unknown capability string, a grant to oneself, a grant
outside the granter's own subtree, a grant to the top, and one the granter neither holds nor may
pass on. `--delegable` gives only the right to grant it on, not to use it. The subtree rule is
checked at the moment of granting and not afterwards, so a later promote may move a granted agent
under one that never authorized it. `sb status` marks a set that differs from the role's, on the
agent's row and on every row above it. — confirmed 2026-08-23, what `--delegable` gives narrowed
2026-09-08, every role seeded with all of them 2026-09-18

**Isolation is asked for per spawn, and `sb merge` is the way back off it.** `sb delegate
--worktree same|new|<name>` decides where a child works: the caller's checkout, a worktree
and branch of its own, or a workspace that already exists. `same` is the default below a
dispatcher, and the rules are under **Where each spawn lands** in the CUJs above. `sb merge
<child>` folds one finished child's branch into the caller's own branch, in the caller's own
checkout, called as each child finishes rather than saved up. It is assembly and not
landing: it never pushes, never touches `main` and opens no pull request, so it clears no
gate and bypasses none, and one PR at the end survives for free because every child folds
into the same branch. It refuses on a dirty checkout rather than stashing, since the caller's
other children may be working in that same checkout and their uncommitted work is not the
caller's to move. A real conflict spawns one integrator for that one merge, and the caller
carries on with the next child against the result. — confirmed 2026-08-23, against the
merged code, one option for placement 2026-12-17

**An agent's parent is mutable, and `sb done --preserve-children` is the one thing that
moves it.** `parent` is read through a thin resolver at the point of use, so `done` mails
and `cleanup` scopes on whoever an agent reports to now rather than on a copy of the state
at spawn. Promote re-homes an agent's live children onto its own parent in the same
transaction as its own report: they rise one level and the promoter drops out of the chain.
The case it is for is an agent that finds the job is bigger than it was given — a
researcher spawns the worker the work actually needs, hands its findings over as the brief,
and finishes with `--preserve-children`. It takes no capability and there is no topology
capability string at all, because it re-homes your own children onto your own parent and
those children were already that parent's descendants: nobody gains authority over anybody
new, and the promoter gives up its own reporting line as part of finishing. The one refusal
is structural rather than a permission — the top may not promote, since that would leave
its children parentless and unhook the fleet from the row everything else resolves against.
It is a different thing from the reporting handoff under CUJs, which moves a conversation
and leaves the tree where it is. — confirmed 2026-08-23, against the merged code

**A researcher hands execution over in one of two shapes: a child of its own, or a sibling its
parent spawns.** It may spawn the worker that does the work as its own child, and needs no grant
for that. Or it asks its OWN parent to spawn that agent as its SIBLING instead: Andrew approves
that dispatch himself, and the researcher is closed by its parent once the sibling is up and
working — a close tied to the sibling existing, and not to whether or when that sibling's own PR
later merges. The second shape is not the promote above: `--preserve-children` re-homes the
researcher's own EXISTING children, whereas here the parent spawns a NEW agent and no child
moves. A researcher that simply finishes stays open by default, for follow-up, with no
staleness rule and nothing that expires: Andrew closes it when he wants it gone, or `sb` does as
a finished helper or with its finished task. — confirmed 2026-09-02, no grant needed 2026-09-18,
`sb` closing it 2026-12-17

**Guidance is a ledger of situational rules, delivered at the turn they apply to.** A rule
is data — `defaults/guidance.toml`, joined with a repo's own and re-read every turn, so an
edit reaches agents already running — keyed by role, by the `sb` verb just run, by the
agent's live capability set, and by deterministic facts the store can be asked about. There
is no free-text condition and nothing that asks a model whether a situation applies. It
rides the `UserPromptSubmit` hook that already exists, so it reaches an agent that never
talks to sb at all, and when nothing matches nothing is printed. It is SUBTRACTIVE: a rule
that moves here is deleted from the spawn prompt, because a rule in both places is paid for
twice and drifts. Reminder-shaped rules move; identity and orientation prose does not,
since it has no later turn to wait for and must be true from turn one. A ledger that only
grows is the failure mode, so rows are pruned against how often they have actually changed
what an agent did. — confirmed 2026-08-23, against the merged code

**`write-tracked` is one instance of a repo-configurable side-effect class, not a rule of
its own.** `[capabilities.side_effects]` names the capability strings that stand for an
action producing a side effect sb mediates, and says which sb-mediated boundary each is
checked at: `sb merge` refuses a child that does not hold it, `sb done` only flags. Every role
holds `write-tracked`, so today that check refuses nobody on account of a role. A repo
whose dangerous act is a deploy rather than a tracked edit mints its own string there and
gets the same gate, the same subtree-scoped grants and the same fail-closed path with no
structural change anywhere. It is NOT a security control and must not be built as one:
there is no filesystem chokepoint anywhere in sb, so every instance of the class is a
post-hoc check on the sanctioned path, and an agent with its own `git` can push a branch by
hand. — confirmed 2026-08-23, against the merged code

**A Codex agent can commit in its own worktree.** Codex runs its agents in a sandbox, and a linked
worktree keeps its git data outside its own folder. The sandbox may therefore also write that
worktree's own git folder, and no other worktree's. It is set for every Codex agent at spawn,
because Andrew wanted a lasting fix and not a one-off. — confirmed 2026-12-17

### Tasks

**A task is something I asked for.** It holds its agents, pull requests, issues, questions and
files. There are no nested tasks: one task may have several pull requests, and a pull request
belongs to one task. An agent and everything under it are always in the same task, and a
dispatcher still open is in none. Follow-up work joins the same task in most cases. An agent
names its task if it has no title, and keeps the title current with `sb task rename`. — confirmed
2026-12-16

**`sb task link` ties a pull request, an issue or a file to the task.** The agent that opens a
pull request runs it right after. If it forgets, `sb` links the pull request by itself when its
branch belongs to exactly one task. The link is saved, so it outlives the agent. GitHub stays the
authority on the pull request itself. — confirmed 2026-12-16

**A task leaves the list when I close it, or by itself.** By itself means its last agent is closed
and no pull request or question is open, or `sb` closed it after its last pull request merged, as
the CUJs above say. An agent reporting done, or crashing, is not closed. Closing a task first shows
what goes with it, then closes its agents and its terminals and withdraws their questions. It never
merges or closes a pull request and never forces a worktree or a branch away. New work in a
finished task puts it back on the list. — confirmed 2026-12-16, its terminals and `sb` closing it
2026-12-17

### Stages

**Seven stages say how far along a task or a pull request is. Agents set them, except Merging,
which only `sb` sets.** — confirmed 2026-12-16, Merging 2026-12-17

- **Clarifying.** Working out what is being asked.
- **Investigating.** Reading, measuring or designing. Waiting for a design to be approved
  counts.
- **Building.** Making the change and checking it.
- **In review.** A fresh agent is reading it.
- **Merge ready.** The review passed, and only Andrew's checks and his yes are left.
- **Merging.** `sb` is merging it, or waits for its checks.
- **Done.** Merged, or the report was delivered.

A stage blocks nothing, and Merge ready is not permission to merge. A stage belongs to a branch in
a task. Any agent working on that branch can set it, the latest one wins, and it can go back and
forth. The agent the branch was made for, or was handed to, must name the stage when it asks Andrew
something, finishes, or starts a helper, and the command is refused without one. The stage given
with a new helper is for the branch that helper works on. Between those, `sb update` adds a line to
the timeline and can change the stage. A pull request shows its branch's stage: opening one changes
nothing, and merging it on GitHub sets Done. The task shows the stage of the part an agent named a
stage for most recently, among its open pull requests and its branches that have none. Naming the
same stage again counts, and a stage only assumed does not. A part that is Done does not make the
task Done while another part is unfinished. In the list of tasks on `sb web`, a task with more than
one such part stacks the bars of three of them beside the task's stage: the task's own on top, then
the newest of the rest. A branch no agent gave a stage, such as a coordinating agent's own, does
not count while another part is unfinished. An agent that gives its pull requests a stage gives it
to its own branch too, when that branch has no open pull request, was last given a stage before the
first of those pull requests was linked, and is not Done, so an empty branch does not show an older
stage than its pull requests. A pull request is assumed to be Building only when no agent gave its
branch a stage, or the last work on that branch was already Done.

A question asked at Merge ready that links pull requests is about those pull requests. Approving
the merge also answers the question, once nothing else in it waits for approval. `sb web` shows
one item for each pull request, with the question inside it, and not the question as another
item. Once a merge has started, the pull request leaves Needs you. A draft cannot be approved,
so there the question stays an item of its own. — confirmed 2026-12-17, the empty branch
following its pull requests 2026-12-18, in place of the stage belonging to the main agent until
a pull request took it over; the task following its newest part 2026-12-18, in place of the
part furthest behind

The timeline is the dated record of what happened, newest first. A task's timeline on `sb web`
groups its entries by branch, in boxes that open and close, with the branch created last on top.
A box holds its branch's updates, stage changes, questions to Andrew, finish reports, and events
`sb` sees itself, such as a merge. A stage change says the new stage first, in that stage's
colour. What an agent did on a branch another agent owns is indented, unless it changed the
stage, and such a helper finishing is not a stage change. What belongs to no branch stands
outside the boxes, and how the task was created is at the very bottom. A question says whether it
was answered, never what Andrew answered.

A pull request's timeline holds its branch's entries in the same order, with a helper's result
under the entry that started it. On GitHub it is a plain list, and it may be public: it has the
questions to Andrew, why a merge stopped and what helpers reported, but never his answers, his
approvals or what he typed. It sits at the bottom of the one comment described under **When the PR
opens** in the CUJs above, never in a second comment. — confirmed 2026-12-18, in place of a pull
request's timeline with only its updates and stage changes

### Scope

**Siblings are not invisible to each other; any other dispatcher's entire tree is
invisible.** Across that boundary agents cannot `sb tell` or anything else. It now applies
only to dispatchers still open. Everything I start myself in one repo is one group with no
boundary inside it: every agent started from the New task box or with `sb new`, in any task,
and everything under them. Those agents can message each other, and a message from an agent
in another task is labelled with that task. Separating two subtrees inside one dispatcher's
tree is not something we have to do. — confirmed 2026-08-09, agents I start myself
2026-12-17

**Only agents have the scope constraints.** The board is shared, and from it Andrew
crosses freely into any tree. The New task box acts as him, so it reaches any task too. —
confirmed 2026-08-09, the box 2026-12-17

**Agents the dispatcher spawns directly are owned by it — no other agent owns
them — and they answer to it.** They can talk to each other, but they should not: keeping
it simple is the point. That set can grow without it spawning anything: a child finishing
with `--preserve-children` hands its live children up to whoever it reported to. Nothing
takes one away, and nobody outside its tree ever gains one. — confirmed 2026-08-09, the
promote case added 2026-08-23

### Interface

**`sb web` is the one place I need for running switchboard.** Everything I used to do in herdr or a
terminal can be done on the page, and herdr keeps running underneath. `sb web` starts herdr if it
is not running, and after a restart offers to bring the agents back. It does not start itself at
login, and it is mine: an agent that runs it is refused. — confirmed 2026-12-17

**Each window shows one repo.** I switch repos from the top left or open another window. Needs
you shows that repo, and the repo button counts what waits in the others. — confirmed 2026-12-18

**Clicking an agent puts me with it.** It opens on its Conversation, with its real Terminal one
click away. The terminal is the same one herdr shows, and menus, permission popups and slash
commands are answered there. A task has its own terminals, and a Terminals page lists those that
belong to no open task: this repo's, with Elsewhere in every window. I can stop, close and bring
back an agent from the page, and closing first says what goes with it. A repo `sb` does not know
yet is opened from the page too. — confirmed 2026-12-17, this repo's terminals 2026-12-18

**Needs you, Tasks and New task stay on the left in every view.** Only the button in the top bar
hides them. The views are the Workbench,
Track, Terminals and Stats. Any panel can fill everything except the left side, and Esc goes back,
except in a terminal, where every key goes to the terminal. Track shows progress only: no
questions and no agent. "Needs you" is the one strong colour. I order the tasks, size the
panels, and pick light or dark and four colours, and the browser keeps all of that. — confirmed
2026-12-17, the tasks alone 2026-12-18

**The stats show only what was measured.** A number that cannot be read is left empty and never
shown as 0. Reading them must stay light on the computer, and the text of conversations never
leaves it. Cost is at list prices and says it is not a bill. The page can stop only processes left
running by closed agents: it asks them to stop and never forces them. The usage limits for Claude
and Codex are in the top bar, with details on a click. — confirmed 2026-12-17

**A question about how something looks links a page that shows it.** The agent makes a Claude
artifact, or a ChatGPT Page from Codex, and passes it with `--link`. If the answer is a setting,
the page has the controls, the chosen values as text and a button that copies them. If it cannot
make a page it says so and describes the choices in words, and it makes none when a sentence is
enough. On the question card, the choice I pick and the note I type are separate, and both are
sent. — confirmed 2026-12-17

**Every single view I see in herdr that is made by sb — `sb new`, dispatchers, agents, etc. —
needs to be a split pane with `sb board`.** A terminal opened from `sb web` is a plain shell
without one. — confirmed 2026-08-09, `sb new` in place of `sb start` and terminals opened from the
page 2026-12-17

**`sb board` stays as it is right now.** It shows the full tree with its nest structure;
an archived agent shows collapsed, which it already does. Clicking an agent's name in
the tree brings that agent into focus automatically — it is like a fake UI to move
around quickly. That is all it needs for now; the rest of what it has works fine and
auditing it comes later. — confirmed 2026-08-09

**A plugin may draw its own section on the board.** A `board.py` beside the plugin is handed the
rows of each worktree group, and the board draws what it returns under a heading of the plugin's
own naming. No shipped plugin has one now that plans are gone. — confirmed 2026-08-17, the plans
section gone 2026-12-16

**Nothing focuses on spawn.** `sb start` was the one exception, and it starts nothing now.
Clicking a name on the board is navigation, not a spawn, and does bring that agent into
focus. — confirmed 2026-08-09, the exception gone 2026-12-17

**When something needs me, Needs you in `sb web` shows it, and so does the board.** What puts it
there is `sb ask human`, a pull request at Merge ready, an agent waiting at a menu, or an agent
that is stuck. There should be no alerts, in the browser or from herdr. The page has none, but
main does not meet the herdr half yet: `sb` still raises a herdr notification when an agent asks
me something, or reports done with no parent. — confirmed 2026-08-09, Needs you in `sb web` and no
alerts 2026-12-17, the gap found in the code 2026-12-18

### Commands

**`sb delegate` works out where a spawn lands, and `--worktree` is the one flag that
overrides it.** The rules are under **Where each spawn lands** in the CUJs above. — confirmed
2026-08-27, one flag 2026-12-17

**The agent that spawned a child cleans it up, and it should do this aggressively** — probably
literally every agent that is done, with the exceptions under **Cleanup follows a merge's
authority, not who is above it** and **A throwaway delegatee is the delegator's to close on done,
without asking** in the CUJs above. Cleaning up an agent always cleans its children. `sb cleanup
<name>` closes the finished ones with it. A finished child that has to stay open, because of an
open question for example, is skipped and named, and the rest still close. If the agent itself has
to stay open or a child is still working, nothing closes unless `--force` is given. An agent
started with `sb new` has nobody above it: Andrew closes it himself or closes its task, or `sb`
closes it with its finished task. A dispatcher still open never sweeps on its own judgement. It
closes children when Andrew tells it to, and when a child reports its task fully done it may ask
him to approve closing it. Work he merged himself needs no second ask. The automatic worktree sweep
below is not an exception: it closes whole workspaces rather than agents, and only where every
agent has already finished. — confirmed 2026-08-09, the dispatcher half 2026-08-15, the sweep's
place in it 2026-08-16, agents with no dispatcher above them 2026-12-17, `sb` closing a finished
task 2026-12-17, plain `sb cleanup` taking finished children 2026-12-18

**`sb done` keeps the agent open.** It is just a status update and a message for the
parent, which then decides whether to close it. It uses the default
delivery mode, so an idle parent is woken when a child finishes rather than
monitoring. When other children may finish at the same moment, the doorbell is held briefly
and rings once for all of them. With no parent above, the report is for Andrew and shows on the
task. — confirmed 2026-08-09, delivery corrected against the code 2026-12-17

**Cleanup closes the agents, closes the tab, and closes the entire space and deletes the
worktree if everything else is closed too.** Pushing first is a convention and not a gate here:
`sb cleanup` and `sb workspace close`, both typed by hand, still delete a worktree holding
unpushed commits. The automatic sweep below and `sb` closing a finished task are the two paths
where landing is a rule rather than a habit. — confirmed 2026-08-09, the convention separated
from the sweep's rule 2026-08-16

**A board sweeps the fleet's worktrees twice an hour, at :00 and :30 on the system
clock.** A worktree goes only when nothing is left to lose: no live agent, nothing git can
see uncommitted, its commits merged or pushed — or the only unpushed ones docs-only, which
`DESIGN-TRUTH.md` is never part of — and quiet for over a day on both clocks, last agent
activity and last commit. Landed means merged **or** pushed, because origin is the bar,
and it is read off this machine's repository with nothing asked over the network, so a
branch pushed and never fetched back still counts. Docs-only is decided by path — a `.md`
anywhere, or anything under `notes/`, `design/`, `learnings/`, `research/` — never by
reading what a change really is. Every unknown holds: a git that will not answer is not
evidence that there is nothing to lose. Exactly one board sweeps per tick, and no board
running means no sweep, which is the accepted cost of having no daemon. Every worktree
deletion is `sb workspace close`'s, gates and all; the repository's own checkout and the
space the sweep is standing in are never candidates; and the gate answering "is anything
live in there" counts any process of Andrew's own sitting in the directory, agent or not,
which is deliberately left as it is. Ignored content does not hold a worktree back from a
sweep the way it holds back a close typed by hand — every worktree here carries
`__pycache__` and the like, so refusing on those would not be a conservative sweep but no
sweep at all — while work git can see holds one open unconditionally. The sweep takes rows
as well as directories: a workspace row whose checkout is already gone is swept too, and a
retired row is deleted outright along with the agent rows filed under it — what that costs
is under `sb restore` below. Everything held back is named with the reason, every half
hour, and that list is the half of this a person reads. `sb sweep` is the same run typed
by hand, and it is the human's: an agent asking for it is refused. — confirmed 2026-08-16,
the rows 2026-08-25

**`sb status` is for agents; `sb board` is Andrew's view of the tree.** A soft
convention about what each is for, not an enforced gate. — confirmed 2026-08-09, soft
rather than gated confirmed 2026-08-12

**There is `tell` only. No agent ever waits on another agent.** `tell --needs-reply`
inserts a static prompt saying you must reply to that agent at some point, since it is
waiting for a reply. `sb ask` to an agent records a question that stays open until it is
answered, and the asker does not wait for that either. — confirmed 2026-08-09, `sb ask`
2026-08-27

**`sb tell` has two delivery modes.** — confirmed 2026-08-09, the when-idle mode removed
2026-12-17

- **next turn** (the default). The doorbell is sent instantly; the agent's own system
  queues it and delivers it at its next turn boundary — the same as sending a message to
  Claude while it is working. It waits for nothing and cancels nothing.
- **interrupt.** Injected mid-turn, cancelling what the agent was doing. Used when we
  need to change course, or the agent is doing something wrong.

**A doorbell is checked afterwards, and rung again if nothing shows it landed.** herdr
pastes the text and presses Enter, and under load the paste lands while the Enter is
dropped — every layer above reports success and the message is stranded with nobody aware.
So a doorbell is no longer sent once and left: about 45 seconds later, housekeeping looks
for a submission in the recipient's own transcript, and re-sends the doorbell when it
cannot find one — a notice to read the inbox and never a blind Enter, which could submit a
half-typed line of Andrew's or answer a modal. It runs off everybody's turn, so the sender still
waits for nothing, and after a couple of repairs it gives up and says so. — confirmed 2026-08-16,
superseding the 2026-08-09 reading that a doorbell was sent once and never checked

**`sb tell` is for agents only, both ways round.** Andrew does not use it — he writes in the
message box on `sb web` or types directly into the session — and it cannot address a human.
Anything needing a human is `sb ask human`. — confirmed 2026-08-09, the message box 2026-12-17

**An agent asking Andrew something writes the whole message in the chat first, then calls `sb ask
human`.** He reads either that chat message or the question's parts on `sb web`, so each must be
enough on its own, and both are written to the human-facing output rules. The question itself is
one short line, and the flags carry the rest: what the work is, the context, what happened since
he last replied, what waits on the answer, the options and the recommended one, and any link. —
confirmed 2026-08-09, the parts shown on the page in place of a `why` he never saw 2026-12-17

**After Andrew answers a question, the agent just continues.** It is woken when he answers on `sb
web` or with `sb answer`, and nothing else closes the question. If he answers by typing into the
session, the agent closes its own question with `sb withdraw` and carries on. — confirmed
2026-08-09, the question closed by its answer 2026-12-17

**A parent is not told that its child asked Andrew something.** It is not needed: that is more
layers and more out-of-sync problems, and the page and the board already show it. — confirmed
2026-08-09

**A child with an open question is not cleaned up.** `sb cleanup` refuses it unless `--force` is
given, and closing it withdraws the question. — confirmed 2026-08-09 as a rule left to judgment,
the refusal corrected against the code 2026-12-17

**`sb inspect` is for looking at an agent's pane from a terminal, and it should show more tail —
like 100 lines.** Andrew reads a question on `sb web`. — confirmed 2026-08-09, questions read on
the page 2026-12-17

**`sb restore` is gone if the worktree is gone.** Aggressive cleanup therefore destroys
it, and so now does the sweep, with nobody typing anything — both accepted: the push is
the recovery path for the work, not restore. What the sweep costs is bounded by the rules
it deletes under, since it only ever reaches a worktree whose commits are on origin or are
docs-only, and a swept branch's ref is deleted with `git branch -d`, which refuses an
unmerged one. The agent rows under a swept workspace go with the workspace, so their
`sb restore` and their `sb inspect` history go with it too. So a sweep costs a checkout,
its restore, and that history — never a commit. — confirmed 2026-08-09, the sweep 2026-08-16,
the agent rows 2026-08-25

**`sb inbox --peek` stays, and it must be clear that once a message is read it will not
be brought up again.** — confirmed 2026-08-09

**A workspace forks from `origin/main` by default.** That is what `sb new` does. A child given a
worktree of its own forks from the branch its parent is on, so it starts with its parent's
commits, and from `origin/main` when that branch is `main`. — confirmed 2026-08-09, the parent's
branch corrected against the code 2026-12-18

**The task owner pushes and opens the PR, and only the merge is gated.** The task owner may push
and open the PR after implementation, applicable verification and fresh review are complete. The
merge follows **When the work lands, `sb` does the merge, not an agent** in the CUJs above. `sb
merge` is a separate act: it folds an isolated child's branch into the caller's branch and reaches
no push, `main` or pull request. — confirmed 2026-08-27, only the merge gated 2026-09-01

**`sb workspace new` is deleted, provided the other commands cover it fully and it is
clear how to use them.** — confirmed 2026-08-09

**`sb log` is likewise for agents rather than Andrew — also soft — but it stays, it
could be useful.** — confirmed 2026-08-09, soft rather than gated confirmed 2026-08-12

**`sb presets` needs a parameter to list, and one to apply the prompt to the current
chat or just read it.** Picking a preset should inject a prompt: sb pastes it in, the
same path as any other message. This must be known to all sessions. — confirmed
2026-08-09

**`sb models` is fine as it is.** — confirmed 2026-08-09

**Andrew will never call the spawn and lifecycle commands himself, other than `sb new`.** What is
his is `sb web`, the board and the session he types into. `sb sweep` is his rather than an agent's
and does not change that: it is the board's own housekeeping run by hand, and the board runs it
without anybody typing it. — confirmed 2026-08-09, `sb sweep` placed against it 2026-08-16, `sb
new` and `sb web` 2026-12-17

---

## Explicitly rejected

*Ruled out, so they stay ruled out. The decision each one came from is in Product
decisions; this is the list of what no longer exists.*

**The human inbox — 100% removed.** It is confusing, and Andrew cannot see the messages. Needs you
on `sb web` is not one: it lists open questions and merges, and nobody can send it a message. —
confirmed 2026-08-09, Needs you placed against it 2026-12-17

**The reconciler's nudge to an agent that went quiet.** A loop pinged every agent whose
turn had ended without a report or a question, telling it to do one or the other. It
fired five times in the fleet's entire history and never once changed an outcome. A stall still
shows on the board and under Needs you, and stays there for a person to act on; nothing speaks to
the agent about it. The loop itself still confirms a dead pane and tells its parent. This
rejection is for ordinary silent agents. It does not include the one-time reminder, after 30
minutes, earned by an explicit `sb waiting` declaration. — confirmed 2026-08-25, superseding the
2026-08-09 rule that a reconciler pings an idle agent, narrowed 2026-08-28

**A synchronous question between agents.** `sb ask` and `tell --needs-reply` are asynchronous:
nobody blocks another agent's turn waiting for an immediate response. — confirmed 2026-08-27

**Polling as waiting.** Intentional waiting is recorded once and woken by the relevant
background, any-child or all-child condition. Repeated status or inbox turns are not the
waiting mechanism. — confirmed 2026-08-27

**`sb interrupt` as a verb.** Interrupting is a delivery mode of `tell`. — confirmed
2026-08-09

**`--keep`, `--ephemeral`, `--include-kept`, `--leave-children`.** Cleanup is the parent's,
and it should always take the children. — confirmed 2026-08-09, worded as the parent's rather
than the lead's 2026-08-15, since a dispatcher now closes on Andrew's say-so

**Hard tool-layer enforcement of what a dispatcher may do.** No gate, no blocked verbs: a
dispatcher legitimately writes a handoff file and legitimately reads one, and a rule that
cannot tell those from doing the work would either block the job or wave the work through.
A well-written prompt is judged sufficient. The capability set that arrived later did not
reopen this: there is no filesystem chokepoint anywhere in sb, so `write-tracked` is checked
after the fact at `sb merge` and only flagged at `sb done`, never at the write itself. —
confirmed 2026-08-14, the capability set placed against it 2026-08-23

**A revoke, and an expiry on a grant.** A grant is one shot and lasts the agent's
lifetime: `cleanup` ends the lifetime and `restore` starts a fresh one from the stored
seed. That bound is what makes a grant cheap to give and impossible to forget about. —
confirmed 2026-08-23

**A grantable `start` or `new`.** Starting a task takes Andrew's word each time, and neither
`start` nor `new` is a capability string at all. A repo naming `start` in a role template
changes nothing. — confirmed 2026-08-23, worded for agents that start a task on his word
2026-12-17

**A capability for topology.** Promote is self-service and there is no topology capability
string: re-homing your own children onto your own parent takes a right over nobody, and the
one refusal on it is structural rather than a permission. — confirmed 2026-08-23

**A hard cap on worktrees or on fan-out width.** No number is enforced. `sb status` carries the
open-worktree count — the agent's own and its subtree's — and the guidance ledger nudges past a
soft threshold; a ceiling would refuse a legitimate twenty-way fan-out at the moment the fleet is
doing its most valuable work. The refusal when the computer is low on memory is not a cap: it
reads the memory that is free and counts no agents. — confirmed 2026-08-23, the memory check
placed against it 2026-11-25

**`sb handoff` as its own verb, and a batch `sb merge`.** The handoff is a flag on the verb
that already exists, because the spawn half is `sb delegate` unchanged and the message half
is the `done` summary. Merging is one child at a time, because batching made assembly wait
for the last child. — confirmed 2026-08-23

**`--no-board`.** Every sb-made view is split with the board. — confirmed 2026-08-09

**Focus as a flag.** Nothing focuses on spawn, and nothing can ask for it. — confirmed
2026-08-09, `sb start`'s own focus gone 2026-12-17

**Plans, steps and change records.** — confirmed 2026-12-16

**Nested tasks.** One task, several pull requests. — confirmed 2026-12-16

**Pictures, videos or small pages inside a question.** It was built and tried, then dropped: opening
one link costs less than keeping all of that. — confirmed 2026-12-17

**Commands and options nobody used.** `sb who-holds`, `sb configure` for an agent's own reminders,
`sb tell --when-idle`, and `sb delegate`'s `--isolation`, `--workspace` and `--assignment`. —
confirmed 2026-12-17

---

## Open / undecided

*Questions that are open — listed here so they are visibly undecided rather than quietly
assumed.*

**Real cross-repo dispatch does not exist and is not close.** The store is per repo, so a
child in another repo would have no parentage, no messaging, no status, no board row and
no cleanup reaching it — that is a multi-store fleet, not a flag. What ships instead is a
question to Andrew, and one click that runs `sb new` in the other repo, where the agent
belongs to that repo alone. No agent can do it. Whether the missing thing is ever built is
undecided. — open 2026-08-14, the one click 2026-12-17

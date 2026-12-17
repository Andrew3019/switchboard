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

**`design/PLANS-AND-STEPS.md` is the only other file held to this bar.** It carries these
same rules — only Andrew decides its content, nothing arrives by inference, absence is not
a decision —
for one subject: plans, steps, templates and change records. That file is where the detail
of that subject lives, and this file stays the authority wherever the two meet, so the
entries under Plans below are what it is read against. Every other doc, README and code
comment in the repo stays untrusted until checked against the code. — confirmed 2026-08-18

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
10 minutes. `sb start` starts nothing now and points to `sb new`. — confirmed 2026-08-09, replaced by the New task box and `sb new` 2026-12-17

**A dispatcher opened with `sb start` keeps working until I close it.** It sits in a bare
space over the repo's main checkout, bare meaning no worktree of its own. Where this file
gives a dispatcher a space, children or a conversation, it means one of these. — the
dispatcher's home confirmed 2026-08-14, no new ones 2026-12-17

**How work enters the system.** Research, discussion and advice begin without a plan. A
clear bounded change is handed to one task-owning lead or worker and runs directly, without
a placeholder plan or separate change-approval ceremony. Work needing investigation,
design, tradeoff analysis, coordination or material risk management enters the shaped path:
its first task-owning agent creates a lightweight plan before the shaping work can diverge.
That plan is expanded in place and approved before tracked implementation. A direct change
that discovers material uncertainty moves to the shaped path before continuing. The
dispatcher chooses the initial owner and preserves the request; it does not decide the
solution. — confirmed 2026-08-27

**A dispatcher chooses an initial task owner, not an agent tree.** A worker is suitable for
a clearly bounded outcome with no expected orchestration. A lead is suitable when the shape
is uncertain, the work may need planning or coordination, or one owner needs broader
authority. Neither choice predetermines delegation. A lead may complete the entire job
itself; a worker arranges its own bounded temporary help — chiefly the review of its own
change — and stays the owner of the whole job. — confirmed 2026-08-27, that help authority
made a seeded default rather than an exception 2026-08-31

**Nothing creates a TOP any more.** Only `sb start` ever did, so the tops that exist are the
dispatchers still open. An agent started with `sb new` is not one: it has no parent and no
stamp. Being a top was stamped at the start, and `sb delegate` still branches on the stamp:
a top's spawn gets a new space and worktree, and so does anything I start myself. Any other
agent's spawn gets a tab in the caller's space unless that spawn asks for isolation. A bare
agent's delegate is refused outright — and since 2026-08-31 no SHIPPED role is bare, so that
refusal is now for a role a repo declared without `spawn`. That stamp, not the prompt, is
what decides where an agent's children land by default. What an agent may do *itself* is a
different question, and the answer to it is no longer the role alone: a role is a TEMPLATE
that seeds a live per-agent capability set, and that set is what every gate reads — see
Capabilities and isolation below. Dispatcher and lead are still two roles with two prompts,
not one role told its scope. — confirmed 2026-08-09, the second half confirmed 2026-08-14,
corrected against the merged capability and isolation code 2026-08-23, no new tops
2026-12-17

**The dispatcher ROLE is not gated, and saying "only a top has the dispatcher role" would be
false.** `dispatcher` is a name `--role` takes like any other. The list of roles every agent
gets no longer offers it, but a lead that types it spawns a child holding the dispatcher
prompt with no stamp and a parent above it — verified by running it. What stops that is the
lead prompt saying it is not one of its options, which is the same answer given everywhere
else here: enforcement of what a dispatcher is and does was rejected, so the prompt is the
mechanism. The two halves are separate and both true — top-ness was stamped by `sb start`
and nothing gives it now, and the role that goes with it is only asked for. — confirmed
2026-08-14, the role list and the end of new tops 2026-12-17

**An agent starts a task only when Andrew tells it to.** His word in its chat or in an answer
is enough, and it then runs `sb new "<the job>" --asked "<his exact words>"`. The result is the
same as from the New task box: a separate task with an agent of its own, which answers to him
and not to the agent that started it. The new task's timeline shows his words and which agent
started it. Without his words the command is refused, and the agent may suggest the task with
`sb ask human`. `sb` cannot check that he really said it, so this is a rule agents are told,
with a record he can see. An agent that needs help with its own task uses `sb delegate`. Asking
for the dispatcher role there is a different act and is not refused, per the entry above. No
capability string stands for any of this — see Explicitly rejected. — confirmed 2026-12-17, in
place of the 2026-08-11 rule that only a human may start one

**A fork that fails refuses the spawn and tells the parent.** It never falls back to
Andrew's own checkout. If I started the agent myself, the New task line or `sb new` tells me.
The old rule was that `sb start` run inside a worktree is refused too, naming the main
checkout to run it from. `sb new` may be run inside one, and the agent it starts still forks
from the default branch. — confirmed 2026-08-09, `sb new` 2026-12-17

**Where each spawn lands.** `sb new` starting an agent = new worktree/space and agent, in a
new task or an existing one. A dispatcher spawns a bare agent = new worktree/space and
agent, and that agent spawns from its own role's template — which since 2026-08-31 names
`spawn` for every shipped role, so a grant from above is no longer what unlocks it. A
dispatcher spawns a lead = same thing. A lead spawning anything = new tab in the same exact
space, unless that spawn asks for isolation. So by default a sub-lead a lead spawns is a tab
in the lead's space, and its whole subtree stays in that one space — but the dispatcher is
no longer the only agent that can create one. — confirmed 2026-08-09, the grant and
isolation exceptions corrected against the merged code 2026-08-23, `sb new` 2026-12-17

**A worktree belongs to a space, not to an agent.** Everything in a lead's space shares
that lead's worktree, since a lead's spawns are tabs in it by default. A bare agent gets
its own worktree because it gets its own space, and so does a child spawned with
`--worktree new`: isolation mints a space, it never gives one agent a private tree inside
somebody else's. — confirmed 2026-08-09, read-only exception dropped 2026-08-12, isolation
added 2026-08-23

**A plan exists only for shaped work.** Research, discussion and clear bounded changes do
not get one. A shaped plan begins before investigation or design can diverge, initially
records only what is honestly known, and expands in place through solution design, formal
planning and approval. The absence of a plan on direct work is intentional rather than a
skip. What a plan is, and who writes it, are under Plans below. — confirmed 2026-08-27

**While the work runs.** No dispatcher is involved. An agent started with `sb new` has no
parent, so it asks me and reports to me directly, and the task's page shows its progress,
questions and pull requests. A dispatcher still open is just idle while its children work. It
should not be monitoring. It persists until Andrew closes it. — confirmed 2026-08-09, work
started without one 2026-12-17

**When implementation finishes.** The main agent performs proportionate verification
against the coherent completed change and fixes ordinary failures. A fresh implementation
reviewer then examines the current result. The reviewer omits nits, applies safe local minor
fixes under scoped authority and reports them, and returns defensible major issues to the
main agent. The PR opens only when applicable verification is current and no major review
issue remains. — confirmed 2026-08-27

**When the PR opens.** One authoritative comment begins with exactly what Andrew must do:
only decisions or manual checks agents could not cover, or an explicit statement that none
remain. Intent, solution, reviewed commit, evidence and risks follow, and the pull request's
timeline (see Stages below) comes last; detailed plan and execution history are secondary.
Andrew's landing approval applies to the current reviewed head. The task owner remains the
channel for this review rather than handing it back through an idle dispatcher. — confirmed
2026-08-27, the timeline's place 2026-12-16

**When the work lands, `sb` does the merge, not an agent.** Andrew's Approve button starts it,
or an agent does with `sb pr merge` when it was told to. Typed text on a merge question means
"not yet". The authority has two shapes: Andrew's approval of one commit, which is the default,
or an agent-decided landing authorised down the tree by a parent's instruction. `sb` waits for
the checks in the background and merges exactly the approved commit, without rerunning tests,
builds, reviews or manual checks. It works on any repo and uses only what GitHub reports. No
checks means it merges at once. The merge method is the one per-repo setting, and GitHub's
auto-merge is not used. A failed or cancelled check, a conflict or a new commit sends the work
back to the agent with the reason. Unresolved major review state remains visible and
unfinished. Isolated child branches are folded in before the assembled branch is pushed. —
confirmed 2026-08-27, the two landing authorities 2026-09-01, `sb` merging 2026-12-17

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
closes itself, in the entry above, a child closes when its work lands — except a merge it
decided on its own standing authority, which stays open until whoever is above it has reviewed
it. That carve-out applies at every level: a worker's own spawned helper, a lead's child, a
dispatcher's direct child, a researcher's own spawned child. Below that: a lead closes on its
own judgment, a dispatcher on Andrew's. An agent started with `sb new` has nobody above it, so
no other agent closes it when its work lands: it stays until its task closes, by Andrew or by
`sb` as above. Which of the two a merge was is decided by WHO DECIDED IT rather than who typed
it, and an agent that cannot tell from what it was told treats it as the standing one and keeps
the child open. — confirmed 2026-09-02, agents started with `sb new` 2026-12-17

**A throwaway delegatee is the delegator's to close on done, without asking.** An agent
given a task that delegates a small throwaway piece of it — filing GitHub issues, a short
bounded errand, anything that produces nothing worth reviewing or opening — closes that
child the moment it reports done and simply reports the result, rather than asking whoever
is above it. It is a scoped exception to closing being carried out but never decided below
the top, and it holds for whoever did the delegating: a dispatcher, a lead or a worker. What
bounds it is the KIND of work and not the role — research, a change heading for a PR, or any
big or uncertain piece is not a throwaway and closes on the rules above: the delegator asks,
or waits on the merge authority, as before. A delegatee that left an open question or an
unmerged branch, or whose finish is uncertain, is not this either and stays open.
— confirmed 2026-09-18

**A follow-up on a child's report is a handoff, not another relay.** A parent may report a
child's work once; it may not become the channel for the conversation about it. "When work
finishes" above still governs the first time a child's completion reaches me — the
dispatcher or lead writes a short line in the child's own words and blocks, or folds it
into a synthesis. What changes is anything after that: if I come back wanting more on a
piece of work already reported — explain it further, defend it, walk me through the
reasoning — that belongs to the child, not to whoever first told me about it. The parent
restores the child if needed, tells it what to explain and to `sb block` once it has, then
reports itself done and steps aside. I talk to the child directly from there; when I am
done with it, it reports done to its own parent as usual. — confirmed 2026-08-16

---

## Product decisions

### General

**If it needs to be known, it is known at spawn.** An agent needs to know a thing exists
and that it can call it — not specifically how to use it; it can then go in and poke it.
Agents cannot be trusted to take the initiative and work out what is available. What
needs to be known differs by agent and by role: not every plugin for every agent. Put
what is needed at spawn for now; we can clean up and prune later, but we want to get
things working first. The pruning now has a mechanism and has partly happened: a
reminder-shaped rule is delivered at the turn it applies to rather than bought at spawn by
every agent — see the guidance ledger below — while anything that must be true from turn
one still travels in the spawn prompt. — confirmed 2026-08-09, the ledger's carve-out
2026-08-23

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
the configured roles, and generated text names them from configuration. Planner is a
first-class bounded specialist role. Adding or removing a configured role changes the
vocabulary without another maintained prose list. — confirmed 2026-08-27

**Model choice is configured and human intent must resolve reliably.** Exact configured
names and unambiguous common formatting variants resolve to the same tier. Unknown or
ambiguous names fail actionably rather than becoming accidental raw provider identifiers;
raw models remain an explicit escape path. — confirmed 2026-08-27

**We should detect failures, and can start with just telling the parent that it has
failed.** How detection works, whether anything retries, and what becomes of
half-finished work are all deferred for now. One known hole to be aware of while it is
deferred: a dead agent's half-finished edits sit in the worktree its whole space shares —
or in its own, if it was spawned isolated — and nobody owns them. — confirmed 2026-08-09,
the isolated case named 2026-08-23

**How many spaces and agents are alive at once is fine as it is right now.** — confirmed
2026-08-09

**There should not be too many hard guidelines and rules.** Catching the general case is
worth more than a rule for each one — e.g. a reply that was asked for and never came
surfaces through the idle state, which is enough for it to be noticed and chased. —
confirmed 2026-08-09, the reconciler's ping dropped out of it 2026-08-25 with the entry
under Explicitly rejected

**Implementation is kept coherent before normal verification.** The main agent completes
the related implementation, then runs tests, builds and agent-driven walkthroughs in
proportion to scope and risk. Early diagnostic checks are allowed when they distinguish
causes or guide implementation. Full suites are not universal and are not repeated between
related edits. The main agent owns ordinary failures and fixes. QA is used only for a
specialized environment, perspective or scenario that adds coverage; it is not the routine
test runner. — confirmed 2026-08-27

**Every landing change receives fresh implementation review.** Review breadth may have one
or several facets according to risk, but the reviewer did not author the target before the
review began. Findings are major, minor or nit. Nits are omitted. A safe local unambiguous
minor fix is applied by the reviewer and named in the result. A major issue returns to the
main agent and must be defensible by reachable live path, likelihood, impact and remediation
value. A rare low-impact issue does not justify a large complex fix merely because it can be
imagined. — confirmed 2026-08-27

**Intentional waiting is a runtime state, not repeated polling.** Plain waiting covers
native subagents and background work; any-child and all-child waiting cover declared
cohorts. The stop hook recognizes it, and stalled detection recognizes each declaration for
30 minutes. A causally relevant event may wake it sooner; after 30 minutes the reconciler
sends that agent one targeted prompt to check status and either resume or declare the
appropriate waiting state again. Ordinary message content should arrive with its
notification when safe, while durable inbox storage, reply tracking, interrupts, blocking,
restoration, cleanup and notification holdback remain authoritative. — confirmed
2026-08-27, bounded reminder confirmed 2026-08-28

**Operational vocabulary comes from live configuration.** Supported roles, models,
capabilities, plugins, presets and plan steps are generated and inspectable. Safe common
spelling and punctuation variants normalize only when they identify one target. Unknown or
ambiguous input fails with nearby valid choices. Raw provider models and ad-hoc prompts
remain explicit escape paths rather than the silent meaning of a typo. — confirmed
2026-08-27

**Agents should avoid blocking unless it is really needed** — a genuine, big,
behaviour-changing design question; being blocked on running some command; being
explicitly told to block; an ambiguous instruction; going back and forth with the agent
itself; or finished work that needs Andrew's input or approval to complete. — confirmed
2026-08-09, ambiguous instruction confirmed 2026-08-12

### Human-facing output

*Who reads it decides whether these rules apply — not which command carried it, and not
where in a task it happens. Covered: the message written before `sb block`, a reply to
something Andrew typed, a write-up or progress update he asked for in the pane, any back
and forth with him, and an `sb done` summary whose parent is him — a top orchestrator's
always is. His words on the session write-up that prompted this: "that was just a summary
i asked for the entire session, not sb done, but same should apply". Not covered: what
only another agent reads — `sb tell`, a summary a parent agent reads, task text sent to a
child. — confirmed 2026-08-14*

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

**A message that ends in a block closes with "Where we are now".** Its own header, one line
under it, twenty words at most and the header not counted: what the overall task or topic
is, and which of the seven stages it is at — Clarifying, Investigating, Building, In review,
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

### Dispatchers and leads

**The hierarchy, and what a dispatcher sits above.** A dispatcher is above spaces and
worktrees and repos — its scope is the whole of its own tree — though in practice it is
usually specific to one repo. Below it is a lead in a worktree of its own — or a single
worker in that same worktree of its own, where the whole job fits one agent — then another
lead or worker below that, to no fixed depth: unlimited levels are allowed,
but stupid levels of it are not wanted and have not been observed. The dispatcher's scope
is a placement and a capability set, not only a prompt: it is above the worktrees and it
does not hold the right to write files git tracks — see the entry on its fixed set below.
— confirmed 2026-08-09, hierarchy restated 2026-08-14, what a dispatcher spawns being a
lead or a worker 2026-08-15, the capability half 2026-08-23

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
cannot carry a newline, so a dispatcher or lead relaying an ask longer than one line writes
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

**Shared placement does not determine decomposition.** Children share a lead's worktree by
default, so overlapping concurrent writes must be avoided, serialized or isolated. The lead
first chooses coherent outcome boundaries; it does not create children merely to assign
disjoint files. `--worktree new` remains the per-child escape hatch when overlap or
independent integration justifies it, and `sb merge` folds that branch back. — confirmed
2026-08-27

**Not every level gets a worktree of its own — the shared model is the one Andrew means, and
it is what the code already does.** An agent started with `sb new` and each of a
dispatcher's children get a worktree and a space of their own; below that, a lead's children
are tabs sharing the lead's worktree and branch, and so is everything under them. He had
earlier described every level as isolated, and has said plainly that he meant the code's
way. Proved live and not merely read: a top-level agent spawned a lead, that lead spawned
two workers, and the lead and both workers ended up with the same workspace, branch and
directory — one worktree for the whole subtree, differing only by pane. It was ever in doubt
because everything Andrew had watched was spawned by a top, which forks a worktree per child
under either model, so observation alone could not tell the two apart. What stays genuinely
unknown: no collision between siblings editing the same file has ever been observed in this
repo — that is the record's silence, not a failed attempt to provoke one. What has changed
is that the fallback named then is now built. A lead may choose an isolated worktree for a
particular spawn, and that is exactly the shape it was described in: a per-spawn escape
hatch asked for one child at a time, not an isolated-by-default rebuild. Below the agents
that get a space of their own, shared is still the default. — confirmed 2026-08-14, the
escape hatch built 2026-08-23, `sb new` 2026-12-17

**A lead owns the requested outcome and may perform every ordinary part of it.** It may
investigate, read and edit the codebase, design, implement, verify, integrate, communicate
with Andrew and land the work within its authority. It delegates only when independence,
specialization, useful parallelism, extensive research, planning, review or genuinely
separable scale earns the coordination cost. Review is always assigned to a fresh agent;
other delegation is optional. — confirmed 2026-08-27

**Dispatcher and lead must be clearly differentiated, and some mechanism other than the
prompt must make that true as well.** The mechanism is the `is_top` stamp, which decides
where each one's children land, and — since the capability migration — the two sets the
templates seed, which genuinely differ: the top holds no `write-tracked`, a lead holds it
and `fork`. Past that, the prompt is the mechanism and is judged enough — see Explicitly
rejected. — confirmed 2026-08-09, prompt-is-enough confirmed 2026-08-14, the capability
half 2026-08-23

**`orchestrator` is retired as a role name.** It survives only as a config alias for
`lead`, resolving all the way through — so a stale `--role orchestrator` gets a lead
rather than being refused as unknown. — confirmed 2026-08-14, vocabulary resolution
confirmed 2026-08-27

### Capabilities and isolation

*What an agent may DO, and where its children land. Both used to be read off the role name
and the `is_top` stamp; both are now live per-agent state. The stamp survives and still
decides placement by default — the entries above under CUJs are what these are read
against. — confirmed 2026-08-23*

**Capabilities are a live per-agent set, and a role is only the template it is seeded
from.** The retired shape was one bool per role (`delegate = true/false`), which answered
exactly one question and would have needed a second field for every rule after it. Now
every gated action is a capability STRING checked through one function, so adding a rule
means adding a string rather than another refusal function beside the gate. Four strings
ship — `spawn`, `fork`, `write-tracked` and `dispatch` — and the first three are the ones
with a gate site today; `dispatch` is seeded and grantable vocabulary with nothing checking
it yet. The set is open-ended and a repo may add to it. A
spawn seeds the child its FULL role template, regardless of the spawner's own set: the
spawner chooses the child's role and the role's template decides what the child holds, so a
read-only `researcher` (holding only `spawn`) can spawn a `builder` that writes without
holding `write-tracked` itself. This is deliberately not the grant rule — `sb grant` still
hands a right, or `--delegable` passes one down, only from an agent that holds it — because
a spawn equips a NEW agent of a chosen role rather than widening an existing one, and
`write-tracked` is a post-hoc review gate, not a preventive control, so every write a
spawned agent makes still lands through review and a PR whoever spawned it. It used to
narrow — a child was seeded its template intersected with what its spawner could pass down,
with the top the one exception that seeded the full template even for rights it did not
hold. That exception is now the rule for every spawner; the only way `is_top` still changes
the seed is the top's own fixed set (no `write-tracked`, §2.0). What the role name still
decides on its own is the prompt and the model tier. — confirmed 2026-09-08, spawn ∩-rule dropped (spawn-seeding only; `sb grant`
still bounded by possession)

**Every shipped role is seeded `spawn`, and that is an EXPERIMENT rather than a settled
rule.** A change that lands is reviewed by a fresh agent that did not write it, and until
now a leaf could not put that agent up: its template held no `spawn`, so the review got
handed back to whoever spawned it — which spawned the reviewer into the PARENT's checkout,
a tree with none of the work in it. So `worker`, `builder`, `reviewer`, `qa` and
`researcher` now carry `spawn` in their templates and a leaf arranges the review of its own
change. It is deliberately broad and we are trying it out: "we can tighten later", and what
to watch is whether a leaf starts growing a tree instead of putting up one reviewer. Since
the ∩-rule was dropped a leaf can also equip what it spawns — a `researcher` that specced a
fix can spawn a `builder` that writes it — bounded by the role it names rather than by what
the leaf itself holds; `qa` and `researcher` still hold no `write-tracked` of their own.
— confirmed 2026-08-31 as an experiment; spawn-equips-fully updated 2026-09-08

**The top dispatcher's capability set is fixed, and it holds no `write-tracked`.** It is
the one bundle that is not data: not editable by a repo's role files, not derived from any
mutable row, and never the target of a grant. It holds `spawn`, `dispatch` and `fork` —
`fork` because forking is what a top is for, having no space of its own to lend — and it
does not hold the right to write files git tracks, because it works over a person's own
main checkout. This is the placement half of the dispatcher, not the role half: a non-top
agent given the `dispatcher` role is an ordinary agent with that prompt and that template's
own bundle, which is a different thing and is the entry above on the role not being gated.
— confirmed 2026-08-23, against the merged code

**`sb grant` is how an agent gets a capability it was not seeded with.** One shot and
lifetime-scoped: there is no revoke and no expiry, `cleanup` ends the grant and `restore`
starts a fresh lifetime from the stored seed. The refusals are the design — an unknown
capability string is refused rather than written down, a grant never targets the granter, a
grant reaches only inside the granter's own subtree, the top is never a target, and a
granter may only hand on what it holds or may itself pass down. `--delegable` splits those
two: the recipient's children are seeded with the capability while the recipient still may
not use it, which is what lets a read-only researcher equip the writers below it without
becoming a writer. The subtree rule is an admission check at the moment of granting and not
an invariant anything maintains: a later promote may lift a granted agent under a lead that
never authorized it, and what carries that residual is the divergence marker on the
agent's row rather than a re-check — `sb status` draws that marker in the
ROLE column, on the agent and on everything above it. — confirmed 2026-08-23, against the
merged code

**Isolation is asked for per spawn, and `sb merge` is the way back off it.** `sb delegate
--worktree same|new|<name>` decides where a child works: the caller's checkout, a worktree
and branch of its own, or a workspace that already exists. `same` is the default, and `new`
needs `fork`, which the lead template carries — so a
lead arrives able to isolate a child that needs it, and its ordinary spawns are unchanged.
Three rules decide placement, in order: a workspace named outright wins, otherwise a caller
with no space to lend forks anyway, otherwise what the spawn asked for. `sb merge <child>`
folds one finished child's branch into the caller's own branch, in the caller's own
checkout, called as each child finishes rather than saved up. It is assembly and not
landing: it never pushes, never touches `main` and opens no pull request, so it clears no
gate and bypasses none, and one PR at the end survives for free because every child folds
into the same branch. It refuses on a dirty checkout rather than stashing, since a lead's
shared children are working in that same checkout and their uncommitted work is not the
caller's to move. A real conflict spawns one integrator for that one merge, and the caller
carries on with the next child against the result. — confirmed 2026-08-23, against the
merged code, one option for placement 2026-12-17

**An agent's parent is mutable, and `sb done --preserve-children` is the one thing that
moves it.** `parent` is read through a thin resolver at the point of use, so `done` mails
and `cleanup` scopes on whoever an agent reports to now rather than on a copy of the state
at spawn. Promote re-homes an agent's live children onto its own parent in the same
transaction as its own report: they rise one level and the promoter drops out of the chain.
The case it is for is an agent that finds the job is bigger than it was given — a
researcher spawns the lead the work actually needs, hands its findings over as the brief,
and finishes with `--preserve-children`. It takes no capability and there is no topology
capability string at all, because it re-homes your own children onto your own parent and
those children were already that parent's descendants: nobody gains authority over anybody
new, and the promoter gives up its own reporting line as part of finishing. The one refusal
is structural rather than a permission — the top may not promote, since that would leave
its children parentless and unhook the fleet from the row everything else resolves against.
It is a different thing from the reporting handoff under CUJs, which moves a conversation
and leaves the tree where it is. — confirmed 2026-08-23, against the merged code

**A researcher hands execution over in one of two shapes: a child of its own, or a sibling its
parent spawns.** It may spawn the lead or worker that does the work as its own child; that
child is seeded read-only exactly as the researcher is, and may write files git tracks only on
an explicit `sb grant` from above, given once Andrew has approved the task the researcher
scoped. Nothing about grants changes here: the grant entry above is the whole of that
mechanism, and the seeding rule under Capabilities is what decides whether a given grant
reaches a child already spawned or only the next one. Or the researcher asks its OWN parent to
spawn that agent as its SIBLING instead: Andrew approves that dispatch himself, so the
approval is in it by construction, and the researcher is closed by its parent once the sibling
is up and working — a close tied to the sibling existing, and not to whether or when that
sibling's own PR later merges. The second shape is not the promote above and must not be
collapsed into it: `--preserve-children` re-homes the researcher's own EXISTING children onto
its parent as the researcher drops out of the chain, whereas here the parent spawns a NEW
agent and no child moves. The first shape is the one promote is written for, and may well end
in one. A researcher that simply finishes stays open by default, for follow-up, with no
staleness rule and nothing that expires: Andrew closes it when he wants it gone, or `sb` does as
a finished helper or with its finished task. — confirmed 2026-09-02, `sb` closing it 2026-12-17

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
checked at: `sb merge` refuses a child that does not hold it, `sb done` only flags. A repo
whose dangerous act is a deploy rather than a tracked edit mints its own string there and
gets the same gate, the same subtree-scoped grants and the same fail-closed path with no
structural change anywhere. It is NOT a security control and must not be built as one:
there is no filesystem chokepoint anywhere in sb, so every instance of the class is a
post-hoc check on the sanctioned path, and an agent with its own `git` can push a branch by
hand. — confirmed 2026-08-23, against the merged code

### Plans

*When a plan exists at all is a CUJ, above. What one is, and who may touch it, is here. How
a plan lands its work is under Commands, in the entries on pushing, merging and cleanup. The
detail behind all of it lives in `design/PLANS-AND-STEPS.md`.*

**Plans, steps, templates and change records are distinct.** A **step** is the unit of
planned work: what one agent owns, what gets progress and evidence, and what carries a try
count and notes. A **plan** is the evolving DAG for one shaped change, with an identity,
worktree, changelog and kept record. It is semi-structured, changeable and interpreted by an
agent rather than executed by anything. A **template** is a copied starting plan with no
live link back to its source. A **change record** is the durable landing record shared by
direct and shaped work: path, task owner, intent or approved contract, solution, evidence,
independent review, human-only checks, PR/head identity, landing authority (human or standing)
and final outcome.
A direct change has a change record when it heads toward a PR and no plan; the record carries
a fixed execution+landing step skeleton (implementation, review, the PR, merge) so the change
is legible on the board and its PR — a fixed list, not the shaped DAG a plan is. The human-only
checklist is not a step of its own: `create-pr` writes it onto the record's `human_checks` as
it opens the PR. A shaped change attaches its plan to the same record. Research or discussion
creates neither until it becomes landing work. — confirmed 2026-08-27, the skeleton corrected
to four steps against the merged fold 2026-08-31

**A shaped plan has one accountable task owner and may grant bounded shape ownership to a
planner.** The first task-owning agent creates the lightweight record and remains
accountable for the outcome. A planning specialist may temporarily own formal construction
and challenge the proposed solution. It expands the same plan in place, then returns
ownership. A fresh main agent after approval is optional and requires a concrete continuity,
capability, independence or scale reason. Ordinary step owners update their own progress and
evidence; material reshaping returns to the current plan owner. Shape writes remain
serialized through the plan's single write path. — confirmed 2026-08-27

**Ticking a step is not a shape edit, and the duty is work-scoped.** An agent ticks the step
it did the WORK of; holding a plan's shape neither makes another agent's step its to tick nor
exempts it from its own. The plans verbs tick the fixed skeleton themselves as they land it,
so a step a verb closed needs no hand-tick, while a step finished any other way is the doer's
and re-ticking one already done is an idempotent no-op. A cascade is the backstop for a step
whose work is done but left open: whoever next sees it that way — the plan owner reading a
report, the next agent up — ticks it, or acts on it when the outcome is not complete.
— confirmed 2026-08-31

**A dispatcher is never involved in a plan.** It does not plan one, own one, tick one or
read one. It decides who owns the work, which is the same scope as "A dispatcher only
dispatches; it does not interpret" above: a plan belongs to a worktree, and worktrees are
below it. — confirmed 2026-08-18, reworded with that entry 2026-12-17

**Every step carries a short display name for the board, and so does the plan.** A step's
name is a sentence and a board cell is a few columns, so a step named "list every claim the
document makes about the code" is authored with a display like "list claims" — as short as it
can be made, abbreviating and cutting words the title already implies — short but readable,
not vowel-stripped. It is required on every step, not optional: a cell with no display drew
the name clipped mid-clause and the informative half was the half cut, so the board was
unreadable until it was authored. It pairs with the
name exactly — a named step's display lives in its definition and an edit to it reaches every
plan naming that step; an on-the-fly step's lives on the step. A plan carries its own display
too, longer than a step's since it owns the whole header line, and a display *version* of the
title rather than an abbreviation of it; the board draws it instead of the title, and a plan
authored without one falls back to its title. There is no per-cell clip any more — display
names are short by construction, and the only clipping left is the board's own from the right
when the pane is narrow. It is the same split the board already makes — the board is a
picture, the plan's own listing is the full text. — confirmed 2026-08-19

**A step names what it comes after, and every step but the plan's first must.** The board is
a DAG drawn from the deps, so a plan recording no order between its steps renders as a loose
vertical stack with no arrows — which is what every early plan did. The first step is the
exempt root, and a second start is exempt too where the step SAYS it is one — `root: true`,
written into the file, and written for a step the library places ahead of everything already
in the plan. Nothing can tell a deliberate second root from a forgotten edge by looking at
it, so the plan says which it is: a marked start is complete and draws like anything else, an
unmarked one still reports, and a step carrying the mark AND a dep is reported too rather
than one half of it being quietly picked. The mark exists because the only other way off the
warning was an edge nobody meant, and a plan that misstates its own order to satisfy a
rendering rule is worse than the warning. Display and deps are required in more than one
place, because a plan is edited by hand as often as by command: the shape verbs (`create`,
`name-step`, `template use`) refuse to mint a step with no display; every other write warns
and still writes, naming the offending steps — a `tick` that would not land because of a
rendering rule is worse than the rendering; and the board draws the defect red.
Completeness is never a whole-file refusal — that is `_check`'s job and it stays
structure-only. — confirmed 2026-08-19, the deliberate second root confirmed 2026-08-20,
restated 2026-08-21 for the going of `dep` and `add-step`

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

A stage blocks nothing, and Merge ready is not permission to merge. A stage belongs to a branch
in a task. Any agent working on that branch can set it, the latest one wins, and it can go back
and forth. The agent the branch was made for, or was handed to, must name the stage when it
asks Andrew something, finishes, or starts a helper, and the command is refused without one.
The stage given with a new helper is for the branch that helper works on. Between those, `sb
update` adds a line to the timeline and can change the stage. A pull request shows its branch's
stage: opening one changes nothing, and merging it on GitHub sets Done. The task shows the part
furthest behind, among its open pull requests and its branches that have none. A branch no
agent gave a stage, such as a coordinating agent's own, does not count while another part is
unfinished. A pull request is assumed to be Building only when no agent gave its branch a
stage, or the last work on that branch was already Done.

A question asked at Merge ready that links pull requests is about those pull requests.
Approving the merge also answers the question, once nothing else in it waits for approval. `sb
web` shows one item for each pull request, with the question inside it, and not the question as
another item. Once a merge has started, the pull request leaves Needs you. A draft cannot be
approved, so there the question stays an item of its own. — confirmed 2026-12-17, in place of
the stage belonging to the main agent until a pull request took it over

The timeline is the dated record of what happened. A task's timeline holds updates, stage
changes, questions to Andrew with his answers, finish reports, and events `sb` sees itself,
such as a merge. A pull request's timeline holds only its updates, its stage changes, why a
merge stopped, and when it was opened, merged or closed. It sits at the bottom of the one
comment described under **When the PR opens** in the CUJs above, never in a second comment.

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
it simple is the point. That set can grow without it spawning anything: a lead finishing
with `--preserve-children` hands its live children up to whoever it reported to. Nothing
takes one away, and nobody outside its tree ever gains one. — confirmed 2026-08-09, the
promote case added 2026-08-23

### Interface

**Every single view I see that is made by sb — `sb new`, dispatchers, leads, agents, etc. —
needs to be a split pane with `sb board`.** — confirmed 2026-08-09, `sb new` in place of `sb
start` 2026-12-17

**`sb board` stays as it is right now.** It shows the full tree with its nest structure;
an archived agent shows collapsed, which it already does. Clicking an agent's name in
the tree brings that agent into focus automatically — it is like a fake UI to move
around quickly. That is all it needs for now; the rest of what it has works fine and
auditing it comes later. — confirmed 2026-08-09

**The click is not working sometimes.** Andrew first suspected the side panel; the
evidenced cause is that board rows are measured in characters rather than terminal
columns, so one wide character (an emoji, CJK) wraps a row and every row below it is off
by one — the narrow default pane is why it looked like the panel. — confirmed 2026-08-09

**A plugin may draw its own section on the board, and the plans plugin draws PLANS.**
Rendering plans under the tree is the one thing the plugin cannot do from outside, so the
board grows an extension point — a seam that reads a `board.py` beside the plugin, hands it
the rows of each worktree group, and draws what it returns under a heading of the plugin's
own naming. The plans plugin uses it to draw each plan as a header and its steps as a
left-to-right flowchart, coloured by progress rather than columned, with the short display
name of each step in the cell, the plan's own display as the header, and any plan or step
still missing a display or a dep it has not marked deliberate drawn in red. A board that
ships no such plugin, or a plugin that ships no `board.py`, costs nothing: the seam imports
neither unless both are there. — confirmed 2026-08-17, display-and-defect clause confirmed 2026-08-19

**Nothing focuses on spawn.** `sb start` was the one exception, and it starts nothing now.
Clicking a name on the board is navigation, not a spawn, and does bring that agent into
focus. — confirmed 2026-08-09, the exception gone 2026-12-17

**When something needs me, the board shows it, and `sb block`.** (To be explained
later.) — confirmed 2026-08-09

### Commands

**`sb delegate` works out where a spawn lands, and `--worktree` is the one flag that
overrides it.** A dispatcher's spawn gets a space and worktree of its own whatever role it
is given — the code branches on the `is_top` stamp, not on the role — and so does anything
Andrew starts himself. Below those the default is a tab in the caller's space, and
`--worktree new` asks for a separate worktree. A dispatcher chooses a worker for a clearly
bounded outcome and a lead for uncertain shape, planning or broader ownership, but neither
choice decides whether children will be spawned. Both receive the same top-level workspace
setup; their role templates differ in authority. — confirmed 2026-08-27, what Andrew starts
himself 2026-12-17

**The lead handles cleanup itself, and it should do this aggressively** — probably literally
every agent that is done, save the one carve-out below. Cleaning up a lead always cleans its
children. An agent started with `sb new` has no dispatcher to close it or to ask about
closing it: Andrew closes it himself, with Close task on the task's page, or
`sb` closes it with its finished task. What stays open
below a dispatcher that is still open is decided by the person watching the board, and never
by the dispatcher sweeping on its own judgement — what changes is that the dispatcher
carries that decision out. It closes children when Andrew tells it to, and when a child
reports its task fully done it may ask him to approve closing it. That ask is itself
excepted for a small throwaway it delegated — filing issues, a short errand, nothing worth
reviewing or opening — which it closes on done and reports rather than asking, stated once
under **A throwaway delegatee is the delegator's to close on done, without asking** in the
CUJs above; the bar against sweeping on its own judgement is untouched, because that
targeted close is a child it chose to spawn for a throwaway, not a bare sweep. For landing
work, cleanup follows the recorded landing approval and does not create another routine
gate, so a finished task owner is not a separate ask — except where the landing was the
child's own standing-authority merge, which stays open until whoever is above it has
reviewed it. That carve-out is not a dispatcher speciality and is stated once for every
level under **Cleanup follows a merge's authority, not who is above it** in the CUJs above.
The automatic worktree sweep is not an exception to that and not a judgement anybody is
making: it closes whole workspaces rather than agents, it only reaches one where every agent
has already finished, and an agent still working or blocked holds its worktree open. The
agent rows under a workspace it takes go with the workspace, which is that same
whole-workspace act and not a decision about any agent. — confirmed 2026-08-09, the
dispatcher half 2026-08-15, superseding the 2026-08-14 wording that left closing below a
dispatcher entirely off it; the sweep's place in it 2026-08-16 and its agent rows
2026-08-25; landing cleanup authority updated 2026-08-27; the standing-authority carve-out
2026-09-02; agents with no dispatcher above them 2026-12-17

**`sb done` keeps the agent open.** It is just a status update and a message for the
parent, which then decides whether to close it. It uses the default
delivery mode, so an idle dispatcher is woken when a child finishes rather than
monitoring. When other children may finish at the same moment, the doorbell is held briefly
and rings once for all of them. — confirmed 2026-08-09, delivery corrected against the code
2026-12-17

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
waiting for a reply. — confirmed 2026-08-09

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
cannot find one — a re-send and never a blind Enter, which could submit a half-typed line
of Andrew's or answer a modal. It runs off everybody's turn, so the sender still waits for
nothing, and after a couple of repairs it gives up and says so. — confirmed 2026-08-16,
superseding the 2026-08-09 reading that a doorbell was sent once and never checked

**`sb tell` is for agents only, both ways round.** Andrew does not use it — he types
directly into the session — and it cannot address a human. Anything needing a human is
`sb block`. — confirmed 2026-08-09

**An agent blocking writes the whole message in the chat first, then calls `sb block`.**
That chat message is the one Andrew reads, so it is written to the human-facing output
rules. He will not see the `why`; it is just bookkeeping. This must be made clear. —
confirmed 2026-08-09, "at full length" dropped for the human-facing output rules
2026-08-14

**After Andrew answers a block, the agent just continues.** It clears its own block on
receiving his reply, so answering by typing into the pane is what works. — confirmed
2026-08-09

**A parent is not told that its child blocked.** It is not needed: that is more layers
and more out-of-sync problems, and the board already shows it. — confirmed 2026-08-09

**A lead may only clean up a blocked child if it reads the block as stale** — already
resolved elsewhere, or the status simply has not updated. Not a hard rule for now: an
agent clearing its own block covers most of it, and we will see how it plays out. —
confirmed 2026-08-09

**`sb inspect` is how Andrew reads a blocked agent's full message, and it should show
more tail — like 100 lines.** — confirmed 2026-08-09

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

**A workspace forks from `origin/main` by default.** — confirmed 2026-08-09

**Pushing and PR landing follow the change record's authority.** The task owner may push and
open the PR after implementation, applicable verification and fresh review are complete. The
landing authority covers the current reviewed head, and how the merge is then made is under
**When the work lands, `sb` does the merge, not an agent** in the CUJs above.
The default branch/workspace shape remains unchanged. `sb merge` is a
separate act: it folds an isolated child's branch into the caller's branch and reaches no
push, `main` or pull request. — confirmed 2026-08-27, `sb` merging 2026-12-17

**`sb workspace new` is deleted, provided the other commands cover it fully and it is
clear how to use them.** — confirmed 2026-08-09

**`sb log` is likewise for agents rather than Andrew — also soft — but it stays, it
could be useful.** — confirmed 2026-08-09, soft rather than gated confirmed 2026-08-12

**`sb presets` needs a parameter to list, and one to apply the prompt to the current
chat or just read it.** Picking a preset should inject a prompt: sb pastes it in, the
same path as any other message. This must be known to all sessions. — confirmed
2026-08-09

**`sb models` is fine as it is.** — confirmed 2026-08-09

**Andrew will never call the spawn and lifecycle commands himself, other than
`sb start`.** The surfaces that are his are the board, the session he types into, and
`sb inspect` for reading a blocked agent. `sb sweep` is his rather than an agent's and does
not change that: it is the board's own housekeeping run by hand, and the board runs it
without anybody typing it. — confirmed 2026-08-09, `sb sweep` placed against it 2026-08-16

---

## Explicitly rejected

*Ruled out, so they stay ruled out. The decision each one came from is in Product
decisions; this is the list of what no longer exists.*

**The human inbox — 100% removed.** It is confusing, and Andrew cannot see the messages.
— confirmed 2026-08-09

**The reconciler's nudge to an agent that went quiet.** A loop pinged every agent whose
turn had ended without `sb done` or `sb block`, telling it to report one or the other. It
fired five times in the fleet's entire history and never once changed an outcome. Three of
the five still have transcripts: one was pre-empted by real mail and never read at all, one
bought a redundant re-check of work that was already running, and one added a caveat to a
brief while leaving the agent's own state exactly where it was. A stall still surfaces — on the board, in `sb status --needs-me`, in DRIFT —
and stays there for a person to act on; nothing speaks to the agent about it any more. What
stays: the Stop hook, which catches the ordinary silent finish at the moment it happens,
and the loop itself, which still confirms a dead pane and tells its parent. — confirmed
2026-08-25, superseding the 2026-08-09 rule that a reconciler pings an idle agent that is
neither blocked nor done. This rejection remains for ordinary silent agents; it does not
include the one-time 30-minute reminder earned by an explicit `sb waiting` declaration. —
narrowed 2026-08-28

**`sb ask` as a synchronous request.** Agent messages and reply tracking remain
asynchronous; nobody blocks another agent's turn waiting for an immediate response. —
confirmed 2026-08-27

**Polling as waiting.** Intentional waiting is recorded once and woken by the relevant
background, any-child or all-child condition. Repeated status or inbox turns are not the
waiting mechanism. — confirmed 2026-08-27

**`sb interrupt` as a verb.** Interrupting is a delivery mode of `tell`. — confirmed
2026-08-09

**`--keep`, `--ephemeral`, `--include-kept`, `--leave-children`.** Cleanup is the parent's,
and it always takes the children. — confirmed 2026-08-09, worded as the parent's rather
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

**A hard cap on worktrees or on fan-out width.** Nothing is refused and no number is
enforced. `sb status` carries the open-worktree count — the agent's own and its subtree's
— and the guidance ledger nudges past a soft threshold; a ceiling would refuse a legitimate
twenty-way fan-out at the moment the fleet is doing its most valuable work. — confirmed
2026-08-23

**`sb handoff` as its own verb, and a batch `sb merge`.** The handoff is a flag on the verb
that already exists, because the spawn half is `sb delegate` unchanged and the message half
is the `done` summary. Merging is one child at a time, because batching made assembly wait
for the last child. — confirmed 2026-08-23

**`--no-board`.** Every sb-made view is split with the board. — confirmed 2026-08-09

**Focus as a flag.** Nothing focuses on spawn, and nothing can ask for it. — confirmed
2026-08-09, `sb start`'s own focus gone 2026-12-17

---

## Open / undecided

*Questions that are open — listed here so they are visibly undecided rather than quietly
assumed.*

*The item that used to sit here — the mechanism distinguishing the top agent from a
nested one — was answered on 2026-08-09 by the `is_top` stamp and moved to Product
decisions. That answer covered where an agent's children go; it never covered what an
agent may do itself, which is now answered too, by the split into two roles with two
prompts. Both are in Product decisions and neither is open. What follows is.*

**Real cross-repo dispatch does not exist and is not close.** The store is per repo, so a
child in another repo would have no parentage, no messaging, no status, no board row and
no cleanup reaching it — that is a multi-store fleet, not a flag. What ships instead is a
question to Andrew, and one click that runs `sb new` in the other repo, where the agent
belongs to that repo alone. No agent can do it. Whether the missing thing is ever built is
undecided. — open 2026-08-14, the one click 2026-12-17

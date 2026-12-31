# switchboard

**Run a team of AI coding agents from one page.**

https://github.com/user-attachments/assets/7f727623-3317-4592-8e9f-089cf50d39d2

One coding agent on a real repository can run out of context partway through a job. switchboard lets an agent bring in other agents when the job needs them, and gives you one page where you watch the work and make the calls that are yours.

## How it works

- **You start a task.** Type what you want in the page's New task box, or run `sb new "..."`. An agent takes the job in a git worktree of its own.
- **It asks when a choice is yours.** The agent asks once, with the options and the one it recommends, and carries on when you answer.
- **It brings in helpers when the job needs them.** Researchers, builders, and a fresh reviewer for every change that lands. Claude Code and Codex agents can review each other's work.
- **Every message goes through one command.** Agents reach each other and you only through `sb`, which saves every message.
- **What is not for now goes in Later.** Tell an agent to save something, or select text and press Later. A copy of the agent writes a note with everything a fresh agent needs, and Start begins it whenever you like.
- **You approve, sb merges.** Agents do not merge without your yes. Press Approve on the pull request's page and sb merges that exact commit once its checks pass.

## The page

| View | What it shows |
|---|---|
| Workbench | One task: its question for you, its pull requests, its timeline and an agent's conversation |
| Track | One row per task, with its pull requests across seven stages from Clarifying to Done |
| Agents | The agents on every open task in the repo, and what each is doing |
| Stats | Tokens used and lines merged, for today or the last 7 or 30 days |
| Terminals | Terminals that belong to no open task. An agent's own terminal opens from the agent |

## Quick start

Built on macOS. Needs Python 3.11 or later, [herdr](https://herdr.dev) 0.9.5 or later, Claude Code, and the GitHub CLI logged in with a GitHub remote on your repository. Codex is optional.

```sh
git clone https://github.com/Andrew3019/switchboard
export PATH="$PWD/switchboard/bin:$PATH"
cd your-repo
sb doctor
sb init
sb web
```

`sb doctor` checks herdr's version and anything that conflicts with switchboard.

## Under the hood

- About 45,000 lines of Python with no required packages, and a React page.
- One SQLite database per repository holds the agents, messages and events.
- Nothing blocks. An agent that waits on another ends its turn and is woken when the answer lands.
- Claude Code hooks record the start and end of every turn, so a stalled agent shows on the page.
- About 2,300 tests that need no network and no herdr.

## Status

A personal tool, used every day to build itself. MIT licensed.

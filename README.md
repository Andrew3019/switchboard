# switchboard

**Run a team of AI coding agents from one page.**

<img width="1440" alt="The switchboard page" src="https://github.com/user-attachments/assets/7e7631c5-7453-49a7-b2e2-2810cb6a4204" />

One coding agent on a real repository runs out of context partway through the job. switchboard gives every job a team instead, and one page where you watch it work and make the calls that are yours.

## How it works

- **You start a task.** Type what you want in the page's New task box, or run `sb new "..."`. An agent takes the job on its own git branch.
- **It asks before it builds.** When a choice is yours, the agent asks once, with the options and the one it recommends, and waits for your answer.
- **It puts up a team.** Builders work in parallel on separate branches. A fresh agent reviews each pull request, and Claude Code and Codex agents can review each other's work.
- **Agents talk to each other, not through you.** Every message goes through one command, `sb`, so every exchange is on the record.
- **You approve, sb merges.** Nothing merges until you approve it on the pull request's page, and sb merges only the commit you saw.

## The page

| View | What it shows |
|---|---|
| Workbench | One task: its question for you, its pull requests, its timeline and the agent's conversation |
| Agents | The team on a task, who is working and who is waiting |
| Track | Every task's branches moving through seven stages, from Clarifying to Done |
| Timeline | Each step of a task, grouped by branch |

## Quick start

Built on macOS. Needs Python 3.11 or later, [herdr](https://herdr.dev) and Claude Code. Codex is optional.

```sh
git clone https://github.com/Andrew3019/switchboard
export PATH="$PWD/switchboard/bin:$PATH"
cd your-repo
sb init
sb web
```

## Under the hood

- About 45,000 lines of Python using only the standard library, and a React page.
- One SQLite store. Modules meet at the store, not at each other.
- Nothing blocks. An agent that waits on another ends its turn and is woken when the answer lands.
- Claude Code hooks record the start and end of every turn, and a stop gate refuses a turn that ends without a report.
- About 2,300 tests that need no network and no terminal manager.

## Status

A personal tool, used every day to build itself. MIT licensed.

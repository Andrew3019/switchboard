# Model selection: what switchboard uses, what it should use

Three scouts fed this: the model landscape and cost, community sentiment, and what
this repo actually does today.

Dated 2026-08-16. Opus 5 is three weeks old, so all sentiment here is fresh and unsettled.

**Since superseded, 2026-09-27:** Anthropic shipped Opus 5.5, which beats Opus 5 on every
published benchmark at roughly 40% lower cost and 30% faster. Andrew moved every Opus tier
in `defaults/models.toml` — `default`, `strong`, `opus-5-medium` and `prose` — to
`claude-opus-5-5` at medium effort, so all four now resolve identically. `prose` moved with
them, and that one is a knowing override rather than a like-for-like upgrade: its 4.8 pin was
about writing style, not capability, and Opus 5.5's prose and verbosity behaviour has not been
independently verified. If the "Claudeslop" complaints below still apply to 5.5, `prose` is
the tier to revisit.

**Superseded again, 2026-12-22:** Anthropic shipped Opus 5.6 and Sonnet 5.6 on 2026-12-21 at
the same prices as 5.5: $4 / $20 and $2 / $10. Andrew moved every Opus tier to
`claude-opus-5-6` and every Sonnet tier (`cheap`, `careful`) to `claude-sonnet-5-6`, efforts
unchanged, and moved `researcher` from `cheap` to `careful` (Sonnet 5.6 at high).

- Opus 5.6 against 5.5, from Anthropic's launch post: Terminal-Bench 4.1 73.0% against 69.2%,
  FrontierCode at medium 56% against 31%. One independent test (computingforgeeks) found it
  about twice as fast and 44% cheaper per coding task at medium. Its one reported regression,
  ProgramBench, Anthropic puts down to running out of context before submitting.
- Sonnet 5.6 against 5.5: FrontierCode at medium 47% against 15%, Terminal-Bench 4.1 67.9%
  against 68.8%. It costs 10 to 33 percent more per run at the same effort.
- No role moved from Opus to Sonnet. At medium, Opus 5.6 cost $0.015 per task against
  Sonnet 5.6's $0.010 in that test, which is a small gap for the roles doing the long work.
- Prompt changes followed Anthropic's "Prompting Claude Opus 5.6" guide: the human-facing rule
  that let agents drop articles and copulas was removed, and a line was added to keep code
  blocks indented under their bullets. Its "reduce unnecessary check-ins" text was left out,
  because Anthropic reports it lowers how well the model follows its system prompt.

The model table below is current. Everything after it describes the state on 2026-08-16.

## The models, briefly

| Model | id | $/MTok in/out | ~$ per agent task | What it is for |
|---|---|---|---|---|
| Fable 5 | `claude-fable-5` | $10 / $50 | $1.40–4.40 | Hardest reasoning, longest autonomous runs. Slow. Runs until stopped. |
| Opus 5.6 | `claude-opus-5-6` | $4 / $20 | — | Current flagship since 2026-12-22. The pin for `default`, `strong`, `opus-5-medium` and `prose`. |
| Sonnet 5.6 | `claude-sonnet-5-6` | $2 / $10 | — | The pin for `cheap` and `careful` since 2026-12-22. |
| Opus 5.5 | `claude-opus-5-5` | ~40% under Opus 5 | — | Flagship from 2026-09-27 to 2026-12-22. Beats Opus 5 on every published benchmark, and is reported ~30% faster. Superseded Opus 5 as the pin for `default`, `strong`, `opus-5-medium` and `prose`. Exact rates not checked against the console. |
| Opus 5 | `claude-opus-5` | $5 / $25 | $0.70–2.20 | Anthropic's default for agentic coding. Thinking on by default. Chattiest of the family. |
| Opus 4.8 | `claude-opus-4-8` | $5 / $25 | $0.70–2.20 | Previous flagship, same price. Terser than 5. Under-reaches for subagents/search. |
| Opus 4.7 / 4.6 | `claude-opus-4-7` / `-4-6` | $5 / $25 | $0.70–2.20 | Older. No reason to pick over 4.8 except pinning. |
| Sonnet 5 | `claude-sonnet-5` | $2 / $10 | $0.30–0.90 | Prior-Opus-tier quality at ~2.5x less. Full effort ladder. |
| Haiku 4.5 | `claude-haiku-4-5-20251001` | $1 / $5 | $0.15–0.45 | Cheapest. Not a like-for-like substitute; also its permission classifier stalls unattended agents. |

All of these are active, none retired. Opus 5, 4.8, 4.7 and 4.6 cost exactly the same as each
other, so choosing among those four is a behaviour choice and never a cost one; Opus 5.5
broke that, being both newer and cheaper.

Task-cost figures assume 150k–500k input / 20k–60k output with ~80% cache reads.
That cache ratio is our own modelling assumption, not an Anthropic number.

One open question: Sonnet 5 shows $2/$10 live, but cached docs call that an intro rate
reverting to $3/$15 after 2026-08-31. Unresolved — worth a console check.

## What switchboard does today

Roles name a *tier*, not a model. `defaults/models.toml` is the only file where a
model name appears.

- `cheap` → `--model sonnet --effort medium`
- `default` → **nothing passed at all** — whatever the Claude Code CLI itself defaults to
- `strong` → `--model opus --effort high` — **used by no shipped role**

So: **researcher is on Sonnet 5. Everything else is unpinned**, riding the CLI's own
default (currently Sonnet 5 in observed sessions). Nobody is on Opus by default, anywhere.

Overriding is possible per-role (`.switchboard/roles.toml`) or per-call
(`sb delegate --model <tier>`); an unknown tier name passes straight through as a
literal model id, so `--model claude-opus-4-8` already works today.

## The table

"Best" = what the work actually needs, on capability. "Reddit" = what the community
would pick, weighted toward your dislike of Opus 5's style.

| Role / task | Current | Best (capability) | Preferred (Reddit / style) | Recommendation |
|---|---|---|---|---|
| **dispatcher** — route an ask to lead or worker | CLI default (Sonnet 5) | Sonnet 5 | no view | **Opus 4.8, medium** (`prose`) — the decision is small, but this is the top agent and the only one a person reads unmediated, which is what `prose` is for |
| **lead** — split work, synthesise, write to humans | CLI default (Sonnet 5) | Opus 5 | **Opus 4.8** | **Opus 4.8, high** — leads write the prose you read; this is where the style complaint bites |
| **worker** — implementation, and the fallback for any undefined role | CLI default (Sonnet 5) | Opus 5, xhigh | **Opus 4.8** (contested) | **Opus 5** (`default`) — stays on Claude whatever the coding scores say, because it is `default_role` and `fallback_role` both, and a codex tier here puts a codex-cli dependency on every ordinary spawn |
| **builder** — the code-writing leaf, asked for by name | GPT-5.6-sol, medium | GPT over Claude for code | GPT over Claude for code | **Opus 5, medium** (`opus-5-medium`) again since 2026-09-10 — it was this tier from 2026-09-01, spent three days on `gpt-luna-max-effort` as the one shipped role on codex, and is back (Andrew). A role file cannot know whether the next job handed to a builder is direct-path, so the cheap tier goes back to being chosen per spawn by whoever does |
| **researcher / scout** — read, map, report | Sonnet 5, medium | Sonnet 5 | no view | **keep**, bump to high effort for a first scout |
| **reviewer** — read work, give a verdict | CLI default (Sonnet 5) | Opus 5, high | Opus 5 | **Sonnet 5, high** (`careful`) — Opus 5 is the better diagnostician, but reviewers fan out one per diff, so the shipped default takes the effort dial instead and `--model strong` escalates the review that earns it |
| **qa** — does the thing actually work | CLI default (Sonnet 5) | Sonnet 5, high | no view | **Sonnet 5, high** — tool-driven verification, not deep reasoning |
| **adversarial review** (a procedure a lead runs) | inherits reviewer/CLI default | Opus 5, high | Opus 5 | **Opus 5, high** — the explicit escalation the reviewer row reserves it for; run more of them rather than making every review costlier |
| **summarisation** (`sb done`) | whoever wrote it | n/a | n/a | not separable — it rides the agent's own model |
| **direct-path implementation** (a tier, not a role) | n/a | n/a | n/a | **GPT-6-Luna, max** (`gpt-luna-max-effort`, or `luna`) — the cheap model thinking as hard as it can, for work whose requirements are already settled. Named per spawn on a `worker` or `builder`, by whoever judged the work direct; no role defaults to it. `lead`, `dispatcher` and `reviewer` are refused it in `defaults/models.toml`. Ships ON since 2026-09-07, and carries a raised context budget (872k window, 650k auto-compact) |

## What the community actually says

The output-style complaint is real and broad, not a fringe view. Within a week of
Opus 5's launch the community had coined "Claudeslop" for its verbosity, hedging and
apology loops, with a circulating catalogue of tics: "load-bearing", em-dashes,
"worth stating plainly", "full stop", "isn't just X — it's Y". People report rolling
back to Opus 4.8 or 4.6, or paying up for Fable 5, specifically to escape it.

Two things worth acting on:

- **Generic "be concise" reportedly does not work.** What works is naming the specific
  tics. Anthropic's own guidance agrees on the mechanism: lowering effort does not
  shorten Opus 5's output, only an explicit brevity instruction does (~20% in their
  testing).
- **Remove "double-check your work" phrasing.** On Opus 5 that makes it worse — it
  already over-verifies. Good advice on older models, inverted here.

Both are prompt changes, not model changes, and both are cheap.

Coding quality is genuinely split: Opus 5 is praised for long unattended runs and bug
diagnosis, but a repeated counter-claim is that it is "a clear step down from 4.8 at
implementing" and burns roughly twice the tokens for the same task. A real minority
holds that 4.6 was the last good model. Nobody has settled this yet.

Sentiment on Sonnet 5 and Haiku 4.5 is thin — the cost-conscious crowd has not weighed
in post-launch. Treat the Sonnet recommendations above as reasoning from capability and
price, not as community consensus.

## Two gaps found on the way

Reported rather than fixed — neither was in scope at the time.

1. **`sb restore` drops a per-call `--model` override.** It re-resolves the tier from
   the agent's role alone, so an agent spawned `--model strong` comes back on its role's
   plain tier (`switchboard/broker.py:4643-4648`).
2. **The `default` tier pinned nothing**, so the roles on it followed whatever the Claude
   Code CLI decided its default was — which could change under you without any switchboard
   change, and meant switchboard could not answer "what model is my fleet on".
   **Since closed**: every shipped Claude tier now names a concrete id
   (`defaults/models.toml`), `default` among them at `claude-opus-5-6` since 2026-12-22, `claude-opus-5-5` from 2026-09-27, and
   at `claude-opus-5` before that. `standard` is the one
   tier left that still defers, and it defers on purpose — it is the name for that answer.

## What this costs

Pinning `default` to Opus 5 is where the money goes. `worker` is the role still on that
tier, so worker spawns move off the CLI's Sonnet-5 default and onto Opus 5: roughly
$0.30–0.90 to $0.70–2.20 per task, call it 2.5x on the role that does the heavy work.
`lead` was already Opus-tier through `prose` and does not move.

Reviewer was the third candidate for that move and went the other way. `careful` is Sonnet 5
at high effort — the same model it was already running on, at the same price per token — so
it buys the extra judgement with effort rather than with a bigger model, and `--model strong`
is there for the review that genuinely needs Opus. dispatcher, researcher and qa are
unchanged.

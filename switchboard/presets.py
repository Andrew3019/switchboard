"""Presets — drop-in prompt text, per repo.

A preset is one markdown file in `<repo>/.switchboard-shared/presets/<name>.md` if everyone
who clones the repo should have it, or `<repo>/.switchboard/presets/<name>.md` if only this
machine should. Adding a behaviour means adding a file; nothing registers it, nothing
imports it.

    sb delegate "review PR 42" --role reviewer --with evidence --with @report-bug
    sb presets adversarial                       read one instead of being spawned with it

The second line is the other half. Not every preset is a disposition stapled onto a spawn
— some are procedures an agent is told to go and follow, bound to nothing and read by name
when the job comes up. `text()` below is that path, and `adversarial` is why it exists.

This was called a "plugin" until the word was needed for something else. A preset is
prompt text and cannot run; a plugin is Python and can. `.md` versus `.py` is the whole
sorting rule, and it is why the two now have separate names, separate directories, and
separate bindings files. See `design/PLUGIN-REDESIGN.md` §1.

Instructions, and nothing else
------------------------------

A preset never selects a role, a model, permissions, a place in the hierarchy or runtime
configuration (INV-61, spec §5). It is a procedure — `adversarial`, `verify`, this repo's
`house-rules` — and the whole point of keeping it to that is that the SAME preset then
applies to any role on any model, and applying one cannot change what an agent IS.

That is already the shape of this module rather than a rule bolted onto it: a preset has
no fields, so there is nowhere to put a role or a model. Two consequences worth naming,
because both look like counter-examples and neither is one:

- `presets.toml` has a `[roles]` table. That BINDS a preset to a role — it says which
  agents get these instructions — and it is the opposite of a preset choosing a role. The
  choice still belongs to whoever types `--role`. See `defaults/presets.toml`, which keeps
  the bindings out of `roles.toml` for exactly this reason.
- A preset's TEXT may well tell its reader to `sb delegate --role reviewer`. That is an
  instruction about some OTHER agent, which is what a procedure is made of. It selects
  nothing about the agent holding the preset.

`body()` is where the one shape that would break this is refused: TOML front matter, which
is how a ROLE file declares its model and means nothing at all here.

Why files rather than lines in the protocol:

- The protocol is what EVERY agent needs. A preset is what SOME agents need, and paying
  for it on every spawn is exactly the context tax C0 warns about.
- Presets are per-repo, so what switchboard's agents need has no bearing on lore's.
- They are editable without touching code, which is the point of "customizable".

Preset FILES are layered, and this docstring claimed for a long time that they were not —
as did `defaults/presets.toml` and `verify.md`, which built an argument on top of the claim.
See `available()`: the shipped directory is read first and a repo's `<name>.md` replaces the
shipped one of that name. It has to work that way, because shipping BINDINGS without the
files they name leaves a fresh clone pointing at an untracked directory.

What the original no-layering argument was protecting — that a shipped preset should not
arrive in every repo whether or not it suits the work — is carried instead by the split
between shipping and binding. Shipping a file makes a preset NAMEABLE; only a binding makes
it APPLIED. Bindings join across layers rather than replacing, so adding one cannot silently
drop another, and an unwanted shipped preset costs a repo nothing.

Files are written multi-line for humans and flattened to a single line on the way out,
because herdr rejects newlines in agent arguments — the constraint that already forced
the protocol out of CLAUDE.md and into the system prompt.

An unrecognised `--with` value is passed through verbatim, so a one-off instruction still
works without creating a file for it.

One notation, two kinds of thing
--------------------------------

A preset and a plugin may share a name, so the `@` sigil says which is meant:

    all = ["own-files", "@todo"]

`own-files` is a preset file; `@todo` is the fragment shipped by the plugin `todo`. Three
rules, in this order (§3.3):

- `@<name>` that does not resolve to an enabled plugin with an `agent.md` FAILS. The `@`
  prefix is reserved and there is no literal passthrough for it.
- A **bare** name matching no preset file but matching an enabled plugin is an ERROR
  naming the sigil. Without this, `--with todo` ships the one-word string `"todo"` into a
  system prompt: it looks like success and is not.
- Every other bare name behaves exactly as before — preset file if one matches, otherwise
  literal passthrough.

Resolving `@<name>` reads one markdown file and stops. Nothing here imports a plugin, and
that is the property the whole load model of `plugins.py` rests on: `delegate` is the verb
the entire system runs on, and it has never heard of plugin code.

How a fragment fails depends on how it was asked for
----------------------------------------------------

`explicit` is the set of names the caller named by hand — `delegate`'s `extra`, which is
`--with`. A fragment in it that will not resolve raises; one that arrived from a binding in
`presets.toml` is skipped with a note, because delegation must not fail over somebody's
half-installed todo plugin. The default is the empty set, and that is the correct default
rather than merely a compatible one: a name nobody typed is a binding.

The bare-name rule is NOT asymmetric, and the difference is the point. `@todo` failing is
a statement about this machine — the plugin is not installed here yet — which is a
condition a spawn should survive. A bare `todo` is a statement about the file: there is no
reading under which shipping the literal word was intended, and it is wrong everywhere the
file is read.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Collection, Iterable, Optional

from . import config
from . import plugins as plugins_mod
from . import validate

# What tells a plugin's fragment from a preset file wherever prompt text is named.
SIGIL = "@"

# Named in the error you get for a plugin that is available but off, because that error's
# whole job is to say where the fix goes. Assembled from `[paths]` so it cannot become a
# lie the day someone moves the file.
_ENABLEMENT_HINT = "{}/{}".format(config.setting("paths.repo_dir"),
                                  config.setting("paths.plugins_file"))

# Both of these are `[paths]` entries in settings.toml — see config.py. The functions stay
# because "where do presets live" is a question the rest of the code should ask rather than
# assemble for itself.
#
# Each reads the new key and falls back to the pre-rename one, so a repo still holding
# `.switchboard/plugins/` and `.switchboard/plugins.toml` keeps working untouched. There is
# no flag day: the fallback only applies when the new spelling is genuinely absent, so a
# repo that has moved never looks at the old path again.


def preset_dir(repo: Path) -> Optional[Path]:
    return config.path_for_legacy("presets_dir", "plugins_dir", repo)


def bindings_file(repo: Path) -> Optional[Path]:
    return config.path_for_legacy("presets_file", "plugins_file", repo)


def shared_preset_dir(repo: Path) -> Optional[Path]:
    """The repo's COMMITTED presets — see `config.shared_dir`. This is where a preset goes
    when everyone who clones the repo should have it, `.switchboard/presets/` where it goes
    when only this machine should."""
    return config.shared_path_for("presets_dir", repo)


def available(repo: Path) -> dict[str, Path]:
    """Every preset this repo can name — shipped, then committed, then machine-local.

    Layered like everything else in `defaults/`: a `<name>.md` in a later layer replaces the
    earlier one of that name, and a repo with no preset directory at all still gets the
    shipped ones. Without this the shipped `presets.toml` bound names to files that only
    existed in an untracked directory, so a fresh clone had bindings pointing at nothing —
    and the same held for a repo's own house rules until the committed layer existed.
    """
    found: dict[str, Path] = {}
    shipped = config.defaults_dir() / "presets"
    for d in (shipped, shared_preset_dir(repo), preset_dir(repo)):
        if d is None or not d.is_dir():
            continue
        found.update({f.stem: f for f in sorted(d.glob("*.md"))})
    return found


def flatten(text: str) -> str:
    """Markdown on disk, one line on the wire. See `config.flatten` — the same rule applies
    to the protocol, to role prompts, and to these, so it lives in one place."""
    return config.flatten(text)


# What a preset may NOT declare — the whole of INV-61, enforced where the file is read.
#
# A preset is a reusable set of INSTRUCTIONS and nothing else: it never selects a role, a
# model, permissions, a place in the hierarchy or runtime configuration (spec §5). Those are
# separate choices, which is what lets one preset apply to any role on any model.
#
# Structurally a preset already cannot carry them: there is no field anywhere in this module
# to put one in, and every path below turns the file into prompt TEXT. What is missing without
# this check is the FRONT MATTER case. `config.front_matter` is how a ROLE file declares
# `model = "careful"`, the notation is shipped and documented (`sb presets sb-setup`), and a
# preset with a `+++` block gets none of that meaning — `flatten` would ship the raw TOML into
# a system prompt as prose. So the one shape that looks like a bundled preset is refused by
# name, rather than half-working.
#
# Refused however it arrived, unconditionally, for the same reason a bare plugin name is
# (see the module docstring): this is a statement about the FILE, and there is no reading
# under which the TOML was meant to be prompt text. Unlike a missing `@fragment`, it is
# wrong in every repo that reads it, so surviving the spawn would be the worse outcome.
def body(path: Path) -> str:
    """One preset file's raw text, refused if it tries to be more than instructions."""
    raw = path.read_text()
    declared, _ = config.front_matter(raw)
    if declared:
        raise validate.Invalid(
            f"{path}: a preset is instructions only and has no fields — it cannot select a "
            f"role, model, permissions or configuration (spec §5). Delete the front matter "
            f"({', '.join(sorted(declared))}); role and model are named at spawn with "
            f"--role/--model, and configuration lives in the repo's config.")
    return raw


def text(repo: Path, name: str) -> tuple[Path, str]:
    """One preset's prose, and the file it came from. Raises `KeyError` if there is none.

    For READING a preset rather than being spawned with one. Some presets are procedures
    an agent is told to go and follow — `adversarial` is the shipped example — and until
    this existed the only way to reach one was to be spawned with it already stapled on,
    which meant every such agent paid its length forever whether it ran the procedure or
    not. Discovering that a procedure exists and reading it on demand is the cheaper shape,
    and it is the one an orchestrator told "run an adversarial review" actually needs.

    `config.prose` rather than `flatten`: the caller is going to read this.
    """
    found = available(repo)
    if name not in found:
        raise KeyError(name)
    path = found[name]
    return path, config.prose(body(path))


def bindings(repo: Path) -> tuple[tuple[str, ...], dict[str, tuple[str, ...]]]:
    """Returns (applied to every agent, per-role additions).

    Shipped bindings joined with this repo's: a repo adding one must not wipe the others.
    """
    return config.preset_bindings(repo)


def for_role(repo: Path, role: str, extra: Iterable[str] = ()) -> list[str]:
    """Layered, most general first: every-agent -> this role -> the caller's `--with`.

    Each layer APPENDS. A role adds to the repo baseline and a caller adds to both, so
    neither can silently drop something the repo decided every agent should have. Only
    `[except]` in `presets.toml` takes an every-agent binding away from a role.
    """
    every, per_role = bindings(repo)
    without = config.preset_exceptions(repo).get(role, ())
    out = [n for n in every if n not in without]
    for n in (*per_role.get(role, ()), *extra):
        if n not in out:
            out.append(n)
    return out


def resolve(
    names: Iterable[str],
    repo: Optional[Path] = None,
    *,
    explicit: Collection[str] = frozenset(),
    on_event: Optional[Callable[..., None]] = None,
) -> list[str]:
    """Turn `--with` values and bindings into prompt lines.

    `@<name>` becomes that plugin's `agent.md`, clipped to its budget. A name that matches
    a preset file becomes that file's contents. Anything else is a literal instruction, so
    throwaway customization needs no file at all.

    `explicit` is the names the caller named by hand; see the module docstring for why a
    fragment in it raises where one from a binding is skipped. `on_event` is how the two
    non-fatal outcomes — a skipped fragment and a truncated one — reach the store and,
    for the ones a person should see, stderr. It takes `store.log_event`'s keywords, so a
    caller holding a database handle passes one line. No callback means no reporting,
    which is what a test or a `--json` reader wants.
    """
    repo = Path(repo or Path.cwd())
    found = available(repo)
    out = []
    for n in names:
        if n.startswith(SIGIL):
            line = _fragment(repo, n[len(SIGIL):],
                             explicit=n in explicit, on_event=on_event)
        elif n in found:
            line = flatten(body(found[n]))
        elif n in plugins_mod.enabled(repo):
            # The one-word-string failure, made loud. Not conditioned on `explicit`: a
            # bare plugin name is wrong however it arrived.
            raise validate.Invalid(
                f"'{n}' is a plugin fragment — write '{SIGIL}{n}'")
        else:
            line = n
        if line:
            out.append(line)
    return out


def _fragment(repo: Path, name: str, *, explicit: bool,
              on_event: Optional[Callable[..., None]]) -> Optional[str]:
    """One `@<name>`, resolved — or the failure, rendered per its provenance.

    An enabled plugin is required, not merely an available one: enabled is the state that
    says this repo runs the thing, and injecting instructions for verbs that will not
    dispatch tells an agent to run commands it cannot.
    """
    line = plugins_mod.fragment(repo, name) if name in plugins_mod.enabled(repo) else None
    if not line:
        why = _unresolved(repo, name)
        if explicit:
            raise validate.Invalid(why)
        _report(on_event, kind="fragment_skipped", plugin=name, reason=why)
        return None
    clipped = plugins_mod.clip(line)
    if clipped != line:
        # Logged rather than printed: the fragment still went out, the spawn was fine, and
        # the person who needs to know is whoever edits agent.md next — not whoever is
        # delegating right now.
        _report(on_event, kind="fragment_truncated", plugin=name,
                chars=len(line), limit=plugins_mod.FRAGMENT_BUDGET)
    return clipped


def _unresolved(repo: Path, name: str) -> str:
    """Why `@<name>` did not resolve, phrased for whoever has to fix it.

    Three distinct conditions with three distinct fixes, so they get three distinct
    sentences: one message covering all of them would send you to the wrong file twice
    before the right one.
    """
    at = f"{SIGIL}{name}"
    if name not in plugins_mod.available(repo):
        return f"'{at}' names no plugin — see `sb plugin list`"
    if name not in plugins_mod.enabled(repo):
        return (f"'{at}' is not enabled — add it to {_ENABLEMENT_HINT}: "
                f'enabled = ["{name}"]')
    return (f"'{at}' has no agent.md, so the plugin '{name}' contributes no prompt text")


def _report(on_event: Optional[Callable[..., None]], **payload: Any) -> None:
    if on_event is not None:
        on_event(**payload)


# -- the transition, reported rather than enforced (§8.2) ----------------------


def deprecations(repo: Path) -> list[str]:
    """Pre-rename spellings still on disk, each with the exact command that moves it.

    There is no flag day. `.switchboard/plugins/` holding `*.md` and `.switchboard/plugins.toml`
    holding `all`/`[roles]` both still work — a preset is a FILE and a plugin is a DIRECTORY
    with an `__init__.py`, and the two TOML vocabularies are disjoint, so nothing has to
    guess. What is missing without this is any signal that a repo is on the old spelling at
    all, and the whole job of `sb doctor` is to say so out loud before the fallback is
    someday retired.

    Notices, not problems: nothing here is broken and none of it changes the exit code. The
    `git mv` is exact so the fix is a paste, not a puzzle.
    """
    out: list[str] = []
    d = config.repo_dir(repo)
    if d is None:
        return out

    old_dir = config.path_for("plugins_dir", repo)
    new_dir = config.path_for("presets_dir", repo)
    stale = sorted(p for p in old_dir.glob("*.md")) if old_dir and old_dir.is_dir() else []
    for p in stale:
        note = (f"preset in the pre-rename directory: {_rel(p, repo)}\n"
                f"       git mv {_rel(p, repo)} {_rel(new_dir / p.name, repo)}")
        # Only when the new directory is genuinely absent is the old one still read
        # (`config.path_for_legacy`). Once it exists, the old one is dead weight that looks
        # live — a strictly worse state than being on the old spelling, and the one worth
        # shouting about.
        if new_dir is not None and new_dir.is_dir():
            note += (f"\n       (ignored — {_rel(new_dir, repo)}/ exists, so nothing "
                     f"reads this file)")
        out.append(note)

    old_file = config.path_for("plugins_file", repo)
    new_file = config.path_for("presets_file", repo)
    if old_file is not None and old_file.is_file():
        data = config.read_toml(old_file)
        binds = [k for k in ("all", "roles") if k in data]
        if binds:
            what = " and ".join(f"`{k}`" for k in binds)
            if "enabled" in data:
                # Both meanings in one file. It parses correctly — the keys are disjoint —
                # but `git mv` would carry the enablement away with the bindings, so the
                # fix is a split and saying "mv" here would be wrong.
                out.append(
                    f"{_rel(old_file, repo)} holds both meanings: {what} are preset "
                    f"bindings, `enabled` is plugin enablement\n"
                    f"       move {what} into {_rel(new_file, repo)} and leave "
                    f"`enabled` where it is")
            elif new_file is not None and new_file.is_file():
                out.append(
                    f"preset bindings in {_rel(old_file, repo)} are ignored — "
                    f"{_rel(new_file, repo)} exists and wins\n"
                    f"       merge {what} into {_rel(new_file, repo)} and delete the old file")
            else:
                out.append(
                    f"preset bindings in the pre-rename file: {_rel(old_file, repo)}\n"
                    f"       git mv {_rel(old_file, repo)} {_rel(new_file, repo)}")
    return out


def _rel(p: Path, repo: Path) -> str:
    """Relative to the worktree when it can be, so the `git mv` is runnable where you are.

    Deliberately not resolved: `.switchboard/` is frequently a symlink into the main
    checkout, and resolving it would take the path outside the worktree and turn a runnable
    `git mv` into an absolute one that git may refuse.
    """
    try:
        return str(Path(p).relative_to(Path(repo)))
    except ValueError:
        return str(p)

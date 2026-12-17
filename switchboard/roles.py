"""Role profiles.

A role is a spawn profile: which model tier, and the prompt that tells an agent who it
is. Vocabulary is data (C12): repositories may add definitions, while callers still have
to select one of the effective roles or use the explicit ad-hoc prompt path.

A role names a TIER only. What a tier maps to — provider, model, effort — is models.py's
job, so no model name appears here. And no role name, disposition or prompt appears here
either: the definitions are files, one markdown file per role, read by config.py.

    defaults/roles/<name>.md          shipped
    <enabled plugin>/roles/<name>.md  plugin-specific specialists
    <repo>/.switchboard/roles.toml    this repo's overrides
    <repo>/.switchboard/roles/*.md    this repo's own roles, in the same form

Later layers override earlier ones FIELD BY FIELD, so changing a reviewer's tier keeps its
prompt. See config.py for the merge rules.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from . import config, models

# Agents ask for a tier, never a model id. Keeps model names out of prompts and templates,
# survives model churn, and ports to another backend unchanged (P0).


def _default_tier() -> str:
    """The tier a role gets when its own file does not name one."""
    return config.setting("vocabulary.default_tier")


# THE CAPABILITY STRINGS. A gated action is one of these, checked through
# `Broker.require_capability`; adding a rule means adding a string here, not another
# refusal function beside the gate. The vocabulary is OPEN-ENDED on purpose — `merge`,
# `self-configure` and whatever comes next are each one string plus one gate, not a
# subsystem — and it lives here rather than in the broker because a role's default bundle
# is written in terms of it and `roles` is the lower module.
#
# There is deliberately no `start`. `sb start` is a hardcoded, fail-closed, human-only gate
# in the CLI (`cli.py`, the `start` branch) and it stays there: a grantable version of it is
# how a top would come to mint another top, so the string does not exist to be granted.
CAP_SPAWN = "spawn"                    # may this caller spawn an agent at all?
CAP_FORK = "fork"                      # does this caller's spawn mint a space of its own?
CAP_DISPATCH = "dispatch"              # may it hand work to an agent it did not spawn?
CAP_WRITE_TRACKED = "write-tracked"    # may it write files git tracks?

# THE WHOLE VOCABULARY, as one set. `sb grant` checks against it and refuses anything else,
# and that refusal is the fail-CLOSED half of the grant path: a grant is durable, silent and
# irrevocable, so a typo (`--delegable wrte-tracked`) must be an error rather than a row
# nothing will ever read and nobody will ever notice is dead.
#
# Open-ended still means what it said — a new gated action is a new string here plus one
# gate, not a subsystem — but "open-ended" is about how the set GROWS, not about accepting
# whatever a caller types. `start` is not in it and never will be.
CAPABILITIES = frozenset({CAP_SPAWN, CAP_FORK, CAP_DISPATCH, CAP_WRITE_TRACKED})

# THE SIDE-EFFECT CLASS (spec §2.1, unit E4). `write-tracked` above is ONE INSTANCE of it,
# and this is the reader that makes the class a class: which capability strings name *an
# action that produces a side effect sb mediates, and that therefore wants review before it
# lands*, and which sb-mediated BOUNDARY each is checked at. It is DATA — a table in
# `[capabilities.side_effects]`, shipped with one row and extensible by any repo — for the
# same reason the capability vocabulary is open-ended: a deploy repo whose dangerous action
# is `terraform apply` mints `deploy` there and gets the same grant/seed/enforcement
# mechanics with no structural change and no second refusal function.
#
# NOT A SECURITY CONTROL, and the code that reads this must not be built as one. There is
# no filesystem chokepoint anywhere in sb (`hooks.py` installs `UserPromptSubmit` and
# `Stop`; there is no `PreToolUse`), so every instance of this class is a POST-HOC check on
# the sanctioned path, never a preventive per-write gate. This is substrate generality:
# the substrate is more general than the one instance shipped on it.
#
# `write-tracked`'s semantics are NOT stretched to cover cloud state. It would gate the
# `.tf` EDIT — the safe half — and be silent on the APPLY, and two agents in two isolated
# worktrees can each still apply against the same state file. The answer to that repo is
# its own string in this table, not a wider reading of this one.
def side_effect_capabilities(repo: Optional[Path] = None) -> dict[str, tuple[str, ...]]:
    """`{capability: the boundaries it is checked at}` for this repo.

    Read fresh rather than frozen at import: a repo's `.switchboard/settings.toml` is one
    of the layers, so freezing it would mean the shipped table was the only one that could
    ever be true.

    `start` is dropped whatever any file says, for the one reason it is dropped from
    `Broker.known_capabilities`: it is not a capability, it is a hardcoded human-only gate,
    and no path may make it grantable — including this one, which feeds that vocabulary.
    """
    table = config.setting("capabilities.side_effects", {}, repo=repo)
    if not isinstance(table, dict):
        raise config.ConfigError(
            "[capabilities.side_effects] must be a table of `capability = [boundary, ...]`, "
            f"got {table!r}")
    out: dict[str, tuple[str, ...]] = {}
    for cap, boundaries in table.items():
        if cap == "start":
            continue
        if isinstance(boundaries, str):     # one boundary, unbracketed — meant, not a typo
            boundaries = [boundaries]
        if not isinstance(boundaries, list) or any(not isinstance(b, str) for b in boundaries):
            raise config.ConfigError(
                f"side-effect capability '{cap}' must name the boundaries it is checked at "
                f"as a list of strings, got {boundaries!r}")
        out[cap] = tuple(b for b in boundaries if b != config.RESET)
    return out


# ROLES ARE SOFT GUIDANCE, NOT PERMISSION CLASSES (#326, spec §5). This is the one line
# that makes that true, and everything below reads it: EVERY role resolves to the whole
# vocabulary, so no role-based gate ever refuses. "A role describes the job the agent was
# launched to do; it is not a permission class... Roles affect prompt guidance, what
# Switchboard-specific context is included at spawn, and expected focus. They do not impose
# hard capability restrictions: a researcher can still edit code, run commands, delegate and
# spawn." Delegation is an ordinary agent capability now, not one role's privilege.
#
# NEUTRALIZED RATHER THAN RIPPED OUT, deliberately. The broker's gate, `sb grant`, the
# seed/held/passable columns and the side-effect table all stay exactly where they are and
# keep working; what changed is the set they are handed for a role, and that is one
# constant. A repo that needs a real restriction back gets it by narrowing this — one edit,
# one place — rather than by rebuilding a substrate somebody deleted. Removing the substrate
# itself is a later cleanup and was explicitly out of scope here.
#
# IT IS A FLOOR AND NOT A CEILING. A role file's `capabilities` list still widens — the
# vocabulary is open-ended and a repo mints its own strings on a role (`_bundle`) — it just
# cannot take anything away any more.
#
# WHAT STILL REFUSES, and why neither is a role permission class: `sb start` is a hardcoded
# human-only gate with no capability string at all, and a STAMPED TOP takes `TOP_CAPABILITIES`
# below — a fact about a placement (§2.0), not about the `dispatcher` role, which as an
# ordinary agent resolves to everything like every other role.
ROLE_CAPABILITIES = CAPABILITIES

# What a role gets when its own definition names no bundle — the same as what a role that
# names one gets, since #326. Kept as its own name because the readers below say two
# different things with it ("nobody wrote a bundle" and "this bundle"), and a repo
# re-arming role restrictions wants those two decisions separable again.
DEFAULT_CAPABILITIES = ROLE_CAPABILITIES

# The top dispatcher's bundle, and the one bundle that is NOT data (§2.0). A top is a
# placement plus a stamp plus a FIXED set: it is not editable, not layerable by a repo's
# roles file, and not derived from any mutable row. `write-tracked` is absent and that is
# the whole invariant — the top works over a person's own checkout, so the rule is "no
# tracked-file WRITE", not "no fork". It holds `fork` because forking is what a top is FOR:
# it has no space to lend, and holding `fork` gives it no write, no second top and no way
# to leave its position.
TOP_CAPABILITIES = frozenset({CAP_SPAWN, CAP_DISPATCH, CAP_FORK})


def bundle_for_delegate(delegate: bool) -> frozenset:
    """THE BACK-COMPAT READ. What a role's retired `delegate = true/false` meant, as a set.

    A role used to carry that bool, and `.switchboard/roles.toml` and `roles/*.md` files in
    the wild still say so. Rather than break them, the bool maps onto the bundle it always
    meant: `true` is the delegating bundle a lead has below the top, `false` is a leaf that
    may write — which is what every non-delegating role could do, since writing was gated
    nowhere.

    `fork` is not reachable from the bool in either direction: forking was never a role
    property (it read the `is_top` stamp on the caller), so inferring it from `delegate`
    would hand a capability to rows that never had it.

    Applied per config LAYER, in `config._bundled`, so a repo's `delegate` line and a
    shipped `capabilities` line are two spellings of one field and the later one wins.

    INERT SINCE #326, and still called: roles are soft guidance, so both answers are the
    whole vocabulary. The function stays because `config._bundled` runs it per layer to keep
    a `delegate` line and a `capabilities` line one field — dropping it would change how
    files MERGE, which is a different question from what the merged bundle resolves to.
    """
    return ROLE_CAPABILITIES


def _bundle(fields: dict) -> frozenset:
    """A merged role definition's bundle, or a leaf's if it names none.

    SINCE #326 IT IS NEVER NARROWER THAN `ROLE_CAPABILITIES`, whatever the definition says:
    every role resolves to the whole shipped vocabulary, so no role-based gate refuses. A
    file's `capabilities` list is still read, and it can only ADD — which is not a leftover
    but the one thing that list still does. The vocabulary is open-ended and a repo MINTS
    its own strings on a role (`[release] capabilities = ["release"]`), and those strings
    reach `Broker.known_capabilities`, `sb grant` and the side-effect table through here. A
    repo's own extension of the substrate is not a switchboard role permission class, and
    #326 was not asked to take it away.

    So a declared list widens and never narrows. `["!reset", "write-tracked"]` — the
    spelling `config._bundled` gives a retired `delegate` bool, and the spelling a repo used
    to narrow a shipped role with — resolves to everything, which is exactly the
    neutralization: the file still loads, and it no longer takes anything away.

    `delegate` is already gone by here — `config._bundled` rewrites it a layer at a time —
    except on a dict handed straight to `load()` by a test or a caller, which is why the
    bool is still understood and still cannot reach the `Role` model.
    """
    declared = fields.get("capabilities")
    if not declared:
        return ROLE_CAPABILITIES
    return ROLE_CAPABILITIES | frozenset(c for c in declared if c != config.RESET)


@dataclass
class Role:
    name: str
    model: str = ""                 # a TIER name, not a model id
    prompt: str = ""
    capabilities: frozenset = DEFAULT_CAPABILITIES   # the role's DEFAULT bundle
    tiers: Optional[models.Tiers] = field(default=None, repr=False, compare=False)

    # The bundle is a FIELD, not a check against the literal role name. "Bare" is a
    # property of a kind of agent, and a role named `worker` is only today's spelling of
    # it — vocabulary is data (C12), there is no closed set, and a repo that adds its own
    # leaf role or renames this one would slip straight through `role == "worker"`. It
    # defaults to a leaf's bundle for the same reason every other safety default points
    # that way: a role nobody thought about is a leaf, and being wrong that way costs a
    # refusal a person can lift, not a tree of agents nobody meant to exist.
    #
    # It replaces `delegate: bool`, which answered exactly one question — may this agent
    # spawn — and had to grow a second field for every rule after it. A SET answers the
    # next question by holding another string. A repo file that still says `delegate` maps
    # onto a bundle on the way in (`_bundle`), so nothing on disk breaks.
    #
    # It is the CHILD's ceiling: a child is seeded its role template in full at spawn
    # (`seed_for`), regardless of the spawner's own set — the spawner picks the role, the
    # role's template decides what the child holds. What stays bounded by possession is
    # `sb grant`, not the spawn (§2.1).

    def __post_init__(self):
        # Defaulted here rather than in the signature, so that even a Role built by hand
        # gets its tier from `[vocabulary]` rather than from a literal in this file.
        self.model = self.model or _default_tier()
        # A list from TOML, a set from a caller: one type past this point, so membership
        # reads the same everywhere and nothing mutates a role's ceiling in place.
        self.capabilities = frozenset(self.capabilities)

    def spec(self, override: Optional[str] = None) -> models.ModelSpec:
        """The resolved provider + model + effort for this role's tier.

        Everything the spawn layer needs is on the returned spec; see
        `ModelSpec.cli_args()`. Raw model ids require the explicit ``raw:<id>`` selector.

        `override` is a per-call tier name (`sb delegate --model strong`). It goes through
        the same table as the role's own, which is the whole point: a caller that names a
        tier gets that tier's effort too, and neither path can hand a raw tier name to a
        provider CLI. There is deliberately no `model_id()` shortcut any more — it existed,
        it dropped effort silently, and every caller of it was a bug.

        THE ROLE GATE LIVES HERE, and here is the only place it can: a tier that names
        `forbidden_roles`, or that hangs off a settings switch, is refused for THIS role,
        and this method is the one point in the tree where a tier and the role about to run
        on it are both in hand. Every spawn path funnels through it — `Broker.delegate`,
        `sb start`'s top, and the `sb instructions` preview — so the refusal lands before a
        pane exists rather than as an agent already running on a tier meant to be kept away
        from it. It applies to the role's OWN tier as much as to an override: "this role
        may never run on that tier" is a fact about the pair, not about who typed the name.
        """
        spec = (self.tiers or models.load()).resolve(override or self.model)
        spec.gate(self.name)
        return spec

    def stored_spec(self, override: Optional[str] = None) -> models.ModelSpec:
        """Resolve an override read from an existing agent row.

        NO GATE, unlike `spec()` above, and the difference is what the two are for. This
        reads a tier already recorded against an agent that exists — a restore, or the
        codex stickiness read in `Broker.delegate` — and a tier only got into that column
        by passing the gate on the way in. Re-checking it here would mean a settings switch
        flipped off, or a role added to `forbidden_roles`, made a live agent unrestorable;
        a restore should bring an agent back on the tier it was actually running. The
        stickiness read re-resolves through `spec()` before anything spawns, so nothing
        reaches a pane ungated.
        """
        tiers = self.tiers or models.load()
        return tiers.resolve_stored(override) if override else tiers.resolve(self.model)


def load(repo: Optional[Path] = None) -> dict[str, Role]:
    """Role definitions only — what an agent IS.

    Which behaviours get injected into it is a separate concern; see presets.py.
    """
    merged = config.roles(repo)
    tiers = models.load(repo)
    return {k: Role(name=k, tiers=tiers, capabilities=_bundle(v),
                    **{f: x for f, x in v.items() if f not in _BUNDLE_FIELDS})
            for k, v in merged.items()}


# The two spellings `_bundle` reads, and one field that was removed and is ignored. Kept OUT of the `Role(**v)` splat rather than absorbed
# by the dataclass: `delegate` is gone from the model, and a field the model still accepted
# would be a field somebody could still read.
_BUNDLE_FIELDS = ("capabilities", "delegate", "config_ceiling")


def get(roles: dict[str, Role], name: str, repo: Optional[Path] = None) -> Role:
    """Resolve a configured role or alias, accepting only unique spelling variants.

    Ad-hoc behaviour is explicit through ``sb delegate --as`` and still uses a configured
    role as its capability/model profile. An unknown ``--role`` is therefore a typo, not
    an implicit custom role with the fallback profile.

    `repo` is what makes "a repo is allowed to decide differently" true rather than merely
    stated. Both settings this reads are layered — shipped, then the repo's own — and both
    were being read with no repo at all, which resolves the shipped layer and stops. A repo
    that retired a role of its own and wrote the alias for it in `.switchboard/settings.toml`
    got silence: the name was refused exactly as if the alias had never been written.
    Every caller in the broker has a repo and passes it; the default is for tests that only
    care about the shipped table.

    A RETIRED name is a different case from a name nobody ever defined: `orchestrator` used
    to mean "an agent that owns this and splits it". So `[vocabulary] role_aliases` maps
    an old name onto the role that replaced it, and the alias resolves ALL the way — the
    returned Role carries the new name, so the board, the prompt and the stored row all say
    what the agent actually is rather than what it was typed as. Data, not a literal here,
    for the same reason every other name in this file is (C12).
    """
    if name in roles:
        return roles[name]
    aliases = config.setting("vocabulary.role_aliases", repo=repo)
    alias = aliases.get(name)
    if alias and alias in roles:
        return roles[alias]

    key = _lookup_key(name)
    pairs = [(n, n) for n in roles]
    pairs.extend((n, target) for n, target in aliases.items() if target in roles)
    resolved = {target for spelling, target in pairs if _lookup_key(spelling) == key}
    if len(resolved) == 1:
        return roles[resolved.pop()]
    if len(resolved) > 1:
        raise RoleConfigError(
            f"role {name!r} is ambiguous; use one of these exact names: "
            f"{', '.join(sorted(resolved))}")

    vocabulary = sorted(set(roles) | set(aliases))
    nearby = difflib.get_close_matches(name, vocabulary, n=4, cutoff=0.35)
    shown = ", ".join(nearby or vocabulary[:8]) or "(none configured)"
    raise RoleConfigError(
        f"no role {name!r}; nearby choices: {shown}. Run `sb roles` for the live table, "
        "or use `--as <prompt>` with a configured role for an explicit custom prompt")


class RoleConfigError(ValueError):
    """A caller named no unique role in the effective repository vocabulary."""


def _lookup_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", name.casefold())


def get_or_fallback(roles: dict[str, Role], name: str,
                    repo: Optional[Path] = None) -> Role:
    """Resolve live vocabulary, retaining old stored custom roles as worker-shaped rows.

    User-facing selection uses strict ``get``. This compatibility path is only for facts
    already in the store and internal template probes, where refusing an old row would
    make it unrestorable or unreadable after the vocabulary migration.
    """
    try:
        return get(roles, name, repo)
    except RoleConfigError:
        fallback = config.setting("vocabulary.fallback_role", repo=repo)
        base = roles.get(fallback) or Role(fallback)
        return Role(name=name, model=base.model, prompt=base.prompt,
                    capabilities=base.capabilities, tiers=base.tiers)


def template_capabilities(roles: dict[str, Role], name: str, is_top: bool,
                          repo: Optional[Path] = None) -> frozenset:
    """THE BASELINE a live capability set is read against — what an agent of this role is
    seeded with at spawn, now for every spawner (§2.1: a spawn no longer narrows).

    One function because two callers must not disagree about it: `Broker.seed_for` writes
    the seed from it, and `status.collect` renders divergence against it. If the renderer
    kept its own copy of "what a lead normally gets", every row would drift from the truth
    the moment either side moved.

    It is the EFFECTIVE template rather than the raw bundle, and the top is the whole of
    the difference now: a stamped top takes its fixed set (§2.0) and nothing else, whatever
    its role template says.

    **`fork` USED TO BE SUBTRACTED HERE FROM EVERY NON-TOP ROW, and D2 removed that.** It
    was withheld because the fork decision read the caller's capability set, so a lead
    holding `fork` would have had EVERY one of its spawns silently minted a new workspace;
    the template naming it was a ceiling — "may be granted isolation" — with no request
    site to spend it at. Both halves are gone: `delegate(isolation="own")` is that site,
    and the decision reads the `is_top` STAMP again with `shared` as the default for
    everyone else (`Broker.mints_space`, `Broker.isolates`). So a lead now ARRIVES able to
    isolate a child that asks for it, and its ordinary spawns are unaffected — which is the
    point, because needing `sb grant fork` before every fan-out is the bureaucracy the
    capability set exists to remove. Only a role whose template names `fork` gains anything
    (of the shipped roles, `lead`); the rest are unchanged because their bundles never
    named it.

    It is the WHOLE seed now: a spawn seeds this template in full regardless of who spawned
    it, so a non-top row's held set diverges from this only through a later `sb grant` (the
    marker still renders those), never through a spawner having narrowed it.
    """
    if is_top:
        return frozenset(TOP_CAPABILITIES)
    return get_or_fallback(roles, name, repo).capabilities

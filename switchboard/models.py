"""Model tier resolution.

A tier is a human-readable name — `cheap`, `default`, `strong`, or anything you invent —
that maps to a PROVIDER, a MODEL and an EFFORT level. Tier names are user vocabulary (C12):
the set is open, and the mapping is config, not code. Nothing outside this file should know
the name of a model.

TOML, not YAML, so this stays dependency-free (`tomllib` is stdlib).

Layering, most general first — each level overrides the last:

    defaults/models.toml  →  ~/.config/switchboard/models.toml  →  <repo>/.switchboard/models.toml

The first of those is a shipped FILE, not a dict in this module. No model name appears in
Python anywhere, including in this docstring — `defaults/models.toml` is where you find out
what `strong` means, the file format, and why it is aliases rather than pinned ids. That is
the point of moving it there: one answer, in the place someone would edit it.

Effort is set with the verified `--effort <level>` flag rather than the CLAUDE_EFFORT
environment variable. A flag is per-spawn and explicit; an inherited env var would silently
give every child its parent's effort.

Resolution returns everything the spawn layer needs, and for one provider that is CLI
flags. It is not universal: `--model`/`--effort` are Claude Code's flag names, and codex
has no equivalent for either — its model and effort are keys in a private per-agent
`CODEX_HOME/config.toml` instead (`switchboard/codex.py`). So `cli_args()` answers [] for
it, and exactly one place in the system branches on `provider`: `Herdr.start_agent`, which
is the layer that types a provider's command line.
"""

from __future__ import annotations

import difflib
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from . import config


def _shipped() -> dict:
    """The shipped tier table, read from `defaults/models.toml` every time.

    Not cached into a module constant: `SWITCHBOARD_DEFAULTS` can point somewhere else, and
    a value frozen at import would ignore it.
    """
    return config.shipped_models()


class _Shipped:
    """`SHIPPED["tiers"]` kept working, backed by the file rather than by a dict here.

    A view, not a copy — the file is where the answer lives, and anything that snapshots it
    at import time is a second place the tiers can be wrong.
    """

    def __getitem__(self, key: str):
        return _shipped()[key]

    def get(self, key: str, default=None):
        return _shipped().get(key, default)

    def __contains__(self, key: str) -> bool:
        return key in _shipped()

    def __iter__(self):
        return iter(_shipped())

    def __repr__(self) -> str:
        return repr(_shipped())


SHIPPED = _Shipped()


def wired_providers() -> tuple[str, ...]:
    """Providers with a backend behind them. A fact about this codebase, not a preference,
    so it is shipped-only: a repo claiming `codex` works would fail at spawn time instead
    of at resolution time, where the message can still say what is wrong."""
    return tuple(_shipped().get("providers", {}).get("wired") or ())


def effort_levels() -> tuple[str, ...]:
    """What the provider CLI accepts for `--effort`. Shipped-only for the same reason."""
    return tuple(_shipped().get("providers", {}).get("effort_levels") or ())


# Module-level snapshots for callers that only want the names. The functions above are what
# resolution uses, so pointing SWITCHBOARD_DEFAULTS elsewhere still takes effect.
WIRED_PROVIDERS = wired_providers()
EFFORT_LEVELS = effort_levels()


def _default_provider() -> str:
    """The provider a tier gets when it names none or an explicit raw model uses."""
    return (_shipped().get("defaults") or {}).get("provider", "")


# The fields a tier table may set. Anything else is a typo, and saying so beats resolving
# to a spec that quietly ignores it.
_BRANDS = {"gpt": "GPT", "deepseek": "DeepSeek"}
TIER_KEYS = frozenset({"provider", "model", "effort", "extra_args", "codex_provider",
                       "forbidden_roles", "enabled_by",
                       "model_context_window", "model_auto_compact_token_limit"})

# The provider whose per-agent settings travel as a config FILE rather than as CLI flags,
# and therefore the only one that can carry a context budget. Written in Python beside
# `ModelSpec._FLAG_PROVIDERS` and for the same reason that one is: it is a fact about which
# code path exists (`switchboard/codex.py` writes the file), not a preference a repo gets
# to override. `codex.PROVIDER` is the same string; it is not imported because this module
# is below that one and stays free of it.
CODEX_PROVIDER = "codex"

# Per-user, between the shipped tiers and the repo's — what `strong` means on YOUR machine.
ENV_GLOBAL_CONFIG = "SWITCHBOARD_MODELS_CONFIG"


def _global_config() -> Path:
    return Path(config.setting("paths.global_models"))


def _repo_config(repo: Path) -> Optional[Path]:
    return config.path_for("models_file", repo)


GLOBAL_CONFIG = _global_config()


class ModelConfigError(ValueError):
    """Config names something switchboard cannot turn into a spawn."""


@dataclass(frozen=True)
class ModelSpec:
    """A resolved tier: everything the spawn layer needs, and nothing it must interpret."""

    tier: str
    # Every construction site passes one; the fallback exists so a hand-built spec in a
    # test or a REPL is not the one place a provider name is written in Python.
    provider: str = field(default_factory=lambda: _default_provider())
    model: Optional[str] = None      # None = let the provider CLI pick its own default
    effort: Optional[str] = None     # None = inherit whatever the provider CLI defaults to
    extra_args: tuple[str, ...] = ()

    # An optional SUB-provider, for a binary that speaks to more than one API. `provider`
    # stays the binary switchboard starts — a deepseek tier is still `codex`, and still
    # goes down the codex path — and this names a `[codex.<name>]` section of the settings
    # file holding the endpoint, the wire protocol and the environment variable with the
    # key. `switchboard/codex.py` is the only reader; it turns that section into the
    # `[model_providers.<name>]` block of the agent's private config.toml. None means the
    # binary's own API, which is every tier that predates the field.
    #
    # Named for the one provider it applies to rather than something general like
    # `endpoint`, because it IS codex-specific: it is the name of a codex config key, and
    # a claude tier that set it would be silently ignored. `defaults/models.toml` is where
    # a person meets it.
    codex_provider: Optional[str] = None

    # THE CONTEXT BUDGET, in tokens, and CODEX-ONLY for the same reason `codex_provider`
    # above is: both are the names of codex config keys, written through to the agent's
    # private `config.toml` verbatim. Claude Code has no equivalent flag and no equivalent
    # setting, so a claude tier naming either is refused at resolution rather than
    # silently dropped — the mistake is worth a sentence, and a context window that did
    # not take effect is invisible until an agent compacts at the wrong size.
    #
    # None on both means "whatever the model's own catalog entry says", which is every
    # tier that does not set them. They are separate keys and not one, because codex
    # treats them separately: the window is how much the model will hold, and the
    # auto-compact limit is the point at which codex starts summarising to stay under it.
    model_context_window: Optional[int] = None
    model_auto_compact_token_limit: Optional[int] = None

    # THE TWO GATES ON A TIER, and both are DATA for the reason every other name in this
    # module is: no model name appears in Python, so neither may the name of the one tier
    # that happens to want gating. A tier that sets neither is every tier that predates
    # them and resolves exactly as before.
    #
    # `forbidden_roles` — the roles this tier may never run. Checked in `Role.spec()`,
    # which is the one place a tier and the role about to run on it are both in hand;
    # `Tiers.resolve()` knows no role and stays a pure lookup, so `sb models` still lists
    # a gated tier instead of failing on it. It is a check on the ROLE, not on the caller:
    # `--model X` on a forbidden role is refused whoever typed it, and the tier being the
    # role's own default would be refused just the same.
    #
    # `enabled_by` names a SETTINGS key that must be true for this tier to be usable, and
    # `enabled` is that key's value, read once at `load()` where the repo is in hand. Two
    # fields rather than one because the refusal has to name the key a person would edit.
    forbidden_roles: tuple[str, ...] = ()
    enabled_by: Optional[str] = None
    enabled: bool = True

    # The providers whose per-agent settings travel as CLI FLAGS. Everything else delivers
    # them some other way and must get an empty list here rather than Claude Code's flag
    # names — see `cli_args`. A tuple in Python rather than a config key because it is a
    # fact about which code path exists, not a preference: adding a provider to it without
    # writing that path would produce flags no binary accepts.
    _FLAG_PROVIDERS = ("claude",)

    def gate(self, role: Optional[str] = None) -> None:
        """Refuse this tier if it is switched off, or forbidden to `role`.

        The other half of `cli_args()`'s unwired check, and here for the same reason it is
        there: a refusal that can still say what is wrong. Both of these are questions
        about CONFIG, so the answer is known before a pane exists — where the message can
        name the settings key to edit or the roles the tier is kept away from, rather than
        surfacing as an agent that ran on a tier nobody meant it to have.

        Called by `Role.spec()`, which is every spawn path and the `sb instructions`
        preview. Deliberately NOT called by `stored_spec()`: that reads a tier already
        recorded against a live agent, and a restore must bring an agent back on the tier
        it was actually running rather than re-litigate a config decision made since.
        """
        if not self.enabled:
            raise ModelConfigError(
                f"tier '{self.tier}' is switched off; set `{self.enabled_by} = true` in "
                f"settings.toml to enable it")
        if role and role in self.forbidden_roles:
            raise ModelConfigError(
                f"tier '{self.tier}' may not be used by role '{role}' — it is kept off "
                f"{', '.join(self.forbidden_roles)}")

    def cli_args(self) -> list[str]:
        """The provider's CLI flags for this tier — which for one provider is none at all.

        This was the whole point of the module and it is now half of it: the caller
        appends these and never asks which provider it is talking to. What changed is that
        `--model`/`--effort` are Claude Code's flag NAMES, not a universal vocabulary.
        Codex has neither; its model and reasoning effort are keys in a private per-agent
        `CODEX_HOME/config.toml` that `switchboard/codex.py` writes and
        `Herdr.start_agent` triggers. Emitting the claude flags for it would hand `codex`
        an argument it rejects outright, so this returns [] and the SPEC goes down beside
        the flags for the one caller that needs to know (`Broker.delegate`).

        The unwired check stays first and stays here. It is the one refusal that can still
        name what is wrong — by spawn time the message would be a provider CLI's complaint
        about an unknown flag.
        """
        wired = wired_providers()
        if self.provider not in wired:
            raise ModelConfigError(
                f"tier '{self.tier}' asks for provider '{self.provider}', which has no "
                f"backend yet (wired: {', '.join(wired)})"
            )
        if self.provider not in self._FLAG_PROVIDERS:
            return []
        args: list[str] = []
        if self.model:
            args += ["--model", self.model]
        if self.effort:
            args += ["--effort", self.effort]
        args += list(self.extra_args)
        return args


@dataclass
class Tiers:
    """The resolved tier table for one repo."""

    tiers: dict[str, ModelSpec] = field(default_factory=dict)
    default_provider: str = ""

    def __post_init__(self):
        self.default_provider = self.default_provider or _default_provider()

    def __contains__(self, name: str) -> bool:
        return name in self.tiers

    def resolve(self, name: Optional[str]) -> ModelSpec:
        """Tier name → spec.

        Exact configured names win. A case/punctuation/spacing variant is accepted only
        when it identifies one configured tier uniquely. Raw provider model ids remain
        available, but only through the explicit ``raw:<id>`` spelling: a typo in a tier
        must never silently select a different execution path.
        """
        if not name:
            fallback = config.setting("vocabulary.default_tier")
            return self.tiers.get(fallback) or ModelSpec(
                tier=fallback, provider=self.default_provider)
        if name in self.tiers:
            return self.tiers[name]
        if name.startswith("raw:"):
            model = name.removeprefix("raw:").strip()
            if not model:
                raise ModelConfigError(
                    "raw model selector is empty; use `raw:<provider-model-id>`")
            if any(c.isspace() for c in model):
                raise ModelConfigError(
                    "a raw provider model id must be one word; spacing variants are "
                    "accepted only for configured tier names")
            return ModelSpec(tier=name, provider=self.default_provider, model=model)

        key = _lookup_key(name)
        matches = [n for n in self.tiers if _lookup_key(n) == key]
        if len(matches) == 1:
            return self.tiers[matches[0]]
        if len(matches) > 1:
            raise ModelConfigError(
                f"model tier {name!r} is ambiguous; use one of these exact names: "
                f"{', '.join(sorted(matches))}")

        nearby = difflib.get_close_matches(name, self.names(), n=4, cutoff=0.35)
        choices = nearby or self.names()
        shown = ", ".join(choices[:8]) or "(none configured)"
        raise ModelConfigError(
            f"no model tier {name!r}; nearby choices: {shown}. Run `sb models` for the "
            "live table, or use `raw:<provider-model-id>` for an explicit raw model")

    def names(self) -> list[str]:
        return sorted(self.tiers)

    def resolve_stored(self, name: Optional[str]) -> ModelSpec:
        """Resolve a persisted override, including pre-migration implicit raw ids.

        New user input always uses strict ``resolve``. Rows written before raw ids gained
        the ``raw:`` marker contain only the provider id, so this compatibility reader
        preserves those existing agents without reopening the ambiguous CLI path.
        """
        try:
            return self.resolve(name)
        except ModelConfigError:
            if not name or name.startswith("raw:") or any(c.isspace() for c in name):
                raise
            return ModelSpec(tier=f"raw:{name}", provider=self.default_provider, model=name)


def official_name(provider: str, model: Optional[str], effort: Optional[str]) -> str:
    """A model and its effort as a person says them: `Opus 5.6 medium`, `GPT-6.3 Astra medium`."""
    plain = re.sub(r"^claude-(?=.)|-\d{8}$|\[.*\]$", "", model or provider)
    words = re.sub(r"(?<=\d)-(?=\d)", ".", plain).split("-")
    said = " ".join(_BRANDS.get(w, w[:1].upper() + w[1:]) for w in words)
    return " ".join(x for x in (said.replace("GPT ", "GPT-"), effort) if x)


def _lookup_key(name: str) -> str:
    """Safe spelling equivalence for user-facing vocabulary, not model identity."""
    return re.sub(r"[^a-z0-9]+", "", name.casefold())


def _spec(name: str, cfg: dict, default_provider: str,
          repo: Optional[Path] = None) -> ModelSpec:
    unknown = set(cfg) - TIER_KEYS
    if unknown:
        raise ModelConfigError(
            f"tier '{name}' has unknown key(s): {', '.join(sorted(unknown))}")
    effort = cfg.get("effort")
    levels = effort_levels()
    if effort is not None and effort not in levels:
        raise ModelConfigError(
            f"tier '{name}' has effort '{effort}'; valid levels are "
            f"{', '.join(levels)}"
        )
    # A LIST OF STRINGS, checked as one. `isinstance(list)` first and not merely "is it
    # iterable": a bare string is iterable and would pass as its own characters, and a
    # scalar is not iterable at all and would leave this function as a TypeError from the
    # comprehension rather than as the refusal this module promises. Both are the same
    # mistake in a repo's own `models.toml`, so both get the same sentence.
    forbidden = cfg.get("forbidden_roles") or []
    if not isinstance(forbidden, list) or not all(isinstance(r, str) for r in forbidden):
        raise ModelConfigError(
            f"tier '{name}' must name `forbidden_roles` as a list of role names, "
            f"got {forbidden!r}")
    gate_key = cfg.get("enabled_by")
    if gate_key is not None and not isinstance(gate_key, str):
        raise ModelConfigError(
            f"tier '{name}' must name `enabled_by` as a dotted settings key, e.g. "
            f"\"routing.<something>_enabled\", got {gate_key!r}")
    # POSITIVE INTS, and `bool` excluded by hand: `isinstance(True, int)` is true in
    # Python, so `model_context_window = true` would otherwise resolve to a window of one
    # token and fail somewhere far from the file that said it.
    provider = cfg.get("provider") or default_provider
    budget = {}
    for key in ("model_context_window", "model_auto_compact_token_limit"):
        value = cfg.get(key)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ModelConfigError(
                f"tier '{name}' must name `{key}` as a positive whole number of tokens, "
                f"got {value!r}")
        # Refused rather than dropped: these are codex config keys and nothing writes them
        # for any other provider, so a claude tier setting one is a mistake that would
        # otherwise be invisible until an agent compacted at the wrong size.
        if provider != CODEX_PROVIDER:
            raise ModelConfigError(
                f"tier '{name}' sets `{key}`, which only the '{CODEX_PROVIDER}' provider "
                f"can carry; this tier is '{provider}'")
        budget[key] = value

    return ModelSpec(
        tier=name,
        provider=provider,
        model=cfg.get("model"),
        effort=effort,
        extra_args=tuple(cfg.get("extra_args") or ()),
        codex_provider=cfg.get("codex_provider"),
        **budget,
        forbidden_roles=tuple(forbidden),
        enabled_by=gate_key,
        enabled=_enabled(name, gate_key, repo),
    )


def _enabled(tier: str, key: Optional[str], repo: Optional[Path]) -> bool:
    """Is the settings switch this tier hangs off turned on? No switch means always on.

    Read at LOAD, where the repo whose settings layer applies is in hand — `ModelSpec` is
    frozen and a spec that re-read config every time it was asked would be a second place
    the answer could differ from the one the spawn used.

    A MISSING KEY IS OFF, not an error, and that is the whole shape of a feature flag: the
    tier stops resolving and whoever named it falls back to the role's own tier, which is
    what they would have had before the flag existed. Every other setting in this codebase
    raises when it is absent, and rightly — switchboard cannot run without knowing where
    the store lives. This one it can: the answer to "is this experiment switched on here"
    when nobody has said is NO. That matters for a config file older than the flag, a
    `SWITCHBOARD_DEFAULTS` pointed somewhere else, or a repo that `"!reset"` the table —
    none of which should take the whole tier table down with a ConfigError.

    A key that IS there and is not a boolean is still an error, and a separate one: someone
    wrote the flag and it is not doing what they think. `"false"` in quotes is a non-empty
    string and therefore true, which is the exact trap `config.flag` exists to name.
    """
    if not key:
        return True
    value = config.setting(key, None, repo=repo)
    if value is None:                       # nobody has said; TOML has no null, so absent
        return False
    if not isinstance(value, bool):
        raise ModelConfigError(
            f"tier '{tier}' is gated on setting '{key}', which must be true or false, got "
            f"{value!r} — a quoted \"true\"/\"no\" is a string, and every non-empty "
            f"string is true")
    return value


def _read(path: Path) -> dict:
    try:
        if not path.exists():
            return {}
    except OSError:
        return {}
    try:
        return tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as e:
        raise ModelConfigError(f"{path}: {e}") from e


def _layer(into: dict, raw: dict) -> None:
    """Merge one config file over the accumulated table, per tier rather than wholesale.

    Per-tier merge is what lets a repo override just the effort of `strong` without
    restating its provider and model.
    """
    for name, cfg in (raw.get("tiers") or {}).items():
        if not isinstance(cfg, dict):
            raise ModelConfigError(f"tier '{name}' must be a table, e.g. [tiers.{name}]")
        into.setdefault(name, {}).update(cfg)


def load(repo: Optional[Path] = None, *, global_config: Optional[Path] = None) -> Tiers:
    """`defaults/models.toml`, then the global file, then the repo file."""
    shipped = _shipped()
    merged = {k: dict(v) for k, v in (shipped.get("tiers") or {}).items()}
    provider = _default_provider()

    gpath = Path(global_config) if global_config is not None else Path(
        os.environ.get(ENV_GLOBAL_CONFIG) or _global_config()).expanduser()
    repo_paths = [p for p in ([_repo_config(repo)] if repo else []) if p is not None]
    for path in [gpath, *repo_paths]:
        raw = _read(path)
        provider = (raw.get("defaults") or {}).get("provider") or provider
        _layer(merged, raw)

    return Tiers(
        tiers={n: _spec(n, cfg, provider, repo) for n, cfg in merged.items()},
        default_provider=provider,
    )


def resolve(name: Optional[str], repo: Optional[Path] = None) -> ModelSpec:
    """Convenience for callers that resolve one tier and do not hold a Tiers around."""
    return load(repo).resolve(name)

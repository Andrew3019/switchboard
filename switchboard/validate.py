"""Argument validation — the boundary between what a caller typed and what herdr gets.

Everything here is a pure function of its input: no store, no herdr, no state at all. That
is deliberate — validation must be cheap enough to run on every argument before anything is
spawned or written, and testable without a database. The one import is config.py, which
reads files and nothing else: the caps below are tunable per repo, and a cap written as a
literal here is a cap nobody can adjust without a patch.

Two rules do most of the work, and both come from herdr:

  * an agent name must match ``[a-z][a-z0-9_-]{0,31}``;
  * **no agent argument may contain a newline**. herdr answers
    ``invalid_agent_argument`` ("agent arguments cannot be encoded safely for the target
    shell") and refuses. This covers the ``--append-system-prompt`` lines AND the task
    text handed to ``agent prompt``.

One rule is ours rather than herdr's, and it is in `reason`: a question put to a person
(`sb ask human`) is capped short, because the human never reads that field and a long one
is an answer the agent has sent nowhere. See that docstring — it is the one place here
enforcing a shape.

Left to herdr, both surface as an error that names neither the flag the human typed nor
the fix — and, for a call that waits on herdr, as a wedged shell that blocks for the
full timeout.
Shell injection is NOT the concern: every subprocess call is an argument list and
``shell=True`` appears nowhere. The concern is invalid input reaching herdr.

Validators return the *normalised* value (stripped) so the caller can use what came back
rather than the raw argument, and raise `Invalid` — a ValueError, so the CLI's existing
handling of it is already correct.
"""

from __future__ import annotations

import os
import re
from typing import Iterable, Optional

from . import config

# Every cap here is `[limits]` in defaults/settings.toml. No fallback value is repeated
# here: a spare copy in Python is a second place to update, which is the thing moving
# configuration into files was meant to end. Read the file for what each cap is FOR — the
# reasoning lives next to the number.
MAX_AGENT_NAME = config.setting("limits.agent_name")
MAX_TEXT = config.setting("limits.text")
MAX_QUESTION_LINE = config.setting("limits.question_line")
MAX_QUESTION_PART = config.setting("limits.question_part")
MAX_UPDATE_LINE = config.setting("limits.update_line")
MAX_UPDATE_MORE = config.setting("limits.update_more")
MAX_ABOUT = config.setting("limits.about")
MAX_PROMPT = config.setting("limits.prompt")
MAX_REF = config.setting("limits.ref")
MAX_TOKEN = config.setting("limits.token")

# herdr's rule, verbatim: one leading letter plus up to MAX_AGENT_NAME - 1 more. The shape
# is herdr's and not negotiable; only the length is read from config, and only so that the
# rule and the number it is checked against cannot drift apart.
AGENT_NAME = re.compile(r"[a-z][a-z0-9_-]{0,%d}\Z" % (MAX_AGENT_NAME - 1))

# Addresses, not agents. Both happen to satisfy AGENT_NAME, but naming them here means a
# rename of either cannot silently start failing validation.
RESERVED_TARGETS = (config.setting("vocabulary.parent"),
                    config.setting("vocabulary.human"))

# Named in the error you get for a multi-line prompt, because that error's whole job is to
# say where multi-line guidance DOES belong. Assembled from `[paths]` so it cannot become
# a lie the day someone moves the directory.
PRESET_DIR_HINT = "{}/{}/".format(config.setting("paths.repo_dir"),
                                  config.setting("paths.presets_dir"))

# C0 control characters, minus the whitespace we tolerate (\t \n \r). These arrive from
# copy-paste and terminal escape sequences; they corrupt any pane they are echoed into.
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

_NOT_IN_NAME = re.compile(r"[^a-z0-9_-]+")

# git check-ref-format, the parts expressible as a character class: no control chars, no
# space, and none of ~ ^ : ? * [ \
_BAD_IN_REF = re.compile(r"[\x00-\x20~^:?*\[\\\x7f]")

_URL = re.compile(r"https?://\S+\Z", re.I)
_SCHEME = re.compile(r"[a-z][a-z0-9+.-]*:", re.I)

# The parts a question to a person must carry, as (key in `parts`, the flag that sets it).
HUMAN_QUESTION_PARTS = (("about", "--about"), ("context", "--context"),
                        ("blocked", "--blocked"), ("catch_up", "--catch-up"),
                        ("options", "--recommend"))


class Invalid(ValueError):
    """A caller's argument is unusable. The message is written for the person who typed
    it: what is wrong, and what to do instead."""


# -- text ----------------------------------------------------------------


def text(value: Optional[str], field: str, *, max_len: int = MAX_TEXT) -> str:
    """Free text that stays inside switchboard — a message body, a question.

    Newlines are allowed here: these are stored and read back through `sb inbox`, and
    only ever reach herdr truncated to a notification. Emptiness is not: an empty message
    rings someone's doorbell for nothing, which costs them a turn (C0).
    """
    v = _require_str(value, field).strip()
    if not v:
        raise Invalid(f"{field} is empty — say something, or omit it")
    if _CONTROL.search(v):
        raise Invalid(f"{field} contains control characters; send plain text")
    if len(v) > max_len:
        raise Invalid(
            f"{field} is {len(v)} characters, over the {max_len} limit. Write it to a "
            f"file and send the path — switchboard passes paths, never contents."
        )
    return v


def line(value: Optional[str], field: str, *, max_len: int = MAX_TEXT) -> str:
    """Text that will become a herdr argument, so it must be one line.

    A task, a prompt, a summary, an interrupt. All of these end up either in
    `agent prompt` or in `--append-system-prompt`/`--message`, and herdr rejects a newline
    in any of them outright.
    """
    v = text(value, field, max_len=max_len)
    if "\n" in v or "\r" in v:
        raise Invalid(
            f"{field} must be a single line: herdr refuses any agent argument containing "
            f"a newline (invalid_agent_argument), so this would fail at spawn. Put "
            f"multi-line guidance in a file and pass the path, or in a "
            f"{PRESET_DIR_HINT}<name>.md preset."
        )
    return v


def reason(value: Optional[str], field: str = "reason") -> str:
    """`sb ask human "<q>"` — a one-line note on a board row, not a message to the human.

    The only validator here that is enforcing a SHAPE rather than a constraint somebody
    else imposes, and the reason it has to be mechanical is C6: the right shape was
    written down in the protocol and an orchestrator still put its whole answer here.
    The human reads the asking agent's own chat, with `sb inspect`; this field reaches him
    as at most a clipped row on the board. So a question big enough to be the whole message
    is not a long question, it is a message that has been sent nowhere — and the agent
    cannot tell, because `ask` succeeded.

    Both refusals therefore say the same thing and name the same fix, including the one
    that used to blame herdr. herdr's newline rule is real (the reason travels on to
    `report-agent --message`) but it is the wrong thing to tell the caller: an agent that
    hears "herdr refuses newlines" learns that its text is fine and its formatting is not,
    flattens six paragraphs into one line, and gets through — which is exactly what
    happened, and it filed a bug against the refusal afterwards. The cap is what closes
    that door, so the two checks are one message with one fix in it.

    What the refusal does NOT do is say what the chat message should contain. It used to
    name the parts ("the findings, the options, the numbered questions") and close with a
    specimen call, and it is read at exactly the moment the agent is composing for a
    human — so it anchored harder than any prompt text could. DESIGN-TRUTH 2026-08-14:
    nothing may be turned into something to copy. It names the field's job, the mistake,
    and where the message goes; shape is the protocol's business, not an error string's.
    """
    v = _require_str(value, field).strip()
    if not v:
        raise Invalid(f"{field} is empty — say in one line what you need")
    if _CONTROL.search(v):
        raise Invalid(f"{field} contains control characters; send plain text")
    if "\n" in v or "\r" in v or len(v) > MAX_QUESTION_LINE:
        problem = (f"is {len(v)} characters, over the {MAX_QUESTION_LINE} a question line "
                   f"may carry" if len(v) > MAX_QUESTION_LINE else "must be a single line")
        raise Invalid(
            f"{field} {problem}. It is the one-line decision, a headline, NOT the "
            f"message the human reads — they read your own chat, and the parts you pass "
            f"with the other flags. So do not shorten or "
            f"flatten your message to fit: leave it whole, as the last thing in your "
            f"chat, where they will read it, and keep this field to one line naming the "
            f"decision you are waiting for."
        )
    return v


def question_parts(*, about: Optional[str] = None, context: Optional[str] = None,
                   catch_up: Optional[str] = None, blocked: Optional[str] = None, recommend: Optional[str] = None,
                   options: Iterable[str] = (), links: Iterable[str] = (),
                   cwd: str) -> Optional[dict]:
    """The structured parts of `sb ask`, as stored in `questions.parts`. None if none given.

    The text parts never reach herdr, so they may be multi-line. `context` is the whole
    explanation from the agent's chat — the human may read only the page — so it is capped
    like a message, not like a part. A file link is resolved
    against `cwd` and stored in full, symlinks followed, because whoever reads it later
    stands somewhere else.
    """
    options = list(options)
    links = list(links)
    if options and recommend is None:
        raise Invalid("--option needs a --recommend beside it: one option is the one you "
                      "recommend, and it goes first")
    if all(v is None for v in (about, context, catch_up, blocked, recommend)) and not links:
        return None
    opts = [] if recommend is None else [dict(_option(recommend, "--recommend"),
                                              recommended=True)]
    opts += [dict(_option(o, "--option"), recommended=False) for o in options]
    return {
        "about": None if about is None else text(about, "--about", max_len=MAX_QUESTION_PART),
        "context": None if context is None else text(context, "--context"),
        "catch_up": (None if catch_up is None
                     else text(catch_up, "--catch-up", max_len=MAX_QUESTION_PART)),
        "blocked": (None if blocked is None
                    else text(blocked, "--blocked", max_len=MAX_QUESTION_PART)),
        "options": opts,
        "links": [_link(v, cwd) for v in links],
    }


def human_question(parts: Optional[dict]) -> None:
    """Refuse a question to a person that is missing a part the page needs to show it."""
    missing = [flag for key, flag in HUMAN_QUESTION_PARTS if not (parts or {}).get(key)]
    if missing:
        raise Invalid(
            f"a question to the human needs {', '.join(missing)}: what the work is about, "
            f"everything they need to know to answer (the explanation from your chat), "
            f"what is blocked until they answer, what happened since they last replied to "
            f"you, and the option you recommend. They read these on their page beside "
            f"the one-line decision.")


def _option(value: str, field: str) -> dict:
    label, sep, detail = _require_str(value, field).partition(" | ")
    return {"label": line(label, f"{field} label", max_len=MAX_QUESTION_LINE),
            "detail": text(detail, f"{field} detail", max_len=MAX_QUESTION_PART)
            if sep else None}


def _link(value: str, cwd: str) -> dict:
    v = _require_str(value, "--link")
    title, sep, target_ = v.partition(" | ")
    if not sep:
        title, target_ = None, v
    else:
        title = line(title, "--link title", max_len=MAX_QUESTION_LINE)
    target_ = line(target_, "--link target")
    if _URL.match(target_):
        return {"title": title, "target": target_, "kind": "url"}
    if _SCHEME.match(target_):
        raise Invalid(f"--link {target_!r}: a link is an http(s) URL or a file path")
    path = os.path.realpath(os.path.join(cwd, os.path.expanduser(target_)))
    if not os.path.exists(path):
        raise Invalid(f"--link {target_!r}: no such file ({path})")
    return {"title": title, "target": path, "kind": "file"}


def token(value: Optional[str], field: str, *, max_len: int = MAX_TOKEN) -> str:
    """A single identifier-ish word — a model name, a tier."""
    v = line(value, field, max_len=max_len)
    if re.search(r"\s", v):
        raise Invalid(f"{field} must be one word, got {v!r}")
    return v


# -- names ---------------------------------------------------------------


def agent_name(value: Optional[str], field: str = "agent name") -> str:
    """An explicit agent name, checked against herdr's rule rather than herdr's error.

    Rejecting `QA` here costs a typo; letting it through costs a failed spawn whose
    message mentions neither the name nor the rule.
    """
    v = _require_str(value, field).strip()
    if not v:
        raise Invalid(f"{field} is empty")
    if not AGENT_NAME.fullmatch(v):
        why = (f"it is {len(v)} characters, over the {MAX_AGENT_NAME} herdr allows"
               if len(v) > MAX_AGENT_NAME else
               "it must start with a lowercase letter and contain only lowercase "
               "letters, digits, '_' and '-'")
        raise Invalid(
            f"bad {field} {v!r}: {why} (herdr requires [a-z][a-z0-9_-]{{0,31}}). "
            f"Try {slug_name(v)!r}."
        )
    return v


def slug_name(value: str, *, reserve: int = 0) -> str:
    """Force any string into a legal agent name.

    Names are derived from things people choose freely — a role, a branch, a workspace —
    so `--role "QA Bot"` would otherwise produce the agent name `QA Bot-1` and fail at
    spawn. `reserve` holds back room for a suffix the caller will append (`-1`, `-99`),
    because truncating AFTER appending is how a name loses the part that made it unique.
    """
    limit = max(1, MAX_AGENT_NAME - max(0, reserve))
    s = _NOT_IN_NAME.sub("-", (value or "").strip().lower())
    s = re.sub(r"-{2,}", "-", s).strip("-_")
    if not s or not ("a" <= s[0] <= "z"):
        s = "w-" + s            # a name must start with a letter; keep the rest visible
    return s[:limit].strip("-_") or "w"


def ref_name(value: Optional[str], field: str = "workspace name") -> str:
    """A workspace name, which IS the git branch name — no prefix, no escaping.

    So git's rules are the rules (`git check-ref-format`). Caught here they name the
    offending character; caught by git they arrive as "fatal: invalid reference" from
    inside a herdr call three layers down.
    """
    v = _require_str(value, field).strip()
    if not v:
        raise Invalid(f"{field} is empty")
    if len(v) > MAX_REF:
        raise Invalid(f"{field} is {len(v)} characters, over the {MAX_REF} limit")
    bad = _BAD_IN_REF.search(v)
    problem = None
    if bad:
        problem = ("whitespace and control characters are not allowed"
                   if bad.group() <= " " else f"{bad.group()!r} is not allowed")
    elif ".." in v or "//" in v or "@{" in v:
        problem = "'..', '//' and '@{' are not allowed"
    elif v.startswith(("-", "/", ".")):
        problem = "it may not start with '-', '/' or '.'"
    elif v.endswith(("/", ".", ".lock")):
        problem = "it may not end with '/', '.' or '.lock'"
    elif v == "@":
        problem = "'@' on its own is not a branch name"
    if problem:
        raise Invalid(
            f"bad {field} {v!r}: it is used verbatim as the git branch name, and "
            f"{problem}. Try {slug_name(v)!r}."
        )
    return v


def target(value: Optional[str], field: str = "recipient") -> str:
    """Who a message is for: an agent name, `parent`, or `human`.

    Shape only — whether the agent exists is the broker's business, and it already fails
    fast on an unknown one rather than blocking for the whole timeout.

    `human` is a legal shape and NOT a legal `tell` recipient: a person has no mailbox, so
    the broker refuses it there with a sentence naming `sb ask human`. Rejecting it here
    instead would answer "who do I tell?" with a shape complaint, which teaches nobody the
    one way in — and `sb ask`, which shares this validator, takes `human` for real.
    """
    v = _require_str(value, field).strip()
    if v in RESERVED_TARGETS:
        return v
    return agent_name(v, field)


def targets(values: Iterable[str], field: str = "recipient") -> list[str]:
    out = [target(v, field) for v in values]
    if not out:
        raise Invalid(f"no {field} given")
    return out


# -- numbers -------------------------------------------------------------


def positive_int(value, field: str, *, max_value: Optional[int] = None) -> int:
    """A count or a timeout. `--timeout 0` is a fifteen-minute-looking call that returns
    nothing; a negative one is the same bug wearing a different sign."""
    n = int(value)
    if n < 1:
        raise Invalid(f"{field} must be at least 1, got {n}")
    if max_value is not None and n > max_value:
        raise Invalid(f"{field} must be at most {max_value}, got {n}")
    return n


# -- internals -----------------------------------------------------------


def _require_str(value: Optional[str], field: str) -> str:
    if value is None:
        raise Invalid(f"{field} is required")
    if not isinstance(value, str):
        raise Invalid(f"{field} must be text, got {type(value).__name__}")
    return value

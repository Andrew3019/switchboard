"""The dispatcher: one model call that reads a person's text and says what it should start.

It has no tools and no saved session, and it starts nothing. `newtask` acts on its answer,
which `decide` has already checked against the tasks, repos and model tiers that exist.
"""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Iterable, Optional

from . import codex, collector, config, models, stages, store, tasks

DAYS = 14
TASKS_SHOWN = 60
MATCHES_SHOWN = 8
GITHUB_WAIT = 3
NAMED_MAX = 5
TITLE_MAX = 70
QUESTION_MAX = 200
ROLES = ("worker", "researcher")
OLD = "old:"                    # an agent's work from before tasks existed, by its spawn
_NAMED = re.compile(r"https://\S+/(?:issues|pull)/\d+|(?<![\w/&])#\d+\b")


class NoAnswer(Exception):
    """The call gave nothing `sb` can act on. The message is for the person."""


def flat(text: Optional[str], limit: int) -> str:
    """One line of at most `limit` characters."""
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[:limit - 3].rstrip() + "..."


# ---------------------------------------------------------------------------
# What it is given
# ---------------------------------------------------------------------------


def ago(at: Optional[int]) -> str:
    sec = max(0, store.now() - (at or 0))
    for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if sec >= size:
            n = sec // size
            return f"{n} {unit}{'s' if n > 1 else ''} ago"
    return "just now"


def _task_line(t: dict, past: stages.History, running: set) -> str:
    said = past.timeline(t["id"])
    report = next((x for x in said if x["kind"] == "report"), None)
    agents = ", ".join(
        f"{m['name']} {'running' if m['name'] in running and not m['closed'] else 'closed'}"
        for m in t["agents"] if (m["name"], m["spawn"]) in past.mains)
    prs = ", ".join(f'"{p["title"] or p["number"]}" {p["state"]}' for p in t["prs"])
    stage = past.stage(t["id"])["stage"]
    return (f'- {t["id"]} "{flat(t["title"] or "untitled", 120)}" '
            + (f"finished {ago(t['finished_at'])}" if t["finished"]
               else "open" + (f", {stage}" if stage else ""))
            + f". Agents: {agents or 'none'}."
            + (f" Pull requests: {prs}." if prs else "")
            + (f" Last report: {flat(report['text'], stages.SENTENCE_MAX)}" if report else ""))


def task_lines(db: sqlite3.Connection, past: stages.History, running: set,
               hint: Optional[str]) -> dict[str, str]:
    """`{task id: its line}` for the tasks open or finished lately, newest first."""
    def newest(t: dict) -> int:
        return max([t["created_at"] or 0] + [x["at"] for x in past.timeline(t["id"])[:1]])

    found = [t for t in tasks.load(db)
             if not t["finished"] or (t["finished_at"] or 0) >= store.now() - DAYS * 86400
             or t["id"] == hint]
    found.sort(key=lambda t: (t["id"] == hint, newest(t)), reverse=True)
    return {t["id"]: _task_line(t, past, running) for t in found[:TASKS_SHOWN]}


def named_titles(text: str, cwd: Path) -> list[str]:
    """The titles of the issues and pull requests the text names, if GitHub is quick."""
    refs = list(dict.fromkeys(m.group().rstrip(".,)") for m in _NAMED.finditer(text)))[:NAMED_MAX]
    if not refs:
        return []

    def title(ref: str) -> Optional[str]:
        url = tasks.github_url(ref)
        where = "/".join(url[0].split("/")[3:5]) if url else "{owner}/{repo}"
        number = url[2] if url else ref[1:]
        try:
            p = subprocess.run(
                ["gh", "api", f"repos/{where}/issues/{number}", "--jq",
                 '(if .pull_request then "pull request" else "issue" end) + ", " + .state '
                 '+ ": " + .title'],
                cwd=str(cwd), capture_output=True, text=True, timeout=GITHUB_WAIT)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return f"- {ref} is an {flat(p.stdout, 200)}" if p.returncode == 0 else None

    with ThreadPoolExecutor(NAMED_MAX) as pool:
        return [line for line in pool.map(title, refs) if line]


def about_repo(checkout: Path) -> str:
    """The first line of prose in a repo's README."""
    for f in sorted(checkout.glob("[Rr][Ee][Aa][Dd][Mm][Ee]*")):
        try:
            for line in f.read_text(errors="replace").splitlines()[:60]:
                if re.match(r"\s*[A-Za-z*_]", line):
                    return flat(line, 160)
        except OSError:
            pass
    return "no description"


def look_back(db: sqlite3.Connection, words: str, running: set) -> dict[str, str]:
    """`{id: line}` for the older work whose title, brief, report or pull request fits best.

    Work from before tasks existed has no task, so its id is `old:<the spawn>`.
    """
    wanted = {w.rstrip("s") for w in re.findall(r"[a-z0-9]{3,}", words.lower())}
    past = stages.History(db)
    homes = {(m["name"], m["spawn"]): tid for tid, found in past.agents.items() for m in found}
    known = {t["id"]: t for t in tasks.load(db)}
    said: dict[str, list[str]] = {}
    at: dict[str, int] = {}
    roots: dict[str, dict] = {}
    for t in known.values():
        said[t["id"]] = [t["title"] or "", *(p["title"] or "" for p in t["prs"])]
        at[t["id"]] = t["created_at"] or 0
    spawns: dict[str, list[tuple]] = {}
    for life in tasks._lives(db):
        if life["top"]:
            continue
        key = homes.get((life["name"], life["spawn"]))
        if key is None:
            root = life["root"]
            if root["spawn"] is None:
                continue
            key = f"{OLD}{root['spawn']}"
            roots[key] = root
        said.setdefault(key, []).append(f"{life['name']} {life['about'] or ''}")
        at[key] = max(at.get(key, 0), life["created_at"] or 0)
        if life["spawn"]:
            spawns.setdefault(life["name"], []).append((life["spawn"], key))
    reports: dict[str, str] = {}
    for e in db.execute("SELECT id, agent, task_id, kind, payload, created_at FROM events "
                        "WHERE kind IN ('delegate', 'done', ?) ORDER BY id", (stages.YOU_ASKED,)):
        p = json.loads(e["payload"] or "{}")
        key = e["task_id"] if e["kind"] == stages.YOU_ASKED else next(
            (k for s, k in reversed(spawns.get(e["agent"], [])) if s <= e["id"]), None)
        if key not in said:
            continue
        text = p.get("job") or p.get("text") if e["kind"] == stages.YOU_ASKED \
            else p.get("task") if e["kind"] == "delegate" else tasks.report_text(e["payload"])
        said[key].append(text or "")
        at[key] = max(at[key], e["created_at"])
        if e["kind"] == "done" and text:
            reports[key] = text
    scores = {}
    for key, parts in said.items():
        title, rest = parts[0].lower(), " ".join(parts).lower()
        score = sum((w in rest) + (w in title) for w in wanted)
        if score:
            scores[key] = score
    best = sorted(scores, key=lambda k: (scores[k], at[k]), reverse=True)[:MATCHES_SHOWN]
    out = {}
    for key in best:
        if key in known:
            out[key] = _task_line(known[key], past, running)
        else:
            root = roots[key]
            out[key] = (f'- {key} "{flat(root["about"] or root["name"], 120)}" from '
                        f"{ago(at[key])}. Agent: {root['name']} closed."
                        + (f" Last report: {flat(reports[key], 200)}" if key in reports else ""))
    return out


# ---------------------------------------------------------------------------
# The call
# ---------------------------------------------------------------------------


def _schema(repos: Iterable[str], ids: Iterable[str], tiers: list[str],
            procedures: list[str]) -> dict:
    def one_of(*values: str) -> dict:
        return {"type": "string", "enum": list(dict.fromkeys(values))}

    def record(fields: dict) -> dict:
        return {"type": "object", "properties": fields, "required": list(fields),
                "additionalProperties": False}

    text, flag = {"type": "string"}, {"type": "boolean"}
    job = record({"repo": one_of(*repos), "task": one_of("", *ids), "agent": text,
                  "new_agent": flag, "blank": flag, "role": one_of(*ROLES), "title": text,
                  "name": text, "part": text, "model": one_of("", *tiers),
                  "procedure": one_of("", *procedures)})
    return record({"jobs": {"type": "array", "items": job}, "find": text, "question": text,
                   "choices": {"type": "array", "items": text}, "not_work": text})


def call(spec: models.ModelSpec, system: str, body: str, schema: dict, timeout: float) -> dict:
    """Ask the model once. -> its answer, unchecked."""
    with tempfile.TemporaryDirectory(prefix="sb-dispatch-") as empty:
        out = Path(empty) / "answer.json"
        if spec.provider == codex.PROVIDER:
            if spec.codex_provider:
                raise NoAnswer(f"The dispatcher cannot run on {spec.tier}: [dispatch] model takes "
                               f"a claude tier, or a codex tier on codex's own API.")
            form = Path(empty) / "schema.json"
            form.write_text(json.dumps(schema))
            argv = ["codex", "exec", "--ephemeral", "--ignore-user-config", "--ignore-rules",
                    "--skip-git-repo-check", "--sandbox", "read-only", "--color", "never",
                    "--output-schema", str(form), "--output-last-message", str(out),
                    *(["--model", spec.model] if spec.model else []),
                    *(["-c", f"model_reasoning_effort={json.dumps(spec.effort)}"]
                      if spec.effort else []), "-"]
            body = f"{system}\n\n{body}"
        else:
            argv = ["claude", "-p", *spec.cli_args(), "--tools", "", "--strict-mcp-config",
                    "--disable-slash-commands", "--no-session-persistence",
                    "--setting-sources", "", "--system-prompt", system,
                    "--json-schema", json.dumps(schema), "--output-format", "json"]
        try:
            p = subprocess.run(argv, input=body, capture_output=True, text=True, cwd=empty,
                               env=collector.fleet_env(), timeout=timeout)
        except subprocess.TimeoutExpired:
            raise NoAnswer(f"The dispatcher did not answer within {timeout:g} seconds.") from None
        except OSError as e:
            raise NoAnswer(f"The dispatcher could not be run: {e}") from None
        try:
            got = json.loads(out.read_text()) if spec.provider == codex.PROVIDER \
                else json.loads(p.stdout).get("structured_output")
        except (OSError, ValueError, AttributeError):
            got = None
    if p.returncode or not isinstance(got, dict):
        why = flat(p.stderr.strip().splitlines()[-1] if p.stderr.strip() else "", 200)
        raise NoAnswer("The dispatcher could not be reached." + (f" It said: {why}" if why else ""))
    return got


def _check(got: dict, text: str, repos: Iterable[str], ids: Iterable[str],
           tiers: Iterable[str], procedures: Iterable[str], *, partial: bool) -> dict:
    """The answer, with everything in it known to exist."""
    unusable = NoAnswer("The dispatcher gave an answer that cannot be used.")
    allowed = {"repo": set(repos), "task": {"", *ids}, "role": set(ROLES),
               "model": {"", *tiers}, "procedure": {"", *procedures}}
    try:
        jobs = [{k: j[k] for k in (*allowed, "agent", "new_agent", "blank", "title", "name",
                                   "part")} for j in got["jobs"]]
        if any(j[k] not in values for j in jobs for k, values in allowed.items()):
            raise unusable
        shared = partial or len(jobs) > 1 or bool(got["not_work"].strip())
        for j in jobs:
            j["title"] = flat(j["title"], TITLE_MAX) or flat(text, TITLE_MAX)
            part = j["part"] if j["part"].strip() and j["part"] in text else j["title"]
            j["part"] = " ".join(part.split()) if shared else ""
        return {"jobs": jobs, "find": flat(got["find"], 200),
                "question": " ".join(got["question"].split()),
                "choices": [c for c in (flat(c, 80) for c in got["choices"]) if c][:4],
                "not_work": flat(got["not_work"], 300)}
    except (KeyError, TypeError, AttributeError):
        raise unusable from None


def decide(db: sqlite3.Connection, repo: Path, text: str, *, here: str,
           others: dict[str, Path], running: set, hint: Optional[str] = None,
           recent: Iterable[str] = (), answered: Iterable[tuple[str, str]] = (),
           only: Iterable[str] = ()) -> dict:
    """What the text should start: `{jobs, question, choices, not_work}`.

    `here` is the selected repo's name and `others` the repos it may name instead. `only`
    limits it to the parts of the text that are for this repo.
    """
    tiers = models.load(repo)
    spec = tiers.resolve(config.setting("dispatch.model", repo=repo))
    skills = {s.command: s.description for s in config.operator_skills(repo)}
    past = stages.History(db)
    lines = task_lines(db, past, running, hint)
    repos = {here: "the selected repo", **{n: about_repo(p) for n, p in others.items()}}
    body = [
        "Repos:\n" + "\n".join(f"- {n}: {line}" for n, line in repos.items()),
        f"Selected repo: {here}",
        f"Tasks in {here}, open or finished in the last {DAYS} days:\n"
        + ("\n".join(lines.values()) or "(none)"),
        f"The person is looking at the page of task: {hint or 'none'}",
        "Model tiers: " + ", ".join(tiers.names()),
        "Set-up procedures:\n" + ("\n".join(f"- {c}: {config.flatten(d)}"
                                           for c, d in skills.items()) or "(none)"),
        "Their recent requests, newest first:\n" + ("\n".join(recent) or "(none)"),
    ]
    if titles := named_titles(text, repo):
        body.append("On GitHub:\n" + "\n".join(titles))
    body.append(f"Their message:\n<message>\n{text}\n</message>")
    if only := list(only):
        body.append("Only these parts of it are for you. The rest is already taken care of:\n"
                    + "\n".join(f"- {x}" for x in only))
    body += [f'You asked them: "{q}"\nThey answered: "{a}"' for q, a in answered]
    system = (config.defaults_dir() / "dispatch.md").read_text()
    wait = float(config.setting("dispatch.timeout", repo=repo))

    def ask(ids: Iterable[str]) -> dict:
        known = (list(repos), list(ids), tiers.names(), list(skills))
        return _check(call(spec, system, "\n\n".join(body), _schema(*known), wait), text, *known,
                      partial=bool(only))

    got = ask(lines)
    if got["find"] and not got["jobs"] and not got["question"]:
        found = look_back(db, got["find"], running)
        body.append(f'You searched older work for "{got["find"]}". Matches:\n'
                    + ("\n".join(found.values()) or "(nothing matched)")
                    + "\nAnswer now. Do not use find again.")
        got = ask(dict.fromkeys([*lines, *found]))
    if got["question"]:
        got["jobs"] = []
    if not (got["jobs"] or got["question"] or got["not_work"] or answered):
        raise NoAnswer("The dispatcher gave an answer that cannot be used.")
    return {k: got[k] for k in ("jobs", "question", "choices", "not_work")}

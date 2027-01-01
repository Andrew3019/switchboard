"""`sb web`: the human's local browser page for questions and activity across every repo.

One foreground process, started by hand. It reads each repo's store read-only and never
writes to one: every write runs this checkout's `bin/sb` as a child, in the repo's main
checkout, with the agent environment removed so the caller is the human. The one exception is
a side chat, which has its own folder beside the store (`sidechat`). Agent states come
from `sb status --json` run in each repo, so no repo's plugin code is loaded in here, and
pull requests from `sb task sync`, which is also what saves the links between them and tasks.

Terminals are herdr's. The page reaches them through `Herdr` and nothing about them is saved.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import mimetypes
import os
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional

from . import (agentpage, codex, collector, config, conversation, files, keepalive, later, limits, newtask,
               pictures, pulls, refresh, sidechat, stages, store, tasks, terminals, usage, validate, web_stats,
               websocket)
from .herdr import EVERY_LINE, PANE_ENV, Herdr, HerdrError

HOST = "127.0.0.1"
COOKIE = "sbweb"
TOKEN_ENV = "SB_WEB_TOKEN"
STATUS_EVERY = 5
CLAUDE_COMPACTS_AT = 400_000
SYNC_EVERY = 30
SOURCE_EVERY = 5
SB_TIMEOUT = 60
CLOSE_TIMEOUT = 600
SYNC_TIMEOUT = 180
TERMINALS_EVERY = 5
RESTART_EVERY = 15
SETTLING = 60                   # seconds after herdr starts in which its shells are still coming up
RESTARTED_ENV = "SB_WEB_RESTARTED"
MIN_COLS, MAX_COLS, MAX_ROWS = 80, 500, 300
MAX_BODY = 200_000
NOT_STARTED = 10                # seconds until text `sb new` has not saved is given back
ENTRIES_SHOWN = 50
MAX_ENTRIES = 100_000
SEARCH_FROM = 3
SEARCH_SHOWN = 50
FEEDBACK_LABEL = "sb-web"
FEEDBACK_TITLE = 120
FILE_MAX = 1_000_000
RAW_MAX = 32_000_000
INDEX_MAX = 5000
IMAGES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"}
GITHUB_WAIT = 15
GITHUB_FRESH = 60
GITHUB_RECENT = 30
HUMAN = "human"
CHECKOUT = Path(__file__).resolve().parent.parent
SB = CHECKOUT / "bin" / "sb"
DIST = Path(__file__).resolve().parent / "web_dist"
_STORE_DIRNAME = config.setting("paths.store_dirname")


@dataclass(frozen=True)
class Repo:
    id: str
    git_dir: Path
    checkout: Path

    @property
    def db_path(self) -> Path:
        return self.git_dir / _STORE_DIRNAME / "state.db"


def child_env(*, poll: bool = False) -> dict:
    """The environment every child runs in: this one minus who we are, so `sb` sees the human."""
    env = collector.fleet_env()
    for k in (TOKEN_ENV, RESTARTED_ENV):
        env.pop(k, None)
    if poll:
        env["SB_BOARD_POLL"] = "1"
    return env


def _own_env() -> dict:
    """`child_env`, with the person's own Codex login and never an agent's private one."""
    env = child_env()
    if f"/{_STORE_DIRNAME}/" in env.get("CODEX_HOME", ""):
        del env["CODEX_HOME"]
    return env


def checkout_for(git_dir: Path) -> Optional[Path]:
    """The repo's main checkout, or None when it is not a repo the page should show."""
    db = git_dir / _STORE_DIRNAME / "state.db"
    if not db.is_file():
        return None
    where = collector._doorbell_cwd(db)
    if where is None:
        return None
    root = Path(where).resolve()
    if root in (Path("/"), Path.home().resolve()) or not root.is_dir():
        return None
    return root


def _icon(repo: Repo) -> tuple[bytes, str]:
    types = {"favicon.ico": "image/x-icon", "favicon.png": "image/png",
             "favicon.svg": "image/svg+xml", "apple-touch-icon.png": "image/png"}
    candidates = []
    for root, dirs, files in os.walk(repo.checkout):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and
                         d not in {"node_modules", "vendor", "build", "dist", "target", "Pods"})
        folder = Path(root)
        for name in files:
            path = folder / name
            if folder.name == "AppIcon.appiconset" and name.lower().endswith(".png"):
                candidates.append((0 if name == "AppIcon.png" else 1, path, "image/png"))
            elif name in types:
                candidates.append((len(path.parts), path, types[name]))
    for _, path, mime in sorted(candidates):
        try:
            if path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(repo.checkout):
                return path.read_bytes(), mime
        except OSError:
            continue
    name = repo.checkout.name
    hue = int(hashlib.sha256(name.encode()).hexdigest()[:6], 16) % 360
    letter = html.escape(name[0].upper())
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64">'
           f'<rect width="64" height="64" rx="14" fill="hsl({hue},55%,38%)"/>'
           f'<text x="32" y="48" text-anchor="middle" fill="white" font-size="46" '
           f'font-family="sans-serif" font-weight="bold">{letter}</text></svg>')
    return svg.encode(), "image/svg+xml"


class Discovery:
    """Repos from the `sb` usage log, read incrementally, plus any named with `--repo`."""

    def __init__(self, extra: list[Path]):
        self.offsets: dict[Path, int] = {}
        self.extra = set(extra)
        self.git_dirs = set(extra)
        self.temp = {Path(tempfile.gettempdir()).resolve(), Path("/tmp").resolve(),
                     Path("/var/tmp").resolve(), Path("/private/var/folders")}
        self.repos: dict[str, Repo] = {}
        self.lock = threading.Lock()

    def refresh(self) -> dict[str, Repo]:
        with self.lock:
            directory = usage.usage_dir()
            for f in sorted(directory.glob("*.jsonl")) if directory.is_dir() else []:
                start = self.offsets.get(f, 0)
                try:
                    with f.open("rb") as fh:
                        fh.seek(start)
                        data = fh.read()
                except OSError:
                    continue
                end = data.rfind(b"\n") + 1
                self.offsets[f] = start + end
                for raw in data[:end].splitlines():
                    try:
                        repo = json.loads(raw).get("repo")
                    except ValueError:
                        continue
                    if repo:
                        self.git_dirs.add(Path(repo))
            found: dict[Path, Path] = {}
            for g in self.git_dirs:
                c = checkout_for(g)
                if c is not None and (g in self.extra or not any(c.is_relative_to(t) for t in self.temp)):
                    found[g] = c
            known = {r.git_dir: r for r in self.repos.values()}
            out: dict[str, Repo] = {}
            for g in sorted(found, key=lambda g: (g not in known, str(found[g]))):
                if g in known:
                    out[known[g].id] = known[g]
                    continue
                rid = validate.slug_name(found[g].name) or "repo"
                if rid in {"api", "assets", "fonts", "licences"} or rid in out or rid in self.repos or \
                        sum(c.name == found[g].name for c in found.values()) > 1:
                    rid = f"{rid}-{hashlib.sha256(str(g).encode()).hexdigest()[:6]}"
                out[rid] = Repo(rid, g, found[g])
            self.repos = out
            return dict(out)


def run_sb(repo: Repo, argv: list[str], *, timeout: float = SB_TIMEOUT,
           poll: bool = False) -> dict:
    """Run this checkout's `sb` in the repo as the human. -> {ok, result, error}."""
    try:
        p = subprocess.run([sys.executable, str(SB), *argv], cwd=str(repo.checkout),
                           env=child_env(poll=poll), capture_output=True, text=True,
                           timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"ok": False, "result": None, "error": f"sb {argv[0]} timed out"}
    try:
        result = json.loads(p.stdout) if p.stdout.strip() else None
    except ValueError:
        result = p.stdout.strip()
    err = p.stderr.strip()
    if p.returncode != 0 and not err:
        err = f"sb {argv[0]} exited {p.returncode}"
    return {"ok": p.returncode == 0, "result": result, "error": err or None}


def _git(cwd: str, *args: str) -> Optional[str]:
    try:
        p = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True,
                           env=child_env(), timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return p.stdout if p.returncode == 0 else None


def _columns(db: sqlite3.Connection, table: str) -> set:
    return {r[1] for r in db.execute(f"PRAGMA table_info({table})")}


def _json(text: Optional[str]) -> Any:
    try:
        return json.loads(text) if text else None
    except ValueError:
        return None


class Cache:
    """Per-repo `sb status --json` and `sb task sync`, refreshed in the background."""

    def __init__(self, discovery: Discovery):
        self.discovery = discovery
        self.status: dict[str, dict] = {}
        self.status_error: dict[str, str] = {}
        self.synced: dict[str, dict] = {}
        self.pr_error: dict[str, str] = {}
        self.sync_at: dict[str, float] = {}
        self.syncing: dict[str, Future] = {}
        self.github: dict[tuple[str, str], dict] = {}
        self.recent: dict[str, dict] = {}
        self.pool = ThreadPoolExecutor(max_workers=8)
        self.sync_pool = ThreadPoolExecutor(max_workers=8)
        self.herdr = Herdr()
        self.inside_herdr = any(os.environ.get(k) for k in PANE_ENV)
        self.boot: Optional[float] = None
        self.last_boot: Optional[float] = None
        self.lost: dict[str, list[dict]] = {}
        self.lost_at = 0.0
        self.returning: dict[tuple[str, str], dict] = {}
        self.lock = threading.Lock()
        self.terminal_lock = threading.Lock()
        self.terminals: tuple[float, list[dict]] = (0.0, [])
        self.limits = limits.Limits(_own_env)
        self.computer = web_stats.Computer(self)
        self.work = web_stats.Work()
        self.contexts: dict[str, dict[str, dict]] = {}

    def tick(self) -> None:
        self._boot()
        repos = list(self.discovery.refresh().values())
        list(self.pool.map(self._status, repos))
        list(self.pool.map(self._contexts, repos))
        self._lost(repos)
        now = time.time()
        for repo in repos:
            last = self.syncing.get(repo.id)
            if now - self.sync_at.get(repo.id, 0) >= SYNC_EVERY and (not last or last.done()):
                self.sync_at[repo.id] = now
                self.syncing[repo.id] = self.sync_pool.submit(self._sync, repo)

    def _boot(self) -> None:
        boot = self.herdr.started_at()
        if boot and boot != self.last_boot:
            self.last_boot = boot
            self.lost, self.lost_at = {}, 0.0
            with self.lock:
                self.returning = {}
        self.boot = boot

    def _lost(self, repos: list[Repo]) -> None:
        """Work out which agents herdr's last stop took out, until none of them is left."""
        now = time.time()
        settled = self.lost_at > (self.boot or 0) + SETTLING
        if not self.boot or (settled and not any(self.lost.values())) \
                or now - self.lost_at < RESTART_EVERY:
            return
        argv = ["restore", "--sweep", "--after-restart", "--dry-run", "--json"]
        for repo, r in zip(repos, self.pool.map(
                lambda repo: run_sb(repo, argv, poll=True), repos)):
            if r["ok"] and isinstance(r["result"], dict):
                self.lost[repo.id] = [{"name": n, "error": None} for n in r["result"]["restored"]] \
                    + [{"name": x["name"], "error": x["reason"]}
                       for x in r["result"]["unrestorable"] + r["result"]["failed"]]
        self.lost_at = now

    def restart(self) -> dict:
        """Whether herdr runs, and what its last stop took out, for the top of every page."""
        with self.lock:
            going = dict(self.returning)
        agents = [{"repo": r, "name": x["name"], "state": "failed" if x["error"] else "lost",
                   "error": x["error"]} for r, found in self.lost.items() for x in found
                  if (r, x["name"]) not in going]
        agents += [{"repo": r, "name": n, **how} for (r, n), how in going.items()]
        return {"running": self.boot is not None, "boot": self.boot, "agents": agents,
                "inside": self.inside_herdr}

    def bring_back(self) -> None:
        """Restore every agent herdr's last stop took out, each once, and note how it went."""
        repos = self.discovery.repos
        with self.lock:
            todo = {r: [x["name"] for x in found if not x["error"]
                        and (r, x["name"]) not in self.returning]
                    for r, found in self.lost.items() if r in repos}
            for r, names in todo.items():
                self.returning.update({(r, n): {"state": "waiting", "error": None}
                                       for n in names})

        def one_repo(rid: str) -> None:
            for name in todo[rid]:
                self.returning[(rid, name)] = {"state": "coming back", "error": None}
                r = run_sb(repos[rid], ["restore", "--json", name], timeout=CLOSE_TIMEOUT)
                here = not r["ok"] and self._is_open(repos[rid], name)
                self.returning[(rid, name)] = {
                    "state": "back" if r["ok"] or here else "failed",
                    "error": None if here else r["error"]}

        for rid in todo:
            threading.Thread(target=one_repo, args=(rid,), daemon=True).start()

    def _is_open(self, repo: Repo, name: str) -> bool:
        """Is this very agent in its pane, and not another repo's of the same name?"""
        try:
            return terminals.agent_pane(self.herdr, _life(repo, name, None)) is not None
        except HerdrError:
            return False

    def list_terminals(self, *, fresh: bool = False) -> list[dict]:
        """Every terminal of every repo, read at most every few seconds."""
        with self.terminal_lock:
            at, found = self.terminals
            if fresh or time.time() - at >= TERMINALS_EVERY:
                found = terminals.listing(self.herdr, [
                    _known(r) for r in self.discovery.repos.values()])
                self.terminals = (time.time(), found)
            return found

    def last_lines(self) -> list[dict]:
        """`list_terminals`, with what each one in no open task printed last."""
        found = self.list_terminals()
        free = [t["pane"] for t in found if not t["tasks"]]
        with ThreadPoolExecutor(8) as pool:
            last = dict(zip(free, pool.map(lambda p: terminals.last_lines(self.herdr, p), free)))
        return [{**t, "last": last.get(t["pane"], [])} for t in found]

    def closed(self, tid: str) -> None:
        with self.terminal_lock:
            at, found = self.terminals
            self.terminals = (at, [t for t in found if t["id"] != tid])

    def _status(self, repo: Repo) -> None:
        r = run_sb(repo, ["status", "--json", "--all"], poll=True)
        if r["ok"] and isinstance(r["result"], dict):
            self.status[repo.id] = {a["name"]: a for a in r["result"].get("agents", [])}
            self.status_error.pop(repo.id, None)
        else:
            self.status_error[repo.id] = r["error"] or "sb status gave no JSON"

    def _contexts(self, repo: Repo) -> None:
        """How full the conversation of every open Claude agent is."""
        try:
            db = store.connect(path=repo.db_path, readonly=True)
        except (sqlite3.Error, OSError):
            return
        try:
            rows = [dict(r) for r in db.execute("SELECT * FROM agents WHERE pane_id IS NOT NULL")]
        finally:
            db.close()
        self.contexts[repo.id] = {
            a["name"]: {**_limits(a, repo), "tokens": got[0], "compactions": got[1],
                        "session": a["session_id"]}
            for a in rows if (got := self.work.usage.context(a))}

    def _sync(self, repo: Repo) -> None:
        r = run_sb(repo, ["task", "sync", "--json"], timeout=SYNC_TIMEOUT, poll=True)
        if not (r["ok"] and isinstance(r["result"], dict)):
            self.pr_error[repo.id] = r["error"] or "sb task sync gave no JSON"
            return
        if not r["result"]["error"]:
            self.synced[repo.id] = r["result"]
            self.pr_error.pop(repo.id, None)
        else:
            self.pr_error[repo.id] = r["result"]["error"]

    def loop(self) -> None:
        while True:
            try:
                self.tick()
            except Exception as e:                      # noqa: BLE001 — keep serving
                print(f"sb web: refresh failed: {e}", file=sys.stderr)
            time.sleep(STATUS_EVERY)


def _limits(a: dict, repo: Repo) -> dict:
    """When this agent's conversation is summed up, and when to warn before that.

    An agent with no recorded limit gets Claude Code's own, `CLAUDE_COMPACTS_AT`.
    """
    full = config.setting("refresh.compact_at_tokens", repo=repo.checkout)
    warn = config.setting("refresh.warn_at_tokens", repo=repo.checkout)
    said = a.get("compact_at") or CLAUDE_COMPACTS_AT
    limit = min(said, a.get("context_window") or said)
    early = limit < full or warn >= limit
    return {"limit": limit, "warn_at": min(warn, limit * 0.7) if early else warn,
            "estimate": a.get("compact_at") is None}


def _known(repo: Repo) -> terminals.Known:
    db = store.connect(path=repo.db_path, readonly=True)
    try:
        return terminals.known(db, repo.id, repo.checkout)
    finally:
        db.close()


def _read_repo(repo: Repo, cache: Cache, pull: Optional[str] = None,
               task: Optional[str] = None) -> dict:
    """Everything the pages show for one repo, from its store and the caches.

    `pull` is the URL of a pull request to add what the store knows about, as `pull`. `task` is
    the id of the one task to give its timeline by branch.
    """
    db = store.connect(path=repo.db_path, readonly=True)
    try:
        agents = {r["name"]: dict(r) for r in db.execute(
            "SELECT * FROM agents ORDER BY created_at, name")}
        qcols = _columns(db, "questions")
        optional = "".join(f", q.{c}" if c in qcols else f", NULL AS {c}"
                           for c in ("parts", "task_id"))
        questions = [dict(r) for r in db.execute(
            f"SELECT q.id, q.asker, q.target, q.body, q.created_at, q.escalated_at{optional} "
            "FROM questions q JOIN agents a ON a.name = q.asker "
            "WHERE q.state = 'open' AND a.ended_at IS NULL ORDER BY q.id")]
        replied = dict(db.execute(
            "SELECT to_agent, MAX(created_at) FROM messages WHERE from_agent = ? "
            "GROUP BY to_agent", (HUMAN,)).fetchall())
        done = {r["agent"]: {"text": tasks.report_text(r["payload"]), "at": r["created_at"]}
                for r in db.execute(
                    "SELECT agent, payload, created_at FROM events WHERE id IN "
                    "(SELECT MAX(id) FROM events WHERE kind = 'done' GROUP BY agent)")}
        escalated = {}
        for q in questions:
            if q["escalated_at"]:
                row = db.execute(
                    "SELECT payload FROM events WHERE kind = 'question_escalated' "
                    "AND json_extract(payload, '$.question') = ? ORDER BY id DESC LIMIT 1",
                    (q["id"],)).fetchone()
                escalated[q["id"]] = (_json(row["payload"]) or {}).get("was") if row else None
        status = cache.status.get(repo.id)
        synced = cache.synced.get(repo.id, {})
        settled = {r["url"] for r in db.execute("SELECT url FROM task_prs")} \
            if tasks.ready(db) else set()
        past = stages.History(db) if stages.ready(db) else None
        found = tasks.view(db, status or {}, synced.get("prs", ()), past)
        known = pulls.known(db, pull, past, repo.checkout) if pull and past else None
        if known and known["ours"]:
            known["timeline"] = past.pr_tree(pull)
        for t in found:
            if t["id"] == task and past:
                t["timeline"] = past.tree(task)
        notes, later_line = later.listed(db)
        requests = [x for x in newtask.recent(db, repo.id) if not x["id"].startswith(later.REQUEST)
                    or any(j["state"] == "undelivered" for j in x["jobs"])] if past else []
        typed = [{**dict(r), "parts": _json(r["parts"]), "escalated_from": None,
                  "last_reply_at": None, "prs": [], "task_title": None, "tree": [],
                  "request": newtask.bare(r["asker"])} for r in db.execute(
            "SELECT id, asker, target, body, created_at, escalated_at, parts, task_id "
            "FROM questions WHERE state = 'open' AND asker LIKE ? ORDER BY id",
            (newtask.PREFIX + "%",))] if past else []
    finally:
        db.close()

    for name, a in agents.items():
        s = (status or {}).get(name)
        a["status"] = s
        a["visible"] = (not s["closed"] and not s["archived"]) if s else a["ended_at"] is None

    children: dict[Optional[str], list[str]] = {}
    for name, a in agents.items():
        parent = a["parent"] if a["parent"] in agents else None
        children.setdefault(parent, []).append(name)
    dispatchers = {n for n in children.get(None, []) if agents[n]["role"] == "dispatcher"}
    tops = [c for d in children.get(None, []) for c in
            (children.get(d, []) if d in dispatchers else [d])]

    open_by_asker: dict[str, list[dict]] = {}
    for q in questions:
        q["parts"] = _json(q["parts"])
        q["escalated_from"] = escalated.get(q["id"])
        q["last_reply_at"] = replied.get(q["asker"])
        open_by_asker.setdefault(q["asker"], []).append(q)

    def node(name: str, depth: int) -> dict:
        a = agents[name]
        s = a["status"] or {}
        asks = sorted(open_by_asker.get(name, []), key=lambda q: q["target"] == HUMAN)
        return {
            "name": name, "parent": a["parent"], "depth": depth, "role": a["role"],
            "visible": a["visible"], "state": a["state"],
            "derived": s.get("derived_state"), "display": s.get("display_state"),
            "gone": bool(s.get("gone")), "finished": bool(s.get("finished"))
            or a["state"] == "done", "last_activity": s.get("last_activity"),
            "created_at": a["created_at"], "branch": a.get("branch"),
            "workspace": a.get("workspace"), "about": a.get("about"),
            "menu": bool(s.get("at_prompt")), "herdr": s.get("herdr_state"),
            "your_turn": s.get("your_turn"),
            "folder": a["cwd"] if a["cwd"] and Path(a["cwd"]).is_dir() else None,
            "question": ({"id": asks[-1]["id"], "target": asks[-1]["target"],
                          "body": asks[-1]["body"], "created_at": asks[-1]["created_at"]}
                         if asks else None),
            "done": done.get(name),
        }

    def walk(name: str, depth: int) -> list[dict]:
        return [node(name, depth)] + [n for c in children.get(name, [])
                                      for n in walk(c, depth + 1)]

    trees = {top: walk(top, 0) for top in tops}
    top_of = {n["name"]: top for top, nodes in trees.items() for n in nodes}
    by_id = {t["id"]: t for t in found}
    for q in questions:
        top = top_of.get(q["asker"])
        task = by_id.get(q["task_id"])
        on = [past.prs[u] for u in past.asked_on.get(q["id"], ()) if u in past.prs] \
            if past else []
        q["prs"] = [{k: p[k] for k in ("url", "number", "title")} for p in on]
        q["merge"] = bool(past) and q["id"] in past.merges
        q["task_title"] = task and task["title"]
        q["tree"] = ([n for n in trees[top] if n["visible"]] if top else []) \
            or [node(q["asker"], 0)]

    shown = []
    for t in found:
        rows = {m["name"]: m for m in t["agents"] if not m["deleted"]}
        nodes = []
        for name in rows:
            if rows[name]["parent"] not in rows:
                inside = [n for n in walk(name, 0) if n["name"] in rows]
                nodes += [{**n, "closed": rows[n["name"]]["closed"]} for n in inside]
        nodes += [{"name": m["name"], "parent": m["parent"], "depth": 0, "role": m["role"],
                   "state": "closed", "derived": None, "display": None, "gone": False,
                   "finished": True, "last_activity": None, "created_at": m["created_at"],
                   "branch": m["branch"], "about": m["about"], "question": None,
                   "menu": False, "herdr": None, "done": None, "closed": True,
                   "deleted": True}
                  for m in t["agents"] if m["deleted"]]
        active = {n["name"]: n["last_activity"] or n["created_at"] for n in nodes}
        shown.append({**{k: v for k, v in t.items() if k != "agents"}, "nodes": nodes,
                      "mains": sorted((m["name"] for m in tasks.open_mains(t["agents"])),
                                      key=active.get, reverse=True)})

    titles = {t["id"]: t["title"] for t in found}

    def task_of(a: dict) -> Optional[dict]:
        return a["task_id"] and {"id": a["task_id"], "title": titles.get(a["task_id"])}

    stuck = []
    for name, a in agents.items():
        s = a["status"]
        if not s or not a["visible"] or a["role"] == "dispatcher":
            continue
        if s.get("gone") or s.get("derived_state") == "stalled":
            stuck.append({"name": name, "gone": bool(s.get("gone")),
                          "idle": s.get("idle"), "unread": s.get("unread", 0),
                          "last_activity": s.get("last_activity"),
                          "created_at": a["created_at"], "task": task_of(a)})
    turns = [{"name": name, "said": s["your_turn"], "created_at": a["created_at"],
              "last_activity": s.get("last_activity"), "task": task_of(a)}
             for name, a in agents.items()
             if (s := a["status"]) and a["visible"] and s.get("your_turn") is not None]
    tops = [node(n, 0) for n, a in agents.items()
            if a["task_id"] is None and not tasks.pane_closed(a)]
    menus = [{"name": n, "created_at": a["created_at"], "task": task_of(a),
              "last_activity": a["status"].get("last_activity")}
             for n, a in agents.items() if (a["status"] or {}).get("at_prompt")]

    mains = {n for t in shown for n in t["mains"]}
    full = cache.contexts.get(repo.id, {})
    warned = [name for name, c in full.items() if (a := agents.get(name))
              and c["tokens"] >= c["warn_at"] and c["session"] == a["session_id"]
              and (a["parent"] is None or name in mains or store.mode_of(a) == store.DISCUSSION)]

    return {
        "id": repo.id, "name": repo.checkout.name, "checkout": str(repo.checkout),
        "working": sum(a["visible"] and not s.get("gone") and s.get("derived_state") == "working"
                       for a in agents.values() if (s := a["status"])),
        "status_error": cache.status_error.get(repo.id),
        "pr_error": cache.pr_error.get(repo.id),
        "comment_errors": synced.get("comments", []),
        "tasks": shown,
        "no_task": [p for p in synced.get("no_task", []) if p["url"] not in settled],
        "questions": typed + [q for q in questions if q["target"] == HUMAN],
        "requests": requests, "between": [q for q in questions if q["target"] != HUMAN
                    and agents.get(q["target"], {}).get("ended_at") is None],
        "stuck": stuck, "turns": turns, "pull": known, "menus": menus, "dispatchers": tops,
        "warned": warned, "later": notes, "later_line": later_line,
    }


_ROW = ("id", "title", "created_at", "finished", "finished_at", "unchecked", "activity", "stage",
        "prs")


def state(cache: Cache, agents: Optional[str] = None) -> dict:
    repos = []
    for repo in cache.discovery.refresh().values():
        try:
            r = _read_repo(repo, cache)
            del r["pull"], r["warned"]
            if agents == repo.id:
                r["trees"] = {t["id"]: t["nodes"] for t in r["tasks"] if not t["finished"]}
            r["tasks"] = [{
                **{k: t[k] for k in _ROW},
                "asking": sum(q["target"] == HUMAN for q in t["questions"]),
                "newest": next((x for x in t["timeline"] if not x["helper"]), None),
            } for t in r["tasks"]]
            repos.append(r)
        except (sqlite3.Error, OSError) as e:
            repos.append({"id": repo.id, "name": repo.checkout.name,
                          "checkout": str(repo.checkout), "working": 0, "error": str(e), "tasks": [],
                          "no_task": [], "questions": [], "requests": [], "between": [],
                          "stuck": [], "turns": [], "menus": [], "dispatchers": [],
                          "later": [], "later_line": None})
    _join_sent(repos, cache.discovery.repos)
    return {"now": int(time.time()), "repos": repos, "herdr": cache.restart()}


def find_page(cache: Cache) -> dict:
    """What Find can open and `state` does not carry: every agent of a task, and its files."""
    repos = []
    for repo in cache.discovery.repos.values():
        try:
            found = _read_repo(repo, cache)["tasks"]
        except (sqlite3.Error, OSError):
            continue
        repos.append({
            "id": repo.id,
            "agents": [{**{k: n[k] for k in ("name", "created_at", "closed", "role")},
                        "task": {"id": t["id"], "title": t["title"]}}
                       for t in found for n in t["nodes"]],
            "files": [{**f, "task": {"id": t["id"], "title": t["title"]}}
                      for t in found for f in t["files"]],
            "index": file_index(repo)})
    return {"repos": repos}


def search_page(cache: Cache, words: str, repo_id: str) -> dict:
    """The agents of one repo whose conversation has `words` in what was said, the latest first."""
    found = []
    for repo in cache.discovery.repos.values():
        if repo.id != repo_id:
            continue
        try:
            in_tasks = _read_repo(repo, cache)["tasks"]
            db = store.connect(path=repo.db_path, readonly=True)
        except (sqlite3.Error, OSError):
            continue
        try:
            for t in in_tasks:
                for n in t["nodes"]:
                    a = agentpage.life(db, n["name"], n["created_at"])
                    path = a and agentpage.transcript(a, repo.checkout)
                    hit = path and conversation.search(
                        path, conversation.Mail(db, n["name"]), words)
                    if hit:
                        found.append({**hit, "repo": repo.id, "name": n["name"],
                                      "created_at": n["created_at"], "closed": n["closed"],
                                      "task": {"id": t["id"], "title": t["title"]}})
        finally:
            db.close()
    return {"found": sorted(found, key=lambda x: x["at"] or 0, reverse=True)[:SEARCH_SHOWN]}


def _join_sent(repos: list[dict], known: dict[str, Repo]) -> None:
    """Keep a link at the origin when a forwarded request arrives."""
    shown = {x["id"] for r in repos for x in r["requests"]}
    for r in repos:
        for x in r["requests"]:
            for job in x["jobs"]:
                if not (to := job.get("sent")):
                    continue
                there = known.get(to["repo"])
                if to["request"] in shown or (there and newtask.known(there.checkout, to["request"])):
                    job.update(lead=f"Started in {to['repo']}. ", destination=to["repo"])
                elif time.time() - to["at"] > NOT_STARTED:
                    job.update(state="failed", can=["retry"], lead=f"Did not start in {to['repo']}")


def task_page(repo: Repo, cache: Cache, key: str, entries: int) -> tuple[int, dict]:
    """One task, with its newest `entries` and how it was created.

    The id in the answer is another one when the task was moved.
    """
    db = store.connect(path=repo.db_path, readonly=True)
    try:
        tid = tasks.resolve(db, key)["id"] if tasks.ready(db) else None
    except KeyError:
        tid = None
    finally:
        db.close()
    r = _read_repo(repo, cache, task=tid)
    t = next((t for t in r["tasks"] if t["id"] == tid), None)
    if t is None:
        return 404, {"error": f"there is no task {key} in {repo.checkout.name}"}
    t["timeline"], older = _newest_entries(t["timeline"], entries)
    return 200, {"now": int(time.time()), "task": {
        **t, "older": older,
        "questions": [q for q in r["questions"] if q["task_id"] == tid]}}


def _newest_entries(tree: list[dict], most: int) -> tuple[list[dict], int]:
    """A task's timeline cut to its newest entries, and how many that left out."""
    ages = sorted(((x["at"], x["id"]) for item in tree if item["kind"] != "created"
                   for x in item.get("rows", [item])), reverse=True)
    if len(ages) <= most:
        return tree, 0
    last, out = ages[most - 1], []
    for item in tree:
        if item["kind"] == "branch":
            item = {**item, "rows": [x for x in item["rows"] if (x["at"], x["id"]) >= last]}
            if item["rows"]:
                out.append(item)
        elif item["kind"] == "created" or (item["at"], item["id"]) >= last:
            out.append(item)
    return out, len(ages) - sum(len(x.get("rows", [x])) for x in out if x["kind"] != "created")


def pull_page(repo: Repo, cache: Cache, url: str) -> dict:
    """What `sb` knows about one pull request. GitHub is not asked."""
    r = _read_repo(repo, cache, pull=url)
    known = r["pull"] or {"url": url, "task": None, "ours": False}
    t = known["task"] and next(t for t in r["tasks"] if t["id"] == known["task"]["id"])
    landed = {q["id"] for q in known.get("questions", ())}
    agent = known.get("to") or known.get("linked_by")
    return {"now": int(time.time()), "pull": {
        **known, "questions": [q for q in r["questions"] if q["id"] in landed],
        "agent": next((n for n in t["nodes"] if n["name"] == agent), None) if t else None,
        "others": [p for p in t["prs"] if p["url"] != known["url"]] if t else []}}


def pull_github(repo: Repo, cache: Cache, url: str) -> dict:
    """What GitHub has now, or the last copy read since this server started, and why."""
    r = run_sb(repo, ["task", "show", "--json", "--", url], poll=True)
    got = r["result"] if r["ok"] and isinstance(r["result"], dict) else {}
    error = got.get("error") or r["error"]
    if got.get("github"):
        cache.github[(repo.id, url)] = {"github": got["github"], "at": int(time.time())}
        error = None
    return {"github": None, "at": None, **cache.github.get((repo.id, url), {}),
            "error": error or None, "closing": got.get("closing"),
            "missing": bool(got.get("missing")) and (repo.id, url) not in cache.github}


def _md_roots(repo: Repo) -> list[Path]:
    roots = [repo.checkout]
    listing = _git(str(repo.checkout), "worktree", "list", "--porcelain") or ""
    roots += [Path(line[9:]).resolve() for line in listing.splitlines()
              if line.startswith("worktree ")]
    return roots


def _agent_cwd(repo: Repo, name: str) -> Optional[Path]:
    db = store.connect(path=repo.db_path, readonly=True)
    try:
        row = db.execute("SELECT cwd FROM agents WHERE name=?", (name,)).fetchone()
    finally:
        db.close()
    return Path(row["cwd"]) if row and row["cwd"] else None


def _resolve(repo: Repo, path: str, agent: Optional[str]) -> Path:
    """The file a path names: a relative one is looked for in the agent's folder, then every checkout."""
    p = Path(path).expanduser()
    if p.is_absolute():
        return p
    bases = [*filter(None, [agent and _agent_cwd(repo, agent)]), *_md_roots(repo)]
    return next((b / p for b in bases if (b / p).exists()), bases[0] / p)


def _readable(p: Path) -> tuple[int, Any]:
    """The real file behind `p`, wherever it is on this computer: (200, real path) or (code, error)."""
    real = p.resolve()
    if real.is_dir():
        return 404, "that is a folder"
    if not real.is_file():
        return 404, "no such file"
    with real.open("rb"):
        return 200, real


def read_file(repo: Repo, path: str, agent: Optional[str] = None) -> tuple[int, dict]:
    """A file for the pop-up, with its text when it is text and not too long to show."""
    try:
        p = _resolve(repo, path, agent)
        code, real = _readable(p)
    except (ValueError, RuntimeError, OSError) as e:
        return 400, {"error": str(e), "path": path}
    if code != 200:
        return code, {"error": real, "path": str(p)}
    size, suffix = real.stat().st_size, real.suffix.lower()
    out = {"path": str(p), "mtime": int(real.stat().st_mtime), "size": size}
    if suffix in IMAGES:
        return 200, {**out, "kind": "image"}
    if size > FILE_MAX:
        return 200, {**out, "kind": "big"}
    data = real.read_bytes()
    if b"\0" in data[:8000]:
        return 200, {**out, "kind": "binary"}
    kind = "md" if suffix == ".md" else "html" if suffix in (".html", ".htm") else "text"
    return 200, {**out, "kind": kind, "text": data.decode(errors="replace")}


def file_index(repo: Repo) -> dict:
    """Every file Find offers: what git sees in the checkout, and everything under `.switchboard/`."""
    listing = _git(str(repo.checkout), "ls-files", "-z", "--cached", "--others",
                   "--exclude-standard") or ""
    paths = dict.fromkeys(filter(None, listing.split("\0")))
    for top, dirs, files in os.walk(repo.checkout / ".switchboard"):
        dirs.sort()
        for f in sorted(files):
            if not f.startswith("state.db"):
                paths[str((Path(top) / f).relative_to(repo.checkout))] = None
        if len(paths) > INDEX_MAX:
            break
    return {"checkout": str(repo.checkout), "roots": [str(r) for r in _md_roots(repo)],
            "paths": list(paths)[:INDEX_MAX]}


def _gh(repo: Repo, args: list[str]) -> tuple[Any, Optional[str]]:
    try:
        p = subprocess.run(["gh", *args], cwd=str(repo.checkout), capture_output=True, text=True,
                           timeout=GITHUB_WAIT)
    except subprocess.TimeoutExpired:
        return None, "GitHub did not answer in time"
    except OSError as e:
        return None, f"gh could not be started: {e}"
    if p.returncode != 0:
        return None, p.stderr.strip() or f"gh exited {p.returncode}"
    return json.loads(p.stdout), None


def github_recent(repo: Repo, cache: Cache) -> dict:
    """The newest pull requests and issues on GitHub, read at most once a minute."""
    with cache.lock:
        hit = cache.recent.get(repo.id)
    if hit and time.time() - hit["at"] < GITHUB_FRESH:
        return hit
    fields = "number,title,state,url,updatedAt"
    (pulls_, e1), (issues, e2) = cache.pool.map(lambda kind: _gh(repo, [
        kind, "list", "--state", "all", "--limit", str(GITHUB_RECENT), "--json", fields]),
        ["pr", "issue"])
    out = {"at": time.time(), "error": e1 or e2,
           "pulls": [{**x, "state": x["state"].lower()} for x in pulls_ or []],
           "issues": [{**x, "state": x["state"].lower()} for x in issues or []]}
    if not out["error"]:
        with cache.lock:
            cache.recent[repo.id] = out
    return out


def github_number(repo: Repo, number: int) -> dict:
    """The pull request or issue with this number, from GitHub."""
    got, error = _gh(repo, ["api", f"repos/{{owner}}/{{repo}}/issues/{number}", "--jq",
                            "{number, title, url: .html_url, pull: (.pull_request != null), "
                            "state: (if .pull_request.merged_at then \"merged\" else .state end)}"])
    return {"found": got, "error": error}


def _life(repo: Repo, name: str, at: Optional[int]) -> Optional[dict]:
    db = store.connect(path=repo.db_path, readonly=True)
    try:
        return agentpage.life(db, name, at)
    finally:
        db.close()


def agent_page(repo: Repo, cache: Cache, name: str, at: Optional[int]) -> tuple[int, dict]:
    """One agent, the others in its task, and what it is asking."""
    a = _life(repo, name, at)
    if a is None:
        return 404, {"error": f"no agent {name}"}
    r = _read_repo(repo, cache)
    t = next((t for t in r["tasks"] if t["id"] == a["task_id"]), None)
    db = store.connect(path=repo.db_path, readonly=True)
    try:
        pending = agentpage.waiting(db, a)
        past = store.past_sessions(db, name, a["created_at"])
        going = None if a["deleted"] else refresh.view(db, a, repo.db_path.parent)
    finally:
        db.close()
    side = sidechat.SideChat(repo.db_path.parent, a, repo.checkout)
    s = {} if a["deleted"] else (cache.status.get(repo.id) or {}).get(name) or {}
    closed = a["deleted"] or tasks.pane_closed(a)
    full = None if closed else cache.contexts.get(repo.id, {}).get(name)
    stands = bool(a["cwd"]) and Path(a["cwd"]).is_dir()
    return 200, {"now": int(time.time()), "agent": {
        "name": name, "created_at": a["created_at"], "role": a["role"], "parent": a["parent"],
        "about": a["about"], "branch": a["branch"], "folder": a["cwd"], "closed": closed,
        "deleted": a["deleted"], "closed_at": a.get("ended_at") if closed else None,
        "gone": bool(s.get("gone")) and not closed, "menu": bool(s.get("at_prompt")),
        "herdr": s.get("herdr_state"), "derived": s.get("derived_state"),
        "your_turn": s.get("your_turn"), "mode": a.get("mode") or store.HANDS_FREE,
        "finished": a.get("state") == "done", "waiting": pending,
        "can_return": bool(not a["deleted"] and a["session_id"] and stands),
        "worktree_gone": bool(a["cwd"]) and not stands,
        "context": full and full["session"] == a["session_id"] and {
            **{k: full[k] for k in ("tokens", "limit", "compactions", "estimate")},
            "warn": name in r["warned"]} or None,
        "refresh": None if closed else going,
        "can_refresh": not closed and bool(a["session_id"])
        and not codex.is_codex_agent(name, repo.checkout),
        "earlier": [{"id": p["session_id"], "at": p["ended_at"]} for p in past],
        "side_chat": side.exists(), "can_side_chat": side.can_start(),
        "branch_left": bool(a["branch"]) and _git(
            str(repo.checkout), "rev-parse", "--verify", "--quiet",
            f"refs/heads/{a['branch']}") is not None},
        "task": t and {k: t[k] for k in ("id", "title", "finished", "stage", "activity")},
        "nodes": t["nodes"] if t else [],
        "questions": [q for q in r["questions"] if q["asker"] == name and not a["deleted"]]}


def conversation_page(repo: Repo, name: str, at: Optional[int], before: Optional[int],
                      since: Optional[int],
                      around: Optional[int] = None,
                      session: Optional[str] = None) -> tuple[int, dict]:
    db = store.connect(path=repo.db_path, readonly=True)
    try:
        a = agentpage.life(db, name, at)
        if a is None:
            return 404, {"error": f"no agent {name}"}
        if session:
            past = next((p for p in store.past_sessions(db, name, a["created_at"])
                         if p["session_id"] == session), None)
            if past is None:
                return 404, {"error": f"{name} has no such earlier conversation"}
            a.update(past)
        return 200, agentpage.read(db, a, repo.checkout, before=before, since=since,
                                   around=around)
    finally:
        db.close()


def side_chat(repo: Repo, name: str, at: Optional[int], do: str, arg: Any = None) -> tuple[int, dict]:
    """The side chat of one agent: its `state`, `read` after a place, `send` a text or `close`."""
    db = store.connect(path=repo.db_path, readonly=True)
    try:
        a = agentpage.life(db, name, at)
        if a is None:
            return 404, {"error": f"no agent {name}"}
        chat = sidechat.SideChat(repo.db_path.parent, a, repo.checkout)
        if do == "close":
            return 200, chat.close()
        if do == "state":
            return 200, chat.state()
        if do == "read":
            return 200, chat.read(db, arg)
        try:
            return 200, chat.send(db, arg)
        except (OSError, codex.CodexHomeError) as e:
            return 200, {"ok": False, "error": str(e)}
    finally:
        db.close()


LATER = {"quote": {"agent": str, "at": int, "quote": str, "why": str, "on": str, "entry": str,
                   "session": str, "side": bool},
         "typed": {"text": str, "task": str}, 
         "edit": {"title": str, "parts": dict, "answers": dict, "text": str},
         "change": {"say": str}, "issue": {"text": str},
         **{verb: {} for verb in ("keep", "start", "talk", "remove", "undo")}}
LATER_OPTIONAL = {"quote": ("at", "entry", "session"), "typed": ("task",),
                  "edit": ("title", "text")}
LATER_NEEDED = ("quote", "say")


def change_later(repo: Repo, note: str, verb: str, body: dict) -> tuple[int, dict]:
    """One button of Later. `note` is `-` for what makes a note."""
    if verb not in LATER or (note == "-") != (verb in ("quote", "typed")) \
            or not (note == "-" or later.ID.fullmatch(note)):
        return 404, {"error": "no such call"}
    told = {k: body.get(k) for k in LATER[verb]}
    if any(type(v) is not LATER[verb][k] and not (v is None and k in LATER_OPTIONAL.get(verb, ()))
           for k, v in told.items()):
        return 400, {"error": "something is missing"}
    if any(not v.strip() for k, v in told.items()
           if k in LATER_NEEDED or (k == "text" and verb != "edit")):
        return 400, {"error": "the text is empty"}
    if (entry := told.get("entry")) and not entry.split(".")[0].isdigit():
        return 400, {"error": "not a message"}
    return 200, run_sb(repo, ["later-note", "--json", f"--with={json.dumps(told)}", verb,
                              *([] if note == "-" else [note])],
                       timeout=CLOSE_TIMEOUT if verb in ("start", "talk", "undo", "issue")
                       else SB_TIMEOUT)


def saved_conversation(repo: Repo, note: str, before: Optional[int],
                       since: Optional[int]) -> tuple[int, dict]:
    """The conversation kept with a note, for when the agent's own is gone."""
    path = repo.db_path.parent / "later" / note / later.CONVERSATION
    if not later.ID.fullmatch(note) or not path.is_file():
        return 404, {"error": "no conversation is saved with that note"}
    db = store.connect(path=repo.db_path, readonly=True)
    try:
        mail = conversation.Mail(db, later.get(db, note)["agent"])
        return 200, {"file": note, **conversation.read(path, mail, before=before, since=since)}
    finally:
        db.close()


def _open_under(repo: Repo, name: str) -> list[str]:
    db = store.connect(path=repo.db_path, readonly=True)
    try:
        return agentpage.under([dict(r) for r in db.execute("SELECT * FROM agents")], name)
    finally:
        db.close()


def _refusals(r: dict) -> list[str]:
    if not r["ok"]:
        return [r["error"]]
    return [f"{x['name']}: {x['reason']}" for x in r["result"]["refused"]]


def close_agent_preview(repo: Repo, cache: Cache, name: str) -> dict:
    """What closing this agent would take, and what `sb` says against it."""
    helpers = _open_under(repo, name)
    dry = run_sb(repo, ["cleanup", "--dry-run", "--json", *helpers, name])
    why = _refusals(dry)
    if why:
        dry = run_sb(repo, ["cleanup", "--dry-run", "--json", "--force", name])
    if not dry["ok"]:
        return dry
    status, took = cache.status.get(repo.id) or {}, dry["result"]
    names = {t["pane"]: t["name"] for t in cache.list_terminals(fresh=True)}
    a = _life(repo, name, None)
    return {"ok": True, "error": None, "result": {
        "helpers": [n for n in took["closed"] if n != name], "closes": name in took["closed"],
        "why": why, "force": bool(why), "still": _refusals(dry),
        "unread": {n: u for n in took["closed"] if (u := status.get(n, {}).get("unread"))},
        "spaces": took["spaces"], "kept": took["spaces_refused"], "branch": a["branch"],
        "terminals": [names.get(p, p) for p in took["terminals"]],
        "panes": took["terminals"],
        "codex": codex.is_codex_agent(name, repo.checkout)}}


CLOSE_KEYS = ("helpers", "force", "spaces", "panes")


def _matters(found: Any) -> Any:
    """A terminal's folder and an agent's state change by themselves, so they do not count."""
    return [{k: x.get(k) for k in ("pane", "running", "agent", "worktree", "branch")}
            if isinstance(x, dict) else x for x in found] if isinstance(found, list) else found


def changed(now: dict, shown: Any, keys: tuple[str, ...]) -> Optional[dict]:
    """The refusal to close what the person was not shown, or None when it is the same."""
    if not now["ok"]:
        return now
    if isinstance(shown, dict) and all(
            _matters(now["result"][k]) == _matters(shown.get(k)) for k in keys):
        return None
    return {"ok": False, "changed": now["result"],
            "error": "Something changed since you opened this. Read it again, then confirm."}


def close_agent(repo: Repo, name: str, force: bool) -> dict:
    names = ["--force", name] if force else [*_open_under(repo, name), name]
    r = run_sb(repo, ["cleanup", "--json", *names], timeout=CLOSE_TIMEOUT)
    if r["ok"] and (why := _refusals(r)):
        return {"ok": False, "result": r["result"], "error": "\n".join(why)}
    return r


def near_repos(cache: Cache) -> list[str]:
    """Git repos in the folders the known ones are in, that the page does not have yet."""
    known = {r.checkout for r in cache.discovery.repos.values()}
    out = set()
    for folder in {c.parent for c in known}:
        try:
            out |= {p for p in folder.iterdir() if not p.name.startswith(".")
                    and (p / ".git").is_dir() and p.resolve() not in known}
        except OSError:
            continue
    return sorted(map(str, out))


def open_repo(cache: Cache, typed: str) -> dict:
    """Add a git repo to the page by running `sb status` in it, which makes its store."""
    path = Path(typed.strip()).expanduser()
    if not path.is_absolute() or not path.is_dir():
        return {"ok": False, "error": f"There is no folder {typed.strip()}. "
                                      "Type the whole path, such as ~/Code/another."}
    git_dir = (_git(str(path), "rev-parse", "--path-format=absolute", "--git-common-dir")
               or "").strip()
    if not git_dir:
        return {"ok": False, "error": f"{path} is not a git repo."}
    if (_git(git_dir, "rev-parse", "--is-bare-repository") or "").strip() == "true":
        return {"ok": False, "error": f"{path} is a bare git repo, with no files to work on."}
    main = store.main_checkout(path)
    r = run_sb(Repo("", Path(git_dir), Path(main)), ["status", "--json"])
    if not r["ok"]:
        return {"ok": False, "error": r["error"]}
    with cache.discovery.lock:
        cache.discovery.git_dirs.add(Path(git_dir))
    found = next((x for x in cache.discovery.refresh().values()
                  if x.git_dir == Path(git_dir)), None)
    if found is None:
        return {"ok": False, "error": f"sb does not work in {main}."}
    return {"ok": True, "error": None, "repo": found.id}


def file_feedback(kind: str, text: str) -> dict:
    """Open an issue about the page itself on switchboard's own GitHub repo. -> {ok, url, error}."""
    title, _, rest = text.strip().partition("\n")
    if len(title) > FEEDBACK_TITLE:
        title, rest = title[:FEEDBACK_TITLE - 3].rstrip() + "...", text.strip()
    body = f"{rest.strip()}\n\nFiled from `sb web` at {_commit()}.".strip()
    try:
        p = subprocess.run(
            ["gh", "issue", "create", f"--title={title}", "--body-file=-",
             f"--label={FEEDBACK_LABEL}", f"--label={kind}"],
            cwd=str(CHECKOUT), env=_own_env(), input=body, capture_output=True, text=True,
            timeout=SB_TIMEOUT)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "GitHub did not answer in time. Check the issues before "
                                      "you send it again."}
    except OSError as e:
        return {"ok": False, "error": f"gh could not be started: {e}"}
    if p.returncode != 0:
        return {"ok": False, "error": p.stderr.strip() or f"gh exited {p.returncode}"}
    return {"ok": True, "url": p.stdout.strip()}


def _token_ok(given: Optional[str], token: str) -> bool:
    return bool(given) and hmac.compare_digest(given, token)


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port: int, token: str, cache: Cache):
        self.token = token
        self.cache = cache
        super().__init__((HOST, port), Handler)
        bound = self.server_address[1]
        self.hosts = {f"127.0.0.1:{bound}", f"localhost:{bound}"}


class Handler(BaseHTTPRequestHandler):
    server: Server

    def log_message(self, fmt, *args):
        pass

    def _send(self, code: int, body: bytes, ctype: str, extra: Optional[dict] = None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        extra = {"X-Frame-Options": "DENY", **(extra or {})}
        for k, v in extra.items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, code: int, obj: Any):
        self._send(code, json.dumps(obj).encode(), "application/json")

    def _cookie(self) -> Optional[str]:
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == COOKIE:
                return v
        return None

    def _guard(self) -> bool:
        host = self.headers.get("Host")
        if host not in self.server.hosts:
            self._send(421, b"wrong host", "text/plain")
            return False
        url = urllib.parse.urlsplit(self.path)
        given = urllib.parse.parse_qs(url.query).get("token", [None])[0]
        if self.command == "GET" and url.path == "/" and given is not None:
            if not _token_ok(given, self.server.token):
                self._send(403, b"wrong token", "text/plain")
                return False
            self._send(200, b'<!doctype html><meta http-equiv="refresh" content="0;url=/">',
                       "text/html", {"Set-Cookie": f"{COOKIE}={self.server.token}; "
                                                   "HttpOnly; SameSite=Strict; Path=/"})
            return False
        origin = self.headers.get("Origin")
        if origin is not None and origin != f"http://{host}":
            self._send(403, b"cross-origin", "text/plain")
            return False
        if self.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none"):
            self._send(403, b"cross-site: open the URL that `sb web` printed", "text/plain")
            return False
        if not _token_ok(self._cookie(), self.server.token):
            self._send(403, b"Open the URL that `sb web` printed (it carries the token).",
                       "text/plain")
            return False
        return True

    def _repo(self, rid: str) -> Optional[Repo]:
        repo = self.server.cache.discovery.repos.get(rid)
        if repo is None:
            self._json(404, {"error": f"no repo {rid}"})
        return repo

    def _name(self, name: str) -> Optional[str]:
        if validate.AGENT_NAME.match(name):
            return name
        self._json(400, {"error": "not an agent name"})
        return None

    def do_GET(self):
        if not self._guard():
            return
        url = urllib.parse.urlsplit(self.path)
        q = urllib.parse.parse_qs(url.query)
        parts = [urllib.parse.unquote(p) for p in url.path.strip("/").split("/")]
        if url.path == "/api/state":
            return self._json(200, state(self.server.cache, q.get("agents", [None])[0]))
        if len(parts) == 3 and parts[:2] == ["api", "icon"]:
            if repo := self._repo(parts[2]):
                self._send(200, *_icon(repo), {"Content-Security-Policy": "sandbox; default-src 'none'"})
            return
        if url.path == "/api/file":
            repo = self._repo(q.get("repo", [""])[0])
            if repo:
                agent = q.get("agent", [""])[0]
                self._json(*read_file(repo, q.get("path", [""])[0],
                                      agent if validate.AGENT_NAME.match(agent) else None))
            return
        if url.path.startswith("/api/raw/"):
            rid, _, rest = url.path[len("/api/raw/"):].partition("/")
            if self._repo(urllib.parse.unquote(rid)):
                self._raw("/" + urllib.parse.unquote(rest))
            return
        if url.path == "/api/github":
            repo, n = self._repo(q.get("repo", [""])[0]), q.get("number", [""])[0]
            if repo:
                self._json(200, github_number(repo, int(n)) if n.isdigit()
                           else github_recent(repo, self.server.cache))
            return
        def number(key: str) -> Optional[int]:
            n = q.get(key, [""])[0]
            return int(n) if n.isdigit() else None

        if len(parts) in (4, 5) and parts[:2] == ["api", "agent"] \
                and parts[4:] in ([], ["conversation"], ["side"], ["side-talk"]):
            repo, name = self._repo(parts[2]), self._name(parts[3])
            if repo and name and parts[4:] == ["side"]:
                self._json(*side_chat(repo, name, number("at"), "state"))
            elif repo and name and parts[4:] == ["side-talk"]:
                self._json(*side_chat(repo, name, number("at"), "read", number("since")))
            elif repo and name and parts[4:]:
                self._json(*conversation_page(repo, name, number("at"), number("before"),
                                              number("since"), number("around"),
                                              q.get("session", [None])[0]))
            elif repo and name:
                self._json(*agent_page(repo, self.server.cache, name, number("at")))
            return
        if len(parts) == 4 and parts[:2] == ["api", "later"]:
            if repo := self._repo(parts[2]):
                self._json(*saved_conversation(repo, parts[3], number("before"), number("since")))
            return
        if url.path == "/api/terminals":
            try:
                cache = self.server.cache
                return self._json(200, {"terminals": cache.last_lines() if "last" in q
                                        else cache.list_terminals()})
            except HerdrError as e:
                return self._json(503, {"error": e.message})
        if url.path == "/api/computer":
            return self._json(200, self.server.cache.computer.get("details" in q, "agents" in q))
        if url.path == "/api/work":
            cache = self.server.cache
            return self._json(200, cache.work.get(list(cache.discovery.repos.values()),
                                                  cache.status, cache.synced))
        if url.path == "/api/keepalive":
            return self._json(200, {"enabled": keepalive.enabled()})
        if url.path == "/api/limits":
            return self._json(200, self.server.cache.limits.get("fresh" in q))
        if url.path == "/api/find":
            return self._json(200, find_page(self.server.cache))
        if url.path == "/api/picture":
            path = pictures.find(q.get("name", [""])[0])
            if path is None:
                return self._json(404, {"error": "that picture is gone"})
            return self._send(200, path.read_bytes(), mimetypes.guess_type(path.name)[0])
        if url.path == "/api/search":
            words = q.get("q", [""])[0].strip()
            if len(words) < SEARCH_FROM:
                return self._json(400, {"error": f"type at least {SEARCH_FROM} characters"})
            return self._json(200, search_page(self.server.cache, words, q.get("repo", [""])[0]))
        if url.path == "/api/repos":
            return self._json(200, {"near": near_repos(self.server.cache)})
        if len(parts) == 5 and parts[:2] == ["api", "screen"]:
            return self._screen(parts[2], parts[3], parts[4], number, "take" in q, "watch" in q)
        if len(parts) == 4 and parts[:2] == ["api", "task"]:
            repo, n = self._repo(parts[2]), q.get("entries", [""])[0]
            if repo:
                self._json(*task_page(repo, self.server.cache, parts[3], min(
                    int(n), MAX_ENTRIES) if n.isdigit() and int(n) else ENTRIES_SHOWN))
            return
        if len(parts) in (4, 5) and parts[:2] == ["api", "files"]:
            if repo := self._repo(parts[2]):
                self._files(repo, parts[3], parts[4] if len(parts) == 5 else "", q)
            return
        if len(parts) in (3, 4) and parts[:2] == ["api", "pr"]:
            repo, found = self._repo(parts[2]), tasks.github_url(q.get("url", [""])[0])
            if repo and not (found and found[1] == "pull"):
                self._json(404, {"error": "that is not a pull request's address"})
            elif repo:
                read = pull_github if parts[3:] == ["github"] else pull_page
                self._json(200, read(repo, self.server.cache, found[0]))
            return
        if url.path.startswith("/api/"):
            return self._json(404, {"error": "no such call"})
        self._static(url.path)

    do_HEAD = do_GET

    def _pane(self, kind: str, rid: str, key: str) -> Optional[str]:
        """The pane behind an agent's name or a terminal's id, or None when it has none."""
        h = self.server.cache.herdr
        if kind == "terminal":
            return next((p["pane_id"] for p in h.pane_list() if p["terminal_id"] == key), None)
        repo = self.server.cache.discovery.repos.get(rid)
        a = _life(repo, key, None) if repo else None
        return terminals.agent_pane(h, a) if a and not a["deleted"] else None

    def _screen(self, kind: str, rid: str, key: str, number, take: bool, watch: bool):
        """Turn this request into a WebSocket that carries one terminal, or only shows it."""
        if self.headers.get("Origin") is None:
            return self._send(403, b"Origin required", "text/plain")
        asked = self.headers.get("Sec-WebSocket-Key")
        if (self.headers.get("Upgrade") or "").lower() != "websocket" or not asked:
            return self._json(400, {"error": "this address is for a terminal connection"})
        h = self.server.cache.herdr
        self.close_connection = True
        self.wfile.write((
            "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {websocket.accept(asked)}\r\n\r\n").encode())
        ws = websocket.Socket(self.rfile, self.wfile)
        try:
            pane = self._pane(kind, rid, key)
        except HerdrError as e:
            return ws.say({"type": "closed", "reason": e.message, "gone": True})
        if pane is None:
            return ws.say({"type": "closed", "reason": "It is not open in herdr.", "gone": True})
        if watch:
            cols, rows = size = h.pane_size(pane) or (MIN_COLS, 24)
            return websocket.watch(ws, h.watch_terminal(pane, cols=cols, rows=rows), size,
                                   lambda: h.pane_size(pane))
        websocket.carry(ws, h.control_terminal(
            pane, cols=min(max(number("cols") or MIN_COLS, MIN_COLS), MAX_COLS),
            rows=min(max(number("rows") or 24, 2), MAX_ROWS), takeover=take),
            lambda: agentpage.wraps_paste(h, pane, kind == "agent"))

    def _terminal(self, key: str, verb: str, body: dict) -> dict:
        """The buttons of one terminal."""
        h, cache = self.server.cache.herdr, self.server.cache
        try:
            t = next((t for t in cache.list_terminals(fresh=True) if t["id"] == key), None)
            if t is None:
                return {"ok": verb == "close", "error": "That terminal is already closed."}
            if verb == "copy":
                return {"ok": True, "text": h.read_pane(t["pane"], lines=EVERY_LINE,
                                                        source="recent-unwrapped")}
            if verb == "interrupt":
                if t["running"] or t["agent"]:
                    h.pane_keys(t["pane"], "ctrl+c")
                return {"ok": True, "stopped": bool(t["running"] or t["agent"])}
            if verb == "rename" and isinstance(body.get("name"), str) and body["name"].strip():
                h.rename_pane(t["pane"], validate.line(body["name"], "the name", max_len=80))
            elif verb == "close":
                running = t["agent"] or terminals.in_front(h, t["pane"])
                if running and body.get("running") != running:
                    return {"ok": False, "running": running, "error": None}
                h.close_pane(t["pane"])
                cache.closed(key)
                return {"ok": True}
            else:
                return {"ok": False, "error": "no such call"}
            cache.list_terminals(fresh=True)
        except HerdrError as e:
            if e.code == "confirmation_required":
                return {"ok": False, "error": "herdr keeps this one open. It is the last terminal "
                        "of the main checkout, and the repo's worktrees are grouped under it."}
            return {"ok": False, "error": e.message}
        except validate.Invalid as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True}

    def _new_terminal(self, repo: Repo, folder: Any) -> dict:
        """A shell in one of this repo's worktrees, or in the main checkout if that is gone."""
        h, cache = self.server.cache.herdr, self.server.cache
        where = Path(folder).resolve() if isinstance(folder, str) and folder else repo.checkout
        there = where in tasks._checked_out(repo.checkout) and where.is_dir()
        try:
            pane = terminals.open_in(h, where if there else repo.checkout, repo.checkout)
            cache.list_terminals(fresh=True)
        except HerdrError as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "id": pane["terminal_id"], "moved": not there}

    def _agent(self, repo: Repo, name: str, verb: str, body: dict) -> Optional[dict]:
        """The buttons of one agent, or None when there is no such button."""
        cache = self.server.cache
        if verb == "preview":
            return close_agent_preview(repo, cache, name)
        if verb == "close":
            return changed(close_agent_preview(repo, cache, name), body.get("shown"), CLOSE_KEYS) \
                or close_agent(repo, name, body.get("shown")["force"])
        if verb == "restore":
            return run_sb(repo, ["restore", "--json", name], timeout=CLOSE_TIMEOUT)
        if verb == "dismiss":
            return run_sb(repo, ["dismiss", "--json", name])
        if verb == "mode" and body.get("mode") in store.MODES:
            return run_sb(repo, ["mode", "--json", name, body["mode"]])
        if verb == "refresh" and body.get("do") in ("start", "send", "fresh", "again", "check",
                                                    "resend", "cancel"):
            return run_sb(repo, ["refresh", "--json", f"--picks={json.dumps(body.get('picks') or {})}",
                                 body["do"], name])
        if verb not in ("stop", "focus"):
            return None
        try:
            pane = self._pane("agent", repo.id, name)
            if pane is None:
                return {"ok": False, "error": f"{name} has no open terminal."}
            if verb == "stop":
                now = (cache.status.get(repo.id) or {}).get(name) or {}
                return {"ok": True, "stopped": agentpage.stop(
                    cache.herdr, pane, stuck=now.get("derived_state") == "stalled")}
            cache.herdr.focus(pane)
        except HerdrError as e:
            return {"ok": False, "error": e.message}
        return {"ok": True}

    def _files(self, repo: Repo, key: str, what: str, q: dict):
        """The Files tab: a task's branches, the diff of a run of commits, or one file of it."""
        arg = {k: v[0] for k, v in q.items()}
        db = store.connect(path=repo.db_path, readonly=True)
        try:
            tid = tasks.resolve(db, key)["id"] if tasks.ready(db) else None
            if tid is None:
                raise KeyError(key)
            if what == "":
                return self._json(200, files.listing(db, repo.checkout, tid))
            run = (arg.get("branch", ""), arg.get("first", ""), arg.get("last", ""))
            if what == "diff":
                return self._json(200, files.diff(db, repo.checkout, tid, *run))
            if what == "blob":
                path = arg.get("path", "")
                data = files.blob(db, repo.checkout, tid, *run, arg.get("side", ""), path)
                return self._send(200, data, mimetypes.guess_type(path)[0] or "text/plain", {
                    "Content-Security-Policy": "sandbox; default-src 'none'; style-src 'unsafe-inline'"})
            self._json(404, {"error": "no such call"})
        except KeyError:
            self._json(404, {"error": f"there is no task {key} in {repo.checkout.name}"})
        except files.Refused as e:
            self._json(e.code, {"error": str(e)})
        except subprocess.TimeoutExpired:
            self._json(504, {"error": "git took too long"})
        finally:
            db.close()

    def _raw(self, path: str):
        """A file's own bytes, for a picture or an HTML page drawn in a frame without scripts."""
        try:
            code, real = _readable(Path(path))
        except (ValueError, RuntimeError, OSError) as e:
            code, real = 400, str(e)
        if code != 200:
            return self._json(code, {"error": real})
        if real.stat().st_size > RAW_MAX:
            return self._json(413, {"error": "too big to show"})
        ctype = mimetypes.guess_type(real.name)[0] or "application/octet-stream"
        self._send(200, real.read_bytes(), ctype, {
            "X-Frame-Options": "SAMEORIGIN",
            "Content-Security-Policy": "sandbox allow-same-origin; default-src 'self' data:; "
            "style-src 'self' 'unsafe-inline' data:; script-src 'none'; form-action 'none'; "
            "frame-ancestors 'self'"})

    def _static(self, path: str):
        rel = path.lstrip("/") or "index.html"
        f = (DIST / rel).resolve()
        if not f.is_relative_to(DIST.resolve()) or not f.is_file():
            f = DIST / "index.html"
        if not f.is_file():
            return self._send(500, b"web_dist is missing: build web/ first", "text/plain")
        ctype = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
        self._send(200, f.read_bytes(), ctype, {
            "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; connect-src 'self' "
            + " ".join(f"ws://{h}" for h in sorted(self.server.hosts)) + "; form-action 'none'; base-uri 'none'; frame-ancestors 'none'"})

    @staticmethod
    def _task_argv(key: str, verb: str, body: dict) -> Optional[list[str]]:
        """The `sb task` command behind a button, or None when the call makes no sense.

        `key` is a task id, or `pr` for a pull request that has no task.
        """
        def arg(name: str) -> Optional[str]:
            v = body.get(name)
            return v if isinstance(v, str) and v.strip() else None

        base = ["task", verb, "--json"]
        if key == "pr":
            url, to = arg("url"), arg("task")
            if verb == "ignore" and url:
                return [*base, "--", url]
            if verb == "link" and url and to:
                return [*base, f"--task={to}", "--", url]
            base, head = ["task", "approve", "--json"], arg("head")
            agent = [f"--to={to}"] if (to := arg("to")) else []
            if verb == "approve" and url and head:
                answers = [f"--answers={n}" for n in body.get("answers") or []
                           if isinstance(n, int)]
                close = ["--close-task"] if body.get("close") is True else []
                return [*base, f"--head={head}", *agent, *answers, *close, "--", url]
            if verb == "take-back" and url and head:
                return [*base, f"--head={head}", "--take-back", "--", url]
            if verb == "changes" and url and (text := arg("text")):
                return [*base, f"--ask-changes={text}", *agent, "--", url]
            return None
        if not tasks.ID.match(key):
            return None
        if verb == "rename" and (title := arg("title")):
            return [*base, f"--task={key}", "--", title]
        if verb == "move" and (to := arg("to")):
            return [*base, f"--to={to}", key]
        if verb == "preview":
            return ["task", "close", "--json", key]
        return [*base, "--yes", key] if verb == "close" else None

    @staticmethod
    def _new_argv(rid: str, verb: str, body: dict) -> Optional[list[str]]:
        """The `sb new` command behind a button of the New task box, or None."""
        base, job, task = ["new", f"--request={rid}"], body.get("job"), body.get("task")
        task = task if isinstance(task, str) and tasks.ID.match(task) else None
        text = body.get("text")
        if verb == "start" and isinstance(text, str):
            late = f"--before={time.time() + NOT_STARTED - 1:.0f}"
            return [*base, late, *([f"--hint={task}"] if task else []), "--", text]
        if verb == "undo" and isinstance(job, int):
            return [*base, f"--undo={job + 1}"]
        if verb == "to" and task:
            return [*base, f"--to={task}"]
        return {"go-on": [*base, "--go-on"], "worker": [*base, "--worker"]}.get(verb)

    def do_POST(self):
        if not self._guard():
            return
        if self.headers.get("Origin") is None:
            return self._send(403, b"Origin required", "text/plain")
        if (self.headers.get("Content-Type") or "").split(";")[0].strip() != "application/json":
            return self._json(415, {"error": "JSON only"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        picture = urllib.parse.urlsplit(self.path).path == "/api/picture/-/-/save"
        if not 0 <= n <= (pictures.MAX_BODY if picture else MAX_BODY):
            return self._json(413, {"error": "bad or oversized body"})
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return self._json(400, {"error": "expected a JSON object"})
        if picture:
            return self._json(200, pictures.save(body.get("data")))
        if isinstance(body.get("text"), str) and not self.path.startswith("/api/feedback/"):
            body["text"] = pictures.with_paths(body["text"])
        parts = [urllib.parse.unquote(p) for p in
                 urllib.parse.urlsplit(self.path).path.strip("/").split("/")]
        if len(parts) != 5 or parts[0] != "api":
            return self._json(404, {"error": "no such call"})
        _, kind, rid, key, verb = parts
        cache = self.server.cache
        if parts == ["api", "computer", "local", "process", "stop"]:
            programs = body.get("programs")
            if type(programs) is not list or not programs or not all(
                    type(p) is list and len(p) == 2 and type(p[0]) is int and 1 < p[0] < 2**31
                    and type(p[1]) is int and p[1] > 0 for p in programs):
                return self._json(400, {"error": "Invalid process identity"})
            repos = list(cache.discovery.repos.values())
            return self._json(200, cache.computer.machine.stop(repos, programs))
        if parts == ["api", "computer", "local", "keepalive", "set"]:
            if type(body.get("enabled")) is not bool:
                return self._json(400, {"error": "enabled must be true or false"})
            keepalive.switch(body["enabled"])
            return self._json(200, {"ok": True})
        if kind == "herdr" and verb == "start":
            try:
                cache.herdr.start_server(child_env())
            except (HerdrError, OSError) as e:
                return self._json(200, {"ok": False, "error": getattr(e, "message", str(e))})
            return self._json(200, {"ok": True})
        if kind == "herdr" and verb == "bring-back":
            cache.bring_back()
            return self._json(200, {"ok": True})
        if kind == "repo" and verb == "open" and isinstance(body.get("folder"), str):
            return self._json(200, open_repo(cache, body["folder"]))
        if kind == "feedback" and key in ("bug", "suggestion") and verb == "send":
            text = body.get("text")
            if not isinstance(text, str) or not text.strip():
                return self._json(400, {"error": "the text is empty"})
            return self._json(200, file_feedback(key, text))
        if kind == "terminal" and verb != "open":
            return self._json(200, self._terminal(key, verb, body))
        repo = self._repo(rid)
        if repo is None:
            return
        text = body.get("text") if isinstance(body.get("text"), str) else None
        if kind == "q" and key.isdigit() and verb in ("answer", "resolve", "escalate"):
            if verb == "answer":
                if not text or not text.strip():
                    return self._json(400, {"error": "the answer is empty"})
                return self._json(200, run_sb(repo, ["answer", "--json", key, "--", text]))
            return self._json(200, run_sb(repo, [verb, "--json", key]))
        if kind == "later":
            return self._json(*change_later(repo, key, verb, body))
        if kind == "new" and newtask.ID.match(key) and (argv := self._new_argv(key, verb, body)):
            try:
                if verb == "start" and body["text"].strip():
                    validate.text(body["text"], "the text")
                newtask.launch(repo.checkout, argv)
            except validate.Invalid as e:
                return self._json(200, {"ok": False, "error": str(e)})
            except (OSError, subprocess.SubprocessError) as e:
                return self._json(200, {"ok": False, "error": f"sb could not be started: {e}"})
            return self._json(200, {"ok": True})
        if kind == "task" and (argv := self._task_argv(key, verb, body)):
            if verb == "close" and (no := changed(
                    run_sb(repo, self._task_argv(key, "preview", {})), body.get("shown"),
                    ("closing", "terminals", "removed"))):
                return self._json(200, no)
            return self._json(200, run_sb(
                repo, argv, timeout=CLOSE_TIMEOUT if verb == "close" else SB_TIMEOUT))
        if kind == "terminal" and verb == "open":
            return self._json(200, self._new_terminal(repo, body.get("folder")))
        name = self._name(key)
        if name is None:
            return
        if kind == "agent" and verb == "tell":
            if not text or not text.strip():
                return self._json(400, {"error": "the message is empty"})
            return self._json(200, run_sb(repo, ["tell", "--json", name, "--", text]))
        if kind == "agent" and verb in ("side-send", "side-close"):
            if verb == "side-send" and not (text and text.strip()):
                return self._json(400, {"error": "the message is empty"})
            at = body.get("at") if type(body.get("at")) is int else None
            return self._json(*side_chat(repo, name, at, verb.removeprefix("side-"), text))
        if kind == "agent" and (done := self._agent(repo, name, verb, body)) is not None:
            return self._json(200, done)
        self._json(404, {"error": "no such call"})


def _commit() -> str:
    out = _git(str(CHECKOUT), "rev-parse", "--short", "HEAD")
    return out.strip() if out else "unknown"


def _watch_source(start: Optional[str]) -> None:
    """Re-exec when this checkout's code changes, keeping the token so open tabs keep working."""
    while True:
        time.sleep(SOURCE_EVERY)
        now = collector.source_signature()
        if now and start and now != start:
            print("sb web: code changed on disk, restarting", flush=True)
            os.environ[RESTARTED_ENV] = "1"
            websocket.stop_watching()
            os.execv(sys.executable, sys.orig_argv)


def run(port: int, extra_repos: list[str]) -> int:
    """Serve the page until interrupted. -> exit code."""
    extra = []
    for r in extra_repos:
        try:
            extra.append(store.repo_root(Path(r).expanduser().resolve()))
        except RuntimeError as e:
            print(f"sb web: --repo {r}: {e}", file=sys.stderr)
            return 2
    token = os.environ.get(TOKEN_ENV) or secrets.token_urlsafe(24)
    os.environ[TOKEN_ENV] = token
    cache = Cache(Discovery(extra))
    try:
        server = Server(port, token, cache)
    except OSError as e:
        print(f"sb web: cannot listen on {HOST}:{port}: {e}", file=sys.stderr)
        return 1
    if cache.inside_herdr:
        print("sb web: this is a herdr pane, so the page stops when herdr does. "
              "Run it in another terminal app.", file=sys.stderr, flush=True)
    if RESTARTED_ENV not in os.environ and cache.herdr.started_at() is None:
        print("sb web: herdr was not running, starting it", flush=True)
        try:
            cache.herdr.start_server(child_env())
        except (HerdrError, OSError) as e:
            print(f"sb web: {getattr(e, 'message', e)}", file=sys.stderr, flush=True)
    cache.tick()
    threading.Thread(target=cache.computer.loop, daemon=True).start()
    threading.Thread(target=cache.loop, daemon=True).start()
    threading.Thread(target=_watch_source, args=(collector.source_signature(),),
                     daemon=True).start()
    repos = ", ".join(sorted(cache.discovery.repos)) or "none yet"
    print(f"sb web: running {CHECKOUT} at {_commit()}", flush=True)
    print(f"sb web: repos: {repos}", flush=True)
    print(f"sb web: open http://{HOST}:{port}/?token={token}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        websocket.stop_watching()
        server.server_close()
    return 0

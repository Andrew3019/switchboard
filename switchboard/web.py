"""`sb web`: the human's local browser page for questions and activity across every repo.

One foreground process, started by hand. It reads each repo's store read-only and never
writes to one: every write runs this checkout's `bin/sb` as a child, in the repo's main
checkout, with the agent environment removed so the caller is the human. Agent states come
from `sb status --json` run in each repo, so no repo's plugin code is loaded in here, and
pull requests from `sb task sync`, which is also what saves the links between them and tasks.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import mimetypes
import os
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional

from . import codex, collector, config, output, stages, store, tasks, usage, validate

HOST = "127.0.0.1"
COOKIE = "sbweb"
TOKEN_ENV = "SB_WEB_TOKEN"
STATUS_EVERY = 5
SYNC_EVERY = 30
SOURCE_EVERY = 5
SB_TIMEOUT = 60
CLOSE_TIMEOUT = 600
SYNC_TIMEOUT = 180
TRANSCRIPT_LINES = 200
MAX_BODY = 200_000
ENTRIES_SHOWN = 3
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
    env.pop(TOKEN_ENV, None)
    if poll:
        env["SB_BOARD_POLL"] = "1"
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


class Discovery:
    """Repos from the `sb` usage log, read incrementally, plus any named with `--repo`."""

    def __init__(self, extra: list[Path]):
        self.offsets: dict[Path, int] = {}
        self.git_dirs: set[Path] = set(extra)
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
                if c is not None:
                    found[g] = c
            known = {r.git_dir: r for r in self.repos.values()}
            out: dict[str, Repo] = {}
            for g in sorted(found, key=lambda g: (g not in known, str(found[g]))):
                if g in known:
                    out[known[g].id] = known[g]
                    continue
                rid = validate.slug_name(found[g].name) or "repo"
                if rid in out or rid in self.repos or \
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
        self.pool = ThreadPoolExecutor(max_workers=8)
        self.sync_pool = ThreadPoolExecutor(max_workers=8)

    def tick(self) -> None:
        repos = list(self.discovery.refresh().values())
        list(self.pool.map(self._status, repos))
        now = time.time()
        for repo in repos:
            last = self.syncing.get(repo.id)
            if now - self.sync_at.get(repo.id, 0) >= SYNC_EVERY and (not last or last.done()):
                self.sync_at[repo.id] = now
                self.syncing[repo.id] = self.sync_pool.submit(self._sync, repo)

    def _status(self, repo: Repo) -> None:
        r = run_sb(repo, ["status", "--json", "--all"], poll=True)
        if r["ok"] and isinstance(r["result"], dict):
            self.status[repo.id] = {a["name"]: a for a in r["result"].get("agents", [])}
            self.status_error.pop(repo.id, None)
        else:
            self.status_error[repo.id] = r["error"] or "sb status gave no JSON"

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


def _read_repo(repo: Repo, cache: Cache) -> dict:
    """Everything the page shows for one repo, from its store and the caches."""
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
        found = tasks.view(db, status or {}, synced.get("prs", ()))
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
    known = {t["id"]: t for t in found}
    for q in questions:
        top = top_of.get(q["asker"])
        task = known.get(q["task_id"])
        q["task_title"] = task and task["title"]
        q["tree"] = ([n for n in trees[top] if n["visible"]] if top else []) \
            or [node(q["asker"], 0)]

    shown = []
    for t in found:
        rows = {m["name"]: m for m in t["agents"] if not m["deleted"]}
        nodes, running = [], {n for n in rows if not rows[n]["closed"]}
        for name in rows:
            if rows[name]["parent"] not in rows:
                inside = [n for n in walk(name, 0) if n["name"] in rows]
                nodes += [{**n, "closed": rows[n["name"]]["closed"]} for n in inside]
        nodes += [{"name": m["name"], "parent": m["parent"], "depth": 0, "role": m["role"],
                   "state": "closed", "derived": None, "display": None, "gone": False,
                   "finished": True, "last_activity": None, "created_at": m["created_at"],
                   "branch": m["branch"], "about": m["about"], "question": None,
                   "done": None, "closed": True}
                  for m in t["agents"] if m["deleted"]]
        own = [x for x in t["timeline"] if not x["helper"]]
        waiting = {q["id"] for q in t["questions"]}
        newest = [x for x in own if x.get("question") not in waiting][:ENTRIES_SHOWN]
        shown.append({**{k: v for k, v in t.items() if k != "agents"},
                      "timeline": newest, "entries": len(own),
                      "helper_reports": len(t["timeline"]) - len(own),
                      "nodes": nodes,
                      "roots": [n for n in rows if n in running
                                and rows[n]["parent"] not in running]})

    stuck = []
    for name, a in agents.items():
        s = a["status"]
        if not s or not a["visible"] or a["role"] == "dispatcher":
            continue
        if s.get("gone") or s.get("derived_state") == "stalled":
            stuck.append({"name": name, "gone": bool(s.get("gone")),
                          "idle": s.get("idle"), "unread": s.get("unread", 0),
                          "last_activity": s.get("last_activity")})

    return {
        "id": repo.id, "name": repo.checkout.name, "checkout": str(repo.checkout),
        "status_error": cache.status_error.get(repo.id),
        "pr_error": cache.pr_error.get(repo.id),
        "comment_errors": synced.get("comments", []),
        "tasks": shown,
        "no_task": [p for p in synced.get("no_task", []) if p["url"] not in settled],
        "questions": [q for q in questions if q["target"] == HUMAN],
        "between": [q for q in questions if q["target"] != HUMAN
                    and agents.get(q["target"], {}).get("ended_at") is None],
        "stuck": stuck,
        "prs": synced.get("prs", []),
    }


def state(cache: Cache) -> dict:
    repos = []
    for repo in cache.discovery.refresh().values():
        try:
            repos.append(_read_repo(repo, cache))
        except (sqlite3.Error, OSError) as e:
            repos.append({"id": repo.id, "name": repo.checkout.name,
                          "checkout": str(repo.checkout), "error": str(e), "tasks": [],
                          "no_task": [], "questions": [], "between": [], "stuck": [], "prs": []})
    return {"now": int(time.time()), "repos": repos}


def timeline(repo: Repo, key: str) -> tuple[int, dict]:
    """Every entry of one task, for "Show all"."""
    db = store.connect(path=repo.db_path, readonly=True)
    try:
        if not stages.ready(db):
            return 404, {"error": "this repo's store has no timeline yet"}
        return 200, {"entries": stages.History(db).timeline(tasks.resolve(db, key)["id"])}
    except KeyError as e:
        return 404, {"error": str(e)}
    finally:
        db.close()


def _md_roots(repo: Repo) -> list[Path]:
    roots = [repo.checkout]
    listing = _git(str(repo.checkout), "worktree", "list", "--porcelain") or ""
    roots += [Path(line[9:]).resolve() for line in listing.splitlines()
              if line.startswith("worktree ")]
    return roots


def _linked(repo: Repo, path: str) -> Optional[str]:
    """What this exact path was linked to: `task`, `question`, or None."""
    db = store.connect(path=repo.db_path, readonly=True)
    try:
        if _columns(db, "task_links") and db.execute(
                "SELECT 1 FROM task_links WHERE kind='file' AND target=?", (path,)).fetchone():
            return "task"
        if "parts" not in _columns(db, "questions"):
            return None
        for r in db.execute("SELECT parts FROM questions WHERE parts LIKE ?",
                            (f"%{json.dumps(path)[1:-1]}%",)):
            for link in (_json(r["parts"]) or {}).get("links") or []:
                if link.get("target") == path:
                    return "question"
    finally:
        db.close()
    return None


def read_markdown(repo: Repo, path: str) -> tuple[int, dict]:
    p = Path(path)
    if not p.is_absolute() or p.suffix.lower() != ".md" or ".git" in p.parts:
        return 403, {"error": "only absolute .md paths outside .git"}
    linked = _linked(repo, path)
    if linked is None:
        return 403, {"error": "that file is not linked to a task or from a question"}
    for parent in [p, *p.parents]:
        if parent.is_symlink():
            return 403, {"error": "a symlink in the path"}
    real = p.resolve()
    if linked == "question" and not any(real.is_relative_to(r) for r in _md_roots(repo)):
        return 403, {"error": "outside this repo's checkouts"}
    if not real.is_file():
        return 404, {"error": "no such file"}
    return 200, {"path": path, "text": real.read_text(errors="replace"),
                 "mtime": int(real.stat().st_mtime)}


def transcript(repo: Repo, name: str) -> tuple[int, dict]:
    db = store.connect(path=repo.db_path, readonly=True)
    try:
        row = store.get_agent(db, name)
    finally:
        db.close()
    if row is None:
        return 404, {"error": f"no agent {name}"}
    path = None
    if row["session_id"]:
        path = codex.rollout_path(name, str(row["session_id"]), repo.checkout)
    if path is None:
        d = store.transcript_dir(row["cwd"])
        if d is not None and row["session_id"]:
            cand = d / f"{row['session_id']}.jsonl"
            path = cand if cand.exists() else None
    if path is None:
        return 404, {"error": "no transcript on disk for this agent"}
    return 200, {"path": str(path), "text": output.read_transcript(path, lines=TRANSCRIPT_LINES)}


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
        self.send_header("X-Frame-Options", "DENY")
        for k, v in (extra or {}).items():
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
            return self._json(200, state(self.server.cache))
        if url.path == "/api/file":
            repo = self._repo(q.get("repo", [""])[0])
            if repo:
                self._json(*read_markdown(repo, q.get("path", [""])[0]))
            return
        if len(parts) == 5 and parts[:2] == ["api", "agent"] and parts[4] == "transcript":
            repo, name = self._repo(parts[2]), self._name(parts[3])
            if repo and name:
                self._json(*transcript(repo, name))
            return
        if len(parts) == 5 and parts[:2] == ["api", "task"] and parts[4] == "timeline":
            repo = self._repo(parts[2])
            if repo:
                self._json(*timeline(repo, parts[3]))
            return
        if url.path.startswith("/api/"):
            return self._json(404, {"error": "no such call"})
        self._static(url.path)

    do_HEAD = do_GET

    def _static(self, path: str):
        rel = path.lstrip("/") or "index.html"
        f = (DIST / rel).resolve()
        if not f.is_relative_to(DIST.resolve()) or not f.is_file():
            f = DIST / "index.html"
        if not f.is_file():
            return self._send(500, b"web_dist is missing: build web/ first", "text/plain")
        ctype = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
        self._send(200, f.read_bytes(), ctype, {
            "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline' "
            "https://fonts.googleapis.com; font-src https://fonts.gstatic.com; "
            "img-src 'self' data:; form-action 'none'; base-uri 'none'; frame-ancestors 'none'"})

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
        if not 0 <= n <= MAX_BODY:
            return self._json(413, {"error": "bad or oversized body"})
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return self._json(400, {"error": "expected a JSON object"})
        parts = [urllib.parse.unquote(p) for p in
                 urllib.parse.urlsplit(self.path).path.strip("/").split("/")]
        if len(parts) != 5 or parts[0] != "api":
            return self._json(404, {"error": "no such call"})
        _, kind, rid, key, verb = parts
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
        if kind == "task" and (argv := self._task_argv(key, verb, body)):
            return self._json(200, run_sb(
                repo, argv, timeout=CLOSE_TIMEOUT if verb == "close" else SB_TIMEOUT))
        name = self._name(key)
        if name is None:
            return
        if kind == "agent" and verb == "tell":
            if not text or not text.strip():
                return self._json(400, {"error": "the message is empty"})
            return self._json(200, run_sb(repo, ["tell", "--json", name, "--", text]))
        if kind == "agent" and verb == "focus":
            try:
                p = subprocess.run(["herdr", "agent", "focus", name], env=child_env(),
                                   capture_output=True, text=True, timeout=15)
            except (OSError, subprocess.TimeoutExpired) as e:
                return self._json(200, {"ok": False, "error": str(e)})
            return self._json(200, {"ok": p.returncode == 0,
                                    "error": (p.stderr or p.stdout).strip() or None
                                    if p.returncode else None})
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
    cache.tick()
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
        server.server_close()
    return 0

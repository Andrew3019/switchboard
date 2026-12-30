"""Tokens, time, context and list price of each agent's work, from its saved conversations.

Only numbers and model names leave this module. Each file is read once, then only what was added.
"""

from __future__ import annotations

import datetime
import http.client
import json
import os
import re
import threading
import time
import urllib.request
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator, NamedTuple, Optional

from . import codex, config, keepalive, store
from .output import _record_time

if TYPE_CHECKING:
    from .web import Repo

PRICES_URL = ("https://raw.githubusercontent.com/BerriAI/litellm/main/"
              "model_prices_and_context_window.json")
PRICES_EVERY = 24 * 3600
RECENT = 5 * 3600
CACHE_LASTS = 3600
UNKNOWN = "unknown model"
CLAUDE_LINES = (b'"usage"', b'"turn_duration"', b'"isCompactSummary"')
CODEX_LINES = tuple(f'"{k}"'.encode() for k in (
    "session_meta", "turn_context", "thread_settings_applied", "token_count", "task_complete",
    "web_search_call"))
CODEX_TIERS = {None: "", "default": "", "auto": "", "fast": "_priority"}
LONG_PROMPT = re.compile(r"input_cost_per_token_above_(\d+)k_tokens")


class Call(NamedTuple):
    """One answer of a model. `input` leaves out what was read from or written to the cache."""
    at: float
    model: str
    input: int = 0
    output: int = 0
    write: int = 0
    write_hour: int = 0
    read: int = 0
    searches: int = 0
    tier: str = ""
    fast: bool = False
    us: bool = False

    @property
    def new(self) -> int:
        return self.input + self.output + self.write + self.write_hour


def list_price(call: Call, price: dict[str, float]) -> Optional[float]:
    """What this call costs in dollars, or None when the price list lacks a part of it."""
    prompt = call.input + call.write + call.write_hour + call.read
    steps = [int(m[1]) for k in price if (m := LONG_PROMPT.fullmatch(k))]
    step = max((s for s in steps if prompt > s * 1000), default=None)
    end = (f"_above_{step}k_tokens" if step else "") + call.tier
    write = "cache_creation_input_token_cost"
    if write not in price:
        write = "input_cost_per_token"
    total = 0.0
    for count, key in ((call.input, "input_cost_per_token"),
                       (call.output, "output_cost_per_token"), (call.write, write),
                       (call.write_hour, "cache_creation_input_token_cost_above_1hr"),
                       (call.read, "cache_read_input_token_cost")):
        if count:
            if key + end not in price:
                return None
            total += count * price[key + end]
    for applies, key in ((call.fast, "fast"), (call.us, "us")):
        if applies:
            if key not in price:
                return None
            total *= price[key]
    if call.searches:
        if "search" not in price:
            return None
        total += call.searches * price["search"]
    return total


def _price_table(said: dict) -> dict[str, dict[str, float]]:
    """The models of LiteLLM's file under their own names, with only the prices kept."""
    table = {}
    for model, x in said.items():
        if "/" in model or not isinstance(x, dict) or "input_cost_per_token" not in x:
            continue
        table[model] = {k: v for k, v in x.items()
                        if "_cost" in k and isinstance(v, (int, float))}
        extra = x.get("provider_specific_entry") or {}
        table[model].update({k: extra[k] for k in ("fast", "us") if k in extra})
        search = x.get("search_context_cost_per_query") or {}
        if "search_context_size_medium" in search:
            table[model]["search"] = search["search_context_size_medium"]
    if not table:
        raise ValueError("no prices in the price list")
    return table


class Prices:
    """The public price list on disk, fetched in the background at most once a day.

    The file's time is the last attempt, also a failed one, so a restart does not ask again.
    """

    def __init__(self, path: Path):
        self.path = path
        self.loaded: Optional[int] = None
        self.table: dict[str, dict[str, float]] = {}

    def refresh(self) -> None:
        """Take up a newer copy, and ask for one when due. Without a usable file, no prices."""
        try:
            self._refresh()
        except (OSError, ValueError):
            return

    def _refresh(self) -> None:
        if not self.path.exists():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text("{}")
            os.utime(self.path, (0, 0))
        stat = self.path.stat()
        if time.time() - stat.st_mtime >= PRICES_EVERY:
            os.utime(self.path)
            threading.Thread(target=self._fetch, daemon=True).start()
        if stat.st_mtime_ns != self.loaded:
            self.loaded = stat.st_mtime_ns
            table = json.loads(self.path.read_text())
            if not isinstance(table, dict) or not all(isinstance(x, dict) for x in table.values()):
                raise ValueError("not a price list")
            self.table = table

    def _fetch(self) -> None:
        try:
            with urllib.request.urlopen(PRICES_URL, timeout=60) as r:
                table = _price_table(json.load(r))
            part = self.path.with_suffix(f".{os.getpid()}")
            part.write_text(json.dumps(table))
            part.replace(self.path)
        except (OSError, ValueError, http.client.HTTPException):
            return


class _Log:
    """The numbers in one conversation file, kept up to date by reading what was added."""

    def __init__(self, path: Path):
        self.path = path
        self.inode = self.offset = 0
        self._clear()

    def _clear(self) -> None:
        self.offset = 0
        self.calls: dict[Any, Call] = {}
        self.turns: list[tuple[float, float]] = []
        self.context: Optional[int] = None
        self.compactions = 0
        self.owner: Optional[str] = None
        self.model, self.tier = UNKNOWN, ""
        self.total: Optional[dict] = None
        self.priced_with: Optional[dict] = None
        self.days: dict[str, dict] = {}

    def update(self) -> None:
        with self.path.open("rb") as f:
            stat = os.fstat(f.fileno())
            if stat.st_ino != self.inode or stat.st_size < self.offset:
                self._clear()
                self.inode = stat.st_ino
            if stat.st_size == self.offset:
                return
            f.seek(self.offset)
            for line in f:
                if not line.endswith(b"\n"):
                    break
                self.offset += len(line)
                if any(k in line for k in self.LINES):
                    try:
                        self._add(json.loads(line))
                    except (ValueError, KeyError, TypeError, AttributeError):
                        continue
        self.priced_with = None

    def by_day(self, prices: dict) -> dict[str, dict]:
        """`{day: {tokens, cost, missing}}` at these prices."""
        if self.priced_with is not prices:
            self.priced_with, self.days = prices, {}
            for c in self.calls.values():
                day = self.days.setdefault(str(datetime.date.fromtimestamp(c.at)),
                                           {"tokens": 0, "cost": None, "missing": set()})
                day["tokens"] += c.new
                cost = list_price(c, prices.get(c.model, {}))
                if cost is not None:
                    day["cost"] = (day["cost"] or 0) + cost
                elif prices:
                    day["missing"].add(c.model)
        return self.days


class _ClaudeLog(_Log):
    LINES = CLAUDE_LINES

    def _add(self, rec: dict) -> None:
        at = _record_time(rec)
        if at is None:
            return
        if rec.get("subtype") == "turn_duration":
            self.turns.append((at, rec["durationMs"] / 1000))
            return
        if rec.get("isCompactSummary"):
            self.compactions += 1
            return
        m = rec.get("message") or {}
        u = m.get("usage")
        model = m.get("model") or UNKNOWN
        if not u or model == "<synthetic>":
            return
        wrote = u.get("cache_creation_input_tokens") or 0
        hour = (u.get("cache_creation") or {}).get("ephemeral_1h_input_tokens") or 0
        call = Call(at, model, u.get("input_tokens") or 0, u.get("output_tokens") or 0,
                    wrote - hour, hour, u.get("cache_read_input_tokens") or 0,
                    (u.get("server_tool_use") or {}).get("web_search_requests") or 0,
                    fast=u.get("speed") == "fast", us=u.get("inference_geo") == "us")
        self.calls[m["id"]] = call
        self.context = call.input + wrote + call.read


class _PingLog(_Log):
    """What the keepalive mod wrote down about one conversation. See `keepalive`."""
    LINES = (b'"ping"',)

    def _add(self, rec: dict) -> None:
        u = rec["usage"]
        self.calls[len(self.calls)] = Call(
            _record_time(rec), rec["model"], u["input_tokens"], u["output_tokens"],
            write_hour=u["cache_creation_input_tokens"], read=u["cache_read_input_tokens"])


def _saved(main: _Log, pings: _Log, prices: dict) -> Iterator[tuple[float, str, Optional[float]]]:
    """`(when, model, dollars)`: minus each ping's cost, plus what each return they kept warm saved."""
    warm = []
    for p in pings.calls.values():
        cost = list_price(p, prices.get(p.model, {}))
        yield p.at, p.model, None if cost is None else -cost
        if cost is not None and p.read > p.write_hour:
            warm.append(p.at)
    calls = sorted(main.calls.values(), key=lambda c: c.at) if warm else []
    for before, back in pairwise(calls):
        if back.at - before.at > CACHE_LASTS and back.read and any(
                max(before.at, back.at - CACHE_LASTS) <= at < back.at for at in warm):
            price = prices.get(back.model, {})
            cold = list_price(back._replace(write_hour=back.write_hour + back.read, read=0), price)
            paid = list_price(back, price)
            yield back.at, back.model, None if cold is None or paid is None else cold - paid


class _CodexLog(_Log):
    LINES = CODEX_LINES

    def _add(self, rec: dict) -> None:
        p, at = rec["payload"], _record_time(rec)
        kind = p.get("type")
        if rec["type"] == "session_meta":
            self.owner = self.owner or p.get("session_id") or p.get("parent_thread_id") or p["id"]
        elif rec["type"] == "turn_context":
            self.model = p.get("model") or self.model
        elif kind == "thread_settings_applied":
            tier = p["thread_settings"].get("service_tier")
            self.tier = CODEX_TIERS.get(tier, f"_{tier}")
        elif at is None:
            return
        elif kind == "task_complete":
            self.turns.append((at, p["duration_ms"] / 1000))
        elif kind == "web_search_call" and (p.get("action") or {}).get("type") == "search":
            self.calls[len(self.calls)] = Call(at, self.model, searches=1)
        elif kind == "token_count" and p.get("info"):
            total, u = p["info"]["total_token_usage"], p["info"]["last_token_usage"]
            if total == self.total:
                return
            self.total = total
            read, wrote = u.get("cached_input_tokens") or 0, u.get("cache_write_input_tokens") or 0
            self.calls[len(self.calls)] = Call(
                at, self.model, u["input_tokens"] - read - wrote, u["output_tokens"],
                wrote, read=read, tier=self.tier)
            self.context = u["input_tokens"]


def _split_by_day(end: float, seconds: float) -> Iterator[tuple[str, float]]:
    start = end - seconds
    while start < end:
        day = datetime.date.fromtimestamp(start)
        midnight = datetime.datetime.combine(
            day + datetime.timedelta(days=1), datetime.time()).timestamp()
        yield str(day), min(end, midnight) - start
        start = midnight


class Usage:
    """Reads the conversations of agents, subagents included."""

    def __init__(self, prices: Optional[Path] = None):
        self.prices = Prices(prices or Path(config.setting("paths.user_state")).expanduser()
                             / "model-prices.json")
        self.lock = threading.Lock()
        self.logs: dict[Path, _Log] = {}

    def read(self, repo: Repo, agents: list[dict]) -> dict[tuple[str, int], dict]:
        """`{(name, created_at): {tool, context, recent, days}}`.

        `tool`, `context` and `recent` are None for an agent with no saved conversation. A day
        has `tokens`, `seconds` and `cost`, each None when that day has no record of it, and
        `missing`, the models that have no list price. `saved` is what keeping its cache warm
        saved, less what that cost, and `unsaved` the models that leaves out. `seconds` is the
        agent's own turns only: its subagents work during those. `past` on an agent, the
        conversations it has left, counts in its totals.
        """
        homes = repo.db_path.parent / codex.HOMES_DIRNAME
        with self.lock:
            self.prices.refresh()
            return {(a["name"], a["created_at"]): self._agent(homes, a) for a in agents}

    def context(self, a: dict) -> Optional[tuple[int, int]]:
        """How full a Claude agent's conversation is, in tokens, and how often it was summed up."""
        folder = store.transcript_dir(a["cwd"])
        if not a["session_id"] or folder is None:
            return None
        with self.lock:
            log = self._log(_ClaudeLog, folder / f"{a['session_id']}.jsonl")
        return (log.context, log.compactions) if log and log.context is not None else None

    def _log(self, kind: type[_Log], path: Path) -> Optional[_Log]:
        log = self.logs.get(path) or kind(path)
        try:
            log.update()
        except OSError:
            self.logs.pop(path, None)
            return None
        self.logs[path] = log
        return log

    def _pings(self, homes: Path, session: Optional[str]) -> Optional[_Log]:
        path = homes.parent / keepalive.LOGS_DIRNAME / f"{session}.jsonl"
        return self._log(_PingLog, path) if session and path.exists() else None

    def _find(self, homes: Path, a: dict) -> tuple[Optional[str], Optional[_Log], list[_Log]]:
        """The tool, the agent's own conversation, and that one with its subagents'."""
        session = a["session_id"]
        if not session:
            return None, None, []
        found = [log for p in (homes / a["name"] / "sessions").rglob("rollout-*.jsonl")
                 if (log := self._log(_CodexLog, p)) and log.owner == session]
        if found:
            return "codex", next((x for x in found if x.path.stem.endswith(session)), None), found
        folder = store.transcript_dir(a["cwd"])
        if folder is None:
            return None, None, []
        main = self._log(_ClaudeLog, folder / f"{session}.jsonl")
        found = [log for p in (folder / session / "subagents").rglob("*.jsonl")
                 if (log := self._log(_ClaudeLog, p))]
        return ("claude" if main or found else None), main, [main, *found] if main else found

    def _agent(self, homes: Path, a: dict) -> dict:
        tool, main, logs = self._find(homes, a)
        turns = list(main.turns) if main else []
        own = [(main, a["session_id"])]
        for past in a.get("past", ()):
            _, left, found = self._find(homes, {**a, **past})
            turns += left.turns if left else []
            own.append((left, past["session_id"]))
            logs = [*logs, *found]
        warmed = [(log, pings) for log, session in own
                  if log and (pings := self._pings(homes, session))]
        logs = [*logs, *(pings for _, pings in warmed)]
        days: dict[str, dict] = {}

        def on(day: str) -> dict:
            return days.setdefault(day, {"tokens": None, "seconds": None, "cost": None,
                                         "missing": set(), "saved": None, "unsaved": set()})

        for log in logs:
            for day, x in log.by_day(self.prices.table).items():
                d = on(day)
                d["tokens"] = (d["tokens"] or 0) + x["tokens"]
                d["missing"] |= x["missing"]
                if x["cost"] is not None:
                    d["cost"] = (d["cost"] or 0) + x["cost"]
        for end, seconds in turns:
            for day, part in _split_by_day(end, seconds):
                on(day)["seconds"] = (on(day)["seconds"] or 0) + part
        for log, pings in warmed:
            for at, model, dollars in _saved(log, pings, self.prices.table):
                d = on(str(datetime.date.fromtimestamp(at)))
                if dollars is not None:
                    d["saved"] = (d["saved"] or 0) + dollars
                elif self.prices.table:
                    d["unsaved"].add(model)
        since = time.time() - RECENT
        return {"tool": tool, "context": main.context if main else None,
                "recent": sum(c.new for log in logs for c in log.calls.values() if c.at >= since)
                if logs else None,
                "days": {k: {**v, "missing": sorted(v["missing"]), "unsaved": sorted(v["unsaved"])}
                         for k, v in sorted(days.items())}}

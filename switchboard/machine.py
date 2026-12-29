"""What this computer is doing, for the This Mac popup and the terminal board.

A process's environment holds secrets. `_identity` keeps three named values from it and nothing
else, and of a command line only a short label is kept.
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
import signal
import sqlite3
import struct
import subprocess
import sys
import threading
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable, Iterable, NamedTuple, Optional

from . import config, store, tasks
from .herdr import Herdr, HerdrError

SUBPROCESS_TIMEOUT = config.setting("timeouts.subprocess")
PRESSURE = {1: "Normal", 2: "Warning", 4: "Critical"}
WORKTREES = Path.home() / ".herdr" / "worktrees"
WORKTREES_EVERY = 600
SYSTEM_EVERY = 30
WINDOW_SERVER_EVERY = 120
BASELINE_LASTS = 120
OTHERS_BY_MEMORY, OTHERS_BY_PROCESSOR = 6, 3
NO_AGENT, OTHER_SESSION, NO_PANE = (
    "Panes with no agent", "Agents of another herdr session", "Agents with no pane")
SHELLS = {"sh", "bash", "zsh", "dash", "fish", "login", "env"}
HELPERS = {"caffeinate", "codex-code-mode-host", "git"}
TAKES_A_SCRIPT = re.compile(r"(python|node|ruby|perl|deno|bun|tsx|sh|bash|zsh)[\d.]*$", re.I)
WEB_SERVERS = {"node", "next-server", "npm", "pnpm", "yarn", "npx", "bun", "deno"}
STOP_WAIT = 6
APP = re.compile(r"(/System)?/Applications/(?!.*/Contents/Developer/(?!Applications/))")
TAKES_A_COMMAND = {"npm", "pnpm", "yarn", "npx", "cargo", "go", "make", "uv", "docker"}


# ---------------------------------------------------------------------------
# The cadence
# ---------------------------------------------------------------------------


class Sampler:
    """One value, refreshed off the caller's clock. The whole of the caching story.

    Three states and they are deliberately distinct: fresh (serve it), stale-but-usable
    (serve it AND start a refresh), and too old (serve `None`, still start a refresh). The
    last is what stops a sampler whose subprocess has started timing out from quietly
    presenting a reading from ten minutes ago as the current one.

    A refresh runs on a daemon thread, one at a time — `_running` is not an optimisation
    but the thing that stops a slow sampler being started again on every one of the two
    hundred redraws it takes to finish. Daemon, so a sample in flight can never hold up a
    process that wants to exit.

    A sample that raises or returns `None` leaves the previous value alone and ages it; it
    does not blank it. The failure is a failure to LEARN something new, and the last thing
    known is still the last thing known — until `max_age`, which is where that stops being
    true.

    `clock` is monotonic, not wall clock: these are elapsed times, and the one thing a
    cadence must survive is the system clock moving under it.
    """

    def __init__(self, ttl: float, max_age: float,
                 clock: Callable[[], float] = time.monotonic):
        self.ttl = ttl
        self.max_age = max_age
        self.clock = clock
        self._lock = threading.Lock()
        self._value = None
        self._at: Optional[float] = None
        self._running = False

    def get(self, sample: Callable[[], Optional[dict]], *, wait: bool = False):
        """-> (value or None, age in seconds or None). Never raises."""
        with self._lock:
            value, at, running = self._value, self._at, self._running
        age = None if at is None else self.clock() - at

        if age is None or age >= self.ttl:
            if wait:
                self._store(_guard(sample))
                with self._lock:
                    value, at = self._value, self._at
                age = None if at is None else self.clock() - at
            elif not running:
                self._spawn(sample)

        if age is None or age > self.max_age:
            return None, age
        return value, age

    def _spawn(self, sample: Callable[[], Optional[dict]]) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
        threading.Thread(target=self._run, args=(sample,), daemon=True).start()

    def _run(self, sample: Callable[[], Optional[dict]]) -> None:
        try:
            self._store(_guard(sample))
        finally:
            with self._lock:
                self._running = False

    def _store(self, value: Optional[dict]) -> None:
        if value is None:
            return                              # a failed sample ages the old one
        with self._lock:
            self._value, self._at = value, self.clock()


def _guard(sample: Callable[[], Optional[dict]]) -> Optional[dict]:
    """A sample that raises is a sample that did not happen, not a crashed board."""
    try:
        return sample()
    except Exception:                           # noqa: BLE001 — any failure is "unknown"
        return None

# ---------------------------------------------------------------------------
# One process
# ---------------------------------------------------------------------------


class Identity(NamedTuple):
    """All that is kept of a process's command line and environment."""

    name: str
    runs: str
    agent: Optional[str]
    pane: Optional[str]
    socket: Optional[str]
    app: bool = False


class Proc(NamedTuple):
    """`spent` is seconds of processor time, `children` the same for children that have ended."""

    pid: int
    parent: int
    start: int
    spent: float
    children: float
    memory: int
    who: Identity


def _label(argv: list[str]) -> str:
    """The program, and the script or subcommand it was given. Other arguments can hold secrets."""
    if not argv:
        return ""
    title = argv[0].split()
    if len(title) != 1:
        return os.path.basename(title[0]).lstrip("-") if title else ""
    name = os.path.basename(title[0]).lstrip("-")
    rest = argv[1:]
    if TAKES_A_SCRIPT.match(name):
        if rest[:1] == ["-m"] and len(rest) > 1 and re.fullmatch(r"[\w.]+", rest[1]):
            return f"{name} -m {rest[1]}"
        if rest and re.fullmatch(r"[\w./-]+", rest[0]) and not rest[0].startswith("-"):
            return f"{name} {os.path.basename(rest[0])}"
    elif name in TAKES_A_COMMAND:
        words = rest[:2] if rest[:1] == ["run"] else rest[:1]
        if words and all(re.fullmatch(r"[\w:.-]+", w) and w[0] != "-" for w in words):
            return " ".join([name, *words])
    return name


def _identity(path: str, argv: list[str], env: Iterable[bytes]) -> Identity:
    kept = {}
    for entry in env:
        key, _, value = entry.partition(b"=")
        if key in (b"SB_AGENT", b"HERDR_PANE_ID", b"HERDR_SOCKET_PATH"):
            kept[key] = os.fsdecode(value)
    app = re.search(r"/([^/]+)\.app/", path)
    name = app[1] if app else _label(argv[:1]) or os.path.basename(path)
    if "CoreSimulator" in path or "iPhoneOS.SimulatorRuntime" in path:
        name = "iOS Simulator"
    return Identity(name or "?", _label(argv), kept.get(b"SB_AGENT") or None,
                    kept.get(b"HERDR_PANE_ID") or None, kept.get(b"HERDR_SOCKET_PATH") or None,
                    bool(APP.match(path)))


# ---------------------------------------------------------------------------
# The two systems
# ---------------------------------------------------------------------------


class _Usage(ctypes.Structure):
    """`rusage_info_v2`."""

    _fields_ = [("uuid", ctypes.c_uint8 * 16)] + [(n, ctypes.c_uint64) for n in (
        "user", "system", "pkg_wakeups", "int_wakeups", "pageins", "wired", "resident",
        "footprint", "start", "exit", "child_user", "child_system", "child_pkg_wakeups",
        "child_int_wakeups", "child_pageins", "child_elapsed", "disk_read", "disk_written")]


class _Mac:
    name = "This Mac"

    def __init__(self) -> None:
        self.lib = ctypes.CDLL("/usr/lib/libSystem.dylib")
        self.host = self.lib.mach_host_self()
        ratio = (ctypes.c_uint32 * 2)()
        self.lib.mach_timebase_info(ratio)
        self.second = ratio[1] * 1e9 / ratio[0]
        self.args = ctypes.create_string_buffer(1 << 20)
        self.known: dict[tuple, Identity] = {}

    def _sysctl(self, name: str, shape: str) -> Optional[tuple]:
        out = ctypes.create_string_buffer(64)
        size = ctypes.c_size_t(64)
        if self.lib.sysctlbyname(name.encode(), out, ctypes.byref(size), None, 0):
            return None
        return struct.unpack_from(shape, out)

    def _host(self, call: Callable, flavor: int, words: int) -> Optional[bytes]:
        out = (ctypes.c_uint32 * words)()
        count = ctypes.c_uint32(words)
        return None if call(self.host, flavor, out, ctypes.byref(count)) else bytes(out)

    def memory(self) -> tuple[Optional[int], Optional[float], Optional[str]]:
        total = self._sysctl("hw.memsize", "Q")
        level = self._sysctl("kern.memorystatus_level", "i")
        pressure = self._sysctl("kern.memorystatus_vm_pressure_level", "i")
        return (total and total[0], None if level is None else 100.0 - level[0],
                pressure and PRESSURE.get(pressure[0]))

    def ticks(self) -> Optional[tuple[int, int]]:
        """-> (busy, all), summed over the cores."""
        got = self._host(self.lib.host_statistics, 3, 4)
        if got is None:
            return None
        user, system, idle, nice = struct.unpack("4I", got)
        return user + system + nice, user + system + nice + idle

    def swap(self) -> Optional[dict]:
        usage = self._sysctl("vm.swapusage", "3Q")
        moved = self._host(self.lib.host_statistics64, 4, 64)
        if usage is None:
            return None
        pages = struct.unpack_from("2Q", moved, 112) if moved else None
        page = os.sysconf("SC_PAGE_SIZE")
        return {"used": usage[2], "total": usage[0],
                "moved": pages and (pages[0] * page, pages[1] * page)}

    def processes(self, fresh: bool = False) -> list[Proc]:
        """Every process of this user. The kernel refuses the others.

        Names are kept between reads, since only `exec` changes them, unless `fresh`.
        """
        room = self.lib.proc_listallpids(None, 0) + 256
        pids = (ctypes.c_int * room)()
        found, known = [], {}
        about, usage = ctypes.create_string_buffer(136), _Usage()
        for pid in pids[:self.lib.proc_listallpids(pids, ctypes.sizeof(pids))]:
            if self.lib.proc_pidinfo(pid, 3, ctypes.c_uint64(0), about, 136) != 136 or \
                    self.lib.proc_pid_rusage(pid, 2, ctypes.byref(usage)):
                continue
            parent = struct.unpack_from("I", about, 16)[0]
            seconds, micros = struct.unpack_from("2Q", about, 120)
            start = seconds * 1_000_000 + micros
            key = (pid, start, about[48:96])
            who = (not fresh and self.known.get(key)) or self._identify(pid)
            if who is None:
                continue
            known[key] = who
            found.append(Proc(pid, parent, start, (usage.user + usage.system) / self.second,
                              (usage.child_user + usage.child_system) / self.second,
                              usage.footprint, who))
        self.known = known
        return found

    def _identify(self, pid: int) -> Optional[Identity]:
        size = ctypes.c_size_t(len(self.args))
        which = (ctypes.c_int * 3)(1, 49, pid)
        failed = self.lib.sysctl(which, 3, self.args, ctypes.byref(size), None, 0)
        said = b"" if failed else memoryview(self.args)[:size.value].tobytes()
        ctypes.memset(self.args, 0, len(self.args))
        if failed:
            return None
        count = struct.unpack_from("i", said)[0]
        path, _, rest = said[4:].partition(b"\0")
        words = rest.lstrip(b"\0").split(b"\0")
        return _identity(os.fsdecode(path), [os.fsdecode(w) for w in words[:count]],
                         words[count:])

    def began(self, start: int) -> float:
        return start / 1e6

    def folder(self, pid: int) -> Optional[str]:
        """The folder a process works in."""
        out = ctypes.create_string_buffer(2352)
        if self.lib.proc_pidinfo(pid, 9, ctypes.c_uint64(0), out, 2352) != 2352:
            return None
        return os.fsdecode(out[152:1176].split(b"\0")[0]) or None

    def system_times(self) -> Optional[dict[int, tuple[str, float]]]:
        """{pid: (name, seconds of processor time)} of every other user's process."""
        said, found = _said("ps", "-Ao", "pid=,uid=,time=,comm="), {}
        for line in (said or "").splitlines():
            pid, uid, spent, path = line.split(None, 3)
            if int(uid) != os.getuid():
                name = os.path.basename(path)
                seconds = 0.0
                for part in spent.split(":"):
                    seconds = seconds * 60 + float(part)
                found[int(pid)] = ("Spotlight" if name.startswith("mds") else name, seconds)
        return found or None

    def window_server(self) -> Optional[dict]:
        said = _said("top", "-l", "1", "-F", "-R", "-stats", "mem,command") or ""
        got = re.search(r"^(\d+)([KMG])[+-]?\s+WindowServer\b", said, re.M)
        return got and {"memory": int(got[1]) << {"K": 10, "M": 20, "G": 30}[got[2]]}


class _Linux:
    name = "This computer"

    def memory(self) -> tuple[Optional[int], Optional[float], Optional[str]]:
        said = self._meminfo()
        total, free = said.get("MemTotal"), said.get("MemAvailable")
        return total, (100 * (1 - free / total) if total and free is not None else None), None

    @staticmethod
    def _meminfo() -> dict[str, int]:
        try:
            lines = Path("/proc/meminfo").read_text().splitlines()
        except OSError:
            return {}
        return {k: int(v.split()[0]) * 1024 for k, _, v in (x.partition(":") for x in lines)}

    def ticks(self) -> Optional[tuple[int, int]]:
        try:
            n = [int(x) for x in Path("/proc/stat").read_text().splitlines()[0].split()[1:9]]
        except OSError:
            return None
        return sum(n) - n[3] - n[4], sum(n)

    def swap(self) -> Optional[dict]:
        said = self._meminfo()
        if "SwapTotal" not in said:
            return None
        return {"used": said["SwapTotal"] - said["SwapFree"], "total": said["SwapTotal"],
                "moved": None}

    def processes(self, fresh: bool = False) -> list[Proc]:
        tick, page, me = os.sysconf("SC_CLK_TCK"), os.sysconf("SC_PAGE_SIZE"), os.getuid()
        found = []
        for entry in os.scandir("/proc"):
            if not entry.name.isdigit():
                continue
            at = Path(entry.path)
            try:
                if entry.stat().st_uid != me:
                    continue
                n = (at / "stat").read_text().rpartition(")")[2].split()
                argv = os.fsdecode((at / "cmdline").read_bytes()).split("\0")[:-1]
                who = _identity(os.readlink(at / "exe"), argv,
                                (at / "environ").read_bytes().split(b"\0"))
            except OSError:
                continue
            found.append(Proc(int(entry.name), int(n[1]), int(n[19]),
                              (int(n[11]) + int(n[12])) / tick,
                              (int(n[13]) + int(n[14])) / tick, int(n[21]) * page, who))
        return found

    def began(self, start: int) -> float:
        up = float(Path("/proc/uptime").read_text().split()[0])
        return time.time() - up + start / os.sysconf("SC_CLK_TCK")

    def folder(self, pid: int) -> Optional[str]:
        """The folder a process works in."""
        try:
            return os.readlink(f"/proc/{pid}/cwd")
        except OSError:
            return None

    def system_times(self) -> None:
        return None

    def window_server(self) -> None:
        return None


# ---------------------------------------------------------------------------
# What belongs to whom
# ---------------------------------------------------------------------------


def spent_since(before: dict[int, Proc], now: dict[int, Proc]) -> dict[int, float]:
    """Seconds of processor time each process used between two reads, its ended children's too.

    A child that ended hands its whole time to its parent, so what it had already used at the
    first read is taken off again.
    """
    same = {pid for pid, p in now.items() if pid in before and before[pid].start == p.start}
    handed: dict[int, float] = defaultdict(float)
    for pid, p in before.items():
        if pid in same:
            continue
        up, seen = p.parent, {pid}
        while up in before and up not in same and up not in seen:
            seen.add(up)
            up = before[up].parent
        handed[up] += p.spent + p.children
    began = max((p.start for p in before.values()), default=0)
    out = {}
    for pid, p in now.items():
        if pid in same:
            was = before[pid]
            out[pid] = max(0.0, p.spent - was.spent) \
                + max(0.0, p.children - was.children - handed[pid])
        else:
            out[pid] = p.spent + p.children if p.start >= began else 0.0
    return out


def owners(procs: dict[int, Proc]) -> dict[int, Optional[tuple]]:
    """The (agent, pane, socket) each process runs in, from the nearest one that names them.

    macOS hides the environment of its own programs, shells included. So a pane's shell is
    known by what runs in it, or by being herdr's child when nothing does.
    """
    out: dict[int, Optional[tuple]] = {}

    def owner(pid: int) -> Optional[tuple]:
        if pid not in out:
            out[pid] = None
            if p := procs.get(pid):
                out[pid] = (p.who.agent, p.who.pane, p.who.socket) \
                    if p.who.agent or p.who.pane else owner(p.parent)
        return out[pid]

    for pid in procs:
        owner(pid)
    for pid, p in procs.items():
        up = procs.get(p.parent)
        while out[pid] and up and not out[up.pid] and up.who.name in SHELLS:
            out[up.pid] = out[pid]
            up = procs.get(up.parent)
    for pid in [pid for pid, o in out.items() if not o]:
        del out[pid]
    for pid in procs:
        owner(pid)
    for pid, p in procs.items():
        up = procs.get(p.parent)
        if not out[pid] and up and up.who.name == "herdr" and p.who.name in SHELLS:
            out[pid] = (None, "", None)
    return out


def _rate(before: Optional[tuple], now: float, value: float) -> Optional[float]:
    return (value - before[1]) / (now - before[0]) if before and now > before[0] else None


def _closed(repos: Iterable[Any], names: set[str]) -> tuple[dict, dict]:
    """-> ({(name, pane): repo id}, {name: (repo id, when it closed)}) from the stores.

    Two repos can each have an agent of one name. Then it counts as closed only when both are.
    An agent whose row was cleaned up is known by the event that says so.
    """
    at, rows = {}, defaultdict(list)
    for repo in repos:
        try:
            db = store.connect(path=repo.db_path, readonly=True)
        except (OSError, RuntimeError, sqlite3.Error):
            continue
        try:
            for r in db.execute("SELECT name, pane_id, ended_at FROM agents"):
                if r["name"] in names:
                    at[r["name"], r["pane_id"]] = repo.id
                    rows[r["name"]].append((r["ended_at"] or 0, repo.id, tasks.pane_closed(r)))
            for r in db.execute("SELECT payload, created_at FROM events WHERE kind=?",
                                (store.FORGOTTEN,)):
                name = json.loads(r["payload"])["name"]
                if name in names:
                    rows[name].append((r["created_at"], repo.id, True))
        except sqlite3.Error:
            continue
        finally:
            db.close()
    ended = {n: max(found)[:2] for n, found in rows.items() if all(x[2] for x in found)}
    return at, {n: (repo, when) for n, (when, repo) in ended.items()}


# ---------------------------------------------------------------------------
# What a caller gets
# ---------------------------------------------------------------------------


class Machine:
    """Reads this computer. A rate is the difference between two reads of one instance."""

    def __init__(self) -> None:
        self.os = _Mac() if sys.platform == "darwin" else _Linux()
        self.herdr = Herdr()
        self.socket = os.environ.get("HERDR_SOCKET_PATH")
        self.lock = threading.Lock()
        self.ticks: Optional[tuple[int, int]] = None
        self.moved: Optional[tuple[float, tuple[int, int]]] = None
        self.before: Optional[tuple[float, Optional[tuple[int, int]], dict[int, Proc]]] = None
        self.times: Optional[tuple[float, dict[int, tuple[str, float]]]] = None
        self.worktrees = Sampler(WORKTREES_EVERY, 6 * WORKTREES_EVERY)
        self.system = Sampler(SYSTEM_EVERY, 3 * SYSTEM_EVERY)
        self.window_server = Sampler(WINDOW_SERVER_EVERY, 3 * WINDOW_SERVER_EVERY)

    def read(self, repos: Iterable[Any] = (), detailed: bool = True, *,
             system: bool = True) -> dict:
        """What this computer is doing. None is "could not be read", never zero.

        Without `system` it leaves out the numbers that only `ps`, `top` and `du` can give.
        """
        with self.lock:
            total, used, pressure = self.os.memory()
            ticks, now = self.os.ticks(), time.monotonic()
            out = {"at": time.time(), "name": self.os.name, "cores": os.cpu_count(),
                   "memory_total": total, "memory_used": used, "pressure": pressure,
                   "processor": _busy(self.ticks, ticks), "swap": self._swap(now),
                   "disk": _disk()}
            self.ticks = ticks
            if detailed:
                out.update(self._processes(repos, out["processor"], system))
            return out

    def stop(self, repos: Iterable[Any], programs: Iterable[tuple[int, int]]) -> dict:
        """Ask programs closed agents left running to end, each with everything under it.

        A program is the (pid, start) of its topmost process, which gets its signal first so that
        a script cannot start the rest again. herdr can take seconds to answer, so the processes
        are read after it has.
        """
        with self.lock:
            panes = self._panes()
            if panes is None:
                return {"ok": False, "error": "herdr did not answer, so nothing was stopped"}
            procs = {p.pid: p for p in self.os.processes(fresh=True)}
            _, left = self._sort(repos, procs, panes)
            asked, gone, failed = set(), 0, None
            for pid, start in programs:
                if pid not in left or procs[pid].start != start:
                    gone += 1
                    continue
                for p in sorted(left[pid][3], key=lambda p: p.pid != pid):
                    try:
                        os.kill(p.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        continue
                    except OSError as e:
                        failed = e.strerror
                    asked.add((p.pid, p.start))
        until = time.monotonic() + STOP_WAIT
        while asked and time.monotonic() < until:
            with self.lock:
                asked &= {(p.pid, p.start) for p in self.os.processes()}
            if asked:
                time.sleep(0.2)
        said = []
        if gone:
            said.append(f"{gone} had already changed or ended, so nothing was done to "
                        f"{'it' if gone == 1 else 'them'}.")
        if asked:
            said.append(f"{len(asked)} {'process' if len(asked) == 1 else 'processes'} did not "
                        f"stop{f': {failed}' if failed else ''}.")
        return {"ok": not said, "error": " ".join(said) or None}

    def _swap(self, now: float) -> Optional[dict]:
        swap = self.os.swap()
        if swap is None:
            return None
        moved, before = swap.pop("moved"), self.moved
        self.moved = moved and (now, moved)
        rates = [_rate(before and (before[0], before[1][i]), now, moved[i]) if moved else None
                 for i in (0, 1)]
        return {**swap, "in_rate": rates[0], "out_rate": rates[1]}

    def _panes(self) -> Optional[set[str]]:
        """herdr's panes. An empty answer is no evidence that every pane is gone."""
        try:
            if not self.socket:
                said = _said(self.herdr.binary, "status", "server", "--json")
                self.socket = json.loads(said or "{}").get("socket")
            return self.herdr.pane_ids() or None
        except (HerdrError, ValueError):
            return None

    def _sort(self, repos: Iterable[Any], procs: dict[int, Proc],
              panes: Optional[set[str]]) -> tuple[dict, Optional[dict]]:
        """-> (processes by row, what closed agents left running by pid), or None for the last.

        A row is keyed by ("agent", name, pane, repo id) or ("other", name).
        """
        owned = owners(procs)
        at, closed = _closed(repos, {o[0] for o in owned.values() if o and o[0]})
        rows, left = defaultdict(list), {}

        def root(pid: int) -> Optional[int]:
            found, up = None, pid
            seen = set()
            same = True
            while up in procs:
                if up in seen or procs[up].who.name == "herdr":
                    return None
                seen.add(up)
                same = same and owned[up] == owned[pid]
                if same and (procs[up].who.agent or procs[up].who.name in SHELLS
                             and procs[up].parent == 1):
                    found = up
                up = procs[up].parent
            return found

        for pid, p in procs.items():
            agent, pane, socket = owned[pid] or (None, None, None)
            top = None
            if agent and socket and socket == self.socket and panes is not None and pane \
                    and pane not in panes and agent in closed:
                top = root(pid)
            if top:
                left.setdefault(top, (agent, *closed[agent], []))[3].append(p)
            elif agent and socket != self.socket:
                rows["other", OTHER_SESSION].append(p)
            elif agent and panes is not None and pane not in panes:
                rows["other", NO_PANE].append(p)
            elif agent:
                rows["agent", agent, pane, at.get((agent, pane))].append(p)
            else:
                rows["other", p.who.name if pane is None else NO_AGENT].append(p)
        return rows, None if panes is None else left

    def _processes(self, repos: Iterable[Any], processor: Optional[float],
                   with_system: bool) -> dict:
        ticks, now = self.ticks, time.monotonic()
        procs = {p.pid: p for p in self.os.processes()}
        before, self.before = self.before, (now, ticks, procs)
        spent, share = {}, None
        if before and now - before[0] < BASELINE_LASTS:
            spent = spent_since(before[2], procs)
            share = 100 / (now - before[0]) / (os.cpu_count() or 1)
            processor = _busy(before[1], ticks)

        def row(found: list[Proc]) -> dict:
            return {"processes": len(found), "memory": sum(p.memory for p in found),
                    "processor": share and share * sum(spent[p.pid] for p in found)}

        def runs(found: list[Proc]) -> Optional[str]:
            programs = {p.pid: p for p in found if p.who.name not in SHELLS}

            def inside(p: Proc) -> bool:
                up = procs.get(p.parent)
                while up and up.who.name in SHELLS:
                    up = procs.get(up.parent)
                return bool(up) and up.pid in programs

            under = [p for p in programs.values() if inside(p) and p.who.name not in HELPERS]
            return max(under, key=lambda p: (spent.get(p.pid, 0), p.memory)).who.runs \
                if under else None

        rows, left = self._sort(repos, procs, self._panes())
        agents = [{"name": k[1], "repo": k[3], "pane": k[2], "runs": runs(v), **row(v)}
                  for k, v in rows.items() if k[0] == "agent"]
        others = [{"name": k[1], **row(v)} for k, v in rows.items() if k[0] == "other"]
        ports = _ports([p.pid for x in left.values() for p in x[3]]) if left and with_system \
            else {}

        def program(pid: int, agent: str, repo: str, when: float, found: list[Proc]) -> dict:
            top, app = procs[pid], procs[pid].who.app
            port = min((ports[p.pid] for p in found if p.pid in ports), default=None)
            main = max((p for p in found if p.who.name not in SHELLS), default=top,
                       key=lambda p: p.memory)
            web = port and any(p.who.name in WEB_SERVERS for p in found)
            return {"pid": pid, "start": top.start, "agent": agent, "repo": repo,
                    "closed_at": when, "started": self.os.began(top.start), "app": app,
                    "name": top.who.name if app else "Website" if web else main.who.runs,
                    "port": None if app else port, "folder": _checkout(self.os.folder(pid)),
                    **row(found)}

        gone = None if left is None else sorted(
            (program(pid, *x) for pid, x in left.items()), key=lambda x: -x["memory"])
        system = windows = worktrees = None
        if with_system:
            system, _ = self.system.get(self._system)
            windows, _ = self.window_server.get(self.os.window_server)
            worktrees, _ = self.worktrees.get(_worktrees)
        if windows or system:
            others.append({"name": "WindowServer", "processes": 1, "memory": None,
                           "processor": system and system["WindowServer"], **(windows or {})})
        others.sort(key=lambda x: -(x["memory"] or 0))
        shown = [x for i, x in enumerate(others) if i < OTHERS_BY_MEMORY or x["memory"] is None]
        shown += [x for x in sorted(others, key=lambda x: -(x["processor"] or 0))
                  [:OTHERS_BY_PROCESSOR] if x not in shown and (x["processor"] or 0) >= 1]
        counted = sum(x["processor"] or 0 for x in [*agents, *shown, *(gone or [])])
        return {"processor": processor, "worktrees": worktrees,
                "agents": sorted(agents, key=lambda x: -x["memory"]), "others": shown,
                "left": gone,
                "rest": {"processor": None if share is None or processor is None
                         else max(0.0, processor - counted),
                         "biggest": system and system["biggest"]}}

    def _system(self) -> Optional[dict]:
        """The processor time of other users' programs, which only `ps` may read."""
        if not self.times or time.monotonic() - self.times[0] > BASELINE_LASTS:
            first = self.os.system_times()
            if first is None:
                return None
            self.times = (time.monotonic(), first)
            time.sleep(2)
        before, now, times = self.times, time.monotonic(), self.os.system_times()
        if times is None:
            return None
        self.times = (now, times)
        used: dict[str, float] = defaultdict(float)
        for pid, (name, seconds) in times.items():
            if pid in before[1]:
                used[name] += max(0.0, seconds - before[1][pid][1])
        windows = used.pop("WindowServer", 0.0)
        return {"biggest": max(used, key=used.get) if any(used.values()) else None,
                "WindowServer": windows * 100 / (now - before[0]) / (os.cpu_count() or 1)}


def _busy(before: Optional[tuple[int, int]], now: Optional[tuple[int, int]]) -> Optional[float]:
    if not before or not now:
        return None
    busy, every = now[0] - before[0], now[1] - before[1]
    return 100 * busy / every if every > 0 else None


def _disk() -> Optional[dict]:
    try:
        d = shutil.disk_usage(Path.home())
    except OSError:
        return None
    return {"free": d.free, "total": d.total}


def _said(*argv: str) -> Optional[str]:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, errors="replace",
                           timeout=SUBPROCESS_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout


def _ports(pids: list[int]) -> dict[int, int]:
    """The lowest port each process answers on."""
    said = _said("lsof", "-nP", "-a", "-iTCP", "-sTCP:LISTEN", "-Fn", "-p",
                 ",".join(map(str, pids)))
    out, pid = {}, 0
    for line in (said or "").splitlines():
        if line[0] == "p":
            pid = int(line[1:])
        elif line[0] == "n":
            port = int(line.rpartition(":")[2])
            out[pid] = min(port, out.get(pid, port))
    return out


def _checkout(folder: Optional[str]) -> Optional[str]:
    """The name of the checkout a folder is in, or of the folder itself."""
    if not folder:
        return None
    at = Path(folder)
    return next((p for p in (at, *at.parents) if (p / ".git").exists()), at).name


def _worktrees() -> Optional[dict]:
    if not WORKTREES.is_dir():
        return None
    said = _said("du", "-sk", str(WORKTREES))
    return said and {"count": sum(1 for _ in WORKTREES.glob("*/*/.git")),
                     "bytes": int(said.split()[0]) * 1024}

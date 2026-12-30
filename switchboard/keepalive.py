"""Keeping idle Claude Code agents' prompt cache warm: the switch, and what each agent is given."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Callable, Optional, TypeVar

from . import config, store

MOD = Path(__file__).resolve().parent / "keepalive_mod"
LOGS_DIRNAME = "keepalive"
T = TypeVar("T")


def _switch() -> Path:
    return Path(config.setting("paths.user_state")).expanduser() / "keepalive.json"


def _configured(repo: Optional[Path]) -> dict:
    return {"enabled": config.flag("keepalive.enabled", repo=repo),
            "after_minutes": config.setting("keepalive.after_minutes", repo=repo),
            "for_hours": config.setting("keepalive.for_hours", repo=repo)}


def enabled(repo: Optional[Path] = None) -> bool:
    """What the switch in `sb web` says, or the repo's setting while nobody has used it."""
    try:
        return json.loads(_switch().read_text())["enabled"]
    except FileNotFoundError:
        return config.flag("keepalive.enabled", repo=repo)


def switch(on: bool) -> None:
    """Turn it on or off for every agent on this computer, running ones included."""
    path = _switch()
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(f".{os.getpid()}.tmp")
    part.write_text(json.dumps({"enabled": on}))
    part.replace(path)


def _or_without(build: Callable[[Optional[Path]], T], cwd: Optional[Path], nothing: T) -> T:
    """An agent must start with its hooks whatever is wrong here, so say it and go on without."""
    try:
        return build(cwd)
    except Exception as e:                       # noqa: BLE001 — bad setting, disk, no repo
        print(f"sb: this agent's cache will not be kept warm: {e}", file=sys.stderr)
        return nothing


def session_settings(cwd: Optional[Path]) -> dict:
    """The Claude Code settings an agent needs for the mod.

    Claude Code's own idle compaction fires just before the hour is up, so it is off while
    this is on.
    """
    return _or_without(_session_settings, cwd, {})


def plugin_args(cwd: Optional[Path]) -> list[str]:
    """`--plugin-dir` with a copy of the mod, since Claude Code writes files beside a loaded one."""
    return _or_without(_plugin_args, cwd, [])


def _session_settings(cwd: Optional[Path]) -> dict:
    logs = store.store_dir(cwd) / LOGS_DIRNAME
    logs.mkdir(parents=True, exist_ok=True)
    given = {**_configured(cwd), "switch": str(_switch()), "logs": str(logs)}
    return {"env": {"SB_KEEPALIVE": json.dumps(given)},
            **({"idleCompaction": False} if enabled(cwd) else {})}


def _plugin_args(cwd: Optional[Path]) -> list[str]:
    files = [p for p in sorted(MOD.rglob("*")) if p.is_file()]
    tag = hashlib.sha256(b"".join(p.read_bytes() for p in files)).hexdigest()[:8]
    copy = store.store_dir(cwd) / f"keepalive-mod-{tag}"
    if not copy.exists():
        part = copy.with_name(f"{copy.name}.{os.getpid()}")
        shutil.copytree(MOD, part)
        try:
            part.rename(copy)
        except OSError:
            shutil.rmtree(part)
            if not copy.exists():
                raise
    return ["--plugin-dir", str(copy)]

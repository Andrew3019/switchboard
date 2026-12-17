"""The codex provider seam — the per-agent home, the spawn, and reading a rollout back.

What a test can pin here is the SHAPE: that the home carries everything a codex spawn
needs, that a restore does not wipe the standing instructions, that the spawn passes
codex's flags and none of Claude Code's, and that a rollout record renders. What it
cannot pin is that codex honours any of it, so that half was proved live against
codex-cli 0.147.0 instead — the config keys parse under `--strict-config`, both hooks
fire with arguments, the auth symlink authenticates a real turn, and `AGENTS.md` from a
private `CODEX_HOME` is obeyed. The comments say which claim rests on which.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from switchboard import agentpage, codex, config, conversation, models, output, store  # noqa: E402
from switchboard.broker import HUMAN, Broker  # noqa: E402
from switchboard.herdr import WORKING, Herdr  # noqa: E402
from tests.test_broker import FakeHerdrAPI  # noqa: E402
from tests.test_models import _StubBroker  # noqa: E402
from tests.test_herdr import AGENT_JSON, FakeHerdr, ok  # noqa: E402


def _git_repo(path: Path) -> Path:
    """A real repo, because `store.store_dir` asks git for the shared `.git` rather than
    looking for a directory of that name — a worktree's is a file."""
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=path, capture_output=True)
    return path


class HomeFixture:
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = _git_repo(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, name="w1", **kw):
        kw.setdefault("prompts", ["you are w1", "call sb done"])
        kw.setdefault("worktree", str(self.repo))
        kw.setdefault("model", "gpt-5.5")
        kw.setdefault("effort", "medium")
        kw.setdefault("cwd", self.repo)
        return codex.write_home(name, **kw)

    def config(self, home: Path) -> dict:
        return tomllib.loads((home / "config.toml").read_text())


class CodexHomeTest(HomeFixture, unittest.TestCase):
    def test_a_tiers_context_budget_reaches_the_agents_config_as_numbers(self):
        """The tier keys are only worth carrying if codex reads them as a budget.

        TOML types, not just presence: codex rejects `model_context_window` as a string,
        so quoting these the way `model` is quoted would produce a config.toml that parses
        here and fails at the spawn nobody is watching.
        """
        cfg = self.config(self.write(context_window=872000,
                                     auto_compact_limit=650000))
        self.assertEqual(cfg["model_context_window"], 872000)
        self.assertEqual(cfg["model_auto_compact_token_limit"], 650000)

    def test_a_tier_without_a_context_budget_writes_neither_key(self):
        """Absent means "whatever the model's own catalog entry says", not zero.

        Every tier but one sets neither, and writing them as 0 would cap those agents at
        no context at all rather than leaving the model's default alone.
        """
        cfg = self.config(self.write())
        self.assertNotIn("model_context_window", cfg)
        self.assertNotIn("model_auto_compact_token_limit", cfg)

    def test_a_fresh_checkout_gets_a_real_switchboard_root_before_spawn(self):
        """A missing source path makes codex-linux-sandbox reject the whole spawn.

        `write_home` must create the same resolved path that the generated writable-roots
        grant names, so the first note or brief can be written after the agent starts.
        """
        self.assertFalse((self.repo / ".switchboard").exists())
        home = self.write()
        resolved = (store.worktree_root(self.repo) / ".switchboard").resolve()
        roots = [Path(r) for r in self.config(home)["sandbox_workspace_write"]
                 ["writable_roots"]]
        self.assertTrue(resolved.is_dir())
        self.assertIn(resolved, roots)

    def test_the_home_carries_everything_a_spawn_needs(self):
        """One directory in place of five Claude Code flags. Every key here was verified
        to parse under `codex --strict-config` and to take effect, not merely be accepted:
        the model and effort showed up in the rollout log, the sandbox refused a write
        outside the workspace, and the trust entry stopped the TUI blocking on its prompt
        in a checkout that CODEX_HOME had never seen."""
        home = self.write()
        cfg = self.config(home)
        self.assertEqual(cfg["model"], "gpt-5.5")
        self.assertEqual(cfg["model_reasoning_effort"], "medium")
        self.assertEqual(cfg["sandbox_mode"], "workspace-write")
        self.assertEqual(cfg["approval_policy"], "never")
        self.assertEqual(cfg["tui"]["status_line"], list(codex.STATUS_LINE))
        # Trust is keyed by the RESOLVED absolute path — codex matches on the path it
        # computes for its own cwd, and a checkout reached through a symlinked /tmp is a
        # different string.
        self.assertIn(str(self.repo.resolve()), cfg["projects"])
        self.assertEqual(cfg["projects"][str(self.repo.resolve())]["trust_level"],
                         "trusted")
        # What `workspace-write` alone does not cover, both found by running a real agent:
        # the store is under the SHARED `.git`, which a worktree agent is not standing
        # anywhere near, and the herdr socket is under the human's config dir — without
        # them `sb done` cannot write and every herdr call fails PermissionDenied. Network
        # access is off by default in this mode, which is not what `--permission-mode auto`
        # means for a claude agent.
        roots = cfg["sandbox_workspace_write"]["writable_roots"]
        self.assertTrue(any(Path(r) == store.store_dir(self.repo).parent for r in roots),
                        roots)
        self.assertTrue(any("herdr" in r for r in roots), roots)
        # The store is under that entry rather than beside it — see the worktree test
        # below for the other half of what the shared `.git` has to cover.
        self.assertTrue(any(store.store_dir(self.repo).is_relative_to(Path(r))
                            for r in roots), roots)
        self.assertTrue(cfg["sandbox_workspace_write"]["network_access"])
        # The prompt, unflattened. The single-line rule is herdr's, about ARGUMENTS, and
        # nothing on this path is one.
        text = (home / "AGENTS.md").read_text()
        self.assertIn("you are w1", text)
        self.assertIn("call sb done", text)
        self.assertIn("\n", text)

    def test_a_forked_worktree_agent_can_write_where_git_writes(self):
        """B1, found live: `workspace-write` grants the agent's own worktree, but a forked
        worktree's `.git` is a FILE pointing at `<shared .git>/worktrees/<name>/`, and
        refs and objects are written under the shared `.git` too. With only the
        `agentflow` store granted, a real `git commit` in a forked worktree returned exit
        128 — `Operation not permitted` creating `index.lock` — and so did `git push` and
        `gh pr create`. Every codex WORKER was therefore unable to do the one thing the
        protocol closes on.

        The worktree's own git folder has to be a root BY NAME: codex-cli 0.178.0 keeps it
        read-only when only the shared `.git` above it is granted."""
        subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t",
                        "commit", "-q", "--allow-empty", "-m", "base"],
                       cwd=self.repo, capture_output=True)
        wt = Path(self.tmp.name).parent / f"{self.repo.name}-wt"
        subprocess.run(["git", "worktree", "add", "-q", "-b", "wt", str(wt)],
                       cwd=self.repo, capture_output=True)
        try:
            home = self.write(name="w2", worktree=str(wt), cwd=wt)
            roots = [Path(r) for r in
                     self.config(home)["sandbox_workspace_write"]["writable_roots"]]
            git_dir = Path(subprocess.run(["git", "rev-parse", "--absolute-git-dir"],
                                          cwd=wt, capture_output=True, text=True
                                          ).stdout.strip()).resolve()
            self.assertIn(git_dir, roots)
            self.assertIn(store.repo_root(wt), roots)
            self.assertNotIn(str(git_dir), store.agent_roots(wt))
        finally:
            subprocess.run(["git", "worktree", "remove", "--force", str(wt)],
                           cwd=self.repo, capture_output=True)

    def test_only_a_linked_worktree_has_a_git_folder_of_its_own_to_grant(self):
        self.assertEqual(codex._worktree_git_dir(self.repo), [])
        with tempfile.TemporaryDirectory() as plain:
            self.assertEqual(codex._worktree_git_dir(Path(plain)), [])

    def test_the_notes_tree_is_granted_where_the_symlink_really_points(self):
        """B2, found live 2026-08-23: in a worktree `.switchboard` is a SYMLINK to the
        primary checkout, and the sandbox resolves symlinks before it decides — so a path
        that looks like it is inside the worktree is not, and `apply_patch` on
        `.switchboard/notes/<agent>-<topic>.md` was denied for a real codex agent. The
        protocol tells children to write notes and briefs there. Pinned on the RESOLVED
        target, which is the only string the sandbox ever compares."""
        real = Path(self.tmp.name).parent / f"{self.repo.name}-sb"
        real.mkdir()
        try:
            (self.repo / ".switchboard").symlink_to(real)
            roots = [Path(r) for r in
                     self.config(self.write())["sandbox_workspace_write"]
                     ["writable_roots"]]
            self.assertIn(real.resolve(), roots, roots)
        finally:
            shutil.rmtree(real, ignore_errors=True)

    def test_the_user_state_tree_is_granted_so_report_bug_can_write(self):
        """The other half of the same report: `sb plugin report-bug file` died with
        `[Errno 1] Operation not permitted` writing under `~/.local/state/switchboard`,
        and the protocol tells every agent to file a bug when switchboard breaks. The
        whole root, not one plugin's subdirectory — every user-scope plugin's state sits
        beside the others."""
        roots = [Path(r) for r in
                 self.config(self.write())["sandbox_workspace_write"]["writable_roots"]]
        user_state = Path(config.setting("paths.user_state",
                                         repo=self.repo)).expanduser().resolve()
        self.assertIn(user_state, roots, roots)

    def test_the_cache_base_is_granted_because_the_sandbox_binds_tools_too(self):
        """Codex's sandbox is a KERNEL one, so unlike Claude Code's tool-level check it
        binds every process the agent starts. Found live 2026-09-08: a repo's own
        `tools/remote_build.py`, a script the agent had been asked to run, died with
        `[Errno 30] Read-only file system: '/root/.cache/lore-remote-build/last-activity'`
        — a path nothing in switchboard has ever heard of."""
        roots = [Path(r) for r in
                 self.config(self.write())["sandbox_workspace_write"]["writable_roots"]]
        self.assertIn(Path("~/.cache").expanduser().resolve(), roots, roots)
        # Codex's alone. Claude Code checks Read/Write/Edit and never a Bash path, so the
        # shared list must not grow a grant only the sandbox needs.
        self.assertNotIn(str(Path("~/.cache").expanduser().resolve()),
                         store.agent_roots(self.repo))

    def test_the_grant_is_the_cache_base_and_never_a_credential(self):
        """THE line, drawn here rather than left to the docstring, because twice now the
        wider version passed a reading and failed a review. `$HOME` exposed
        `~/.codex/auth.json` — the one credential every codex agent and the human's own
        CLI share, so a single bad write logs the whole fleet out. The XDG spec's four
        bases exposed `~/.config/gh/hosts.yml`, the gh OAuth token, and with it `gh pr
        create` for everybody. With `approval_policy = "never"` nobody sees either write,
        and codex has no `deny_roots` to express the exclusion (`unknown configuration
        field` under `--strict-config`), so the allow-list IS the protection: widening it
        back has to break a test, not just contradict a comment."""
        roots = [Path(r) for r in
                 self.config(self.write())["sandbox_workspace_write"]["writable_roots"]]
        self.assertNotIn(Path.home().resolve(), roots, roots)
        # `~/.config` as a WHOLE is the round-two finding; `~/.config/herdr`
        # is granted by name and is a socket directory, not a credential one.
        for kept in ("~/.codex", "~/.ssh", "~/.claude", "~/.config",
                     "~/.local/share", "~/.local/bin"):
            d = Path(kept).expanduser().resolve()
            self.assertFalse(any(d == r or d.is_relative_to(r) for r in roots
                                 if r != Path("/")),
                             f"{kept} is writable via {roots}")

    def test_a_cache_base_that_does_not_exist_is_not_granted(self):
        """bwrap refuses to bind a writable root that is not there and takes the whole
        spawn down with it — the same failure `write_home`'s `.switchboard` mkdir exists to
        avoid. A cache directory this machine has never used is also one no tool on it
        writes to, so dropping it costs nothing."""
        missing = Path(self.tmp.name) / "no-such-cache"
        with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(missing)}):
            self.assertNotIn(str(missing), codex._tool_state_roots())

    def test_auth_is_a_symlink_to_the_one_credential(self):
        """Decided, not incidental (Andrew, 2026-08-22): a copy would be a second
        credential per agent, stale the moment the human re-logs in. A private CODEX_HOME
        with neither 401s on every request — verified live."""
        src = self.repo / "real-auth.json"
        src.write_text("{}")
        with mock.patch.object(codex, "AUTH_FILE", str(src)):
            home = self.write()
        link = home / "auth.json"
        self.assertTrue(link.is_symlink())
        self.assertEqual(Path.readlink(link), src)

    def test_an_alternate_provider_reaches_a_different_api_on_the_same_binary(self):
        """VERIFIED LIVE, codex-cli 0.149.1 against DeepSeek: this exact file (plus the
        key in `DEEPSEEK_API_KEY`) started `codex exec`, which reported `provider:
        deepseek`, `model: deepseek-v4-flash`, and answered the prompt. What the test can
        pin is the file; the run is what says the file means anything.

        The plain-codex half is the regression guard and is why it is in the same test: a
        tier that names no alternate provider must produce the file it always did, with
        neither key in it."""
        home = self.write(model="deepseek-v4-flash", effort="low",
                          model_provider="deepseek")
        cfg = self.config(home)
        self.assertEqual(cfg["model"], "deepseek-v4-flash")
        self.assertEqual(cfg["model_provider"], "deepseek")
        block = cfg["model_providers"]["deepseek"]
        # The strings, from DeepSeek's own setup script rather than a guide — `chat` and
        # `deepseek-chat` are the dead combination, and their script rewrites the former.
        self.assertEqual(block["base_url"], "https://api.deepseek.com/")
        self.assertEqual(block["wire_api"], "responses")
        self.assertEqual(block["env_key"], "DEEPSEEK_API_KEY")
        # No `auth.json`: the provider brings its own key, and the human's ChatGPT
        # credential on this path cost 71,648 tokens against 10,364 for the same prompt.
        self.assertFalse((home / "auth.json").exists())

        plain = self.config(self.write(name="w3"))
        self.assertNotIn("model_provider", plain)
        self.assertNotIn("model_providers", plain)

    def test_a_repo_can_point_an_alternate_provider_somewhere_else(self):
        """Why the endpoint is settings and not Python. The base_url and the name of the
        environment variable holding the key are exactly what differs between one machine
        and the next — a proxy, a second account, a self-hosted gateway — so both layer
        like every other setting, PER KEY: overriding the URL leaves the wire protocol
        alone rather than emptying the block."""
        sw = self.repo / ".switchboard"
        sw.mkdir(exist_ok=True)
        (sw / "settings.toml").write_text(
            '[codex.deepseek.provider]\n'
            'base_url = "https://gateway.internal/deepseek/"\n'
            'env_key  = "OUR_DEEPSEEK_KEY"\n')
        cfg = self.config(self.write(model="deepseek-v4-pro", effort="high",
                                     model_provider="deepseek"))
        block = cfg["model_providers"]["deepseek"]
        self.assertEqual(block["base_url"], "https://gateway.internal/deepseek/")
        self.assertEqual(block["env_key"], "OUR_DEEPSEEK_KEY")
        self.assertEqual(block["wire_api"], "responses")     # merged, not replaced
        self.assertEqual(cfg["model"], "deepseek-v4-pro")    # any model, from the tier

    def test_a_provider_with_no_settings_section_fails_loudly(self):
        """The failure this replaces is a `model_provider` naming a provider codex was
        never given a block for — an unrecognisable startup error, in a pane nobody is
        watching, from a file the agent is told not to edit."""
        with self.assertRaises(codex.CodexHomeError) as cm:
            self.write(model="x", model_provider="nosuchthing")
        self.assertIn("codex.nosuchthing.provider", str(cm.exception))

    def test_a_provider_named_after_a_plain_codex_key_fails_by_name(self):
        """`[codex]` carries scalars of its own — `sandbox_mode`, `hook_timeout` — so a
        provider name that collides with one resolves to a str/int here, and the same
        `.get` that reads a section off a dict raised a bare `AttributeError` for it. The
        provider is named either way; only the message is under test."""
        with self.assertRaises(codex.CodexHomeError) as cm:
            self.write(model="x", model_provider="sandbox_mode")
        self.assertIn("sandbox_mode", str(cm.exception))

    def test_a_settings_key_with_a_dot_in_it_stays_one_key(self):
        """Keys are emitted quoted, not just values. Unquoted, `a.b = 1` is a DOTTED key:
        TOML reads it as table `a` with member `b`, so a header the settings file never
        asked for appears and the setting is not where codex looks for it. Contrived
        naming, but `http_headers`-adjacent keys and vendor options are where it would
        turn up."""
        sw = self.repo / ".switchboard"
        sw.mkdir(exist_ok=True)
        (sw / "settings.toml").write_text(
            '[codex.deepseek.provider]\n'
            '"x.y" = "in-the-block"\n'
            '[codex.deepseek.options]\n'
            '"p.q" = "beside-the-selection"\n')
        cfg = self.config(self.write(model="m", model_provider="deepseek"))
        self.assertEqual(cfg["model_providers"]["deepseek"]["x.y"], "in-the-block")
        self.assertEqual(cfg["p.q"], "beside-the-selection")
        self.assertNotIn("p", cfg)

    def test_the_hooks_block_wires_the_events_it_is_given(self):
        home = self.write(hooks={"Stop": "/bin/gate --db /x", "UserPromptSubmit": "/bin/a"})
        cfg = self.config(home)
        stop = cfg["hooks"]["Stop"][0]
        self.assertEqual(stop["matcher"], "*")
        self.assertEqual(stop["hooks"][0]["type"], "command")
        # Arguments survive the TOML quoting AND codex's own splitting — the second half
        # verified live: a hook command carrying `--db <path>` ran with that argv.
        self.assertEqual(stop["hooks"][0]["command"], "/bin/gate --db /x")
        self.assertEqual(cfg["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"],
                         "/bin/a")

    def test_a_restore_does_not_wipe_the_standing_instructions(self):
        """THE ONE THAT WOULD BITE SILENTLY. `restore` composes no prompts — Claude Code's
        `--resume` brings the system prompt back with the session — but codex re-reads
        `AGENTS.md` every turn, so writing an empty one here would restore an agent into
        its own context with no protocol at all."""
        home = self.write()
        before = (home / "AGENTS.md").read_text()
        self.write(prompts=[])
        self.assertEqual((home / "AGENTS.md").read_text(), before)
        # The rest of the home IS rewritten — a restore may be on a different tier.
        self.assertEqual(self.config(home)["model"], "gpt-5.5")

    def test_a_home_is_evidence_of_the_provider_and_goes_with_the_agent(self):
        """`is_codex_agent` asks the directory rather than re-resolving the row's tier: a
        tier is config that may since have been edited to mean something else, while the
        directory exists only because a codex spawn wrote it."""
        self.assertFalse(codex.is_codex_agent("w1", self.repo))
        self.write()
        self.assertTrue(codex.is_codex_agent("w1", self.repo))
        codex.forget_home("w1", self.repo)
        self.assertFalse(codex.is_codex_agent("w1", self.repo))

    def test_a_name_that_is_not_an_agent_name_is_refused(self):
        for bad in ("../escape", "", "a/b"):
            with self.subTest(name=bad), self.assertRaises(codex.CodexHomeError):
                codex.home_path(bad, self.repo)


class PrivateTmpTest(HomeFixture, unittest.TestCase):
    """A home under codex's own temp dir gets a TMPDIR that is not.

    What these pin is the SHAPE, and the shape is all the code decides. The behaviour
    behind it belongs to codex and was proved live instead (codex-cli 0.149.1, bug
    `2026-08-25-134902`): a per-agent `CODEX_HOME` under /tmp made codex decline to lay
    down `codex-linux-sandbox`, and every command in that agent died with `bwrap: execvp
    codex-linux-sandbox: No such file or directory`; the same home with `TMPDIR` pointed
    inside it ran the same command fine. No test here can fail that way — nothing in the
    suite runs bwrap — so a regression that drops the variable is caught by its absence
    and not by the failure it causes.

    The fixture's repo is a `tempfile.TemporaryDirectory`, so it IS under /tmp: these
    agents are exactly the case being fixed.
    """

    def test_a_home_inside_codex_s_temp_dir_gets_a_tmpdir_of_its_own(self):
        home = self.write()
        tmp = codex.private_tmp(home)
        self.assertIsNotNone(tmp)
        self.assertTrue(tmp.is_dir(), "must exist before the spawn: codex panics "
                                      "resolving a $TMPDIR that is not there")
        self.assertEqual(codex.spawn_env("w1", home)["TMPDIR"], str(tmp))
        # The whole point: codex refuses when the home is UNDER the temp dir, so the
        # temp dir must not be one of the home's ancestors. Inside it cannot be.
        self.assertNotIn(tmp, home.parents)

    def test_a_home_anywhere_else_keeps_the_tmpdir_it_inherited(self):
        """None in the normal case, deliberately: pointing TMPDIR into the store would
        put every temp file any tool writes on the repo's disk."""
        elsewhere = Path("/opt/repo/.git/agentflow/codex-homes/w1")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TMPDIR", None)
            self.assertIsNone(codex.private_tmp(elsewhere))
            self.assertNotIn("TMPDIR", codex.spawn_env("w1", elsewhere))

    def test_an_inherited_tmpdir_counts_as_the_temp_dir_too(self):
        """Codex reads `$TMPDIR` first and only falls back to /tmp, so a store under a
        TMPDIR that is not /tmp provokes the same refusal. The same home is left alone
        without it, which is what makes this about the variable and not the path."""
        home = Path("/opt/scratch/codex-homes/w1")
        with mock.patch.dict(os.environ, {"TMPDIR": "/opt/scratch"}):
            self.assertEqual(codex.private_tmp(home), home / codex.AGENT_TMP_DIRNAME)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TMPDIR", None)
            self.assertIsNone(codex.private_tmp(home))

    def test_an_empty_tmpdir_is_a_temp_dir_too_and_breaks_every_home(self):
        """`TMPDIR=` is not "unset": Rust reads `var_os`, so `std::env::temp_dir()` gets
        `Some("")` and codex refuses the aliases for a home ANYWHERE, then panics on the
        empty path. Any non-empty value cures it, so this is the one case where a home
        nowhere near /tmp still wants a tmp dir of its own."""
        elsewhere = Path("/opt/repo/.git/agentflow/codex-homes/w1")
        with mock.patch.dict(os.environ, {"TMPDIR": ""}):
            self.assertEqual(codex.private_tmp(elsewhere),
                             elsewhere / codex.AGENT_TMP_DIRNAME)
            self.assertEqual(codex.spawn_env("w1", elsewhere)["TMPDIR"],
                             str(elsewhere / codex.AGENT_TMP_DIRNAME))

    def test_a_home_anywhere_else_has_nothing_made_for_it_on_disk(self):
        """The other tests ask `private_tmp` and `spawn_env`; this one asks the disk,
        because the cost of getting it wrong is a directory appearing inside every
        production codex home. The fixture's repo is under /tmp and so cannot BE the
        elsewhere case, so `private_tmp` is stubbed to the None it returns there."""
        with mock.patch.object(codex, "private_tmp", return_value=None):
            home = self.write()
        self.assertFalse((home / codex.AGENT_TMP_DIRNAME).exists())


class BrokerSpawnEnvTest(unittest.TestCase):
    """`TMPDIR` is a codex thing, and the gate that keeps it one is in the broker.

    Claude Code has no such refusal — it is the same repo under the same /tmp, and the
    variable would be redirecting the temp files of a provider that never asked.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()      # under /tmp: the case that fires
        self.repo = _git_repo(Path(self.tmp.name))
        self.db = store.connect(path=self.repo / "state.db")
        self.b = Broker(self.db, FakeHerdrAPI(), repo=self.repo)

    def tearDown(self):
        self.db.close(); self.tmp.cleanup()

    def test_only_a_codex_spec_is_given_a_tmpdir(self):
        codex_env = self.b._spawn_env("w1", models.ModelSpec(
            tier="gpt-5.5", provider="codex", model="gpt-5.5", effort="medium"))
        self.assertIn("TMPDIR", codex_env)            # the repo really is under /tmp
        claude_env = self.b._spawn_env("w1", models.ModelSpec(
            tier="strong", provider="claude", model="opus", effort="high"))
        self.assertNotIn("TMPDIR", claude_env)
        self.assertNotIn("CODEX_HOME", claude_env)


class RolloutTest(HomeFixture, unittest.TestCase):
    SID = "01a02c19-22e8-7641-b219-cae9025f4f06"

    def rollout(self, name="w1", sid=None, day="2026/08/22") -> Path:
        sid = sid or self.SID
        d = codex.home_path(name, self.repo) / "sessions" / day
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"rollout-2026-08-22T17-50-40-{sid}.jsonl"
        p.write_text("")
        return p

    def test_a_session_id_is_found_by_filename_and_by_recency(self):
        """Both routes exist because the primary one is the hook payload and this is the
        fallback for a spawn whose hooks never fired — an untrusted codex hook is skipped
        silently, so that is a real case and not a hypothetical."""
        self.write()
        p = self.rollout()
        self.assertEqual(codex.newest_session_id("w1", self.repo), self.SID)
        self.assertEqual(codex.rollout_path("w1", self.SID, self.repo), p)
        self.assertIsNone(codex.rollout_path("w1", "no-such-id", self.repo))

    TUI_PROMPT = {"type": "event_msg",
                  "payload": {"type": "item_completed",
                              "item": {"type": "UserMessage",
                                       "content": [{"type": "text",
                                                    "text": "do the thing"}]}}}
    EXEC_PROMPT = {"type": "event_msg",
                   "payload": {"type": "user_message", "message": "do the thing"}}

    def test_a_delivered_task_is_confirmed_from_the_agent_s_own_rollout(self):
        """The spike found this the expensive way, twice. First there was no codex proof
        at all, so a task that landed on the first send was re-sent the full three times
        and done three times over — idempotent that time; a `git push` would not be. Then
        the proof read only the `exec`-mode record, which the TUI never writes, and the
        second spike did exactly the same thing again."""
        for shape in ("TUI_PROMPT", "EXEC_PROMPT"):
            with self.subTest(shape=shape):
                self.write()
                self.rollout().write_text(json.dumps(getattr(self, shape)) + "\n")
                self.assertTrue(
                    codex.task_arrived("w1", "do the thing", since=0, cwd=self.repo))
                self.assertFalse(
                    codex.task_arrived("w1", "some other task", since=0, cwd=self.repo))

    def test_only_a_submitted_message_counts_as_arrival(self):
        """The same text appears again in the assistant's reply and in any shell command
        that echoes it, and either would confirm a delivery that never happened."""
        self.write()
        self.rollout().write_text(json.dumps(
            {"type": "event_msg",
             "payload": {"type": "item_completed",
                         "item": {"type": "AgentMessage",
                                  "content": [{"type": "Text",
                                               "text": "do the thing"}]}}}) + "\n")
        self.assertFalse(codex.task_arrived("w1", "do the thing", since=0, cwd=self.repo))

    def test_the_prompt_is_found_however_busy_the_agent_has_been_since(self):
        """The nit that was a false negative with teeth. This used to read the tail 500
        records; codex writes one per tool call, per reasoning step and per token count,
        so a busy agent pushes its own submitted prompt out of any window between the send
        and the proof. The cost is not a missing line — `deliver` re-sends a task it cannot
        confirm, so the agent does the work twice."""
        self.write()
        noise = json.dumps({"type": "event_msg",
                            "payload": {"type": "token_count", "info": {}}}) + "\n"
        self.rollout().write_text(
            json.dumps(self.EXEC_PROMPT) + "\n" + noise * 2000)
        self.assertTrue(codex.task_arrived("w1", "do the thing", since=0, cwd=self.repo))

    def test_a_claude_agent_has_no_rollouts_to_find(self):
        self.assertIsNone(codex.newest_session_id("w1", self.repo))
        self.assertIsNone(codex.sessions_dir("w1", self.repo))


class RolloutRenderTest(unittest.TestCase):
    """`sb inspect`'s transcript view, on the other format.

    Codex writes an outer `{timestamp, type, payload}` envelope around `event_msg` and
    `response_item` records, which the Claude renderer drops on the floor — every record
    in a real rollout rendered to nothing before this. Every record below is copied from
    a real rollout produced by a live `codex exec` run.
    """

    def render(self, *records) -> str:
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "rollout.jsonl"
            p.write_text("\n".join(json.dumps(r) for r in records))
            return output.read_transcript(p, lines=50)

    def test_the_two_sides_of_a_turn_render(self):
        text = self.render(
            {"type": "session_meta", "payload": {"session_id": "x"}},
            {"type": "event_msg",
             "payload": {"type": "user_message", "message": "Say the single word PONG"}},
            {"type": "event_msg",
             "payload": {"type": "agent_message", "message": "PONG"}},
        )
        self.assertIn("user: Say the single word PONG", text)
        self.assertIn("assistant: PONG", text)
        # The meta record is noise for this purpose, exactly as Claude's summaries are.
        self.assertNotIn("session_meta", text)

    def test_the_tui_s_own_item_stream_is_what_is_read(self):
        """Records copied from a real spawn. The TUI writes `item_completed` and no
        `user_message`/`agent_message` event at all — reading only the `exec`-mode shapes
        is a viewer that shows an empty transcript for every agent switchboard spawns."""
        text = self.render(
            {"type": "event_msg",
             "payload": {"type": "item_completed",
                         "item": {"type": "UserMessage",
                                  "content": [{"type": "text", "text": "do the thing"}]}}},
            {"type": "event_msg",
             "payload": {"type": "item_completed",
                         "item": {"type": "AgentMessage",
                                  "content": [{"type": "Text", "text": "done it"}]}}},
        )
        self.assertIn("user: do the thing", text)
        self.assertIn("assistant: done it", text)

    def test_commands_and_edits_are_kept_and_reasoning_is_not(self):
        """Kept for the Claude renderer's reason: this is read when something has already
        gone wrong, and that is usually where the cause is. Reasoning is dropped for its
        other reason — it never reached the terminal either."""
        text = self.render(
            {"type": "event_msg",
             "payload": {"type": "item_completed",
                         "item": {"type": "CommandExecution",
                                  "command": ["/bin/zsh", "-lc", "ls"],
                                  "stdout": "a.txt", "exit_code": 0}}},
            {"type": "event_msg",
             "payload": {"type": "item_completed",
                         "item": {"type": "FileChange",
                                  "changes": {"/w/SPIKE.txt": {"type": "add"}}}}},
            {"type": "event_msg",
             "payload": {"type": "item_completed",
                         "item": {"type": "Reasoning", "summary_text": ["thinking"]}}},
        )
        self.assertIn("[exec]", text)
        self.assertIn("ls", text)
        self.assertIn("[result] a.txt", text)
        self.assertIn("[edit] /w/SPIKE.txt", text)
        self.assertNotIn("thinking", text)

    def test_a_claude_transcript_still_renders_the_claude_way(self):
        """The dispatch is per RECORD, and the two vocabularies share no `type` value —
        so nothing that worked before this can fall into the codex branch."""
        text = self.render(
            {"type": "user", "message": {"role": "user", "content": "hello"}},
            {"type": "assistant",
             "message": {"role": "assistant",
                         "content": [{"type": "text", "text": "hi"}]}},
        )
        self.assertIn("user: hello", text)
        self.assertIn("assistant: hi", text)


class CodexAgentPageTest(unittest.TestCase):
    """What `sb web` does differently for a Codex agent."""

    def test_a_turn_that_failed_shows_its_error_in_the_conversation(self):
        failed = {"type": "event_msg", "payload": {
            "type": "task_complete", "last_agent_message": None,
            "error": {"message": "The model is not supported.", "codex_error_info": "other"}}}
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "rollout.jsonl"
            p.write_text(json.dumps(failed) + "\n")
            entries = conversation.read(p, mock.Mock())["entries"]
        self.assertEqual([(e["title"], e["text"]) for e in entries],
                         [("Error", "The model is not supported.")])

    def test_stop_ends_the_turn_of_a_terminal_that_is_scrolled_up(self):
        scrolled, bottom = "row 9\n   ↓ Back to bottom · esc\n› Ask Codex", "row 9\n› Ask Codex"
        for agent, screen, keys in (("codex", scrolled, 2), ("codex", bottom, 1),
                                    ("claude", scrolled, 1)):
            h = mock.Mock()
            h.list_agents.return_value = [
                mock.Mock(pane_id="w1:p1", state=WORKING, raw={"agent": agent})]
            h.read_pane.side_effect = lambda pane, source: {"visible": screen}[source]
            self.assertTrue(agentpage.stop(h, "w1:p1"))
            self.assertEqual(h.pane_keys.call_args_list, [mock.call("w1:p1", "esc")] * keys)

    def test_stop_reaches_an_agent_at_a_menu_or_stuck_and_leaves_an_idle_one_alone(self):
        for state, stuck, pressed in (("blocked", False, True), ("idle", True, True),
                                      ("idle", False, False)):
            h = mock.Mock()
            h.list_agents.return_value = [
                mock.Mock(pane_id="w1:p1", state=state, raw={"agent": "claude"})]
            self.assertEqual(agentpage.stop(h, "w1:p1", stuck), pressed)
            self.assertEqual(h.pane_keys.called, pressed)


class CodexSpawnTest(unittest.TestCase):
    """What `agent start` is actually handed for a codex tier."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = _git_repo(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def start(self, spec, **kw) -> str:
        fake = FakeHerdr(ok({"agent": AGENT_JSON}))
        Herdr("herdr", runner=fake).start_agent(
            "w1", "w1:p9", prompts=["you are w1"], spec=spec, cwd=self.repo, **kw)
        return fake.argv()

    def spec(self, provider="codex"):
        return models.ModelSpec(tier="gpt-5.5", provider=provider,
                                model="gpt-5.5", effort="medium")

    def test_a_codex_spawn_passes_codex_flags_and_none_of_claude_s(self):
        """The seam, from the outside. Claude Code's five per-agent flags do not exist on
        `codex`, and passing one is a spawn that dies on an unknown argument."""
        argv = self.start(self.spec())
        self.assertIn("--kind codex", argv)
        self.assertIn("--dangerously-bypass-hook-trust", argv)
        # Loud rather than fail-open: an unrecognised key in a file WE wrote means codex
        # has moved on, and a silently ignored `hooks` block is a `sb done` gate that is
        # not there.
        self.assertIn("--strict-config", argv)
        for flag in ("--append-system-prompt-file", "--permission-mode", "--settings",
                     "--model", "--effort"):
            self.assertNotIn(flag, argv)

    def test_a_restore_becomes_the_resume_subcommand(self):
        """Codex has no `--resume` flag at all; `codex resume <SESSION_ID>` is a
        subcommand, and global options come before it per its own usage line."""
        argv = self.start(self.spec(), resume="01a0-thread-id")
        self.assertIn("resume 01a0-thread-id", argv)
        self.assertNotIn("--resume", argv)

    def test_a_deepseek_tier_reaches_the_written_config_as_its_provider(self):
        """THE JOIN, and the only one: `_codex_args` forwarding `spec.codex_provider` into
        `codex.write_home` is all that connects a resolved tier to the generated file.
        Both ends were already covered — models.py puts `codex_provider` on the spec,
        codex.py writes a provider block when handed one — and dropping the line between
        them left every one of those tests green while a `deepseek` agent spawned against
        OpenAI. So this drives the real path from the shipped tier to the file on disk.

        `global_config` points at a path that does not exist, the same guard test_models
        uses: a real ~/.config/switchboard/models.toml must not decide this.
        """
        spec = models.load(self.repo, global_config=self.repo / "nope.toml"
                           ).resolve("deepseek")
        self.start(spec)
        cfg = tomllib.loads(
            (codex.home_path("w1", self.repo) / "config.toml").read_text())
        self.assertEqual(cfg["model_provider"], "deepseek")
        self.assertIn("deepseek", cfg["model_providers"])
        self.assertEqual(cfg["model"], "deepseek-v4-flash")

    def test_a_tiers_context_budget_reaches_the_written_config(self):
        """The same JOIN the deepseek test above drives, for the other pair of tier keys.

        Both ends are covered on their own — models.py puts the budget on the spec,
        codex.py writes the keys when handed them — and the two lines of `_codex_args`
        between them are all that connects a resolved tier to the file. Dropping them
        leaves every other test green while a builder spawns on the model's default
        window, which is exactly the failure the budget exists to prevent and is invisible
        until that agent compacts at the wrong size.

        Drives the SHIPPED tier rather than a hand-built spec, so the numbers in
        `defaults/models.toml` are what reaches disk.
        """
        spec = models.load(self.repo, global_config=self.repo / "nope.toml"
                           ).resolve("gpt-luna-max-effort")
        self.start(spec)
        cfg = tomllib.loads(
            (codex.home_path("w1", self.repo) / "config.toml").read_text())
        self.assertEqual(cfg["model"], "gpt-6-luna")
        self.assertEqual(cfg["model_context_window"], 872000)
        self.assertEqual(cfg["model_auto_compact_token_limit"], 650000)

    def test_a_claude_spawn_is_untouched_by_any_of_it(self):
        """The other half of a seam is that the existing side does not move."""
        argv = self.start(models.ModelSpec(tier="strong", provider="claude",
                                           model="opus", effort="high"),
                          model_args=["--model", "opus", "--effort", "high"])
        self.assertIn("--kind claude", argv)
        self.assertIn("--append-system-prompt-file", argv)
        self.assertIn("--permission-mode", argv)
        self.assertIn("--model opus", argv)
        self.assertNotIn("--dangerously-bypass-hook-trust", argv)


class PaneEnvTest(unittest.TestCase):
    """`--env` on the three calls that CREATE a pane, and only those three.

    herdr fixes a pane's environment when its shell is launched and `agent start` has no
    `--env` at all, so anything the agent's process must see has to be decided before the
    pane exists. Verified live that a variable set this way survives into the subprocesses
    codex's own shell tool runs, which is where every `sb` verb an agent types runs.
    """

    def call(self, method, *args, **kw):
        fake = FakeHerdr(ok({"root_pane": {"pane_id": "w1:p2"},
                             "pane": {"pane_id": "w1:p2"},
                             "workspace": {"workspace_id": "w1"}}))
        getattr(Herdr("herdr", runner=fake), method)(*args, **kw)
        return fake.argv()

    def test_every_pane_creating_call_takes_env(self):
        env = {"SB_AGENT": "w1", "CODEX_HOME": "/store/codex-homes/w1"}
        for method, args in (("create_tab", ()),
                             ("create_workspace", ("w1",)),
                             ("split_pane", ("w1:p1",))):
            with self.subTest(method=method):
                argv = self.call(method, *args, env=env)
                self.assertIn("--env SB_AGENT=w1", argv)
                self.assertIn("--env CODEX_HOME=/store/codex-homes/w1", argv)

    def test_no_env_means_no_flags(self):
        self.assertNotIn("--env", self.call("create_tab"))

    def test_a_key_that_would_become_a_different_variable_is_refused(self):
        """A `=` in the VALUE is fine — herdr's own split is unambiguous — and a `=` in
        the key would silently set something else."""
        with self.assertRaises(ValueError):
            self.call("create_tab", env={"A=B": "c"})


class DelegateOntoCodexTest(unittest.TestCase):
    """The end a person actually types: `sb delegate --model gpt-5.5`.

    No new CLI surface — `--model` already takes any tier name and the tier table does
    the rest. What has to be true is that the spawn carries the SPEC (there are no flags
    to carry) and that the pane knows where the agent's home is before codex starts.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = _git_repo(Path(self.tmp.name))
        env = mock.patch.dict(
            os.environ, {"SWITCHBOARD_MODELS_CONFIG": str(self.repo / "none.toml")})
        env.start()
        self.addCleanup(env.stop)
        self.db = store.connect(path=self.repo / "state.db")
        self.h = FakeHerdrAPI()
        self.b = Broker(self.db, self.h, repo=self.repo)

    def tearDown(self):
        self.db.close(); self.tmp.cleanup()

    def test_the_spawn_carries_the_spec_and_none_of_claude_s_flags(self):
        self.b.delegate("t", topic="t", role="worker", model="gpt-5.5", me="orch")
        started = self.h.started[0]
        self.assertEqual(started["model_args"], [])
        self.assertEqual(started["provider"], "codex")
        self.assertEqual(started["model"], "gpt-5.5")

    def test_the_pane_learns_the_home_before_the_agent_starts(self):
        name = self.b.delegate("t", topic="t", role="worker", model="gpt-5.5", me="orch")
        typed = " ".join(cmd for _, cmd in self.h.pane_prompts)
        self.assertIn(f"export SB_AGENT={name}", typed)
        self.assertIn(f"export CODEX_HOME=", typed)
        self.assertIn(f"codex-homes/{name}", typed)

    def test_cleanup_leaves_the_home_where_it_is(self):
        """The closing contract: *closing costs only the pane — session, summary, messages
        and transcript survive, and `sb restore` brings an agent back*. For a codex agent
        all three of those are in the home: the rollouts are the transcript, and
        `AGENTS.md` is the protocol a resumed session re-reads every turn. Deleting it
        here — which an earlier draft did, beside the prompt file — would make a
        cleaned-up codex agent unrestorable and unreadable."""
        name = self.b.delegate("t", topic="t", role="worker", model="gpt-5.5", me="orch")
        # Written by hand: the home is built inside the ADAPTER (`Herdr._codex_args`), so
        # a fake herdr never makes one. What is under test here is the teardown.
        codex.write_home(name, prompts=["p"], worktree=str(self.repo), cwd=self.repo)
        store.set_state(self.db, name, "done")
        self.b.cleanup([name])
        self.assertTrue(codex.is_codex_agent(name, self.repo))


class ReusedNameTest(unittest.TestCase):
    """A top-level name is a PLACE, not a session — so a stale home must not follow it.

    `is_codex_agent` asks the directory rather than the tier, deliberately: a tier's
    provider is whatever the model table says it means today. But `sb start --name` may be
    typed again after the first agent under that name has ended, and `_reopen_name` deletes
    the row so it can be. Left behind, the home makes the NEXT agent under that name look
    like a codex one — a claude top handed the codex proof (delivered three times, never
    confirmed) and a session id nothing records.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = _git_repo(Path(self.tmp.name))
        env = mock.patch.dict(
            os.environ, {"SWITCHBOARD_MODELS_CONFIG": str(self.repo / "none.toml")})
        env.start()
        self.addCleanup(env.stop)
        self.db = store.connect(path=self.repo / "state.db")
        self.b = Broker(self.db, FakeHerdrAPI(), repo=self.repo)

    def tearDown(self):
        self.db.close(); self.tmp.cleanup()

    def _ended_codex_top(self, name="general"):
        store.create_agent(self.db, name=name, role="main", cwd=str(self.repo),
                           is_top=True, tier="gpt-5.5")
        codex.write_home(name, prompts=["p"], worktree=str(self.repo), cwd=self.repo)
        store.set_state(self.db, name, "done")
        self.assertTrue(codex.is_codex_agent(name, self.repo))
        return name

    def test_reopening_a_top_name_takes_the_home_with_the_row(self):
        name = self._ended_codex_top()
        self.b._reopen_name(name)
        self.assertFalse(codex.is_codex_agent(name, self.repo))

    def test_the_husk_of_a_failed_codex_spawn_does_not_outlive_its_name(self):
        """The other place a row is deleted so the name can be claimed again — a spawn
        that died leaves a `failed` row with no pane and no session, and the home its
        adapter had already written."""
        name = "w1"
        store.create_agent(self.db, name=name, role="worker", parent="orch",
                           cwd=str(self.repo), tier="gpt-5.5")
        store.set_state(self.db, name, "failed")
        codex.write_home(name, prompts=["p"], worktree=str(self.repo), cwd=self.repo)
        self.assertTrue(self.b._spawn_husk(name))
        self.b._release_name(name)
        self.assertFalse(codex.is_codex_agent(name, self.repo))
        self.assertIsNone(store.get_agent(self.db, name))

    def test_cleanup_still_leaves_a_live_name_s_home_alone(self):
        """The contract this must not break: closing costs only the pane, and for codex
        the transcript and the standing instructions are both inside the home."""
        name = self._ended_codex_top("cx")
        self.b.cleanup([name])
        self.assertTrue(codex.is_codex_agent(name, self.repo))


class CodexDeliveryProofTest(unittest.TestCase):
    """The proof is asked in three places; all three must ask the right provider.

    A proof that can only ever answer no is worse than none: `deliver` re-sends until it
    is confirmed, so an interrupt that landed on the first send is typed three times and
    then raised as `Undeliverable` anyway — the store row stays unread and the agent
    reads it a fourth time out of its inbox. Only the spawn site had the codex branch;
    these pin the other two, through the single `_task_arrived` they now share.
    """

    TASK = "do the thing"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = _git_repo(Path(self.tmp.name))
        env = mock.patch.dict(
            os.environ, {"SWITCHBOARD_MODELS_CONFIG": str(self.repo / "none.toml")})
        env.start()
        self.addCleanup(env.stop)
        self.db = store.connect(path=self.repo / "state.db")
        self.h = FakeHerdrAPI()
        self.b = Broker(self.db, self.h, repo=self.repo)

    def tearDown(self):
        self.db.close(); self.tmp.cleanup()

    def _codex_agent(self, name="cx", *, arrived: str = "") -> str:
        """A real home with a real rollout — the same evidence the live proof reads."""
        codex.write_home(name, prompts=["p"], worktree=str(self.repo), cwd=self.repo)
        store.create_agent(self.db, name=name, role="worker", parent="orch",
                        cwd=str(self.repo))
        if arrived:
            d = codex.home_path(name, self.repo) / "sessions" / "2026/08/22"
            d.mkdir(parents=True, exist_ok=True)
            (d / "rollout-2026-08-22T17-50-40-01a02c19-22e8-7641-b219-cae9025f4f06.jsonl"
             ).write_text(json.dumps(
                 {"type": "event_msg",
                  "payload": {"type": "user_message", "message": arrived}}) + "\n")
        return name

    def test_an_interrupt_to_a_codex_agent_is_proved_from_its_rollout(self):
        """`_deliver_interrupt`, the `sb tell --interrupt` path. Its cwd IS recorded, so
        before this it installed a claude-shaped proof rather than none — the trap its own
        docstring describes for the no-cwd case."""
        name = self._codex_agent(arrived=self.TASK)
        self.b._deliver_interrupt(name, self.TASK)
        who, proof = self.h.proofs[-1]
        self.assertEqual(who, name)
        self.assertIsNotNone(proof)
        self.assertTrue(proof(0))
        # And it is the TEXT that confirms, not merely the home existing.
        self.b._deliver_interrupt(name, "something else entirely")
        self.assertFalse(self.h.proofs[-1][1](0))

    def test_a_slow_codex_spawn_is_not_stamped_failed(self):
        """`_took_a_turn`'s first and strongest question, asked when a spawn's delivery
        deadline expired. Claude-only, it always answered no for a codex agent, leaving a
        working agent to the two weaker signals."""
        name = self._codex_agent(arrived=self.TASK)
        self.assertIn("transcript",
                      self.b._took_a_turn(name, task=self.TASK, cwd=str(self.repo),
                                          since=0) or "")

    def test_a_claude_agent_is_still_read_from_its_cwd(self):
        """The other half: no home, so the claude reader is what answers — and a codex
        home belonging to nobody of that name must not change that."""
        store.create_agent(self.db, name="cl", role="worker", parent="orch",
                        cwd=str(self.repo))
        with mock.patch.object(output, "task_arrived", return_value=True) as m:
            self.assertTrue(self.b._task_arrived("cl", str(self.repo), self.TASK, 0))
        m.assert_called_once()
        self.assertEqual(m.call_args[0][0], str(self.repo))


class StartOnCodexTest(unittest.TestCase):
    """`sb start --model <tier>` — net-new plumbing, for any provider.

    `sb start` has never had a say in what the dispatcher it makes runs on: `_top` took no
    model at all, so a top was always whatever the `main` role's tier said.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = _git_repo(Path(self.tmp.name))
        env = mock.patch.dict(
            os.environ, {"SWITCHBOARD_MODELS_CONFIG": str(self.repo / "none.toml")})
        env.start()
        self.addCleanup(env.stop)
        self.db = store.connect(path=self.repo / "state.db")
        self.h = FakeHerdrAPI()
        self.h.list_agents = lambda: []
        self.h.focus = lambda n: None
        self.b = Broker(self.db, self.h, repo=self.repo)

    def tearDown(self):
        self.db.close(); self.tmp.cleanup()

    def test_a_top_can_be_started_on_a_codex_tier(self):
        name = self.b.start(name="general", task="do a thing", model="gpt-5.5")
        started = self.h.started[0]
        self.assertEqual(started["provider"], "codex")
        self.assertEqual(started["model_args"], [])
        # Recorded on the row, not re-derived: `restore` has only the row to work from,
        # and re-resolving the tier from the role alone is what silently dropped this
        # override on an agent's second life.
        self.assertEqual(store.get_agent(self.db, name)["tier"], "gpt-5.5")

    def test_the_workspace_is_created_with_the_environment(self):
        """A top's pane comes from `workspace create`, not from `_tab_for`, so that is
        where its environment has to be set."""
        self.b.start(name="general", task="t", model="gpt-5.5")
        env = self.h.workspace_envs[-1]
        self.assertEqual(env.get("SB_AGENT"), "general")
        self.assertTrue(env.get("CODEX_HOME", "").endswith("codex-homes/general"), env)

    def test_no_model_is_still_the_role_s_own_tier(self):
        self.b.start(name="general", task="t")
        self.assertEqual(self.h.started[0]["provider"], "claude")
        self.assertIsNone(store.get_agent(self.db, "general")["tier"])


class ModelsListingTest(unittest.TestCase):
    """`sb models` has to tell the truth about a codex tier.

    The listing shows the flags a tier reaches the provider CLI with, and a codex tier has
    none — which would print as "(provider default)", saying the exact opposite of what is
    true: it has a model and an effort, they just travel in the agent's private home.
    """

    def test_a_codex_tier_shows_its_model_and_effort_and_where_they_go(self):
        line = _models_line("gpt-5.5")
        self.assertIn("gpt-5.5", line)
        self.assertIn("medium", line)
        self.assertNotIn("(provider default)", line)

    def test_a_tier_that_really_defers_still_says_so(self):
        # `standard`, not `default`: `default` pins an id now, and `standard` is the tier
        # that still means "whatever the provider CLI picks".
        self.assertIn("(provider default)", _models_line("standard"))


def _models_line(tier: str) -> str:
    """The one line `sb models` prints for a tier."""
    import argparse
    import contextlib
    import io
    from switchboard import cli
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        cli._dispatch(argparse.Namespace(cmd="models", json=False),
                      _StubBroker(None), None, None)
    return next(ln for ln in out.getvalue().splitlines() if ln.split()[:1] == [tier])


class WhoamiByNameTest(unittest.TestCase):
    """`SB_AGENT` as an identity signal.

    Better than either of the two it joins: `CLAUDE_CODE_SESSION_ID` is one provider's
    variable and codex sets no equivalent at all, and `HERDR_PANE_ID` names a pane, which
    herdr recycles once a pane closes. This names the agent.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = _git_repo(Path(self.tmp.name))
        self.db = store.connect(path=self.repo / "state.db")
        self.b = Broker(self.db, FakeHerdrAPI(), repo=self.repo)
        store.create_agent(self.db, name="w1", role="worker", pane_id="w1:p9")

    def tearDown(self):
        self.db.close(); self.tmp.cleanup()

    def test_an_agent_named_in_the_environment_resolves(self):
        with mock.patch.dict(os.environ, {"SB_AGENT": "w1"}, clear=True):
            self.assertEqual(self.b.whoami(), "w1")

    def test_a_name_this_store_never_heard_of_is_not_an_agent_of_ours(self):
        """Checked against the store rather than trusted. An `SB_AGENT` naming an agent
        this store has no row for is a clone's agent — which `cli._agent_caller` catches
        separately, off the same variable, and refuses."""
        with mock.patch.dict(os.environ, {"SB_AGENT": "stranger"}, clear=True):
            self.assertEqual(self.b.whoami(), HUMAN)
        from switchboard import cli
        with mock.patch.dict(os.environ, {"SB_AGENT": "stranger"}, clear=True):
            self.assertIsNotNone(cli._agent_caller(HUMAN))


if __name__ == "__main__":
    unittest.main()

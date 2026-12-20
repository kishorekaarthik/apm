"""APMLifecycle: a local-bundle install that fails after its deploy leaves nothing (#7290).

PROMISE: P-INV-I7 -- a failed command preserves state: ``apm install -g <bundle>``
that fails after it deployed the bundle's hooks and skills (the MCP stage
cannot write a target's config) exits non-zero and leaves HOME as it found it:
no skill, no live hook, no hook record, no receipt that claims a file.
PROMISE: P-INV-I8 -- an MCP config path that is not a regular file (a FIFO, a link
to one) is refused by name before APM opens it: the install returns, exits 1, and
leaves the tree byte-identical (source: #7290 record cell (g)).
PROMISE: P-INV-I1 -- the lockfile matches the deployed files: a failure that
records no lockfile row leaves no deployed file and no "created" receipt.
CELL: OP=install SRC=local-bundle PRIM={hook, skill, mcp} SCOPE={user, project}
      TGT=every MCP-capable KNOWN_TARGETS value
      FAULT={MCP config path is a folder, MCP stage fails, org-policy refusal
      after the hook write, interrupt before the MCP stage}
OWNER: install/transaction.py ``_local_bundle_journal`` (the local-bundle deploy
journal), settled through install/transaction_journal.py ``bind_bundle_journal``.

Red on main bb21d378: the failed install exits 1 but keeps the bundle's skills,
its hook config (live), the hook script, the per-file hook record and the
config-file receipts that claim them "created", with no lockfile row.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from apm_cli.factory import ClientFactory
from apm_cli.integration.targets import KNOWN_TARGETS
from tests.lifecycle import driver
from tests.utils.apm_lifecycle_runner import ApmLifecycleRunner, CommandResult
from tests.utils.isolated_apm_environment import IsolatedApmEnvironment

pytestmark = [
    pytest.mark.integration,
    pytest.mark.e2e,
    pytest.mark.requires_apm_binary,
    pytest.mark.skipif(os.name == "nt", reason="POSIX signals and paths"),
    pytest.mark.promise("P-INV-I7", "P-INV-I1", "P-INV-I8"),
]

_KILL_HOOK = Path(__file__).with_name("_deploy_kill")
_NAME = "nb-hooked"
_MCP_STAGE = "apm_cli.install.local_bundle_handler:_wire_legacy_bundle_mcp_servers"
_RESTORED = "Deployed files restored to their previous state."


def _mcp_targets() -> list[str]:
    """Registry targets whose MCP adapter writes at user scope."""
    return [
        name
        for name in sorted(KNOWN_TARGETS)
        if name in ClientFactory.supported_clients()
        and ClientFactory.create_client(name).supports_user_scope
    ]


def _evidence(result: CommandResult | subprocess.CompletedProcess) -> str:
    command = getattr(result, "command", getattr(result, "args", None))
    return (
        f"command={command!r}\nexit={result.returncode}\n"
        f"stdout={result.stdout!r}\nstderr={result.stderr!r}"
    )


def _write(path: Path, text: str, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="ascii")
    if mode is not None:
        path.chmod(mode)


class _World:
    """One hermetic HOME (and project), a packed hooked MCP bundle, one target."""

    def __init__(self, tmp_path: Path, binary: Path, target: str, *, user: bool = True) -> None:
        self.isolated = IsolatedApmEnvironment.create(tmp_path / "w", base_env=dict(os.environ))
        self.env = self.isolated.subprocess_env()
        self.env["APM_NON_INTERACTIVE"] = "1"
        self.runner = ApmLifecycleRunner((str(binary),), timeout_seconds=180)
        self.home = self.isolated.home
        self.target = target
        self.bundle = self._pack()
        if user:
            _write(self.home / ".apm/apm.yml", f"name: user\nversion: 1.0.0\ntargets: [{target}]\n")
            self.cwd = self.home
            self.args = ("install", "-g", "--target", target, str(self.bundle))
        else:
            self.cwd = self.isolated.work_root / "project"
            _write(self.cwd / "apm.yml", f"name: p\nversion: 1.0.0\ntargets: [{target}]\n")
            self.args = ("install", "--target", target, str(self.bundle))
        self.roots = (self.home,) if user else (self.cwd, self.home)

    def _pack(self, lsp: dict | None = None, **server_fields: object) -> Path:
        """Author ``nb-hooked`` (two skills, a SessionStart hook, one MCP server), pack it.

        *server_fields* replace the server's own fields (``args``, ``targets``); *lsp*
        adds a ``.lsp.json`` of those LSP servers."""
        src = self.isolated.work_root / "src"
        if lsp is not None:
            _write(src / ".lsp.json", json.dumps(lsp))
        _write(src / ".apm/skills/s/SKILL.md", "---\nname: s\ndescription: hooked\n---\nS.\n")
        _write(src / ".apm/skills/t/SKILL.md", "---\nname: t\ndescription: second\n---\nT.\n")
        _write(src / "scripts/start.sh", "#!/bin/sh\necho hi\n", 0o755)
        hook = {"type": "command", "command": "${CLAUDE_PLUGIN_ROOT}/scripts/start.sh"}
        _write(
            src / ".apm/hooks/start.json",
            json.dumps({"hooks": {"SessionStart": [{"hooks": [hook]}]}}),
        )
        server = {
            "name": f"{_NAME}-mcp",
            "registry": False,
            "transport": "stdio",
            "command": "node",
            "args": ["server.js"],
            **server_fields,
        }
        _write(
            src / "apm.yml",
            f"name: {_NAME}\nversion: 1.0.0\nlicense: MIT\ndescription: d\ntargets: [claude]\n"
            f"dependencies:\n  apm: []\n  mcp:\n    - {json.dumps(server)}\n",
        )
        packed = self.runner.run(
            ("pack", "--format", "claude-plugin", "-o", str(src / "dist")),
            cwd=src,
            env=self.env,
            scenario_id="pack",
        )
        assert packed.returncode == 0, _evidence(packed)
        (bundle,) = sorted((src / "dist").iterdir())
        return bundle

    def mcp_config(self, *, user: bool = True) -> Path:
        """The target's MCP config path under this HOME (or this project)."""
        saved = {key: os.environ.get(key) for key in ("HOME", "CODEX_HOME")}
        os.environ["HOME"] = str(self.home)
        if self.env.get("CODEX_HOME"):
            os.environ["CODEX_HOME"] = self.env["CODEX_HOME"]
        else:
            os.environ.pop("CODEX_HOME", None)
        try:
            client = ClientFactory.create_client(
                self.target, project_root=self.home if user else self.cwd, user_scope=user
            )
            return Path(client.peek_config_path())
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    def state(self) -> dict[str, str]:
        """relpath -> sha256, ``<dir>`` or ``-> target`` of every scope root, receipts
        included; APM's per-run lifecycle bookkeeping and caches are not state."""
        found: dict[str, str] = {}
        for index, root in enumerate((*self.roots, *self._extra_roots())):
            for path in sorted(root.rglob("*")):
                rel = path.relative_to(root).as_posix()
                if rel.split("/")[0] in {"Library", ".cache"}:
                    continue
                if rel.endswith(".apm-lifecycle.lock"):
                    continue
                if rel == ".apm-local" or rel.startswith(".apm-local/"):
                    continue  # the user-scope lifecycle lock's folder and run id
                key = f"{index}:{rel}"
                if path.is_symlink():
                    found[key] = f"-> {os.readlink(path)}"
                elif path.is_dir():
                    found[key] = "<dir>"
                elif not path.is_file():
                    found[key] = "<special>"  # a FIFO is never opened here
                else:
                    found[key] = hashlib.sha256(path.read_bytes()).hexdigest()
        return found

    def _extra_roots(self) -> tuple[Path, ...]:
        relocated = self.env.get("CODEX_HOME")
        if relocated and not Path(relocated).is_relative_to(self.home):
            return (Path(relocated),)
        return ()

    def run(self, *extra: str) -> CommandResult:
        return self.runner.run(
            (*self.args, *extra), cwd=self.cwd, env=self.env, scenario_id=" ".join(extra)
        )

    def faulted(self, **seams: str) -> subprocess.CompletedProcess:
        """The install on the engine with #7283's fault seams set."""
        env = {**self.env, **seams}
        env["PYTHONPATH"] = os.pathsep.join(
            part for part in (str(_KILL_HOOK), env.get("PYTHONPATH", "")) if part
        )
        return subprocess.run(
            (*driver.driver_command("engine"), *self.args),
            cwd=self.cwd,
            env=driver.driver_env(env, "engine"),
            capture_output=True,
            text=True,
            timeout=180,
        )


def _claimed_files(home: Path) -> list[Path]:
    """Every file a deployment receipt names as created or written by APM."""
    receipts = home / ".apm" / "deployment-receipts"
    claimed: list[Path] = []

    def walk(node: object) -> None:
        if isinstance(node, dict):
            if node.get("origin") == "created" and isinstance(node.get("path"), str):
                claimed.append(Path(node["path"]))
            if isinstance(node.get("config"), str) and "runtime" in node:
                claimed.append(Path(node["config"]))
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    for receipt in sorted(receipts.rglob("*.json")) if receipts.is_dir() else ():
        walk(json.loads(receipt.read_text(encoding="utf-8")))
    return claimed


@pytest.mark.parametrize("target", _mcp_targets())
def test_a_bundle_install_whose_mcp_config_is_a_folder_leaves_home_as_it_was(
    tmp_path: Path, apm_binary_path: Path, target: str
) -> None:
    """The MCP stage could not write the target's config (a folder sits at its path): the
    install and its dry run refuse alike before any write, HOME is byte-identical, and
    the printed remedy then installs cleanly."""
    world = _World(tmp_path, apm_binary_path, target)
    config = world.mcp_config()
    config.mkdir(parents=True)
    before = world.state()

    planned = world.run("--dry-run")
    failed = world.run()

    # The preview reports what the install would decide and keeps its exit code 0, as
    # "Would be blocked by policy" does; the install refuses before its first write.
    failure = f"MCP configuration failed for selected runtime(s): {_NAME}-mcp ({target})."
    planned_said = planned.stdout + planned.stderr
    assert planned.returncode == 0, _evidence(planned)
    assert f"Would fail: {failure}" in " ".join(planned_said.split()), _evidence(planned)
    for result in (planned, failed):
        said = result.stdout + result.stderr
        assert "Traceback" not in said, _evidence(result)
        assert "it is a directory, not a regular file. APM left it unchanged." in said, said
        assert _RESTORED not in said, _evidence(result)  # nothing was written to put back
    assert failed.returncode == 1, _evidence(failed)
    assert failure in " ".join((failed.stdout + failed.stderr).split()), _evidence(failed)
    assert world.state() == before, _evidence(failed)
    assert not (world.home / ".apm" / "apm.lock.yaml").exists(), _evidence(failed)
    assert _claimed_files(world.home) == [], _evidence(failed)

    # The printed remedy: fix the runtime MCP config, rerun the original command.
    said = failed.stdout + failed.stderr
    assert "rerun the original install command, retaining --global" in said, said
    config.rmdir()
    fixed = world.run()
    assert fixed.returncode == 0, _evidence(fixed)
    assert config.is_file(), _evidence(fixed)
    assert f"{_NAME}-mcp" in config.read_text(encoding="utf-8"), _evidence(fixed)
    lock = (world.home / ".apm" / "apm.lock.yaml").read_text(encoding="utf-8")
    assert _NAME in lock, lock
    claimed = _claimed_files(world.home)
    assert claimed and all(path.exists() for path in claimed), claimed

    settled = world.state()
    again = world.run()
    assert again.returncode == 0, _evidence(again)
    assert world.state() == settled, _evidence(again)


@pytest.mark.parametrize("placement", ["within-home", "outside-home"])
def test_a_failed_bundle_install_under_a_relocated_codex_home_leaves_both_roots(
    tmp_path: Path, apm_binary_path: Path, placement: str
) -> None:
    """CODEX_HOME away from ~/.codex, inside HOME or outside it: the same failure leaves
    HOME and CODEX_HOME as they were."""
    world = _World(tmp_path, apm_binary_path, "codex")
    if placement == "within-home":
        relocated = world.home / "elsewhere" / "codex-root"
    else:
        relocated = tmp_path / "outside" / "codex-root"
        assert not relocated.is_relative_to(world.home), relocated
    relocated.mkdir(parents=True)
    world.env["CODEX_HOME"] = str(relocated)
    config = world.mcp_config()
    assert config.is_relative_to(relocated), config
    config.mkdir()
    before = world.state()

    failed = world.run()

    assert failed.returncode == 1, _evidence(failed)
    assert world.state() == before, _evidence(failed)
    assert _claimed_files(world.home) == [], _evidence(failed)
    assert sorted(path.name for path in relocated.iterdir()) == ["config.toml"], _evidence(failed)

    # The MCP stage failing after the hook and skill writes leaves both roots too.
    config.rmdir()
    before = world.state()
    stopped = world.faulted(APM_TEST_FAIL_PHASE=_MCP_STAGE)
    assert stopped.returncode != 0, _evidence(stopped)
    assert _RESTORED in stopped.stdout + stopped.stderr, _evidence(stopped)
    assert world.state() == before, _evidence(stopped)
    assert _claimed_files(world.home) == [], _evidence(stopped)


@pytest.mark.parametrize(
    "seams",
    [
        {"APM_TEST_FAIL_PHASE": _MCP_STAGE},
        {"APM_TEST_REFUSE_AFTER": "SKILL.md"},
        {"APM_TEST_INTERRUPT_PHASE": f"{_MCP_STAGE}:before"},
    ],
    ids=["mcp-stage-fails", "refused-after-a-skill-write", "interrupted-before-mcp"],
)
@pytest.mark.parametrize("target", _mcp_targets())
def test_a_bundle_install_stopped_after_its_hook_and_skill_writes_leaves_the_scope(
    tmp_path: Path, apm_binary_path: Path, target: str, seams: dict[str, str]
) -> None:
    """Stopped after the hook and skill writes (a failing MCP stage, an org-policy
    refusal, an interrupt), the -g install fails and leaves HOME byte-identical."""
    world = _World(tmp_path, apm_binary_path, target)
    before = world.state()

    stopped = world.faulted(**seams)

    assert stopped.returncode != 0, _evidence(stopped)
    assert "Traceback" not in stopped.stdout, _evidence(stopped)
    assert world.state() == before, _evidence(stopped)
    assert _claimed_files(world.home) == [], _evidence(stopped)


def test_a_clean_bundle_install_and_its_dry_run_are_unchanged(
    tmp_path: Path, apm_binary_path: Path
) -> None:
    """Control: the dry run writes nothing and names every file the install writes;
    the install succeeds, every receipt claim is on disk, and a rerun is a no-op."""
    world = _World(tmp_path, apm_binary_path, "copilot")
    before = world.state()

    planned = world.run("--dry-run")

    assert planned.returncode == 0, _evidence(planned)
    assert world.state() == before, _evidence(planned)
    installed = world.run()
    assert installed.returncode == 0, _evidence(installed)
    assert _RESTORED not in installed.stdout, _evidence(installed)
    after = world.state()
    written = sorted(
        key.split(":", 1)[1]
        for key, value in after.items()
        if value != "<dir>"
        and before.get(key) != value
        and not key.split(":", 1)[1].startswith(".apm/")
    )
    assert written, after
    assert all(path in planned.stdout for path in written), (written, planned.stdout)
    claimed = _claimed_files(world.home)
    assert claimed and all(path.exists() for path in claimed), claimed
    again = world.run()
    assert again.returncode == 0, _evidence(again)
    assert world.state() == after, _evidence(again)


_GUARD_SECONDS = 90  # a blocked read on the FIFO fails the cell instead of hanging CI


# The linked shape is the -g dotfiles layout only: project scope refuses every link.
@pytest.mark.parametrize(
    ("user", "shape"),
    [(True, "fifo"), (True, "linked-fifo"), (False, "fifo")],
    ids=["user-fifo", "user-linked-fifo", "project-fifo"],
)
@pytest.mark.parametrize("target", _mcp_targets())
def test_an_mcp_config_that_is_a_fifo_is_refused_before_it_is_opened(
    tmp_path: Path, apm_binary_path: Path, target: str, user: bool, shape: str
) -> None:
    """A FIFO at the target's MCP config path (or a -g link to one) is named and left
    alone: the install returns, exits 1, and the tree is byte-identical. The printed
    remedy then installs: the FIFO replaced with a regular file, or the link removed."""
    world = _World(tmp_path, apm_binary_path, target, user=user)
    world.runner = ApmLifecycleRunner((str(apm_binary_path),), timeout_seconds=_GUARD_SECONDS)
    config = world.mcp_config(user=user)
    config.parent.mkdir(parents=True, exist_ok=True)
    if not user:  # a project opts in to its target's folder (OpenCode needs .opencode/)
        (world.cwd / KNOWN_TARGETS[target].root_dir).mkdir(exist_ok=True)
    if shape == "fifo":
        os.mkfifo(config)
    else:
        fifo = world.home / "dotfiles" / config.name
        fifo.parent.mkdir(parents=True, exist_ok=True)
        os.mkfifo(fifo)
        config.symlink_to(fifo)
    before = world.state()

    refused = world.run()

    said = refused.stdout + refused.stderr
    assert refused.returncode == 1, _evidence(refused)
    assert "Traceback" not in said, _evidence(refused)
    assert "it is a FIFO, not a regular file. APM left it unchanged." in said, _evidence(refused)
    assert "Replace it with a regular file or remove it, then retry." in said, _evidence(refused)
    assert world.state() == before, _evidence(refused)
    assert _claimed_files(world.home) == [], _evidence(refused)

    # The printed remedy: replace the FIFO with a regular file, or remove the link.
    config.unlink()
    if shape == "fifo":  # an empty document of the config's format
        config.write_text("{}\n" if config.suffix.startswith(".json") else "", encoding="utf-8")
    fixed = world.run()
    assert fixed.returncode == 0, _evidence(fixed)
    assert config.is_file() and not config.is_symlink(), _evidence(fixed)
    assert f"{_NAME}-mcp" in config.read_text(encoding="utf-8"), _evidence(fixed)
    settled = world.state()
    again = world.run()
    assert again.returncode == 0, _evidence(again)
    assert world.state() == settled, _evidence(again)


def _targets_without_mcp() -> list[str]:
    """Registry targets no MCP adapter serves: a bundle's servers have nowhere to go."""
    return sorted(
        name
        for name in set(KNOWN_TARGETS) - set(ClientFactory.supported_clients())
        if not KNOWN_TARGETS[name].requires_flag  # an experimental target needs its flag
    )


@pytest.mark.parametrize("user", [True, False], ids=["user", "project"])
@pytest.mark.parametrize("target", _targets_without_mcp())
def test_a_bundle_whose_servers_no_target_accepts_is_refused_before_any_write(
    tmp_path: Path, apm_binary_path: Path, target: str, user: bool
) -> None:
    """The MCP stage's admission is asked before the deploy: the install refuses with the
    stage's own rc 1 and message, as on main, but writes nothing (no restore needed); the
    dry run names the same cause and keeps the preview's exit code 0."""
    world = _World(tmp_path, apm_binary_path, target, user=user)
    before = world.state()

    planned = world.run("--dry-run")
    refused = world.run()

    cause = (
        "MCP dependencies are declared, but no effective target can accept their "
        "configuration. Choose a supported --target and retry."
    )
    assert planned.returncode == 0, _evidence(planned)
    assert f"Would fail: {cause}" in " ".join((planned.stdout + planned.stderr).split())
    assert refused.returncode == 1, _evidence(refused)
    assert f"Error installing dependencies: {cause}" in " ".join(
        (refused.stdout + refused.stderr).split()
    ), _evidence(refused)
    for result in (planned, refused):
        said = result.stdout + result.stderr
        assert _RESTORED not in said, _evidence(result)
        assert "Traceback" not in said, _evidence(result)
    assert world.state() == before, _evidence(refused)
    assert _claimed_files(world.home) == [], _evidence(refused)


def test_a_project_bundle_install_whose_mcp_stage_fails_leaves_the_project(
    tmp_path: Path, apm_binary_path: Path
) -> None:
    """Project scope: the MCP stage failing after the deploy puts the project back."""
    world = _World(tmp_path, apm_binary_path, "copilot", user=False)
    before = world.state()

    stopped = world.faulted(APM_TEST_FAIL_PHASE=_MCP_STAGE)

    assert stopped.returncode != 0, _evidence(stopped)
    assert _RESTORED in stopped.stdout + stopped.stderr, _evidence(stopped)
    assert world.state() == before, _evidence(stopped)
    assert _claimed_files(world.home) == [], _evidence(stopped)


def _mcp_hook_targets() -> list[str]:
    """MCP-capable targets that deploy hooks at user scope (they copy the hook script)."""
    return [
        name
        for name in _mcp_targets()
        if "hooks" in (KNOWN_TARGETS[name].primitives or {})
        and "hooks" not in (KNOWN_TARGETS[name].unsupported_user_primitives or ())
    ]


@pytest.mark.parametrize("target", _mcp_hook_targets())
def test_a_bundle_install_refused_after_its_hook_write_leaves_home(
    tmp_path: Path, apm_binary_path: Path, target: str
) -> None:
    """An org-policy refusal right after the hook script is written leaves HOME as it was."""
    world = _World(tmp_path, apm_binary_path, target)
    profile = KNOWN_TARGETS[target]
    (world.home / (profile.user_root_dir or profile.root_dir)).mkdir(exist_ok=True)
    before = world.state()

    stopped = world.faulted(APM_TEST_REFUSE_AFTER="start.sh")

    assert stopped.returncode != 0, _evidence(stopped)
    assert "injected org-policy refusal after start.sh" in stopped.stdout + stopped.stderr
    assert world.state() == before, _evidence(stopped)
    assert _claimed_files(world.home) == [], _evidence(stopped)


def _repacked_world(
    tmp_path: Path, binary: Path, target: str, lsp: dict | None = None, **server_fields
) -> _World:
    """The world, its bundle repacked with the server's *server_fields* (and *lsp*)."""
    world = _World(tmp_path, binary, target)
    shutil.rmtree(world.isolated.work_root / "src" / "dist")
    world.bundle = world._pack(lsp, **server_fields)
    world.args = (*world.args[:-1], str(world.bundle))
    return world


def _plugin_root_world(tmp_path: Path, binary: Path, target: str) -> _World:
    world = _repacked_world(tmp_path, binary, target, args=["${CLAUDE_PLUGIN_ROOT}/s.js"])
    mcp = (world.bundle / ".mcp.json").read_text(encoding="utf-8")
    assert "${CLAUDE_PLUGIN_ROOT}/s.js" in mcp, mcp  # the packed server keeps the launcher
    return world


_PLUGIN_ROOT_TARGETS = [name for name in ("codex", "pi") if name in _mcp_targets()]


@pytest.mark.parametrize("target", _PLUGIN_ROOT_TARGETS)
def test_a_per_server_skip_never_reaches_the_pre_write_refusal(
    tmp_path: Path, apm_binary_path: Path, target: str
) -> None:
    """A server one target cannot write (a ${CLAUDE_PLUGIN_ROOT} launcher) is the MCP
    stage's per-server decision: the pre-write admission never reports "no effective
    target" for it, in the install or its dry run."""
    world = _plugin_root_world(tmp_path, apm_binary_path, target)

    planned = world.run("--dry-run")
    installed = world.run()

    for result in (planned, installed):
        said = " ".join((result.stdout + result.stderr).split())
        assert "no effective target can accept" not in said, _evidence(result)
        assert "Would fail:" not in said, _evidence(result)
        assert "Traceback" not in said, _evidence(result)


@pytest.mark.xfail(
    strict=True, reason="#7272 the per-server skip lands with #7186 (#7287 folds it)"
)
@pytest.mark.parametrize("target", _PLUGIN_ROOT_TARGETS)
def test_a_per_server_skip_installs_the_rest(
    tmp_path: Path, apm_binary_path: Path, target: str
) -> None:
    """With #7186, the ${CLAUDE_PLUGIN_ROOT} server is skipped with one [!] and the
    install exits 0."""
    world = _plugin_root_world(tmp_path, apm_binary_path, target)

    installed = world.run()

    said = installed.stdout + installed.stderr
    assert installed.returncode == 0, _evidence(installed)
    assert said.count("[!] Skipped MCP server") == 1, _evidence(installed)


def _targeted_server_world(tmp_path: Path, binary: Path, target: str, targets: list) -> _World:
    """The world, its bundle packed from a hand-written ``.mcp.json`` whose server keeps
    its ``targets:`` (a ``claude-plugin`` pack drops the field from ``apm.yml`` servers)."""
    world = _World(tmp_path, binary, target)
    src = world.isolated.work_root / "src"
    shutil.rmtree(src / "dist")
    manifest = (src / "apm.yml").read_text(encoding="ascii").split("dependencies:")[0]
    _write(src / "apm.yml", manifest + "dependencies:\n  apm: []\n")
    server = {"command": "node", "args": ["server.js"], "type": "stdio", "targets": targets}
    _write(src / ".mcp.json", json.dumps({"mcpServers": {f"{_NAME}-mcp": server}}))
    packed = world.runner.run(
        ("pack", "--format", "claude-plugin", "-o", str(src / "dist")),
        cwd=src,
        env=world.env,
        scenario_id="pack",
    )
    assert packed.returncode == 0, _evidence(packed)
    (world.bundle,) = sorted((src / "dist").iterdir())
    world.args = (*world.args[:-1], str(world.bundle))
    assert '"targets"' in (world.bundle / ".mcp.json").read_text(encoding="utf-8")
    return world


@pytest.mark.parametrize("dry_run", [False, True], ids=["install", "dry-run"])
def test_a_server_for_another_target_is_skipped_not_refused(
    tmp_path: Path, apm_binary_path: Path, dry_run: bool
) -> None:
    """A server declaring ``targets: [claude]`` under ``--target codex`` is the MCP
    stage's skip, named once: the install (and its dry run) exits 0 with the rest of
    the bundle; the pre-write admission refuses only a run with no MCP-capable target."""
    world = _targeted_server_world(tmp_path, apm_binary_path, "codex", ["claude"])
    before = world.state()

    result = world.run(*(("--dry-run",) if dry_run else ()))

    said = " ".join((result.stdout + result.stderr).split())
    assert result.returncode == 0, _evidence(result)
    assert "no effective target" not in said and "Would fail:" not in said, said
    assert "Traceback" not in said, said
    if dry_run:
        assert world.state() == before, _evidence(result)
        return
    skip = "MCP server targets [claude] do not overlap active install targets [codex]"
    assert said.count(skip) == 1, said
    assert (world.home / ".agents/skills/s/SKILL.md").is_file(), _evidence(result)
    config = world.mcp_config()
    assert not config.exists() or f"{_NAME}-mcp" not in config.read_text("utf-8")


def test_a_skipped_mcp_server_keeps_the_bundle_lsp_plan(
    tmp_path: Path, apm_binary_path: Path
) -> None:
    """A Copilot bundle whose MCP server Copilot skips (an ``${input:...}`` argument)
    still wires its LSP server: the dry run lists the LSP config the install writes."""
    lsp = {"nb-lsp": {"command": "pyright-langserver", "args": ["--stdio"]}}
    lsp["nb-lsp"]["extensionToLanguage"] = {".py": "python"}
    world = _repacked_world(tmp_path, apm_binary_path, "copilot", lsp, args=["${input:token}"])
    (world.home / ".copilot").mkdir(exist_ok=True)
    before = world.state()

    planned = world.run("--dry-run")
    assert planned.returncode == 0, _evidence(planned)
    assert world.state() == before, _evidence(planned)
    installed = world.run()

    assert installed.returncode == 0, _evidence(installed)
    written = sorted(
        path
        for path in world.home.rglob("*")
        if path.is_file()
        and "apm_modules" not in path.parts
        and path.name not in ("apm.yml", "apm.lock.yaml")
        and "nb-lsp" in path.read_text(encoding="utf-8", errors="replace")
    )
    assert written, _evidence(installed)
    listed = " ".join(planned.stdout.split())
    for path in written:
        assert str(path) in listed or path.relative_to(world.home).as_posix() in listed, (
            path,
            _evidence(planned),
        )


def test_a_native_mcp_conflict_leaves_no_unrecorded_bundle_file(
    tmp_path: Path, apm_binary_path: Path
) -> None:
    """A server name the user already holds in one target's MCP config is preserved
    while another target's config is written, and the install fails; the lockfile that
    failure commits records every bundle file left on disk (I1), so nothing stays
    behind unclaimed."""
    world = _World(tmp_path, apm_binary_path, "copilot")
    world.args = ("install", "-g", "--target", "copilot,codex", str(world.bundle))
    (world.home / ".codex").mkdir(exist_ok=True)
    config = world.mcp_config()
    config.parent.mkdir(parents=True, exist_ok=True)
    mine = {"mcpServers": {f"{_NAME}-mcp": {"command": "mine", "args": ["--keep"]}}}
    config.write_text(json.dumps(mine), encoding="utf-8")

    failed = world.run()

    said = " ".join((failed.stdout + failed.stderr).split())
    assert failed.returncode != 0, _evidence(failed)
    assert "MCP installation incomplete" in said, _evidence(failed)
    assert json.loads(config.read_text(encoding="utf-8")) == mine, _evidence(failed)
    lock = world.home / ".apm" / "apm.lock.yaml"
    recorded = lock.read_text(encoding="utf-8") if lock.exists() else ""
    left = [
        rel
        for rel in (".agents/skills/s/SKILL.md", ".agents/skills/t/SKILL.md")
        if (world.home / rel).exists()
    ]
    unrecorded = [rel for rel in left if rel not in recorded]
    assert unrecorded == [], (unrecorded, recorded, _evidence(failed))
    assert all(path.exists() for path in _claimed_files(world.home)), _evidence(failed)

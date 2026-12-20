"""The bundle's pre-write MCP admission refuses only what the MCP stage refuses (#7290).

A server whose ``targets:`` names no runtime of the run is the stage's per-server skip,
never a pre-write refusal; a run with no MCP-capable target is refused with the
stage's own message (``_no_mcp_runtime``).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from apm_cli.install.bundle_admission import refuse_unadmitted_bundle_mcp
from apm_cli.install.errors import RequiredIntegrationError
from apm_cli.models.dependency.mcp import MCPDependency

pytestmark = [pytest.mark.unit, pytest.mark.promise("P-INV-I7")]


class _Logger:
    def __init__(self) -> None:
        self.warnings: list[str] = []

    def warning(self, line: str) -> None:
        self.warnings.append(line)


def _server(**fields) -> MCPDependency:
    spec = {"name": "s", "registry": False, "transport": "stdio", "command": "node"}
    return MCPDependency.from_dict({**spec, "args": ["server.js"], **fields})


@pytest.mark.parametrize("dry_run", [False, True], ids=["install", "dry-run"])
def test_a_server_for_another_target_is_left_to_the_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APM_HOME", str(tmp_path / "apm-home"))
    logger = _Logger()

    refuse_unadmitted_bundle_mcp(
        [_server(targets=["claude"])],
        ["codex"],
        tmp_path,
        user_scope=False,
        logger=logger,
        dry_run=dry_run,
    )

    assert logger.warnings == []


def test_a_run_with_no_mcp_capable_target_is_refused_with_the_stage_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APM_HOME", str(tmp_path / "apm-home"))

    with pytest.raises(RequiredIntegrationError, match="no effective target can accept"):
        refuse_unadmitted_bundle_mcp(
            [_server()], ["agent-skills"], tmp_path, user_scope=False, logger=_Logger()
        )

"""OPS-4: a wheel without the bundled snapshot installs but cannot answer offline."""

from __future__ import annotations

import zipfile
from pathlib import Path

from scripts.check_wheel import missing_from


def _wheel(tmp_path: Path, members: list[str]) -> Path:
    path = tmp_path / "zapproof_mcp-0.0.0-py3-none-any.whl"
    with zipfile.ZipFile(path, "w") as archive:
        for member in members:
            archive.writestr(member, b"x")
    return path


def test_a_wheel_without_the_snapshot_is_reported(tmp_path: Path) -> None:
    wheel = _wheel(tmp_path, ["repindex/mcp/server.py"])

    assert missing_from(wheel) == [
        "repindex/data/snapshot.db",
        "repindex/data/snapshot.json",
    ]


def test_a_wheel_with_the_snapshot_passes(tmp_path: Path) -> None:
    wheel = _wheel(
        tmp_path,
        ["repindex/data/snapshot.db", "repindex/data/snapshot.json"],
    )

    assert missing_from(wheel) == []

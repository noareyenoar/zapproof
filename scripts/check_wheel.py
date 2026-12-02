"""Refuse a built wheel that cannot answer offline.

The bundled snapshot is gitignored because it is a database, and hatchling silently
omits an `artifacts` entry whose file is absent. A release built on a checkout that
never ran `scripts/build_snapshot.py` therefore installs cleanly and then answers
`index_unavailable` for every address. This check runs on the artifact itself, not on
the configuration that was supposed to produce it.

Run after `uv build`:

    uv run python scripts/check_wheel.py dist/*.whl

Exit codes: 0 the wheel carries the snapshot, 1 it does not, 2 usage error.
"""

from __future__ import annotations

import sys
import zipfile
from pathlib import Path

REQUIRED = ("repindex/data/snapshot.db", "repindex/data/snapshot.json")


def missing_from(wheel: Path) -> list[str]:
    """Return the required member suffixes the wheel does not contain."""
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
    return [required for required in REQUIRED if not any(n.endswith(required) for n in names)]


def main(argv: list[str] | None = None) -> int:
    wheels = [Path(arg) for arg in (argv if argv is not None else sys.argv[1:])]
    if not wheels:
        print("usage: check_wheel.py dist/*.whl", file=sys.stderr)
        return 2

    failed = False
    for wheel in wheels:
        if not wheel.is_file():
            print(f"error: {wheel} does not exist", file=sys.stderr)
            failed = True
            continue
        missing = missing_from(wheel)
        if missing:
            print(
                f"error: {wheel.name} is missing {', '.join(missing)}; "
                "run scripts/build_snapshot.py and rebuild",
                file=sys.stderr,
            )
            failed = True
        else:
            print(f"ok: {wheel.name} carries the bundled snapshot")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

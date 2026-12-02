"""R1-F2: the host a response names is the deployment's, never the caller's.

`ZAPPROOF_PUBLIC_URL` and `ZAPPROOF_ALLOW_HOST_FALLBACK` are read at import, so each
case boots a fresh interpreter — reloading the module in place would test a reload,
not a boot.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
ZERO = "0x" + "0" * 40

SCRIPT = f"""
import json
from starlette.testclient import TestClient
from repindex.api import app as module

with TestClient(module.app, base_url="https://request.test") as client:
    body = client.get("/v1/score/{ZERO}", headers=dict(host="spoofed.example")).json()
    print(json.dumps(dict(permalink=body["permalink"])))
"""


def _run(extra: dict[str, str]) -> subprocess.CompletedProcess[str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key
        not in (
            "ZAPPROOF_PUBLIC_URL",
            "ZAPPROOF_ALLOW_HOST_FALLBACK",
            "K_SERVICE",
        )
    }
    env.update({"USAGE_METRICS": "0", "RATE_LIMIT_PER_MINUTE": "0"})
    env.update(extra)
    return subprocess.run(
        [sys.executable, "-c", SCRIPT],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )


def _permalink(extra: dict[str, str]) -> str:
    completed = _run(extra)
    assert completed.returncode == 0, completed.stderr[-2000:]
    return str(json.loads(completed.stdout.strip().splitlines()[-1])["permalink"])


def test_the_configured_public_url_wins_over_a_spoofed_host() -> None:
    permalink = _permalink({"ZAPPROOF_PUBLIC_URL": "https://canonical.example"})
    assert permalink == f"https://canonical.example/v1/score/{ZERO}"


def test_without_a_public_url_and_without_the_flag_the_link_is_relative() -> None:
    permalink = _permalink({})
    assert permalink == f"/v1/score/{ZERO}"


def test_the_host_fallback_is_opt_in() -> None:
    permalink = _permalink({"ZAPPROOF_ALLOW_HOST_FALLBACK": "1"})
    assert permalink == f"https://spoofed.example/v1/score/{ZERO}"


def test_cloud_run_without_a_public_url_fails_at_import() -> None:
    completed = _run({"K_SERVICE": "zapproof"})
    assert completed.returncode != 0
    assert "ZAPPROOF_PUBLIC_URL" in completed.stderr


def test_cloud_run_with_a_public_url_boots() -> None:
    permalink = _permalink(
        {
            "K_SERVICE": "zapproof",
            "ZAPPROOF_PUBLIC_URL": "https://canonical.example",
        }
    )
    assert permalink == f"https://canonical.example/v1/score/{ZERO}"

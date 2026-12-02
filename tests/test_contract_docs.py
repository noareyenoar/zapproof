"""The documents and the code tell one story about the paid x402 route.

N3: the skill and site said `GET /v1/score` might ask for 1 sat (amount "1000"),
while the code serves a separate `GET /v1/paid/score/{identifier}` route at a
`$0.005` default and the deployment never switches it on. This test reads the
constants out of `paid.py` without importing the optional x402 SDK, and fails when a
contract document drifts from them.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
PAID_SOURCE = (REPO / "src" / "repindex" / "api" / "paid.py").read_text(encoding="utf-8")
PAID_MODULE = ast.parse(PAID_SOURCE)


def _literal(node: ast.AST, seen: frozenset[str] = frozenset()) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return _constant(node.id, seen)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _literal(node.left, seen) + _literal(node.right, seen)
    raise AssertionError("paid.py constant is not a string expression")


def _constant(name: str, seen: frozenset[str] = frozenset()) -> str:
    if name in seen:
        raise AssertionError(f"circular constant {name} in paid.py")
    for node in PAID_MODULE.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    return _literal(node.value, seen | {name})
    raise AssertionError(f"{name} not found in paid.py")


PAID_PATH = _constant("PAID_PATH")
DEFAULT_PRICE = _constant("DEFAULT_PRICE")
PAID_PREFIX_TEXT = PAID_PATH.split("{", 1)[0]

# Documents an agent or operator reads to decide how to call the service. Historical
# reports and the owner's decision log are records, not the current contract.
CONTRACT_DOCS = (
    "src/repindex/api/static/skill.md",
    "src/repindex/api/static/skill.th.md",
    "llms-install.md",
    "distribution/site/templates/agents/index.html",
    "distribution/site/templates/agents/th/index.html",
    "distribution/site/templates/llms.txt",
    "distribution/site/templates/llms.th.txt",
    "docs/deploy_cloudrun.md",
    "docs/X402_PAID_ENDPOINT.md",
)

DISABLED_WORDS = ("not enabled", "disabled", "off unless", "ยังไม่เปิดใช้", "ปิดอยู่")


def _read(relative: str) -> str:
    return (REPO / relative).read_text(encoding="utf-8")


def test_the_constants_this_contract_is_written_against_are_still_the_code() -> None:
    """If either changes, every document below must be re-read, not silently pass."""
    assert PAID_PATH == "/v1/paid/score/{identifier}"
    assert DEFAULT_PRICE == "$0.005"


@pytest.mark.parametrize("relative", CONTRACT_DOCS)
def test_each_contract_document_names_the_paid_path_price_and_disabled_state(
    relative: str,
) -> None:
    text = _read(relative)
    lowered = text.lower()

    assert PAID_PREFIX_TEXT in text, f"{relative} does not name the paid path"
    assert "ZAPPROOF_X402_PRICE" in text, f"{relative} does not name the price variable"
    assert DEFAULT_PRICE in text, f"{relative} does not state the code default price"
    assert any(word in lowered for word in DISABLED_WORDS), (
        f"{relative} does not say the paid route is disabled"
    )

    # The old contract: a 1-sat toll on the free route, at amount "1000".
    assert 'amount: "1000"' not in text, f"{relative} still hard-codes the old amount"
    assert "1-sat toll is being brought online" not in text, (
        f"{relative} still advertises the old toll"
    )


def test_the_skill_says_the_free_route_never_asks_for_payment() -> None:
    english = _read("src/repindex/api/static/skill.md")
    thai = _read("src/repindex/api/static/skill.th.md")

    assert "does not ask for payment" in english
    assert "ไม่เคยเรียกเก็บเงิน" in thai
    # The payment steps belong to the paid route, not to the free GET.
    assert "**paid** `GET`" in english
    assert "**paid** `GET`" in thai


@pytest.mark.parametrize(
    "relative",
    (
        "distribution/site/templates/index.html",
        "distribution/site/templates/th/index.html",
    ),
)
def test_the_main_pages_do_not_advertise_a_live_toll(relative: str) -> None:
    text = _read(relative).lower()
    assert "1 sat" not in text
    assert "toll 1 sat" not in text
    assert "being brought online" not in text


def test_the_documented_enablement_matches_the_deploy_artifacts() -> None:
    """The docs say 'disabled' because the deployment does not set the flag."""
    deploy = _read("deploy/cloudrun/deploy.sh")
    dockerfile = _read("deploy/cloudrun/Dockerfile")

    assert "ZAPPROOF_X402_ENABLED" not in deploy
    assert "--extra paid" not in dockerfile


def test_the_container_image_does_not_trust_forwarded_headers_on_its_own() -> None:
    """R1-F1: `ZAPPROOF_TRUST_PROXY=1` baked into the image is spoofable off Cloud Run.

    The last `X-Forwarded-For` entry is only trustworthy behind Cloud Run's edge, so
    the deploy script sets the variable on the service; the image must not.
    """
    dockerfile = _read("deploy/cloudrun/Dockerfile")
    deploy = _read("deploy/cloudrun/deploy.sh")

    assert "ZAPPROOF_TRUST_PROXY=1" not in dockerfile
    assert "ZAPPROOF_TRUST_PROXY=1" in deploy


def test_a_deploy_smoke_checks_the_service_and_cannot_skip_the_log_exclusion() -> None:
    """OPS-2/OPS-8: a ready revision is not a working service; the exclusion is privacy."""
    deploy = _read("deploy/cloudrun/deploy.sh")

    assert "scripts/smoke_hosted.py --base-url \"$URL\"" in deploy
    assert "could not add the request-log exclusion" in deploy
    assert "|| echo \"   could not add the exclusion" not in deploy


def test_every_database_the_image_copies_is_built_before_the_image_build() -> None:
    """OPS-3/OPS-9: a clean checkout has no data/*.db; the image COPY needs both."""
    deploy = _read("deploy/cloudrun/deploy.sh")
    dockerfile = _read("deploy/cloudrun/Dockerfile")

    assert "COPY data/hosted.db" in dockerfile
    assert "COPY data/solana.db" in dockerfile
    assert "scripts/build_hosted_db.py" in deploy
    assert "scripts/build_solana_db.py" in deploy
    # The old conditional only noticed an absent file, never a stale one.
    assert "[ data/repindex.db -nt data/hosted.db ]" in deploy


def test_the_root_image_carries_the_project_build_inputs() -> None:
    """OPS-5: hatchling needs README.md and LICENSE, or `uv sync` fails in the image."""
    dockerfile = _read("Dockerfile")

    assert "README.md" in dockerfile
    assert "LICENSE" in dockerfile


@pytest.mark.parametrize(
    ("source", "rendered"),
    (
        ("src/repindex/api/static/skill.md", "public/skill.md"),
        ("src/repindex/api/static/skill.th.md", "public/skill.th.md"),
    ),
)
def test_the_rendered_site_skill_matches_its_source(source: str, rendered: str) -> None:
    """R3-05: the live site served the old 1-sat contract after the sources changed.

    `public/` is build output and gitignored, so this skips on a clean checkout; on a
    machine where it exists, a stale tree fails instead of being deployed.
    """
    path = REPO / rendered
    if not path.exists():
        pytest.skip("public/ is not rendered in this checkout")

    text = path.read_text(encoding="utf-8")
    match = re.search(r"Base URL: `(https://[^`]+)`", text)
    assert match, f"{rendered} does not name its API origin"
    assert text == _read(source).replace("__API_URL__", match.group(1))


def test_the_cloud_build_upload_excludes_local_secret_files() -> None:
    """`gcloud builds submit .` packages the tree; .env must never be in it."""
    ignore = _read(".gcloudignore")

    for pattern in (".env", ".env.*", "*.pem", "*.key", ".deploy"):
        assert pattern in ignore, f".gcloudignore does not exclude {pattern}"

"""Regression tests for security remediation N2: bound identifier parsing.

The probe before the fix: a 30,000-character base58-alphabet string spent 133 ms in
`_base58_ok` (quadratic big-integer arithmetic) and a 200,000-character one spent
5.5 s. One client could saturate a 1-CPU instance. Every shape the contract names is
far shorter than 200 characters, so the cap costs no legitimate identifier.
"""

from __future__ import annotations

import contextlib
import time

import pytest
from fastapi.testclient import TestClient
from hypothesis import given
from hypothesis import strategies as st

from repindex.api.app import app
from repindex.api.identifiers import (
    KIND_EVM,
    KIND_LIGHTNING_ADDRESS,
    KIND_LIGHTNING_NODE_PUBKEY,
    KIND_MPP_OPERATOR,
    KIND_SOLANA,
    MAX_IDENTIFIER_LEN,
    InvalidIdentifier,
    classify_identifier,
    normalise_identifier,
)

DISCLAIMER_MARKER = "not independently validated"
SOLANA = "Bd2xS189uhhnxUeBeVF3JFXrg8zQgrvqZtpqh8hgkCEQ"
EVM = "0x" + "ab" * 20


@pytest.fixture(scope="module")
def client() -> TestClient:
    return TestClient(app)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (EVM, (KIND_EVM, EVM)),
        (f"did:ethr:{EVM}", (KIND_EVM, EVM)),
        (f"did:ethr:8453:{EVM}", (KIND_EVM, EVM)),
        (f"did:pkh:eip155:8453:{EVM}", (KIND_EVM, EVM)),
        (SOLANA, (KIND_SOLANA, SOLANA)),
        ("02" + "ab" * 32, (KIND_LIGHTNING_NODE_PUBKEY, "02" + "ab" * 32)),
        ("User@Example.COM", (KIND_LIGHTNING_ADDRESS, "user@example.com")),
        ("mpp:Operator-1", (KIND_MPP_OPERATOR, "Operator-1")),
        ("mpp:host.example.com:8443", (KIND_MPP_OPERATOR, "host.example.com:8443")),
    ],
)
def test_legitimate_identifiers_still_classify_identically(
    value: str, expected: tuple[str, str]
) -> None:
    assert classify_identifier(value) == expected


def test_a_long_base58_string_is_rejected_without_decoding() -> None:
    raw = "z" * 30_000
    started = time.perf_counter()
    with pytest.raises(InvalidIdentifier):
        classify_identifier(raw)
    elapsed = time.perf_counter() - started

    assert elapsed < 0.005, f"took {elapsed * 1000:.1f} ms"


def test_the_cap_is_enforced_before_stripping_whitespace() -> None:
    with pytest.raises(InvalidIdentifier):
        classify_identifier(" " * (MAX_IDENTIFIER_LEN + 1))


def test_normalise_identifier_also_refuses_overlong_input() -> None:
    with pytest.raises(InvalidIdentifier):
        normalise_identifier("0x" + "a" * 30_000)


@pytest.mark.parametrize(
    "operator",
    ["", "bad operator", "semi;colon", "x" * 129, "emoji-🙂"],
)
def test_mpp_operator_is_a_bounded_ascii_token(operator: str) -> None:
    with pytest.raises(InvalidIdentifier):
        classify_identifier(f"mpp:{operator}")


def test_the_score_route_returns_422_instead_of_decoding_30k_chars(
    client: TestClient,
) -> None:
    response = client.get("/v1/score/" + "z" * 30_000)

    assert response.status_code == 422
    assert DISCLAIMER_MARKER in response.text
    assert "z" * 100 not in response.text


@given(st.text(min_size=0, max_size=1_000))
def test_classification_never_raises_anything_but_invalid_identifier(value: str) -> None:
    with contextlib.suppress(InvalidIdentifier):
        classify_identifier(value)

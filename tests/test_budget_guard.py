"""The budget guard can detach billing; prove the decision before it can act.

These tests are the only thing standing between a malformed budget notification
and an unlinked billing account, so they cover both directions: every ignore path
and the exact conditions that produce "unlink".
"""

from __future__ import annotations

import base64
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

REPO = Path(__file__).resolve().parent.parent


def _guard() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "budget_guard", REPO / "deploy" / "budget" / "guard" / "main.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    # dataclasses resolve the defining module through sys.modules.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _notice(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "budgetDisplayName": "zapproof-monthly",
        "costAmount": 100.0,
        "budgetAmount": 40.0,
        "alertThresholdExceeded": 2.0,
    }
    payload.update(overrides)
    return payload


def test_a_different_budget_is_ignored() -> None:
    guard = _guard()

    outcome = guard.evaluate(
        _notice(budgetDisplayName="another-project"),
        {},
        enforce=True,
        expected_budget="zapproof-monthly",
        multiplier=2.0,
    )

    assert outcome.action == "ignore"
    assert "another-project" in outcome.reason


def test_below_the_multiplier_is_ignored_even_when_the_alert_fired() -> None:
    guard = _guard()

    outcome = guard.evaluate(
        _notice(costAmount=79.0, alertThresholdExceeded=1.0),
        {},
        enforce=True,
        expected_budget="zapproof-monthly",
        multiplier=2.0,
    )

    assert outcome.action == "ignore"
    assert "below 2x" in outcome.reason


def test_enforcement_off_reports_would_unlink_and_does_nothing() -> None:
    guard = _guard()

    outcome = guard.evaluate(
        _notice(),
        {},
        enforce=False,
        expected_budget="zapproof-monthly",
        multiplier=2.0,
    )

    assert outcome.action == "would_unlink"
    assert "enforcement is off" in outcome.reason


def test_a_dry_run_message_can_never_unlink_even_when_armed() -> None:
    guard = _guard()

    outcome = guard.evaluate(
        _notice(),
        {"origin": "dry-run"},
        enforce=True,
        expected_budget="zapproof-monthly",
        multiplier=2.0,
    )

    assert outcome.action == "would_unlink"
    assert "synthetic" in outcome.reason


def test_armed_at_twice_the_budget_it_unlinks() -> None:
    guard = _guard()

    outcome = guard.evaluate(
        _notice(),
        {},
        enforce=True,
        expected_budget="zapproof-monthly",
        multiplier=2.0,
    )

    assert outcome.action == "unlink"
    assert "2.50x" in outcome.reason


def test_invalid_amounts_are_ignored_not_guessed() -> None:
    guard = _guard()

    for bad in (
        _notice(costAmount="100"),
        _notice(budgetAmount=0),
        _notice(costAmount=None),
        "not an object",
    ):
        outcome = guard.evaluate(
            bad,
            {},
            enforce=True,
            expected_budget="zapproof-monthly",
            multiplier=2.0,
        )
        assert outcome.action == "ignore", bad


def test_push_envelope_decodes_data_and_attributes() -> None:
    guard = _guard()
    notice = _notice()
    envelope = {
        "message": {
            "data": base64.b64encode(json.dumps(notice).encode()).decode(),
            "attributes": {"origin": "dry-run", "billingAccountId": "016658-F73DE9-F619D3"},
        }
    }

    decoded, attributes = guard._decode_push(envelope)

    assert decoded == notice
    assert attributes["origin"] == "dry-run"


def test_push_envelope_without_data_is_rejected() -> None:
    guard = _guard()

    try:
        guard._decode_push({"message": {}})
    except ValueError as error:
        assert "data" in str(error)
    else:  # pragma: no cover - the failure must be explicit
        raise AssertionError("a message without data must not decode")

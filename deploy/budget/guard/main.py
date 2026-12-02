#!/usr/bin/env python3
"""Cloud Billing budget guard: unlink billing when spend reaches 2x the budget.

OPS-10 (owner decision 2026-12-02): keep the existing Cloud Billing budget for
alerts, and when actual spend reaches twice that budget, detach the project from
its billing account so nothing more can be charged. This is the "cost cap is a
fact, not a hope" control behind the 40 THB/month budget.

How it is wired (see ../deploy.sh):

    Cloud Billing budget --notification--> Pub/Sub topic
        --OIDC push--> this service (private Cloud Run)
            --Cloud Billing API--> projects.updateBillingInfo (empty account)

The service is deliberately small and dependency-free: one HTTP handler, the
metadata-server token, and one API call. It is not part of the index and has no
access to any data.

Safety properties:

- `BILLING_GUARD_ENFORCE=0` (the default, and what deploy.sh starts with) logs
  `would unlink` and does nothing. Enforcement is a deliberate second deploy.
- Only notifications whose `budgetDisplayName` equals `BILLING_GUARD_BUDGET_NAME`
  are considered; a different budget's messages are ignored.
- Only `costAmount >= BILLING_GUARD_MULTIPLIER * budgetAmount` acts. The 2.0
  threshold subscription exists to wake the guard; the guard re-checks the ratio
  itself rather than trusting `alertThresholdExceeded`.
- A message published with the attribute `origin=dry-run` can never unlink,
  even when enforcement is on. deploy.sh uses that attribute for its synthetic
  test, so a re-run can never detach billing by accident.
- A malformed message is acknowledged (204) and logged, not retried for seven
  days. A failed unlink returns 500 so Pub/Sub retries it.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOG = logging.getLogger("budget-guard")

PROJECT = os.environ.get("BILLING_GUARD_PROJECT", "")
EXPECTED_BUDGET = os.environ.get("BILLING_GUARD_BUDGET_NAME", "")
MULTIPLIER = float(os.environ.get("BILLING_GUARD_MULTIPLIER", "2"))
ENFORCE = os.environ.get("BILLING_GUARD_ENFORCE", "0") == "1"
PORT = int(os.environ.get("PORT", "8080"))

METADATA_TOKEN_URL = (
    "http://metadata.google.internal/computeMetadata/v1/instance/"
    "service-accounts/default/token"
)
BILLING_INFO_URL = "https://cloudbilling.googleapis.com/v1/projects/{project}/billingInfo"
MAX_PUSH_BYTES = 256 * 1024


@dataclass(frozen=True)
class Outcome:
    action: str  # "ignore" | "would_unlink" | "unlink"
    reason: str


def evaluate(
    notification: object,
    attributes: dict[str, str],
    *,
    enforce: bool,
    expected_budget: str,
    multiplier: float,
) -> Outcome:
    """Decide what to do with one budget notification.

    Pure on purpose: the decision that can detach a billing account is tested
    without network, metadata server or Pub/Sub.
    """
    if not isinstance(notification, dict):
        return Outcome("ignore", "payload is not a JSON object")

    name = notification.get("budgetDisplayName")
    if expected_budget and name != expected_budget:
        return Outcome("ignore", f"budget {name!r} is not {expected_budget!r}")

    cost = notification.get("costAmount")
    budget = notification.get("budgetAmount")
    if (
        not isinstance(cost, (int, float))
        or not isinstance(budget, (int, float))
        or isinstance(cost, bool)
        or isinstance(budget, bool)
        or budget <= 0
    ):
        return Outcome(
            "ignore", f"costAmount/budgetAmount missing or invalid ({cost!r}/{budget!r})"
        )

    ratio = cost / budget
    if ratio < multiplier:
        return Outcome(
            "ignore",
            f"cost {cost} is {ratio:.2f}x budget {budget}, below {multiplier:g}x",
        )

    description = (
        f"cost {cost} is {ratio:.2f}x budget {budget} for {name!r}"
    )
    if attributes.get("origin") == "dry-run":
        return Outcome("would_unlink", f"{description}; synthetic dry-run message, not unlinking")
    if not enforce:
        return Outcome(
            "would_unlink", f"{description}; enforcement is off (BILLING_GUARD_ENFORCE=0)"
        )
    return Outcome("unlink", f"{description}; unlinking project {PROJECT!r}")


def _metadata_token() -> str:
    request = urllib.request.Request(
        METADATA_TOKEN_URL, headers={"Metadata-Flavor": "Google"}
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        body = json.load(response)
    token = body.get("access_token")
    if not isinstance(token, str) or not token:
        raise RuntimeError("metadata server returned no access token")
    return token


def unlink_billing(project: str) -> None:
    """Detach the project from its billing account via Cloud Billing API."""
    if not project:
        raise RuntimeError("BILLING_GUARD_PROJECT is not set")
    token = _metadata_token()
    url = BILLING_INFO_URL.format(project=project)
    body = json.dumps({"billingAccountName": ""}).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method="PUT",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        response.read()


def _decode_push(envelope: object) -> tuple[object, dict[str, str]]:
    if not isinstance(envelope, dict):
        raise ValueError("push envelope is not an object")
    message = envelope.get("message")
    if not isinstance(message, dict):
        raise ValueError("push envelope has no message")
    data = message.get("data")
    if not isinstance(data, str):
        raise ValueError("push message has no data")
    notification = json.loads(base64.b64decode(data))
    attributes = message.get("attributes") or {}
    if not isinstance(attributes, dict):
        attributes = {}
    return notification, {str(k): str(v) for k, v in attributes.items()}


class Handler(BaseHTTPRequestHandler):
    server_version = "zapproof-budget-guard"

    def _reply(self, status: int, text: str = "") -> None:
        payload = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if payload:
            self.wfile.write(payload)

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        self._reply(200 if self.path in ("/", "/healthz") else 404, "ok")

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_PUSH_BYTES:
            self._reply(204)
            LOG.warning("ignored push with bad content-length %s", length)
            return
        raw = self.rfile.read(length)

        try:
            envelope = json.loads(raw)
            notification, attributes = _decode_push(envelope)
        except (ValueError, TypeError) as error:
            # A malformed message will never become valid; acknowledge it rather
            # than have Pub/Sub redeliver it for the whole retention window.
            LOG.error("ignored malformed push: %s", error)
            self._reply(204)
            return

        outcome = evaluate(
            notification,
            attributes,
            enforce=ENFORCE,
            expected_budget=EXPECTED_BUDGET,
            multiplier=MULTIPLIER,
        )

        if outcome.action == "unlink":
            try:
                unlink_billing(PROJECT)
            except (urllib.error.URLError, RuntimeError, TimeoutError) as error:
                LOG.error("UNLINK FAILED for project %s: %s", PROJECT, error)
                self._reply(500, "unlink failed")
                return
            LOG.error("BILLING UNLINKED for project %s: %s", PROJECT, outcome.reason)
        elif outcome.action == "would_unlink":
            LOG.warning("WOULD UNLINK: %s", outcome.reason)
        else:
            LOG.info("no action: %s", outcome.reason)

        self._reply(204)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        LOG.info("%s - %s", self.address_string(), format % args)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(name)s %(message)s"
    )
    LOG.info(
        "budget guard on port %s: project=%r budget=%r multiplier=%g enforce=%s",
        PORT,
        PROJECT,
        EXPECTED_BUDGET,
        MULTIPLIER,
        ENFORCE,
    )
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()

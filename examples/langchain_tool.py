"""`check_counterparty` as a LangChain tool.

This wrapper calls the same function the MCP server exposes, so an agent using
LangChain and an agent using MCP get byte-identical answers.

Install:  pip install langchain-core zapproof-mcp
"""

from __future__ import annotations

from typing import Any

from langchain_core.tools import tool

from repindex.mcp.server import check_counterparty as _check


@tool
def check_counterparty(identifier: str, rail: str = "any") -> dict[str, Any]:
    """Check a counterparty's settled-payment record before paying it.

    Base x402 evidence is indexed, plus a separate seven-day Solana window; every
    Solana answer states that window. Returns settlements, distinct payers, active
    days and a rules-based interpretation. `found: false`,
    `insufficient_evidence` and `rail_not_indexed` are not negative signals.
    Lightning and MPP are not indexed. Use it as one input among several, never as
    an approval to pay.
    """
    return _check(identifier, rail)  # type: ignore[arg-type]

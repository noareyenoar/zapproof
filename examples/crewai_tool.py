"""`check_counterparty` as a CrewAI tool.

Install:  pip install crewai zapproof-mcp
"""

from __future__ import annotations

from typing import Any

from crewai.tools import BaseTool
from pydantic import BaseModel, Field

from repindex.mcp.server import check_counterparty as _check


class CheckCounterpartyInput(BaseModel):
    """Arguments an agent supplies."""

    identifier: str = Field(
        description=(
            "EVM address, did:ethr/did:pkh, Solana address, or x402 seller wallet to "
            "check before payment"
        )
    )
    rail: str = Field(
        default="any",
        description=(
            "base, solana, lightning, or any; Base and a seven-day Solana window are "
            "indexed, Lightning is not"
        ),
    )


class CheckCounterpartyTool(BaseTool):
    """Payment-backed reputation lookup for a counterparty."""

    name: str = "check_counterparty"
    description: str = (
        "Check a counterparty's settled-payment record before paying it: Base x402 "
        "evidence, or a separate seven-day Solana window. Returns settlements, distinct "
        "payers, active days and a rules-based interpretation. Unknown is not bad: "
        "found:false, insufficient_evidence and rail_not_indexed are not negative "
        "signals. Lightning and MPP are not indexed."
    )
    args_schema: type[BaseModel] = CheckCounterpartyInput

    def _run(self, identifier: str, rail: str = "any") -> dict[str, Any]:
        if rail not in ("base", "solana", "lightning", "any"):
            return {
                "error": "invalid_rail",
                "detail": "rail must be one of: base, solana, lightning, any",
            }
        return _check(identifier, rail)  # type: ignore[arg-type]

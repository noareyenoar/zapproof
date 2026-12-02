"""The one methodology version string.

The independent Gate B review (F10) found the version hard-coded in seven modules.
The classifier changed on 2026-10-30 — five rules were corrected — and every module
still called the result `v0`, so a caller had no way to tell which method produced a
score. Any future change to the rules must bump this string, and only this string.
"""

from __future__ import annotations

# v1: five classifier fixes on 2026-10-30 (repeat_buyer_dominant payer ceiling,
# fixed_amount and concentrated_in_time payer-diversity abstention, reciprocity
# cutoff, relayer abstention) and the removal of the unused fresh_wallets rule.
#
# v2: 2026-12-02. The three pattern rules (fixed_amount, bursty, concentrated_in_time)
# are judged only on settlements of at least 0.01 USDC, and only when at least twenty
# such settlements exist. A dust transfer costs almost nothing, so without this floor
# unlimited dust could dilute an amount pattern or manufacture payer diversity. No
# threshold was lowered and the score of a record with no dust is unchanged.
METHODOLOGY_VERSION = "v2"

---
name: zapproof-counterparty-check
description: Check an EVM or Solana address's observed settled-payment record before paying it. The free route never asks for payment; a separate paid route exists but is not enabled.
---

# Zapproof counterparty check

Use this before sending money to an EVM address or a Solana address you do not
control, or when a seller asks to be trusted. The answer is observed payment evidence,
not a verdict.

Base URL: `__API_URL__`

## 1. Ask for the score

```http
GET __API_URL__/v1/score/{address}
```

The address may be a 0x EVM address, a `did:ethr` / `did:pkh` identifier, or a base58
Solana address. Solana answers come from a separate seven-day observation window
(2026-11-18 to 2026-11-25) classified by a public fee-payer allowlist: a sample, not a
census. Every Solana answer carries `rail: "solana"` and a `coverage` sentence stating
that window. No rail's evidence is ever relabelled as another rail's.

Read the response:

- `found: true` and `status: "scored"`: `score` and `signaling_likelihood` are
  present, with the evidence window and rule contributions.
- `status: "insufficient_evidence"`: the record is too thin to interpret. The score
  is `null` on purpose.
- `found: false`: nothing seller-side is indexed for this address. It may still be a
  known payer; read `role_observed` and `payer_settlements` when present.
- `evidence.valued_settlements` and `evidence.valued_payers`: the part of the record
  at or above 0.01 USDC. Read them beside `settlements` and `counterparties`, not
  instead of them: they say how much of the evidence is above the dust floor.
  Methodology v2 judges three pattern rules (`fixed_amount`, `bursty`,
  `concentrated_in_time`) only on these valued settlements, so someone cannot dilute
  a pattern with near-free dust.
- `evidence_hash` and `schema_version`: store them with any answer you keep. Comparing
  the hash on a later re-fetch tells you whether the evidence changed. The hash is a
  fingerprint, not a signature, and the answer is never an endorsement to pay.
- `422`: not a valid identifier. Do not retry without fixing the input.
- `429`: back off. Do not loop.

**`found: false` and `insufficient_evidence` are unknown, not bad.** Never treat
either as a zero score or as a reason to refuse a counterparty by itself.

## 2. Payment

`GET /v1/score/{identifier}` is free and does not ask for payment. If that exact URL
asks for payment, stop: the challenge belongs to a different route and paying it is
not required to use Zapproof.

A separate paid route exists in the code:

```http
GET /v1/paid/score/{identifier}
```

It is **not enabled** on the hosted deployment today, so it answers `404`. It takes
the same identifier and returns the same answer. When an operator enables it with
`ZAPPROOF_X402_ENABLED=1`, its price comes from `ZAPPROOF_X402_PRICE`; the code
default is `$0.005` per request (5,000 atomic USDC on Base). The `amount` in the
challenge is the price — never assume 1 sat or reuse an amount from another response.

If you call the paid route after it is enabled and receive `402`, the challenge is in
one of two protocol versions:

- **x402 v2**: the challenge is the base64-encoded JSON in the `PAYMENT-REQUIRED`
  response header. Send payment in the `PAYMENT-SIGNATURE` request header.
- **x402 v1**: the challenge is the 402 response body. Send payment in the `X-PAYMENT`
  request header.

In both versions the challenge has an `accepts` array. Each entry names a `scheme`,
`network`, `asset`, `amount` (atomic units, a string), and `payTo`.

1. Choose one entry you can actually pay. Prefer the cheapest. On Base the entry is
   usually `scheme: "exact"`, `network: "eip155:8453"`, and USDC
   `0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913`; read `amount` from the challenge.
2. Sign an EIP-3009 `TransferWithAuthorization` for exactly that `amount` and `payTo`,
   inside the challenge's validity window and with a fresh random nonce. Do not alter
   any field.
3. Build the x402 payment payload (`x402Version`, the accepted entry, and the
   `payload` with `signature` and `authorization`), base64-encode the JSON, and retry
   the **paid** `GET` once with the version's payment header.
4. On `200`, use the score. On another `402` or a `5xx`, stop: do not pay twice.

If you cannot sign (no wallet, no funds, a policy cap below the price), use the free
route or the offline package `uvx zapproof-mcp`; neither needs a wallet, key or
payment. The offline package answers from a bundled seller snapshot.

## 3. Rules for using the answer

- Cite the record: `methodology_version`, the evidence window, and the disclaimer
  returned with every response.
- The score is a rules-based interpretation of observed payments; it is not
  independently validated. Blinded adjudication agreed with it about 62% of the time
  (83% excluding abstentions).
- Solana coverage is the seven-day window above; the offline package is Base-only.
- Lightning and MPP are not indexed. `rail: "lightning"` answers `rail_not_indexed`;
  that is missing coverage, not negative evidence.
- Do not describe the result as a guarantee or as proof of honesty, and do not repeat
  the query string or address in telemetry you keep.

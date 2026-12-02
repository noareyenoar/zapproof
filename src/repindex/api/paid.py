"""The paid x402 route, off unless the deployment switches it on.

The free `/v1/score` answer stays free. This module adds a second route that answers
the same question after a USDC payment on Base, using the x402 `exact` scheme. It is
how a paying agent with no account can still call Zapproof, and it is what the x402
catalogs (Bazaar, x402scan, x402-list) require before they will index the service.

Two boundaries this module keeps:

* No key and no wallet live here. `pay_to` is a public address the owner controls;
  the facilitator moves the money. This server only verifies and forwards.
* The paid answer is not cacheable. The free route publishes a 60-second cache and
  an ETag; a paid resource that an intermediary can serve for free defeats itself,
  so the wrapper forces `no-store` and drops the ETag.

Environment (all read once at import time by the application):

  ZAPPROOF_X402_ENABLED=1        install the route at all
  ZAPPROOF_X402_PAY_TO           public, checksummed EVM address (required)
  ZAPPROOF_X402_NETWORK          eip155:8453 (default) or eip155:84532 for rehearsal
  ZAPPROOF_X402_PRICE            default "$0.005" - see the price note below
  ZAPPROOF_X402_FACILITATOR      optional facilitator URL override
  ZAPPROOF_X402_ICON_URL         optional catalog icon URL

Price note: $0.005, not $0.001. CDP charges $0.001 per on-chain settlement after the
free tier, so a $0.001 price would hand every later payment to the facilitator.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from typing import Annotated, Any
from urllib.parse import urlsplit

from eth_utils import is_checksum_address  # type: ignore[attr-defined]
from fastapi import FastAPI, Request, Response
from fastapi import Path as ApiPath
from x402.extensions.bazaar import OutputConfig, declare_discovery_extension
from x402.http import HTTPFacilitatorClient, PaymentOption
from x402.http.middleware.fastapi import PaymentMiddlewareASGI
from x402.http.types import RouteConfig
from x402.mechanisms.evm.exact import ExactEvmServerScheme
from x402.server import x402ResourceServer

from repindex.api.identifiers import MAX_IDENTIFIER_LEN

PAID_PREFIX = "/v1/paid"
PAID_PATH = PAID_PREFIX + "/score/{identifier}"
# The middleware matches Express-style parameters, not FastAPI's braces.
PAID_ROUTE_KEY = "GET " + PAID_PREFIX + "/score/:identifier"

MAINNET = "eip155:8453"
TESTNET = "eip155:84532"
DEFAULT_NETWORK = MAINNET
DEFAULT_PRICE = "$0.005"
DEFAULT_ICON = "https://raw.githubusercontent.com/noareyenoar/zapproof/main/assets/logo.png"
TESTNET_FACILITATOR = "https://x402.org/facilitator"
# The public facilitator serves testnets only; mainnet needs CDP (or another
# facilitator configured explicitly).
_NETWORKS = (MAINNET, TESTNET)
_PRICE = re.compile(r"^\$\d+(?:\.\d{1,6})?$")
_DESCRIPTION = (
    "Settled-payment evidence for one EVM or Solana address, as a rules-based "
    "interpretation with its limits stated. Unknown is returned as unknown."
)
_EXAMPLE = {
    "identifier": "0x0000000000000000000000000000000000000000",
    "found": False,
    "status": "unknown",
    "score": None,
    "note": "This is not a low score. This address is unknown, not bad.",
}


class PaidConfigError(ValueError):
    """The paid route is switched on but cannot be configured safely."""


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, "").strip() or default


def paid_config() -> dict[str, str]:
    """Read and validate the paid-route settings. Raises before serving anything."""
    pay_to = _env("ZAPPROOF_X402_PAY_TO")
    if not pay_to:
        raise PaidConfigError(
            "ZAPPROOF_X402_PAY_TO is required: the public address that receives the "
            "payment. It must be checksummed; convert it once with "
            "python -c 'from eth_utils import to_checksum_address; "
            "print(to_checksum_address(\"0x...\"))'."
        )
    if not is_checksum_address(pay_to):
        raise PaidConfigError(
            "ZAPPROOF_X402_PAY_TO must be an EIP-55 checksummed address. A "
            "lowercase address has no typo protection, and a mistyped payTo sends "
            "payments to nobody."
        )

    network = _env("ZAPPROOF_X402_NETWORK", DEFAULT_NETWORK)
    if network not in _NETWORKS:
        raise PaidConfigError(
            f"ZAPPROOF_X402_NETWORK must be one of {', '.join(_NETWORKS)}; got {network!r}"
        )

    price = _env("ZAPPROOF_X402_PRICE", DEFAULT_PRICE)
    if not _PRICE.match(price):
        raise PaidConfigError(
            f'ZAPPROOF_X402_PRICE must look like "$0.005" (US dollars, up to 6 '
            f"decimals); got {price!r}"
        )

    return {
        "pay_to": pay_to,
        "network": network,
        "price": price,
        "facilitator": _env("ZAPPROOF_X402_FACILITATOR"),
        "icon": _env("ZAPPROOF_X402_ICON_URL", DEFAULT_ICON),
    }


def facilitator_config(network: str, url: str = "") -> Any:
    """Where settlement happens. Mainnet without an override means Coinbase CDP."""
    if url:
        return {"url": url}
    if network == TESTNET:
        return {"url": TESTNET_FACILITATOR}
    missing = [name for name in ("CDP_API_KEY_ID", "CDP_API_KEY_SECRET") if not _env(name)]
    if missing:
        raise PaidConfigError(
            "Base mainnet settlement needs CDP credentials ("
            + ", ".join(missing)
            + "), or set ZAPPROOF_X402_FACILITATOR to another facilitator. There is "
            "no free mainnet facilitator that also feeds the Coinbase catalog."
        )
    from cdp.x402 import create_facilitator_config

    return create_facilitator_config()


class PublicOriginMiddleware:
    """Make the request origin the deployment's configured public origin.

    The x402 SDK builds the 402 `resource.url` from the request's scheme and `Host`
    header. Behind a proxy those are correct only if every `X-Forwarded-*` header is
    trusted, and trusting headers a client can spoof lets the client choose the URL
    it is asked to pay. The deployment already knows its origin (`ZAPPROOF_PUBLIC_URL`
    is set by `deploy.sh`), so it is used instead of the headers. This middleware is
    installed outside the payment middleware so the rewrite happens before the SDK
    builds the challenge.
    """

    def __init__(self, app: Any, public_url: str) -> None:
        parsed = urlsplit(public_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise PaidConfigError(
                "ZAPPROOF_PUBLIC_URL must be an absolute http(s) URL when the paid "
                f"route is enabled; got {public_url!r}"
            )
        self.app = app
        self.scheme = parsed.scheme
        self.netloc = parsed.netloc

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            scope = dict(scope)
            scope["scheme"] = self.scheme
            headers = [(key, value) for key, value in scope["headers"] if key.lower() != b"host"]
            headers.append((b"host", self.netloc.encode("latin-1")))
            scope["headers"] = headers
        await self.app(scope, receive, send)


class PaidRequestMiddleware:
    """Remove conditional-request headers from the paid route.

    The paid handler is the free handler: if `If-None-Match` reaches it, it can answer
    `304 Not Modified` with no body *after* the payment middleware has settled the
    payment. The payer would be charged for an empty response. Conditional requests
    are a free-route feature; on the paid route every answer is new work.
    """

    CONDITIONAL = (b"if-none-match", b"if-modified-since")

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "http" and scope.get("path", "").startswith(PAID_PREFIX):
            scope = dict(scope)
            scope["headers"] = [
                (key, value)
                for key, value in scope["headers"]
                if key.lower() not in self.CONDITIONAL
            ]
        await self.app(scope, receive, send)


def install_paid_endpoint(
    app: FastAPI, handler: Callable[[str, Request], Response]
) -> None:
    """Add the paid route and its payment middleware to an existing app.

    `handler` is the free route's handler: the paid answer is the same evidence, so
    there is one implementation and no second story about what a score means.
    """
    # The x402 SDK builds `resource.url` from the request scheme and Host header. A
    # paid route without PUBLIC_URL would therefore ask the caller to pay a URL the
    # caller chose (independent review R1-F2), so it refuses to install at all.
    public_url = _env("ZAPPROOF_PUBLIC_URL")
    if not public_url:
        raise PaidConfigError(
            "ZAPPROOF_PUBLIC_URL is required when the paid route is enabled: the "
            "x402 challenge builds `resource.url` from the request host, which a "
            "caller can spoof. Set it to the deployment's public origin."
        )
    config = paid_config()
    server = x402ResourceServer(HTTPFacilitatorClient(facilitator_config(
        config["network"], config["facilitator"]
    )))
    # The SDK's own annotations disagree with its runtime: ExactEvmServerScheme does
    # not structurally match SchemeNetworkServer (payment_flows is typed as a dict of
    # configs but holds flow phase names), and the class is untyped. The prototype
    # against the real facilitator answered the same 402 this test asserts.
    server.register(config["network"], ExactEvmServerScheme())  # type: ignore[arg-type,no-untyped-call]

    routes = {
        PAID_ROUTE_KEY: RouteConfig(
            accepts=[
                PaymentOption(
                    scheme="exact",
                    pay_to=config["pay_to"],
                    price=config["price"],
                    network=config["network"],
                    max_timeout_seconds=60,
                )
            ],
            mime_type="application/json",
            description=_DESCRIPTION,
            service_name="Zapproof",
            tags=["reputation", "agents", "base", "x402"],
            icon_url=config["icon"],
            extensions=declare_discovery_extension(
                path_params_schema={
                    "properties": {"identifier": {"type": "string"}},
                    "required": ["identifier"],
                },
                output=OutputConfig(example=_EXAMPLE),
            ),
        )
    }
    app.add_middleware(PaymentMiddlewareASGI, routes=routes, server=server)
    # Added after the payment middleware so they sit outside it: the SDK must see the
    # rewritten origin, and the paid handler must not see conditional headers.
    app.add_middleware(PaidRequestMiddleware)
    app.add_middleware(PublicOriginMiddleware, public_url=public_url)

    def paid_score(
        identifier: Annotated[str, ApiPath(max_length=MAX_IDENTIFIER_LEN)],
        request: Request,
    ) -> Response:
        response = handler(identifier, request)
        # A paid answer must not be served again from a cache, and its ETag would
        # let a caller revalidate without paying.
        response.headers["Cache-Control"] = "no-store"
        if "etag" in response.headers:
            del response.headers["etag"]
        return response

    app.add_api_route(PAID_PATH, paid_score, methods=["GET"], response_model=None)
